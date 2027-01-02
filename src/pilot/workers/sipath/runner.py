# SPDX-License-Identifier: Apache-2.0
"""The process that runs one SiPath job over MCP.

The controller does not hold the MCP session. ``SiPathWorker.submit`` starts
this runner, detached, and the runner owns the server process for the life
of one job: it opens a run, takes the design through the planned steps, polls
each step's job, collects the outputs and writes a job report. Everything it
learns goes into files in the job directory (see ``jobs``).

That is what makes an interruption recoverable. A controller that dies leaves
the runner, the MCP server and the tools running. A controller that restarts
reads the same files and finds the job where it stands: still running, or
finished in its absence.

The runner takes its orders from ``job.json`` and from one file, ``cancel``.
Nothing SiPath returns is treated as an instruction.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import signal
import sys
import tempfile
import time
import traceback
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from pilot.canonical import canonical_bytes
from pilot.mcp import McpClient, McpError, ToolError
from pilot.workers.base import REPORT, report_problem
from pilot.workers.sipath import flow as mapping
from pilot.workers.sipath import jobs
from pilot.workers.sipath.flow import flow_names, provenance_of

READ_LIMIT = 262144  # characters kept of one readable report
ARTIFACTS = (  # (role, name in get_outputs "files")
    ("gds", "gds"),
    ("def", "def_"),
    ("netlist", "verilog"),
    ("signoff", "signoff"),
)
TEXT_REPORTS = (  # (name a policy reads, name in get_outputs "outputs.reports")
    ("sta/setup", "signoff_sta_setup"),
    ("sta/hold", "signoff_sta_hold"),
    ("sta/design_rules", "signoff_sta_design_rules"),
)


class Stop(Exception):
    """The job ends here, with this state."""

    def __init__(self, state: str, code: str | None, transient: bool, detail: str) -> None:
        super().__init__(detail)
        self.state, self.code, self.transient, self.detail = state, code, transient, detail


class Revoked(Exception):
    """The state no longer says that this runner is running the job."""


class Runner:
    def __init__(self, directory: Path) -> None:
        self.directory = directory
        job = jobs.load(directory / jobs.JOB)
        if job is None:
            raise SystemExit(f"{directory} holds no job")
        self.job = job
        self.plan: dict[str, Any] = job["plan"]
        self.run_dir = directory / jobs.RUN
        self.client: McpClient | None = None
        self.state: dict[str, Any] = {}
        self._began = time.monotonic()
        self._terminated = False
        self._sipath_job: str | None = None

    # -- state ---------------------------------------------------------------

    def _elapsed(self) -> float:
        return round(time.monotonic() - self._began, 3)

    def _save(self, **changes: Any) -> None:
        """Replace the state, unless the job has been taken from this runner.

        The worker gives a job up when it finds its runner gone, and records
        that. If it was wrong, this is where the runner learns it: the state
        on disk is no longer a running job of this process, so nothing is
        written and the runner ends.
        """
        path = self.directory / jobs.STATE
        with jobs.locked(self.directory):
            held = jobs.load(path)
            mine = (
                held is not None
                and held.get("state") == "running"
                and held.get("pid") == self.state.get("pid")
                and held.get("started") == self.state.get("started")
            )
            if not mine:
                raise Revoked
            self.state.update(changes)
            self.state["wall_seconds"] = self._elapsed()
            self.state["beat"] = round(time.time(), 3)
            jobs.replace(path, self.state)

    def _stop_requested(self) -> bool:
        return self._terminated or (self.directory / jobs.CANCEL).exists()

    # -- MCP -----------------------------------------------------------------

    def _call(self, tool: str, **arguments: Any) -> Any:
        assert self.client is not None
        began = time.monotonic()
        entry: dict[str, Any] = {"tool": tool, "arguments": arguments}
        try:
            answer = self.client.call(tool, arguments, self.plan["timeouts"]["call"])
            entry["answer"] = "sha256:" + hashlib.sha256(canonical_bytes(answer)).hexdigest()
            return answer
        except McpError as exc:
            entry["error"] = type(exc).__name__
            raise
        finally:
            entry["seconds"] = round(time.monotonic() - began, 3)
            with open(self.directory / jobs.CALLS, "a", encoding="utf-8") as out:
                out.write(json.dumps(entry, sort_keys=True, default=str) + "\n")

    def _wait(self, sipath_job: str, run: str, step: str) -> Mapping[str, Any]:
        """Poll one SiPath job until it ends, stopping it if a stop was requested.

        Every answer must be about the job that was started: its identifier,
        its run and its step. An answer about anything else is not a status
        of this job, whatever it says, and ends the job as a tool error.
        """
        self._sipath_job = sipath_job
        asked_at: float | None = None
        while True:
            status = self._call("job_status", job_id=sipath_job)
            if not isinstance(status, Mapping):
                raise Stop(
                    "failed", "infrastructure.tool_error", False, "job_status answered nothing"
                )
            about = (status.get("id"), status.get("run_id"), status.get("kind"))
            if about != (sipath_job, run, f"run_step {step}"):
                raise Stop(
                    "failed",
                    "infrastructure.tool_error",
                    False,
                    f"job_status answered about another job than the one started for '{step}'",
                )
            if status.get("status") != "running":
                self._sipath_job = None
                if asked_at is not None:
                    raise Stop("cancelled", None, False, "stopped on request")
                return status
            if self._stop_requested():
                if asked_at is None:
                    asked_at = time.monotonic()
                    with contextlib.suppress(ToolError):
                        self._call("cancel_job", job_id=sipath_job)
                elif time.monotonic() - asked_at > self.plan["timeouts"]["cancel"]:
                    # SiPath did not stop its job. End the server and its tools.
                    raise Stop("cancelled", None, False, "stopped by ending the server")
            self._save()
            time.sleep(self.plan["poll_seconds"])

    # -- the job -------------------------------------------------------------

    def run(self) -> int:
        me = os.getpid()
        started = None
        for _ in range(5):
            with contextlib.suppress(jobs.Unknown):
                started = jobs.process_started(me)
            if started:
                break
            time.sleep(0.2)
        if not started:
            # Without a start time nobody could tell this runner from a later
            # process with its identifier. Take nothing; the worker voids the lease.
            print("the runner could not establish its own start time", file=sys.stderr)
            return 1
        first = {
            "job": self.job["job"],
            "lease": self.job["lease"],
            "spec": self.job["spec"],
            "state": "running",
            "pid": me,
            "started": started,
            "since": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "step": None,
            "wall_seconds": 0.0,
            "beat": round(time.time(), 3),
        }
        if not jobs.create(self.directory / jobs.STATE, first):
            return 0  # the lease already has an owner; this process must do nothing
        self.state = first
        signal.signal(signal.SIGTERM, self._on_terminate)
        try:
            self._save(**self._attempt(), finished=datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"))
        except Revoked:
            print("the job was taken from this runner; nothing more is written", file=sys.stderr)
        return 0

    def _attempt(self) -> dict[str, Any]:
        """Run the flow and say how the job ended. The server is gone when this returns."""
        final: dict[str, Any]
        try:
            self._flow()
            final = {"state": "succeeded"}
        except Revoked:
            raise
        except Stop as stop:
            final = {"state": stop.state, "code": stop.code, "transient": stop.transient}
            final["detail"] = stop.detail[:500]
        except ToolError as exc:
            final = {"state": "failed", "code": "infrastructure.tool_error", "transient": False}
            final["detail"] = f"SiPath refused {exc.tool}"
        except McpError as exc:
            code = "infrastructure.worker_lost" if exc.transient else "infrastructure.tool_error"
            final = {"state": "failed", "code": code, "transient": exc.transient}
            final["detail"] = str(exc)[:500]
        except Exception:
            traceback.print_exc()
            final = {"state": "failed", "code": "infrastructure.tool_error", "transient": False}
            final["detail"] = "the runner failed; see runner.log"
        finally:
            ended = self._end_server(patient=True)
        # Whether the run's tools are gone is part of how the job ended. Where
        # that could not be confirmed, the worker confirms it before it tells
        # anyone the job is over.
        final["tools"] = "ended" if ended else "unknown"
        if self._terminated and final["state"] != "succeeded":
            final = {
                "state": "failed",
                "code": "infrastructure.worker_lost",
                "transient": True,
                "detail": "the runner was told to terminate",
                "tools": final["tools"],
            }
        return final

    def _on_terminate(self, *_: object) -> None:
        self._terminated = True

    def _end_server(self, patient: bool = False) -> bool:
        """End the server and this run's tool containers. Whether the containers are known gone.

        A tool container outlives the client that started it, so this run's
        are ended by label. ``patient`` keeps trying for as long as a stop may
        take before the answer is "not known".
        """
        if self.client is not None:
            with contextlib.suppress(Exception):
                self.client.close()
            self.client = None
        deadline = time.monotonic() + (self.plan["timeouts"]["cancel"] if patient else 0.0)
        while True:
            try:
                jobs.end_containers(self.run_dir)
                return True
            except jobs.Unknown:
                if time.monotonic() >= deadline:
                    return False
                time.sleep(min(1.0, self.plan["poll_seconds"]))

    def _flow(self) -> None:
        plan = self.plan
        self.client = McpClient(
            plan["server"], self.directory, plan["env"], self.directory / "server.log"
        )
        info = self.client.start(plan["timeouts"]["start"])
        server_started = None
        with contextlib.suppress(jobs.Unknown):
            server_started = jobs.process_started(self.client.pid or 0)
        self._save(
            server={
                "pid": self.client.pid,
                "started": server_started,
                "name": info.get("name"),
                "version": info.get("version"),
                "protocol": self.client.protocol,
            }
        )
        opened = self._call("open_run", design=plan["design"], workdir=str(self.run_dir))
        if not isinstance(opened, Mapping) or not isinstance(opened.get("run_id"), str):
            raise Stop("failed", "infrastructure.tool_error", False, "open_run returned no run")
        run = opened["run_id"]
        names = flow_names(opened)
        if names != plan["flow"]:
            raise Stop(
                "failed",
                "infrastructure.tool_error",
                False,
                "the design's flow is not the one verified at preflight",
            )
        self._save(run=run)

        parent: str | None = None
        verification: Any = None
        done: list[dict[str, Any]] = []
        failure: str | None = None
        ended: Mapping[str, Any] = {}
        for step in plan["steps"]:
            if self._stop_requested():
                raise Stop("cancelled", None, False, "stopped on request")
            arguments: dict[str, Any] = {"run_id": run, "step": step, "background": True}
            if parent is not None:
                arguments["parent"] = parent
            if plan["parameters"].get(step):
                arguments["variants"] = [plan["parameters"][step]]
            self._save(step=step)
            started = self._call("run_step", **arguments)
            if not isinstance(started, Mapping) or not isinstance(started.get("job_id"), str):
                raise Stop("failed", "infrastructure.tool_error", False, "run_step started no job")
            status = self._wait(started["job_id"], run, step)
            result = status.get("result")
            if isinstance(result, Mapping) and result.get("step") not in (None, step):
                raise Stop(
                    "failed",
                    "infrastructure.tool_error",
                    False,
                    f"the job started for '{step}' reported the result of another step",
                )
            selected = result.get("selected") if isinstance(result, Mapping) else None
            done.append({"step": step, "status": status.get("status"), "selected": selected})
            if status.get("status") != "done" or not isinstance(selected, str):
                failure, ended = step, status
                break
            parent = selected
            if result.get("verification") is not None:
                verification = result["verification"]  # a later step without one keeps it

        listed = self._call("list_attempts", run_id=run)
        attempts = listed.get("attempts") if isinstance(listed, Mapping) else None
        attempts = attempts if isinstance(attempts, list) else []
        if failure is not None and not any(
            isinstance(a, Mapping) and a.get("step") == failure for a in attempts
        ):
            # SiPath reports "no attempt of the step succeeded" and "the step
            # could not be run" the same way: a failed job. What tells them
            # apart is whether an attempt of the step was recorded. None was:
            # nothing ran, so this says nothing about the candidate.
            raise Stop(
                "failed",
                "infrastructure.tool_error",
                False,
                f"SiPath's job for step '{failure}' ended '{ended.get('status')}' "
                f"and recorded no attempt: {self._scrub(str(ended.get('error')))[:300]}",
            )
        chain = mapping.selected_chain(attempts, parent)
        outputs = self._call("get_outputs", run_id=run, attempt=parent) if parent else {}
        with contextlib.suppress(McpError):
            self._call("close_run", run_id=run)
        self._end_server()

        graph = jobs.load(self.run_dir / "graph.json") or {}
        found = provenance_of(graph)
        made_from = mapping.inputs_of(graph)
        seed = mapping.applied_seed(chain, plan["seed_parameters"])
        self._save(provenance=found, steps=done, head=parent, seed=seed)
        # Everything below asks one question: is this evidence about this job,
        # in the environment and from the inputs that were admitted at preflight?
        # If not, nothing is measured from it.
        problems = mapping.provenance_problems(found, plan["expect"])
        problems += mapping.source_problems(self.plan["task"], made_from)
        if made_from != plan["inputs"]:
            differing = sorted(
                key for key in made_from if made_from[key] != plan["inputs"].get(key)
            )
            problems.append(
                "the run was not made from the inputs verified at preflight: "
                + ", ".join(differing)
            )
        broken = mapping.chain_problem(chain, done, graph)
        if broken is not None:
            problems.append(broken)
        if parent and not (isinstance(outputs, Mapping) and outputs.get("attempt") == parent):
            problems.append("get_outputs answered about another attempt than the run's head")
        elif parent and chain and outputs.get("status") != chain[-1].get("status"):
            problems.append(
                "get_outputs says the run's head is "
                f"'{outputs.get('status')}', not the selected attempt the chain ends in"
            )
        if failure is None and plan["workload"] is not None:
            problems += self._workload_problems(chain, graph)
        if problems:
            raise Stop("failed", "infrastructure.tool_error", False, "; ".join(problems))
        self._report(run, parent, chain, verification, outputs, attempts, failure)

    def _workload_problems(
        self, chain: list[dict[str, Any]], graph: Mapping[str, Any]
    ) -> list[str]:
        """Why a power profile was not driven by the workload the task freezes. Empty if it was.

        SiPath's power plugin records, beside its activity, the digest of the
        testbench it simulated. A flow without a power profile has nothing to
        check. One with a profile and no such record cannot be attributed to
        the task's workload, and is refused like one with another testbench.
        """
        if mapping.coverage_ok(chain, 0.0) is None:
            return []
        records = {}
        listed = graph.get("attempts")
        for attempt in listed if isinstance(listed, list) else []:
            outputs = attempt.get("outputs") if isinstance(attempt, Mapping) else None
            named = outputs.get(mapping.ACTIVITY_RECORD) if isinstance(outputs, Mapping) else None
            found = self._inside(named)
            if found is not None:
                with contextlib.suppress(OSError, ValueError):
                    records[str(attempt.get("id"))] = jobs.load(found) or {}
        testbench = mapping.activity_testbench(chain, records)
        if testbench is None:
            return ["the run does not say which testbench drove its power profile"]
        if f"sha256:{testbench}" != self.plan["task"]["workloads"]["visible"].get("digest"):
            return ["the testbench that drove the power profile is not the task's visible workload"]
        return []

    # -- the report ----------------------------------------------------------

    def _report(
        self,
        run: str,
        head: str | None,
        chain: list[dict[str, Any]],
        verification: Any,
        outputs: Any,
        attempts: list[Any],
        failure: str | None,
    ) -> None:
        plan = self.plan
        completed = failure is None
        coverage = mapping.coverage_ok(chain, plan["min_activity_coverage"]) if completed else None
        unapplied = mapping.applied_problems(chain, plan["parameters"], completed)
        measured = (
            mapping.measurements(chain, plan["mode"], plan["workload"], plan["power_corner"])
            if completed and not unapplied
            else []  # nothing is measured of a flow that stopped, or of a run nobody asked for
        )
        if coverage is False:
            # A workload that annotated too little of the design measures nothing usable.
            withheld = ("power_workload", "power_workload_peak", "energy_per_cycle")
            measured = [metric for metric in measured if metric["name"] not in withheld]
        attempt = self.job["record"]["attempt"]
        texts = self._texts(head, chain, verification, outputs, attempts, failure, unapplied)
        report = {
            "schema": REPORT,
            "run": run,
            "graph": head or "none",
            "promoted": mapping.promoted(
                [a for a in attempts if isinstance(a, Mapping)], plan["flow"]
            ),
            "checks": mapping.checks(
                verification if completed else None, completed, coverage, not unapplied
            ),
            "measurements": measured,
            "artifacts": self._artifacts(outputs, chain) if completed else self._artifacts({}, []),
            "reports": [f"{attempt}/{name}" for name in texts],
        }
        reports = self.directory / jobs.REPORTS
        reports.mkdir(exist_ok=True)
        index = {}
        for number, (name, text) in enumerate(texts.items()):
            (reports / f"{number}.txt").write_text(text, encoding="utf-8")
            index[f"{attempt}/{name}"] = f"{number}.txt"
        problem = report_problem(report)
        if problem is not None:
            # Whatever SiPath returned, nothing that is not a valid report leaves here.
            raise Stop("failed", "infrastructure.tool_error", False, f"the job report {problem}")
        jobs.replace(reports / "index.json", index)
        jobs.replace(self.directory / jobs.REPORT, report)

    def _scrub(self, text: str) -> str:
        """Remove what locates this machine from a text before a policy may read it."""
        for path, label in ((str(self.run_dir), "<run>"), (str(self.directory), "<job>")):
            text = text.replace(os.path.realpath(path), label).replace(path, label)
        home = os.path.expanduser("~")
        if home and home != "/":
            text = text.replace(home, "<home>")
        return text[:READ_LIMIT]

    def _texts(
        self,
        head: str | None,
        chain: list[dict[str, Any]],
        verification: Any,
        outputs: Any,
        attempts: list[Any],
        failure: str | None,
        unapplied: list[str],
    ) -> dict[str, str]:
        summary = {
            "head": head,
            "failed_step": failure,
            "not_applied": unapplied,
            "steps": [
                {
                    "attempt": a.get("id"),
                    "step": a.get("step"),
                    "status": a.get("status"),
                    "parameters": a.get("params"),
                    "seconds": a.get("seconds"),
                    "error": None if a.get("error") is None else str(a.get("error"))[:2000],
                }
                for a in attempts
                if isinstance(a, Mapping)
            ],
        }
        texts = {"flow/summary": json.dumps(summary, indent=1, sort_keys=True, default=str)}
        if isinstance(verification, Mapping):
            texts["signoff/checks"] = json.dumps(
                verification, indent=1, sort_keys=True, default=str
            )
        for attempt in chain:
            if attempt.get("step") in (mapping.PLACEMENT, "extract"):
                name = f"{attempt['step']}/metrics"
                texts[name] = json.dumps(attempt.get("metrics") or {}, indent=1, sort_keys=True)
        listed = outputs.get("outputs") if isinstance(outputs, Mapping) else None
        files = listed.get("reports") if isinstance(listed, Mapping) else None
        if isinstance(files, Mapping):
            for name, key in TEXT_REPORTS:
                text = self._read_inside(files.get(key))
                if text is not None:
                    texts[name] = text
        return {name: self._scrub(text) for name, text in texts.items()}

    def _inside(self, path: Any) -> Path | None:
        """A path SiPath named, if it is a regular file inside this job's run directory."""
        if not isinstance(path, str) or not path:
            return None
        resolved = Path(os.path.realpath(path))
        root = Path(os.path.realpath(self.run_dir))
        if root not in resolved.parents or not resolved.is_file():
            return None
        return resolved

    def _read_inside(self, path: Any) -> str | None:
        found = self._inside(path)
        if found is None:
            return None
        with open(found, encoding="utf-8", errors="replace") as source:
            return source.read(READ_LIMIT)

    def _artifacts(self, outputs: Any, chain: list[dict[str, Any]]) -> list[dict[str, Any]]:
        wanted: list[tuple[str, Any]] = []
        files = outputs.get("files") if isinstance(outputs, Mapping) else None
        if isinstance(files, Mapping):
            for role, key in ARTIFACTS:
                entry = files.get(key)
                wanted.append((role, entry.get("path") if isinstance(entry, Mapping) else None))
        for attempt in chain:
            if attempt.get("step") == "extract":
                listed = attempt.get("artifacts")
                names = sorted(listed) if isinstance(listed, Mapping) else []
                wanted += [("spef", name) for name in names if name.endswith(".spef")]
        wanted.append(("graph", str(self.run_dir / "graph.json")))
        out = []
        for role, path in wanted:
            found = self._inside(path)
            if found is not None:
                out.append(self._keep(role, found))
        return out

    def _keep(self, role: str, path: Path) -> dict[str, Any]:
        """Copy a file into the digest-addressed artifact store and describe it."""
        store = Path(self.plan["artifacts"])
        store.mkdir(parents=True, exist_ok=True)
        sha = hashlib.sha256()
        handle, name = tempfile.mkstemp(dir=store, prefix=".incoming.")
        size = 0
        with os.fdopen(handle, "wb") as out, open(path, "rb") as source:
            while block := source.read(1 << 20):
                sha.update(block)
                out.write(block)
                size += len(block)
            out.flush()
            os.fsync(out.fileno())
        digest = sha.hexdigest()
        target = store / digest[:2] / digest
        target.parent.mkdir(exist_ok=True)
        if target.exists():
            os.unlink(name)
        else:
            os.replace(name, target)
        return {"role": role, "digest": f"sha256:{digest}", "bytes": size}


def detach(log: Path) -> None:
    """Leave the controller's process tree: new session, no terminal, output to a log."""
    if os.fork() > 0:
        os._exit(0)
    os.setsid()
    if os.fork() > 0:
        os._exit(0)
    with open(os.devnull, "rb") as null:
        os.dup2(null.fileno(), 0)
    with open(log, "ab") as out:
        os.dup2(out.fileno(), 1)
        os.dup2(out.fileno(), 2)


def main(argv: list[str] | None = None) -> int:
    arguments = sys.argv[1:] if argv is None else argv
    foreground = "--foreground" in arguments
    paths = [argument for argument in arguments if not argument.startswith("--")]
    if len(paths) != 1:
        print("usage: python -m pilot.workers.sipath.runner [--foreground] JOBDIR", file=sys.stderr)
        return 2
    directory = Path(paths[0]).resolve()
    if not foreground:
        detach(directory / "runner.log")
    return Runner(directory).run()


if __name__ == "__main__":
    raise SystemExit(main())
