# SPDX-License-Identifier: Apache-2.0
"""A stand-in for SiPath's MCP server, for tests that must run without any EDA tool.

It speaks the same protocol and offers the tools the worker uses, with the
answer shapes SiPath gives (recorded from SiPath at the commit the plan pins).
It runs nothing: a step "takes" a configured time and its metrics are a fixed
function of the step parameters. What it can do is misbehave on request, which
the real tools cannot be asked to do.

The scenario is a JSON file named by the environment variable ``FAKE_SIPATH``
and read again at every ``open_run``, so a test can change it between calls::

    seconds        {step: seconds a step takes}; "default" for the others (0.02)
    hang           [steps that never finish by themselves]
    ignore_cancel  true: cancel_job is accepted and changes nothing
    fail           {step: error}: the step's attempt fails and is recorded; the
                   job ends "failed", as SiPath ends a step no attempt of which succeeded
    job_error      {step: error}: the job fails before any attempt is recorded
    unselected     [steps whose job ends "done" with nothing selected]
    floor          lowest placement density the design fits in: a lower one is raised
    exit_at        step at whose start the server process dies
    tool_error     {tool: message}: the tool answers with an error
    omit_tools     [tools the server does not offer]
    flow           the design's flow, as a list of step names
    provenance     members merged over the run's provenance
    checks         {check: verdict} merged over the signoff verdict; null for a check
                   the design's signoff does not state
    designs        {name: description} listed beside the stand-in's own
    pdk            the name of the design's PDK (sky130A)
    corners        the corners its timing is reported at (tt_nom, ss_max, ff_min)
    power          {"coverage": fraction, "total_w": watts} adds a power profile
    leak           text put into a readable report, to test what a policy may see
    log            path of a file that gets one line per tool call
    edit           {"rtl" | "sdc" | "description" | "testbench": text}: that input of the
                   design is another file with the same name
    no_inputs      true: the run's graph records no inputs
    status_about   members merged over every job_status answer
    hide_attempts  [steps whose attempts list_attempts leaves out]
    relabel        {step: status}: the status list_attempts and the graph give the step's attempt
    outputs_about  members merged over every get_outputs answer
    stored         what the graph written into the run directory says, where it is not
                   what the server answers: {"empty": true} for no attempts,
                   {"status" | "params" | "metrics": {step: value}} for another record
                   of that step's attempt, {"unselected": [steps]} for steps the
                   graph names no selected attempt of

A design's inputs are pretend files. ``content(kind, design)`` is the sha256
of one, and the run's graph records its leading sixteen digits under a path,
as SiPath does. A test that freezes a task for the stand-in uses the same
function.
"""

from __future__ import annotations

import hashlib
import json
import os
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Any

FLOW = ["synth", "floorplan", "place", "cts", "route_digital", "extract", "signoff"]
CORNERS = ("tt_nom", "ss_max", "ff_min")
IMAGE = "sha256:" + "ab" * 32
PLACE = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "density": {"type": "number", "minimum": 0.05, "maximum": 1.0, "default": 0.55},
        "seed": {"type": "integer"},
        "timing_driven": {"type": "boolean", "default": True},
        "strategy": {"type": "string", "enum": ["area", "delay"]},
    },
}
TOOLS = (
    "list_designs",
    "describe_step",
    "open_run",
    "run_step",
    "job_status",
    "cancel_job",
    "list_attempts",
    "get_outputs",
    "close_run",
)


def scenario() -> dict[str, Any]:
    path = os.environ.get("FAKE_SIPATH")
    if not path or not os.path.exists(path):
        return {}
    with open(path, encoding="utf-8") as source:
        return json.load(source)


def note(entry: dict[str, Any]) -> None:
    path = scenario().get("log")
    if path:
        with open(path, "a", encoding="utf-8") as out:
            out.write(json.dumps(entry, sort_keys=True) + "\n")


def content(kind: str, design: str, edit: str = "") -> str:
    """The sha256 of one pretend input file of a design."""
    return hashlib.sha256(f"{kind} of {design}{edit}".encode()).hexdigest()


class ToolFailure(Exception):
    pass


class Server:
    def __init__(self) -> None:
        self.runs: dict[str, dict[str, Any]] = {}
        self.jobs: dict[str, dict[str, Any]] = {}
        self.lock = threading.Lock()

    # -- tools ---------------------------------------------------------------

    def list_designs(self) -> dict[str, Any]:
        names = {"gcd8": "gcd8: a stand-in design", "other": "another"}
        return {"designs": {**names, **scenario().get("designs", {})}}

    def describe_step(self, step: str | None = None) -> dict[str, Any]:
        names = scenario().get("flow", FLOW)
        schemas = {name: {"type": "object", "properties": {}} for name in names}
        schemas["place"] = PLACE
        if step is not None and step not in schemas:
            raise ToolFailure(f"unknown step {step}")
        return {step: schemas[step]} if step else schemas

    def open_run(self, design: str, workdir: str, **_: Any) -> dict[str, Any]:
        settings = scenario()
        run = f"{Path(design).stem}-{uuid.uuid4().hex[:6]}"
        os.makedirs(workdir, exist_ok=True)
        flow = settings.get("flow", FLOW)
        self.runs[run] = {"workdir": workdir, "flow": flow, "attempts": [], "design": design}
        return {
            "run_id": run,
            "workdir": workdir,
            "openroad": "docker fake-1",
            "pdk": settings.get("pdk", "sky130A"),
            "steps": flow,
            "flow": [{"step": step} for step in flow],
            "recorded_steps": {},
        }

    def run_step(
        self,
        run_id: str,
        step: str,
        parent: str | None = None,
        variants: list[dict[str, Any]] | None = None,
        background: bool = False,
        **_: Any,
    ) -> dict[str, Any]:
        settings = scenario()
        if settings.get("exit_at") == step:
            os._exit(17)
        run = self.runs[run_id]
        if step not in run["flow"]:
            raise ToolFailure(f"unknown step {step}")
        parameters = (variants or [{}])[0]
        unknown = set(parameters) - set(self.describe_step(step)[step]["properties"])
        if unknown:
            raise ToolFailure(f"{step}: unknown parameters {sorted(unknown)}")
        job = f"job-{uuid.uuid4().hex[:8]}"
        seconds = settings.get("seconds", {})
        self.jobs[job] = {
            "id": job,
            "run_id": run_id,
            "kind": f"run_step {step}",
            "status": "running",
            "step": step,
            "parent": parent,
            "parameters": parameters,
            "started": time.time(),
            "until": time.time() + seconds.get(step, seconds.get("default", 0.02)),
            "result": None,
            "error": None,
        }
        if not background:
            while self.job_status(job)["status"] == "running":
                time.sleep(0.01)
            return {**self.jobs[job]["result"], "job_id": job}
        return {"job_id": job, "status": "running", "kind": f"run_step {step}"}

    def job_status(self, job_id: str) -> dict[str, Any]:
        settings = scenario()
        with self.lock:
            job = self.jobs[job_id]
            step = job["step"]
            hung = step in settings.get("hang", [])
            if job["status"] == "running" and not hung and time.time() >= job["until"]:
                self._finish(job, settings)
            keys = ("id", "run_id", "kind", "status", "result", "error", "started")
            return {**{key: job[key] for key in keys}, **settings.get("status_about", {})}

    def cancel_job(self, job_id: str) -> dict[str, Any]:
        with self.lock:
            job = self.jobs[job_id]
            if job["status"] == "running" and not scenario().get("ignore_cancel"):
                job["status"] = "cancelled"
            return {"id": job_id, "status": job["status"]}

    def list_attempts(self, run_id: str, **_: Any) -> dict[str, Any]:
        settings = scenario()
        return {"attempts": self._shown(self.runs[run_id], settings, summaries=True)}

    @staticmethod
    def _shown(run: dict[str, Any], settings: dict[str, Any], summaries: bool) -> list[Any]:
        """The run's attempts as the scenario has them shown. A summary has no outputs."""
        hidden = settings.get("hide_attempts", []) if summaries else []
        relabel = settings.get("relabel", {})
        shown = []
        for attempt in run["attempts"]:
            if attempt["step"] in hidden:
                continue
            entry = {k: v for k, v in attempt.items() if not (summaries and k == "outputs")}
            if attempt["step"] in relabel:
                entry["status"] = relabel[attempt["step"]]
            shown.append(entry)
        return shown

    @staticmethod
    def _stored(attempts: list[Any], settings: dict[str, Any]) -> list[Any]:
        """The attempts as the stored graph has them, where the scenario makes it differ."""
        stored = settings.get("stored", {})
        if stored.get("empty"):
            return []
        out = []
        for attempt in attempts:
            entry = dict(attempt)
            for member in ("status", "params", "metrics"):
                if attempt["step"] in stored.get(member, {}):
                    changed = stored[member][attempt["step"]]
                    entry[member] = (
                        {**entry[member], **changed} if isinstance(changed, dict) else changed
                    )
            out.append(entry)
        return out

    def get_outputs(self, run_id: str, attempt: str) -> dict[str, Any]:
        run = self.runs[run_id]
        found = next(a for a in run["attempts"] if a["id"] == attempt)
        where = Path(found["dir"])
        files = {
            key: {"path": str(where / name), "bytes": (where / name).stat().st_size}
            for key, name in (("gds", "d.gds"), ("def_", "d.def"), ("verilog", "d.v"))
            if (where / name).exists()
        }
        reports = {"signoff_sta_setup": str(where / "sta_setup.rpt"), "outside": "/etc/hosts"}
        return {
            "attempt": attempt,
            "status": found["status"],
            "files": files,
            "outputs": {"reports": reports},
            **scenario().get("outputs_about", {}),
        }

    def close_run(self, run_id: str) -> dict[str, Any]:
        return {"run_id": run_id, "closed": True}

    # -- the pretend flow ----------------------------------------------------

    def _finish(self, job: dict[str, Any], settings: dict[str, Any]) -> None:
        step, run = job["step"], self.runs[job["run_id"]]
        if step in settings.get("job_error", {}):
            job.update(status="failed", error=settings["job_error"][step])
            return
        index = sum(1 for a in run["attempts"] if a["step"] == step)
        identifier = f"{step}.{index}"
        where = Path(run["workdir"]) / step / str(index)
        where.mkdir(parents=True, exist_ok=True)
        failed = settings.get("fail", {}).get(step)
        if step in settings.get("unselected", []):
            failed = "nothing selected"
        attempt = {
            "id": identifier,
            "step": step,
            "dir": str(where),
            "params": job["parameters"],
            "parent": job["parent"],
            "status": "failed" if failed else "selected",
            "metrics": {} if failed else self._metrics(run, step, settings, job["parameters"]),
            "error": failed,
            "seconds": round(time.time() - job["started"], 3),
            "artifacts": {},
            "outputs": {},
        }
        if not failed:
            for name in ("d.gds", "d.def", "d.v"):
                (where / name).write_text(f"{name} of {identifier} {job['parameters']}\n")
            if step == "extract":
                (where / "d.spef").write_text("spef\n")
                attempt["artifacts"] = {str(where / "d.spef"): "00"}
            leak = settings.get("leak", "")
            (where / "sta_setup.rpt").write_text(f"report in {where}\n{leak}\n")
            if step == "signoff" and settings.get("power"):
                # The power plugin's record of what it simulated, beside its activity.
                edit = settings.get("edit", {}).get("testbench", "")
                testbench = content("testbench", Path(run["design"]).stem, edit)
                record = {"simulation": {"testbench": ["/designs/tb.sv", testbench]}}
                (where / "power_activity.json").write_text(json.dumps(record))
                attempt["outputs"] = {"power_activity": str(where / "power_activity.json")}
        run["attempts"].append(attempt)
        if not failed:
            run["head"] = identifier
        self._graph(run, settings)
        if failed and step not in settings.get("unselected", []):
            error = f"step {step}: no successful attempt\n  {identifier}: {failed}"
            job.update(status="failed", error=error)
            return
        verdict = None
        if step == "signoff" and not failed:
            names = ("equivalence", "drc", "lvs", "antenna", "setup", "hold")
            checks = {name: "passed" for name in names}
            checks["harness"] = "skipped"
            checks.update(settings.get("checks", {}))
            checks = {name: stated for name, stated in checks.items() if stated is not None}
            verdict = {"execution": "completed", "verification": "passed", "checks": checks}
        job["status"] = "done"
        job["result"] = {
            "step": step,
            "selected": None if failed else identifier,
            "attempts": [attempt],
            "verification": verdict,
        }

    def _metrics(
        self, run: dict[str, Any], step: str, settings: dict[str, Any], own: dict[str, Any]
    ) -> dict[str, Any]:
        placed: dict[str, Any] = own if step == "place" else {}
        for attempt in run["attempts"]:
            if attempt["step"] == "place":
                placed = attempt["params"]
        density = max(placed.get("density", 0.55), settings.get("floor", 0.0))
        seed = placed.get("seed", 0)
        slack = 4.0 - 10.0 * (density - 0.65) ** 2 + 0.001 * (seed % 7)
        metrics: dict[str, Any] = {"cell_area_um2": 1500.0 + 40.0 * abs(density - 0.5)}
        metrics.update(insts=200.0, hpwl_um=2800.0, std_util=density)
        if step == "place":
            metrics["placement_density"] = density
        if step == "synth":
            metrics["synth_period_ns"] = 10.0
        prefix = "sta_" if step == "signoff" else ""
        corners = settings.get("corners", CORNERS)
        for offset, corner in enumerate(corners):
            metrics[f"{prefix}wns_{corner}"] = slack + 2.0 * (offset != 1)
            metrics[f"{prefix}whs_{corner}"] = 0.2
        if step == "extract":
            metrics.update({f"power_total_w_{corner}": 4.0e-4 for corner in corners})
        power = settings.get("power")
        if power and step == "signoff":
            metrics["power_activity_total_w"] = power.get("total_w", 3.0e-4)
            metrics["power_activity_coverage"] = power.get("coverage", 1.0)
            metrics["power_peak_w"] = 2 * power.get("total_w", 3.0e-4)
        return metrics

    def _graph(self, run: dict[str, Any], settings: dict[str, Any]) -> None:
        provenance = {
            "kind": "docker",
            "id": IMAGE,
            "platform": "linux/arm64",
            "threads": int(os.environ.get("SIPATH_THREADS", "0")),
            "cpus": None,
            "sipath": {"version": "0.0.0", "code_digest": "fake"},
            "pdk_release": {"version": "release-1", "match": True},
        }
        provenance.update(settings.get("provenance", {}))
        design = Path(run["design"]).stem
        edit = settings.get("edit", {})
        pdk = settings.get("pdk", "sky130A")
        graph = {
            "design": design,
            "pdk": pdk,
            "provenance": provenance,
            "head": run.get("head"),
            "attempts": self._stored(self._shown(run, settings, summaries=False), settings),
            "steps": {
                attempt["step"]: {"selected": attempt["id"]}
                for attempt in run["attempts"]
                if attempt["status"] == "selected"
                and attempt["step"] not in settings.get("stored", {}).get("unselected", [])
            },
        }
        if not settings.get("no_inputs"):
            # As SiPath records them: a digest of the resolved description, and
            # the leading digits of each input file's sha256 under its path.
            graph["inputs"] = {
                "design": content("description", design, edit.get("description", ""))[:16],
                "files": {
                    f"/designs/{design}/{design}.v": content("rtl", design, edit.get("rtl", ""))[
                        :16
                    ],
                    f"/designs/{design}/{design}.sdc": content("sdc", design, edit.get("sdc", ""))[
                        :16
                    ],
                    f"/pdk/{pdk}/libs.tech/tech.lef": content("tech", pdk)[:16],
                },
            }
        Path(run["workdir"], "graph.json").write_text(json.dumps(graph))


def respond(server: Server, message: dict[str, Any]) -> dict[str, Any] | None:
    method = message.get("method")
    if "id" not in message:
        return None
    if method == "initialize":
        wanted = message["params"]["protocolVersion"]
        version = scenario().get("protocol", wanted)
        return {
            "protocolVersion": version,
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "fake-sipath", "version": "0"},
        }
    settings = scenario()
    offered = [tool for tool in TOOLS if tool not in settings.get("omit_tools", [])]
    if method == "tools/list":
        return {"tools": [{"name": tool, "inputSchema": {"type": "object"}} for tool in offered]}
    if method == "tools/call":
        name = message["params"]["name"]
        arguments = message["params"].get("arguments", {})
        note({"tool": name, "arguments": arguments, "pid": os.getpid()})
        try:
            if name in settings.get("tool_error", {}):
                raise ToolFailure(settings["tool_error"][name])
            if name not in offered:
                raise ToolFailure(f"unknown tool {name}")
            answer = getattr(server, name)(**arguments)
        except ToolFailure as exc:
            return {"content": [{"type": "text", "text": str(exc)}], "isError": True}
        return {"content": [{"type": "text", "text": json.dumps(answer)}], "isError": False}
    return {}


def main() -> int:
    server = Server()
    for line in sys.stdin:
        message = json.loads(line)
        result = respond(server, message)
        if result is not None:
            reply = {"jsonrpc": "2.0", "id": message["id"], "result": result}
            sys.stdout.write(json.dumps(reply) + "\n")
            sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
