# SPDX-License-Identifier: Apache-2.0
"""Running the checks of a finished SiPath attempt again (plan section 5, level L1).

The independent grader asks for this once the search has ended. It is the
capability ``pilot.workers.base.Regrader`` of the SiPath worker, kept beside
the worker and apart from everything that runs a job.

What is run again, and how:

* A new MCP server process is started, with the server command and the
  environment the jobs ran with.
* *The end of the flow.* The attempt's own run is opened as a recorded run
  and a new run is forked from it, into a directory of the regrade, at the
  attempt the flow selected for the step ``extract`` (where the flow has no
  such step: the step before its last). Every step after that one is then
  run again in the fork, with the parameters the job asked of it. SiPath
  forks only a run whose recorded files still have the digests it recorded,
  so the rerun reads the attempt's own checkpoint and parasitics.
* *The first step.* Where SiPath attributes a check to the first step of the
  flow (the equivalence of the synthesized netlist), that step is run again
  from the frozen inputs, in a second new run.

What is then held to the attempt:

* The run directory must be the one that made the report the ledger records:
  its job report has the report's digest, and its attempt graph is the
  ``graph`` artifact the report names, before the rerun and after it.
* The layout and the netlist the rerun wrote must be the ``def`` and
  ``netlist`` artifacts of the report, byte for byte. What the first step
  wrote again must have the digest the run recorded for what it wrote then.
  The GDS stream is not compared: SiPath's writer stamps the time into it.
* Both new runs must state the environment and the inputs that were verified
  for the job.

What comes back is a job report of the rerun (``Regrade.report``). It states
the checks SiPath attributes to an attempt of the rerun, the worker's own
checks read again from the rerun, and the measurements the rerun's attempts
give. A check of an attempt that was not run again is absent from it.

Nothing SiPath returns is treated as an instruction, and the attempt's run
directory is only read: every file the rerun writes is in the regrade's own
directory, which is removed when the regrade ends. What is kept is what the
grader stores: SiPath's signoff record and attempt graphs of the rerun, with
the paths of this machine replaced by labels.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import shutil
import tempfile
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pilot.canonical import digest
from pilot.mcp import McpClient, McpError, ToolError
from pilot.workers.base import REPORT, Regrade, WorkerError, report_problem
from pilot.workers.sipath import flow as mapping
from pilot.workers.sipath import jobs
from pilot.workers.sipath.binding import KEPT_DIGITS
from pilot.workers.sipath.flow import flow_names, provenance_of

LEVEL = "L1"
FORK_AFTER = "extract"
TOOLS = (
    "open_run",
    "fork_run",
    "run_step",
    "job_status",
    "cancel_job",
    "list_attempts",
    "get_outputs",
    "close_run",
)
IDENTICAL = (("def", "def_", "layout (DEF)"), ("netlist", "verilog", "netlist"))
"""(role in a job report, name in get_outputs "files", what to call it)."""
TIMING = ("setup", "hold", "drv", "annotation", "unconstrained")
"""The checks SiPath's timing engine decides; its record names the engine once for all."""
UNVERIFIED = (
    ("unverified_decks", "rule deck"),
    ("unverified_rtl", "source"),
    ("unverified_sdc", "constraint"),
)
DETAIL = 300  # characters kept of a message of SiPath's


@dataclass(frozen=True)
class _Held:
    """The job that made a report, and the run it left."""

    directory: Path
    plan: Mapping[str, Any]
    graph: Mapping[str, Any]
    graph_digest: str

    @property
    def run(self) -> Path:
        return self.directory / jobs.RUN


@dataclass(frozen=True)
class _Shape:
    """Which steps a regrade runs again, and from where."""

    fork: str  # the attempt the new run is forked at
    tail: tuple[str, ...]  # the steps run again in the fork
    first: str | None  # the attempt of the first step, if that step is run again


def _sha256(path: Path) -> tuple[str, int]:
    sha, size = hashlib.sha256(), 0
    with open(path, "rb") as source:
        while block := source.read(1 << 20):
            sha.update(block)
            size += len(block)
    return sha.hexdigest(), size


def _artifact(report: Mapping[str, Any], role: str) -> Mapping[str, Any] | None:
    found = [item for item in report["artifacts"] if item["role"] == role]
    return found[0] if len(found) == 1 else None


def _held(worker: Any, attempt: str, report: Mapping[str, Any]) -> _Held | str:
    """The job of this worker that made ``report``, or why none can be regraded."""
    wanted = digest(dict(report))
    for path in sorted(worker.jobs.glob(f"*/{jobs.JOB}")):
        try:
            job = jobs.load(path)
            state = jobs.load(path.parent / jobs.STATE)
            kept = jobs.load(path.parent / jobs.REPORT)
        except (OSError, ValueError):
            continue
        if not job or not state or not kept or state.get("state") != "succeeded":
            continue
        record = job.get("record")
        if not isinstance(record, Mapping) or record.get("attempt") != attempt:
            continue
        if digest(kept) != wanted or not isinstance(job.get("plan"), Mapping):
            continue
        directory = path.parent
        named = _artifact(report, "graph")
        if named is None:
            return f"the report of attempt {attempt} names no attempt graph of its run"
        try:
            found, _ = _sha256(directory / jobs.RUN / "graph.json")
            graph = jobs.load(directory / jobs.RUN / "graph.json")
        except (OSError, ValueError):
            found, graph = "", None
        if graph is None or f"sha256:{found}" != named["digest"]:
            return (
                f"the run of attempt {attempt} is not as its report left it: its attempt "
                "graph is not the 'graph' artifact the report names"
            )
        return _Held(directory, job["plan"], graph, named["digest"])
    return f"the worker holds no run that made the report the ledger records for {attempt}"


def _selected(graph: Mapping[str, Any], step: str) -> str | None:
    steps = graph.get("steps")
    entry = steps.get(step) if isinstance(steps, Mapping) else None
    found = entry.get("selected") if isinstance(entry, Mapping) else None
    return found if isinstance(found, str) else None


def _stated(graph: Mapping[str, Any]) -> dict[str, Mapping[str, Any]]:
    """The checks a run's graph states, each with the attempt SiPath attributes it to."""
    verification = graph.get("verification")
    checks = verification.get("checks") if isinstance(verification, Mapping) else None
    if not isinstance(checks, Mapping):
        return {}
    return {str(name): check for name, check in checks.items() if isinstance(check, Mapping)}


def _shape(held: _Held) -> _Shape | str:
    steps = [step for step in held.plan.get("steps", []) if isinstance(step, str)]
    missing = [step for step in steps if _selected(held.graph, step) is None]
    if not steps or missing:
        return "the run did not take its flow to the end: there is no last step to run again"
    start = steps.index(FORK_AFTER) + 1 if FORK_AFTER in steps[:-1] else len(steps) - 1
    if start == 0:
        return "the flow has one step: there is no attempt to run its checks again from"
    first = _selected(held.graph, steps[0])
    attributed = any(check.get("attempt") == first for check in _stated(held.graph).values())
    fork = _selected(held.graph, steps[start - 1])
    assert fork is not None
    return _Shape(fork, tuple(steps[start:]), first if attributed else None)


def _unverified(graph: Mapping[str, Any]) -> str | None:
    """Why SiPath will not fork this run, where the run's own record already says so."""
    inputs = graph.get("inputs")
    inputs = inputs if isinstance(inputs, Mapping) else {}
    found = []
    for member, kind in UNVERIFIED:
        listed = inputs.get(member)
        if isinstance(listed, list) and listed:
            names = sorted({os.path.basename(str(path)) for path in listed})
            shown = ", ".join(names[:4]) + (", ..." if len(names) > 4 else "")
            plural = "file" if len(names) == 1 else "files"
            found.append(f"{len(names)} {kind} {plural} ({shown})")
    if not found:
        return None
    return (
        "SiPath does not continue a run from its checkpoints when it could not verify every "
        f"input of the run, and this run records {' and '.join(found)} as not verified; "
        "its checks can be run again only by running the whole flow again, which is another "
        "run and not a regrade of this one"
    )


def refusal(worker: Any, attempt: str, report: Mapping[str, Any], level: str) -> str | None:
    """Why the attempt cannot be regraded at ``level``. Nothing is run or written to tell."""
    if level != LEVEL:
        return (
            f"the SiPath worker regrades at {LEVEL}; {level} repeats every check with a "
            "second engine, and none is set up"
        )
    held = _held(worker, attempt, report)
    if isinstance(held, str):
        return held
    unverified = _unverified(held.graph)
    if unverified:
        return unverified
    shape = _shape(held)
    return shape if isinstance(shape, str) else None


class _Session:
    """One MCP server process of the regrade."""

    def __init__(self, settings: Mapping[str, Any], scratch: Path, labels: Sequence[Path]) -> None:
        self.settings = settings
        self.labels = labels
        self.client = McpClient(
            settings["server"], scratch, settings["env"], scratch / "server.log"
        )
        self.job: str | None = None

    def start(self) -> None:
        self.client.start(self.settings["timeouts"]["start"])
        offered = {tool.get("name") for tool in self.client.tools()}
        lacking = sorted(set(TOOLS) - offered)
        if lacking:
            raise WorkerError(f"the MCP server lacks the tools {lacking}", transient=False)

    def call(self, tool: str, **arguments: Any) -> Any:
        try:
            return self.client.call(tool, arguments, self.settings["timeouts"]["call"])
        except ToolError as exc:
            said = scrub(str(exc), self.labels)[:DETAIL]
            raise WorkerError(f"SiPath refused {exc.tool}: {said}", transient=False) from None

    def open(self, design: str, workdir: Path, flow: Sequence[str], resume: bool = False) -> str:
        arguments: dict[str, Any] = {"design": design, "workdir": str(workdir)}
        if resume:
            arguments["resume"] = True
        opened = self.call("open_run", **arguments)
        if not isinstance(opened, Mapping) or not isinstance(opened.get("run_id"), str):
            raise WorkerError("open_run returned no run", transient=False)
        if flow_names(opened) != list(flow):
            raise WorkerError(
                "the design's flow is not the one the job was planned for", transient=False
            )
        return opened["run_id"]

    def step(
        self, run: str, step: str, parent: str | None, parameters: Mapping[str, Any] | None
    ) -> Mapping[str, Any]:
        """Run one step to its end and return the last status of its job."""
        arguments: dict[str, Any] = {"run_id": run, "step": step, "background": True}
        if parent is not None:
            arguments["parent"] = parent
        if parameters:
            arguments["variants"] = [dict(parameters)]
        started = self.call("run_step", **arguments)
        job = started.get("job_id") if isinstance(started, Mapping) else None
        if not isinstance(job, str):
            raise WorkerError("run_step started no job", transient=False)
        self.job = job
        deadline = time.monotonic() + self.settings["timeouts"]["probe"]
        while True:
            status = self.call("job_status", job_id=job)
            about = (
                (status.get("id"), status.get("run_id"), status.get("kind"))
                if isinstance(status, Mapping)
                else None
            )
            if about != (job, run, f"run_step {step}"):
                raise WorkerError(
                    f"job_status did not answer about the job started for '{step}'",
                    transient=False,
                )
            if status.get("status") != "running":
                self.job = None
                return status
            if time.monotonic() >= deadline:
                raise WorkerError(f"the rerun of step '{step}' did not finish in time")
            time.sleep(self.settings["poll_seconds"])

    def attempts(self, run: str) -> list[dict[str, Any]]:
        listed = self.call("list_attempts", run_id=run)
        attempts = listed.get("attempts") if isinstance(listed, Mapping) else None
        return [dict(a) for a in attempts if isinstance(a, Mapping)] if attempts else []

    def end(self) -> None:
        if self.job is not None:
            with contextlib.suppress(McpError, WorkerError):
                self.client.call(
                    "cancel_job", {"job_id": self.job}, self.settings["timeouts"]["cancel"]
                )
        with contextlib.suppress(Exception):
            self.client.close()


def scrub(text: str, labels: Sequence[Path]) -> str:
    """``text`` with the paths that locate this machine replaced by labels.

    ``labels`` are the directories to name, most specific first: the
    regrade's own, the attempt's run, the worker's. The home directory is
    replaced last.
    """
    names = ("<regrade>", "<run>", "<worker>")
    for path, label in zip(labels, names, strict=False):
        for spelling in (os.path.realpath(path), str(path)):
            text = text.replace(spelling, label)
    home = os.path.expanduser("~")
    if home and home != "/":
        text = text.replace(home, "<home>")
    return text


def _inside(path: Any, root: Path) -> Path | None:
    """A path SiPath named, if it is a regular file inside ``root``."""
    if not isinstance(path, str) or not path:
        return None
    resolved = Path(os.path.realpath(path))
    if Path(os.path.realpath(root)) not in resolved.parents or not resolved.is_file():
        return None
    return resolved


def _outcome(
    session: _Session, run: str, step: str, status: Mapping[str, Any], attempts: list[Any]
) -> str | None:
    """The attempt a step's job selected, or None if the step ran and selected nothing."""
    result = status.get("result")
    selected = result.get("selected") if isinstance(result, Mapping) else None
    if status.get("status") == "done" and isinstance(selected, str):
        return selected
    if status.get("status") in ("done", "failed") and any(a.get("step") == step for a in attempts):
        return None  # the step ran and no attempt of it stood: a result, and a failed one
    said = scrub(str(status.get("error")), session.labels)[:DETAIL]
    raise WorkerError(
        f"the rerun of step '{step}' ended '{status.get('status')}' and recorded no attempt: "
        f"{said}",
        transient=False,
    )


def _standing(listed: Sequence[Mapping[str, Any]], graph: Mapping[str, Any], step: str) -> bool:
    """Whether the listing or the stored graph shows an attempt of ``step`` that stands."""
    stored = graph.get("attempts")
    stored = list(stored.values()) if isinstance(stored, Mapping) else stored
    records = [*listed, *(stored if isinstance(stored, list) else [])]
    return _selected(graph, step) is not None or any(
        isinstance(a, Mapping) and a.get("step") == step and a.get("status") == "selected"
        for a in records
    )


def _first_problem(
    step: str,
    selected: str | None,
    listed: Sequence[Mapping[str, Any]],
    graph: Mapping[str, Any],
) -> str | None:
    """Why the rerun of the first step does not tell one story. None if it does.

    ``selected`` is the attempt the step's job named, or None if it named
    none. An attempt the job named must be listed, as the selected start of
    a run, and be the one the stored graph records (E16: a listing that
    leaves it out is not a failed step). A job that named none must have
    left no attempt of the step standing, in the listing or in the graph.
    """
    if selected is None:
        if _standing(listed, graph, step):
            return f"step '{step}': its job selected no attempt, and one is recorded as selected"
        return None
    head = next((a for a in listed if a.get("id") == selected), None)
    if head is None:
        return f"step '{step}': the server's listing omits the attempt its job selected"
    if head.get("step") != step or head.get("status") != "selected":
        return f"step '{step}': its attempt is listed as '{head.get('status')}'"
    if head.get("parent") is not None:
        return f"step '{step}': its attempt is not the start of a run"
    return mapping.stored_problem([head], graph)


def _evidence_problem(
    held: Mapping[str, Any],
    before: Sequence[str],
    fork: str,
    tail: Sequence[str],
    ran: Sequence[tuple[str, str]],
    stopped: str | None,
    attempts: Sequence[Mapping[str, Any]],
    tail_graph: Mapping[str, Any],
    outputs: Any,
) -> str | None:
    """Why what the server answered and what it wrote do not tell one story. None if they do.

    A grade is decided from several statements of one rerun: the attempt
    each step's job selected (``ran``), the attempts the server lists for the
    fork (``attempts``), the graph SiPath wrote into the fork's directory
    (``tail_graph``), which is what a verdict cites, and the graph of the
    attempt's own run (``held``), which is the candidate. They must agree.

    The chain the fork inherited (E15). The ``applied`` check reads the
    parameters of the whole chain, so the steps ``before`` the ones run
    again are held as well: one selected attempt per step, in order, each
    the child of the one before, the last of them the attempt the fork was
    taken at, and each with the same step, status, parent, parameters and
    metrics in the candidate's graph and in the fork's.

    The steps run again (E13). One selected attempt per step, each the one
    its job named, each the child of the one before back to the fork, and
    each the same in the fork's graph.

    A step that did not stand. ``stopped`` is the step whose job selected
    nothing, if there is one. No attempt of it may be recorded as selected,
    and the listing may hold no attempt of a rerun step other than the
    selected ones and those of that step: the checks the graph attributes to
    a listed attempt of a rerun step are counted as the rerun's.

    ``outputs`` is None when the rerun stopped at a step; otherwise it must
    be about the last selected attempt.
    """
    last = ran[-1][1] if ran else fork
    chain = mapping.selected_chain(attempts, last)
    inherited = [a for a in chain if a.get("step") not in tail]
    again = [a for a in chain if a.get("step") in tail]
    if [a.get("step") for a in inherited] != list(before):
        return "the fork does not list the steps before the rerun as the attempt's run took them"
    previous: str | None = None
    for attempt in inherited:
        name = attempt.get("step")
        if attempt.get("status") != "selected":
            return f"step '{name}': the fork lists its attempt as '{attempt.get('status')}'"
        if attempt.get("parent") != previous:
            return f"step '{name}': the fork's attempt does not follow the step before it"
        previous = attempt.get("id")
    if previous != fork:
        return "the chain the fork lists does not end in the attempt the fork was taken at"
    problem = mapping.stored_problem(inherited, held)
    if problem is not None:
        return f"{problem}, where the stored graph is that of the attempt's own run"
    problem = mapping.stored_problem(inherited, tail_graph)
    if problem is not None:
        return problem

    if len(again) != len(ran):
        return f"the server lists {len(again)} attempts for {len(ran)} steps that were run again"
    for attempt, (step, selected) in zip(again, ran, strict=True):
        if attempt.get("id") != selected or attempt.get("step") != step:
            return f"step '{step}': the chain holds another attempt than the one its job selected"
        if attempt.get("status") != "selected":
            return f"step '{step}': its attempt is listed as '{attempt.get('status')}'"
        if attempt.get("parent") != previous:
            return f"step '{step}': its attempt does not follow the one before it from the fork"
        previous = selected
    problem = mapping.stored_problem(again, tail_graph)
    if problem is not None:
        return problem

    if stopped is not None and _standing(attempts, tail_graph, stopped):
        return f"step '{stopped}': its job selected no attempt, and one is recorded as selected"
    known = {a.get("id") for a in again}
    for attempt in attempts:
        name = attempt.get("step")
        if name in tail and name != stopped and attempt.get("id") not in known:
            return f"step '{name}': the server lists an attempt of it that no job selected"

    if outputs is not None:
        if not (isinstance(outputs, Mapping) and outputs.get("attempt") == previous):
            return "get_outputs answered about another attempt than the one the rerun ended in"
        if outputs.get("status") != "selected":
            return f"get_outputs says the attempt the rerun ended in is '{outputs.get('status')}'"
    return None


def _checkpoint(graph: Mapping[str, Any], attempt: str) -> tuple[str, str] | None:
    """The file an attempt left as its result and the digest SiPath recorded for it."""
    listed = graph.get("attempts")
    for entry in listed if isinstance(listed, list) else []:
        if not isinstance(entry, Mapping) or entry.get("id") != attempt:
            continue
        outputs, recorded = entry.get("outputs"), entry.get("artifacts")
        path = outputs.get("checkpoint") if isinstance(outputs, Mapping) else None
        kept = recorded.get(path) if isinstance(recorded, Mapping) else None
        if isinstance(path, str) and isinstance(kept, str) and len(kept) >= KEPT_DIGITS:
            return path, kept
    return None


def _comparable(held: _Held, task: Mapping[str, Any], graphs: Sequence[Mapping[str, Any]]) -> None:
    """Refuse a rerun that is not of the environment and the inputs verified for the job."""
    problems: list[str] = []
    for graph in graphs:
        problems += mapping.provenance_problems(provenance_of(graph), held.plan["expect"])
        made_from = mapping.inputs_of(graph)
        problems += mapping.source_problems(task, made_from)
        if made_from != held.plan["inputs"]:
            problems.append("the rerun was not made from the inputs verified for the job")
    if problems:
        raise WorkerError(
            "the rerun is not comparable with the run it repeats: "
            + "; ".join(dict.fromkeys(problems)),
            transient=False,
        )


def _workload_problem(
    chain: Sequence[Mapping[str, Any]], graph: Mapping[str, Any], root: Path, task: Any
) -> str | None:
    """Why a power profile of the rerun is not of the task's workload. None if it is or none ran."""
    if mapping.coverage_ok(chain, 0.0) is None:
        return None
    records = {}
    listed = graph.get("attempts")
    for attempt in listed if isinstance(listed, list) else []:
        outputs = attempt.get("outputs") if isinstance(attempt, Mapping) else None
        named = outputs.get(mapping.ACTIVITY_RECORD) if isinstance(outputs, Mapping) else None
        found = _inside(named, root)
        if found is not None:
            with contextlib.suppress(OSError, ValueError):
                records[str(attempt.get("id"))] = jobs.load(found) or {}
    testbench = mapping.activity_testbench(chain, records)
    if testbench is None:
        return "the rerun does not say which testbench drove its power profile"
    if f"sha256:{testbench}" != task["workloads"]["visible"].get("digest"):
        return "the testbench that drove the rerun's power profile is not the task's workload"
    return None


def _engines(record: Any) -> dict[str, str]:
    """The engine of each check, from the verification scope of SiPath's signoff record."""
    scope = record.get("verification_scope") if isinstance(record, Mapping) else None
    out = {}
    for name, entry in scope.items() if isinstance(scope, Mapping) else ():
        engine = entry.get("engine") if isinstance(entry, Mapping) else None
        if isinstance(engine, str) and engine and len(engine) <= 64:
            out[str(name)] = engine
    timing = out.pop("timing", None)
    if timing is not None:
        out.update({name: timing for name in TIMING})
    return out


def _resources(attempts: Sequence[Mapping[str, Any]], began: float) -> dict[str, Any]:
    steps = []
    for attempt in attempts:
        metrics = attempt.get("metrics") if isinstance(attempt.get("metrics"), Mapping) else {}
        entry: dict[str, Any] = {"step": attempt.get("step"), "seconds": attempt.get("seconds")}
        if mapping._number(metrics.get("mem_peak_mb")):
            entry["peak_memory_mb"] = metrics["mem_peak_mb"]
        steps.append(entry)
    return {"wall_seconds": round(time.monotonic() - began, 3), "steps": steps}


def regrade(worker: Any, attempt: str, report: Mapping[str, Any], level: str) -> Regrade:
    """Run the checks of ``attempt`` again and say what the rerun establishes."""
    reason = refusal(worker, attempt, report, level)
    if reason is not None:
        raise WorkerError(reason, transient=False)
    held = _held(worker, attempt, report)
    assert isinstance(held, _Held)
    shape = _shape(held)
    assert isinstance(shape, _Shape)
    began = time.monotonic()
    parent = worker.root / "regrades"
    try:
        parent.mkdir(parents=True, exist_ok=True)
        scratch = Path(tempfile.mkdtemp(dir=parent, prefix=f"{held.directory.name}-"))
    except OSError as exc:
        raise WorkerError(f"the regrade directory could not be made: {exc.strerror}") from None
    labels = (scratch, held.run, worker.root)
    session = _Session(worker.settings, scratch, labels)
    runs = (scratch / "head", scratch / "tail")
    ended = False
    try:
        return _regrade(worker, held, shape, session, report, runs, began)
    except McpError as exc:
        raise WorkerError(f"SiPath's MCP server: {exc}", transient=exc.transient) from None
    except (OSError, ValueError) as exc:
        raise WorkerError(f"the regrade failed: {exc}") from None
    finally:
        session.end()
        with contextlib.suppress(jobs.Unknown):
            for directory in runs:
                jobs.end_containers(directory)
            ended = True
        shutil.rmtree(scratch, ignore_errors=True)
        if not ended:
            # The regrade ran tools. Whoever grades next is told, and nothing is
            # recorded by a grade whose tools may still be writing.
            raise WorkerError(
                "whether the regrade's tools have stopped is not known; try again",
                transient=True,
            )


def _regrade(
    worker: Any,
    held: _Held,
    shape: _Shape,
    session: _Session,
    report: Mapping[str, Any],
    runs: tuple[Path, Path],
    began: float,
) -> Regrade:
    plan, task = held.plan, worker.manifest["task"]
    head_dir, tail_dir = runs
    steps, design = plan["steps"], plan["design"]
    asked = plan["parameters"]
    session.start()

    # The first step, from the frozen inputs, where a check is attributed to it.
    head: dict[str, Any] | None = None
    head_run = None
    first: str | None = None
    listed: list[dict[str, Any]] = []
    if shape.first is not None:
        head_run = session.open(design, head_dir, plan["flow"])
        status = session.step(head_run, steps[0], None, asked.get(steps[0]))
        listed = session.attempts(head_run)
        first = _outcome(session, head_run, steps[0], status, listed)
        head = next((a for a in listed if a.get("id") == first), None)

    # The end of the flow, in a fork of the attempt's own run.
    base = session.open(design, held.run, plan["flow"], resume=True)
    forked = session.call("fork_run", run_id=base, attempt=shape.fork, workdir=str(tail_dir))
    run = forked.get("run_id") if isinstance(forked, Mapping) else None
    if not isinstance(run, str):
        raise WorkerError("fork_run returned no run", transient=False)
    parent: str | None = shape.fork
    stopped = None
    ran: list[tuple[str, str]] = []
    for step in shape.tail:
        status = session.step(run, step, parent, asked.get(step))
        selected = _outcome(session, run, step, status, session.attempts(run))
        if selected is None:
            stopped = step
            break
        parent = selected
        ran.append((step, selected))
    attempts = session.attempts(run)
    outputs = session.call("get_outputs", run_id=run, attempt=parent) if stopped is None else {}
    for opened in (run, base, head_run):
        if opened is not None:
            with contextlib.suppress(McpError, WorkerError):
                session.call("close_run", run_id=opened)
    session.end()

    tail_graph = jobs.load(tail_dir / "graph.json")
    head_graph = jobs.load(head_dir / "graph.json") if shape.first is not None else None
    if tail_graph is None or (shape.first is not None and head_graph is None):
        raise WorkerError("the rerun recorded no attempt graph", transient=False)
    _comparable(held, task, [g for g in (head_graph, tail_graph) if g is not None])

    completed = stopped is None and (shape.first is None or head is not None)
    chain = mapping.selected_chain(attempts, parent)
    again = [a for a in chain if a.get("step") in shape.tail]
    # The tool's answers and the graphs it wrote must tell one story (E13, E15, E16). If
    # they do not, nothing can be said of the candidate from this rerun, and another may
    # differ.
    contradiction = None
    if head_graph is not None:
        contradiction = _first_problem(steps[0], first, listed, head_graph)
    if contradiction is None:
        contradiction = _evidence_problem(
            held.graph,
            steps[: len(steps) - len(shape.tail)],
            shape.fork,
            shape.tail,
            ran,
            stopped,
            attempts,
            tail_graph,
            outputs if stopped is None else None,
        )
    if contradiction is not None:
        raise WorkerError(
            f"the rerun's evidence contradicts itself: {contradiction}; run the command again",
            transient=True,
        )
    rerun = ([head] if head is not None else []) + again
    problem = _workload_problem(again, tail_graph, tail_dir, task) if completed else None
    if problem is not None:
        raise WorkerError(problem, transient=False)

    # The checks SiPath attributes to an attempt of the rerun, and no other.
    ids = {a.get("id") for a in attempts if a.get("step") in shape.tail}
    stated: dict[str, Any] = {}
    sources: dict[str, tuple[str, ...]] = {}
    for name, check in _stated(tail_graph).items():
        if check.get("attempt") in ids:
            stated[name], sources[name] = check.get("status"), ("signoff", "tail")
    if head is not None and head_graph is not None:
        for name, check in _stated(head_graph).items():
            if check.get("attempt") == head.get("id"):
                stated[name], sources[name] = check.get("status"), ("head",)
    names = {check["name"] for check in report["checks"]}
    applied = None
    if mapping.APPLIED_CHECK in names:
        applied = not mapping.applied_problems(chain, asked, completed)
    coverage = mapping.coverage_ok(again, plan["min_activity_coverage"]) if completed else None
    checks = mapping.checks({"checks": stated}, completed, coverage, applied)

    measured: list[dict[str, Any]] = []
    if completed and applied is not False:
        measured = mapping.measurements(rerun, plan["mode"], plan["workload"], plan["power_corner"])
    if coverage is False:
        withheld = ("power_workload", "power_workload_peak", "energy_per_cycle")
        measured = [metric for metric in measured if metric["name"] not in withheld]

    # What the rerun wrote, held to what the attempt left.
    unusable: list[str] = []
    artifacts: list[dict[str, Any]] = []
    files = outputs.get("files") if isinstance(outputs, Mapping) else None
    files = files if isinstance(files, Mapping) else {}
    for role, key, called in IDENTICAL:
        if stopped is not None:
            break
        entry = files.get(key)
        found = _inside(entry.get("path") if isinstance(entry, Mapping) else None, tail_dir)
        kept = _artifact(report, role)
        if found is None or kept is None:
            unusable.append(
                f"the {called} cannot be compared: "
                + ("the rerun wrote none" if found is None else "the report names none")
            )
            continue
        sha, size = _sha256(found)
        artifacts.append({"role": role, "digest": f"sha256:{sha}", "bytes": size})
        if f"sha256:{sha}" != kept["digest"] or size != kept["bytes"]:
            unusable.append(
                f"the {called} the rerun wrote is not the '{role}' artifact of the attempt"
            )
    if head is not None and head_graph is not None and shape.first is not None:
        before = _checkpoint(held.graph, shape.first)
        after = _checkpoint(head_graph, str(head.get("id")))
        written = _inside(after[0], head_dir) if after is not None else None
        if before is None or written is None:
            unusable.append(
                f"what step '{steps[0]}' wrote cannot be compared: "
                + ("the run" if before is None else "the rerun")
                + " does not record the file and its digest"
            )
        elif not _sha256(written)[0].startswith(before[1]):
            unusable.append(
                f"what the rerun of step '{steps[0]}' wrote is not what the attempt's run "
                "recorded for that step"
            )
    if f"sha256:{_sha256(held.run / 'graph.json')[0]}" != held.graph_digest:
        unusable.append("the attempt's run was changed while its checks were run again")

    # The files the results rest on, as SiPath wrote them, without this machine's paths.
    objects: dict[str, bytes] = {}
    record = None
    entry = files.get("signoff")
    signoff = _inside(entry.get("path") if isinstance(entry, Mapping) else None, tail_dir)
    if signoff is not None:
        text = signoff.read_text(encoding="utf-8", errors="replace")
        with contextlib.suppress(ValueError):
            record = json.loads(text)
        objects["signoff"] = scrub(text, session.labels).encode()
    for key, directory in (("tail", tail_dir), ("head", head_dir)):
        if (directory / "graph.json").is_file():
            text = (directory / "graph.json").read_text(encoding="utf-8", errors="replace")
            objects[key] = scrub(text, session.labels).encode()
    for key, role in (("signoff", "signoff"), ("tail", "graph")):
        if key in objects:
            sha = hashlib.sha256(objects[key]).hexdigest()
            artifacts.append({"role": role, "digest": f"sha256:{sha}", "bytes": len(objects[key])})

    own = ("tail", "head") if "head" in objects else ("tail",)
    evidence = {
        check["name"]: tuple(key for key in sources.get(check["name"], own) if key in objects)
        for check in checks
    }
    engines = _engines(record)
    rerun_report = {
        "schema": REPORT,
        "run": run,
        "graph": parent or "none",
        "promoted": mapping.promoted(chain, plan["flow"]),
        "checks": checks,
        "measurements": measured,
        "artifacts": artifacts,
        "reports": [],
    }
    problem = report_problem(rerun_report)
    if problem is not None:
        raise WorkerError(f"the report of the rerun {problem}", transient=False)
    return Regrade(
        report=rerun_report,
        levels={check["name"]: LEVEL for check in checks},
        engines={name: engine for name, engine in engines.items() if name in stated},
        evidence=evidence,
        objects=objects,
        unusable=tuple(unusable),
        resources=_resources(rerun, began),
    )
