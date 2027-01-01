# SPDX-License-Identifier: Apache-2.0
"""A simulated worker for offline tests and demonstrations.

It runs no tool. A job's measurements come from a fixed analytic function of
the knob settings and the seed, so a campaign against this worker is fully
reproducible and proves nothing about any design. What it does model
faithfully is the part the controller depends on: leases, jobs that take
time, jobs that fail, hang or disappear, and state that outlives the
controller process. The state is kept in a directory for that reason.

Configuration (all members optional)::

    duration_polls   polls before a job finishes (default 1)
    cpu_seconds      CPU time charged per job (default 12.0)
    wall_seconds     wall time charged per job (default 4.0)
    optimum          {knob: value} at which the simulated costs are lowest
    defaults         {knob: value} used when an attempt does not set a knob
    noise            relative seed-to-seed variation (default 0.0)
    violations       [{"knob", "above" or "below", "check"}] checks that fail
    faults           [{"attempt", "kind", ...}] see ``FAULTS``
    environment      members that override the declared execution environment

The settings are checked when the worker is made, before it creates its
directory: see ``settings_problem``. Settings that cannot be used raise
``SettingsError``, so nothing is ever started with them.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import tempfile
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from pilot.canonical import canonical_bytes, digest_bytes
from pilot.workers.base import JobSpec, JobStatus, LeaseConflict, SettingsError, WorkerError

FAULTS = (
    "fail",  # the job fails; "code" and "transient" describe how
    "hang",  # the job never finishes
    "check_fail",  # the job succeeds and the named "check" fails
    "no_promotion",  # the job succeeds without advancing past placement
    "submit_error",  # submit raises after the job was started: a lost reply
    "forget",  # the worker loses the job once it was started
    "corrupt",  # the lease ends up holding a different specification
    "bad_report",  # the job succeeds with a malformed report
    "bad_exit",  # the job reports success and the process exit status "exit_code";
    # "transient" is reported with it as given
    "unmetered",  # the job succeeds and reports none of the times named in "times"
    # The three cancel faults take "hang": true to keep the job from finishing by itself.
    "cancel_error",  # cancel cannot reach the worker, "times" times (default 1; -1 always)
    "cancel_slow",  # cancel is accepted and the job stops "polls" polls later (default 2)
    "cancel_ignored",  # cancel is accepted and the job never stops
    "wrong_identity",  # the answer to "where" (submit, lookup, poll or cancel; default
    # poll) names another job and lease
    "patch_report",  # the job succeeds and "patch" is merged over its report
    "measure",  # the job succeeds and reports "metric" as "value" in "unit"
    "read_error",  # reading a report of the attempt fails; "transient" says how,
    # "times" how often (default -1, always)
)


SETTINGS = (
    "duration_polls",
    "cpu_seconds",
    "wall_seconds",
    "optimum",
    "defaults",
    "noise",
    "violations",
    "faults",
    "environment",
)

WHERE = ("submit", "lookup", "poll", "cancel")
"""The calls a ``wrong_identity`` fault can answer wrongly."""

TIMES = ("cpu_seconds", "wall_seconds")
"""The times a job reports, and so the ones an ``unmetered`` fault can leave out."""

COMMON = ("attempt", "kind", "hang", "exit_code")
"""What a fault of any kind may state. ``hang`` keeps the job from finishing by
itself, and ``exit_code`` is the exit status the job reports once it ends."""

FAULT_MEMBERS = {
    # What a fault of each kind may state beside the common members. A member
    # the worker only passes on (a failure code, an exit status, a measured
    # value, the members of a patch) may hold anything: such a fault exists
    # to report what no sound worker would.
    "fail": ("code", "transient"),
    "hang": (),
    "check_fail": ("check",),
    "no_promotion": (),
    "submit_error": (),
    "forget": (),
    "corrupt": (),
    "bad_report": (),
    "bad_exit": ("transient",),
    "unmetered": ("times",),
    "cancel_error": ("times",),
    "cancel_slow": ("polls",),
    "cancel_ignored": (),
    "wrong_identity": ("where",),
    "patch_report": ("patch",),
    "measure": ("metric", "value", "unit"),
    "read_error": ("transient", "times"),
}


def _number(value: Any) -> bool:
    """Whether ``value`` is a finite number. True and false are not numbers."""
    return isinstance(value, int | float) and not isinstance(value, bool) and math.isfinite(value)


def _whole(value: Any) -> bool:
    """Whether ``value`` is a whole number, written as one. True and false are not."""
    return isinstance(value, int) and not isinstance(value, bool)


def _count_of(value: Any, least: int) -> bool:
    """Whether ``value`` is a whole number of at least ``least``."""
    return _whole(value) and value >= least


def _shown(value: Any) -> str:
    text = json.dumps(value, default=repr) if not isinstance(value, float) else repr(value)
    return text if len(text) <= 40 else text[:37] + "..."


def _fault_problem(fault: Any) -> str | None:
    if not isinstance(fault, Mapping):
        return "must be an object"
    kind = fault.get("kind")
    if not isinstance(kind, str) or kind not in FAULTS:
        return f"unknown fault kind {_shown(kind)}"
    if not isinstance(fault.get("attempt"), str) or not fault["attempt"]:
        return '"attempt" must name the attempt the fault is for'
    allowed = (*COMMON, *FAULT_MEMBERS[kind])
    unknown = sorted(str(name) for name in fault if name not in allowed)
    if unknown:
        return f'a "{kind}" fault has no member {", ".join(unknown)}'
    if "hang" in fault and not isinstance(fault["hang"], bool):
        return '"hang" must be true or false'
    if kind == "check_fail" and (not isinstance(fault.get("check"), str) or not fault["check"]):
        return '"check" must name the check that fails'
    if kind == "wrong_identity" and fault.get("where", "poll") not in WHERE:
        return f'"where" must be one of {", ".join(WHERE)}'
    if kind == "cancel_slow" and not _count_of(fault.get("polls", 2), least=0):
        return '"polls" must be a whole number of at least 0'
    if kind in ("cancel_error", "read_error") and not _count_of(fault.get("times", -1), least=-1):
        return '"times" must be a whole number of at least 0, or -1 for always'
    if kind == "unmetered":
        times = fault.get("times", [])
        if not isinstance(times, list) or any(name not in TIMES for name in times):
            return f'"times" must be a list of {" and ".join(TIMES)}'
    if kind == "patch_report" and not isinstance(fault.get("patch"), Mapping):
        return '"patch" must be an object'
    if kind == "measure":
        missing = [name for name in ("metric", "value", "unit") if name not in fault]
        if missing:
            return f'a "measure" fault must state {", ".join(missing)}'
        if not isinstance(fault["metric"], str):
            return '"metric" must name a metric'
    return None


def _violation_problem(rule: Any) -> str | None:
    if not isinstance(rule, Mapping):
        return "must be an object"
    unknown = sorted(str(name) for name in rule if name not in ("knob", "above", "below", "check"))
    if unknown:
        return f"has no member {', '.join(unknown)}"
    for name in ("knob", "check"):
        if not isinstance(rule.get(name), str) or not rule[name]:
            return f'"{name}" must be a name'
    if "above" not in rule and "below" not in rule:
        return 'must state "above" or "below"'
    for name in ("above", "below"):
        if name in rule and not _number(rule[name]):
            return f'"{name}" must be a finite number'
    return None


def settings_problem(config: Any, manifest: Mapping[str, Any] | None = None) -> str | None:
    """Why the simulated worker cannot be made with these settings. None if it can.

    Every member the worker reads is held to the type and range the worker
    computes with, so that nothing it reads can raise once a campaign runs:
    a count is a whole number, a time or a share a finite number that is not
    negative, a table an object, a list a list. True and false are not
    numbers. A member the worker does not know is refused as well: a
    misspelt setting would otherwise change nothing and say nothing.

    With a ``manifest`` the knob tables are also held to its platform:
    ``optimum`` and ``defaults`` name knobs of it, and give a number for a
    numeric one.
    """
    if config is None:
        return None
    if not isinstance(config, Mapping):
        return "the settings must be an object"
    unknown = sorted(str(name) for name in config if name not in SETTINGS)
    if unknown:
        return f"unknown settings: {', '.join(unknown)}"
    if "duration_polls" in config:
        polls = config["duration_polls"]
        if not _count_of(polls, least=0):
            return f'"duration_polls" must be a whole number of at least 0, not {_shown(polls)}'
    for name in ("cpu_seconds", "wall_seconds", "noise"):
        if name in config and not (_number(config[name]) and config[name] >= 0):
            return f'"{name}" must be a finite number of at least 0, not {_shown(config[name])}'
    for name in ("optimum", "defaults", "environment"):
        if name in config:
            table = config[name]
            if not isinstance(table, Mapping):
                return f'"{name}" must be an object, not {_shown(table)}'
            if any(not isinstance(key, str) for key in table):
                return f'"{name}" must be an object with names for keys'
    knobs = (
        {knob["name"]: knob["type"] for knob in manifest["platform"]["knobs"]}
        if manifest is not None
        else None
    )
    for name in ("optimum", "defaults"):
        for knob, value in config.get(name, {}).items():
            if knobs is not None and knob not in knobs:
                return f'"{name}" names "{knob}", which is not a knob of the platform'
            numeric = name == "optimum" if knobs is None else knobs[knob] in NUMERIC
            if numeric and not _number(value):
                return f'"{name}" must give a finite number for "{knob}", not {_shown(value)}'
            if name == "optimum" and not numeric:
                return f'"optimum" names "{knob}", which is not a numeric knob'
    for name, problem_of in (("violations", _violation_problem), ("faults", _fault_problem)):
        if name in config:
            if not isinstance(config[name], list):
                return f'"{name}" must be a list, not {_shown(config[name])}'
            for index, entry in enumerate(config[name]):
                problem = problem_of(entry)
                if problem:
                    return f'"{name}" entry {index}: {problem}'
    return None


NUMERIC = ("number", "integer")
"""The knob types the simulated costs depend on."""


class SimWorker:
    name = "sim"

    def __init__(
        self,
        root: Path | str,
        manifest: Mapping[str, Any],
        config: Mapping[str, Any] | None = None,
    ) -> None:
        # Checked first: a worker that cannot be used creates nothing.
        problem = settings_problem(config, manifest)
        if problem:
            raise SettingsError(problem)
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.manifest = manifest
        self.config = dict(config or {})
        self.submissions: list[str] = []

    # -- the Worker interface ---------------------------------------------

    def environment(self) -> dict[str, Any]:
        effective = dict(self.manifest["execution"])
        effective.update(self.config.get("environment", {}))
        effective["recorded"] = "effective"
        return effective

    def lookup(self, lease: str) -> JobStatus | None:
        job = self._load(lease)
        if job is None or self._forgotten(job):
            return None
        return self._status(job, "lookup")

    def submit(self, lease: str, spec: JobSpec) -> JobStatus:
        wanted = spec.digest()
        job = self._load(lease)
        if job is not None:
            if job["spec"] != wanted:
                raise LeaseConflict(lease)
            return self._status(job)
        fault = self._fault(spec.attempt)
        job = {
            "job": f"job-{lease}",
            "lease": lease,
            "spec": wanted,
            "record": spec.record(),
            "polls": 0,
            "state": "running",
            "fault": fault,
        }
        if fault and fault["kind"] == "corrupt":
            job["spec"] = digest_bytes(b"another specification")
        self._save(job)
        self.submissions.append(lease)
        if fault and fault["kind"] == "submit_error":
            raise WorkerError("the reply to submit was lost", transient=True)
        return self._status(job, "submit")

    def poll(self, job: str) -> JobStatus:
        held = self._by_job(job)
        if held["state"] == "running":
            held["polls"] += 1
            self._advance(held)
            self._save(held)
        return self._status(held, "poll")

    def cancel(self, job: str) -> JobStatus:
        held = self._by_job(job)
        fault = held["fault"] or {}
        kind = fault.get("kind")
        if kind == "cancel_error" and self._count(held, "cancel_errors", fault.get("times", 1)):
            raise WorkerError("the worker could not be reached to cancel", transient=True)
        if held["state"] == "running":
            if kind == "cancel_slow":
                held.setdefault("stopping", fault.get("polls", 2))
            elif kind != "cancel_ignored":
                held["state"] = "cancelled"
            held["cancel_requested"] = True
            self._save(held)
        return self._status(held, "cancel")

    def read(self, attempt: str, target: str) -> str:
        for path in sorted(self.root.glob("*.json")):
            job = json.loads(path.read_text(encoding="utf-8"))
            if job["record"]["attempt"] == attempt and job["state"] == "succeeded":
                fault = job["fault"] or {}
                if fault.get("kind") == "read_error" and self._count(
                    job, "read_errors", fault.get("times", -1)
                ):
                    raise WorkerError(
                        f"cannot read {target}", transient=bool(fault.get("transient", False))
                    )
                if target not in self._report(job)["reports"]:
                    break
                return f"simulated report {target} for {attempt}\n"
        raise WorkerError(f"no report {target} for {attempt}", transient=False)

    # -- simulation --------------------------------------------------------

    @staticmethod
    def _forgotten(job: Mapping[str, Any]) -> bool:
        return (job["fault"] or {}).get("kind") == "forget" and job["polls"] > 0

    def _fault(self, attempt: str) -> dict[str, Any] | None:
        for fault in self.config.get("faults", []):
            if fault.get("attempt") == attempt:
                return dict(fault)
        return None

    def _count(self, job: dict[str, Any], counter: str, times: int) -> bool:
        """Whether a fault limited to ``times`` occurrences happens once more."""
        seen = job.get(counter, 0)
        if 0 <= times <= seen:
            return False
        job[counter] = seen + 1
        self._save(job)
        return True

    def _advance(self, job: dict[str, Any]) -> None:
        fault = job["fault"] or {}
        kind = fault.get("kind")
        if "stopping" in job:
            job["stopping"] -= 1
            if job["stopping"] <= 0:
                job["state"] = "cancelled"
            return
        if (
            kind == "hang"
            or fault.get("hang")
            or (kind == "cancel_ignored" and job.get("cancel_requested"))
        ):
            return
        if job["polls"] < self.config.get("duration_polls", 1):
            return
        if kind == "fail":
            job["state"] = "failed"
            job["code"] = fault.get("code", "infrastructure.tool_error")
            job["transient"] = bool(fault.get("transient", False))
            job["exit_code"] = fault.get("exit_code", 1)
        else:
            job["state"] = "succeeded"
            job["exit_code"] = fault.get("exit_code", 0)
            if kind == "bad_exit":
                job["transient"] = bool(fault.get("transient", False))

    def _status(self, job: Mapping[str, Any], where: str = "") -> JobStatus:
        fault = job["fault"] or {}
        named = {"job": job["job"], "lease": job["lease"]}
        if fault.get("kind") == "wrong_identity" and fault.get("where", "poll") == where:
            named = {"job": "job-of-another-attempt", "lease": "lease-of-another-attempt"}
        fraction = 1.0 if job["state"] != "running" else 0.0
        costs = {
            "cpu_seconds": self.config.get("cpu_seconds", 12.0) * max(fraction, 0.25),
            "wall_seconds": self.config.get("wall_seconds", 4.0) * max(fraction, 0.25),
        }
        unreported = fault.get("times", ()) if fault.get("kind") == "unmetered" else ()
        report = self._report(job) if job["state"] == "succeeded" else None
        if report is not None and fault.get("kind") == "bad_report":
            report = {"run": report["run"]}
        return JobStatus(
            job=named["job"],
            lease=named["lease"],
            spec=job["spec"],
            state=job["state"],
            report=report,
            code=job.get("code"),
            transient=job.get("transient", False),
            costs={name: costs[name] for name in costs if name not in unreported},
            exit_code=job.get("exit_code"),
        )

    def _report(self, job: Mapping[str, Any]) -> dict[str, Any]:
        record = job["record"]
        fault = job["fault"] or {}
        config = record["config"]
        attempt = record["attempt"]
        netlist = canonical_bytes(
            {"simulated": "netlist", "config": config, "seed": record["seed"]}
        )
        failed = {
            rule["check"]
            for rule in self.config.get("violations", [])
            if self._violates(rule, config)
        }
        if fault.get("kind") == "check_fail":
            failed.add(fault["check"])
        checks = [
            {"name": check["name"], "status": "fail" if check["name"] in failed else "pass"}
            for check in self.manifest["task"]["checks"]
        ]
        measurements = self._measure(config, record["seed"])
        if fault.get("kind") == "measure":
            for metric in measurements:
                if metric["name"] == fault["metric"]:
                    metric.update(value=fault["value"], unit=fault["unit"])
        report = {
            "run": f"run-{record['seed']}",
            "graph": f"g-{attempt}",
            "promoted": fault.get("kind") != "no_promotion",
            "checks": checks,
            "measurements": measurements,
            "artifacts": [
                {"role": "netlist", "digest": digest_bytes(netlist), "bytes": len(netlist)}
            ],
            "reports": [f"{attempt}/sta/setup", f"{attempt}/place/density"],
        }
        if fault.get("kind") == "patch_report":
            report.update(fault["patch"])
        return report

    @staticmethod
    def _violates(rule: Mapping[str, Any], config: Mapping[str, Any]) -> bool:
        value = config.get(rule["knob"])
        if isinstance(value, bool) or not isinstance(value, int | float):
            return False
        return ("above" in rule and value > rule["above"]) or (
            "below" in rule and value < rule["below"]
        )

    def _measure(self, config: Mapping[str, Any], seed: int) -> list[dict[str, Any]]:
        """A smooth bowl around ``optimum`` per numeric knob, plus seeded noise."""
        knobs = {knob["name"]: knob for knob in self.manifest["platform"]["knobs"]}
        optimum = self.config.get("optimum", {})
        defaults = self.config.get("defaults", {})
        distance = 0.0
        for name, knob in sorted(knobs.items()):
            if knob["type"] not in NUMERIC:
                continue
            value = config.get(name, defaults.get(name, knob["min"]))
            span = (knob["max"] - knob["min"]) or 1.0
            best = optimum.get(name, (knob["min"] + knob["max"]) / 2)
            distance += ((value - best) / span) ** 2
        noise = self.config.get("noise", 0.0)
        period = self.manifest["task"]["constraints"]["clocks"][0]["period_ns"]

        def jitter(label: str) -> float:
            if not noise:
                return 1.0
            seedling = canonical_bytes({"seed": seed, "label": label, "config": dict(config)})
            unit = int.from_bytes(hashlib.sha256(seedling).digest()[:8], "big") / 2**64
            return 1.0 + noise * (2 * unit - 1)

        slack = period * (0.08 - 0.6 * distance) * jitter("slack")
        area = 1000.0 * (1.0 + 0.3 * distance) * jitter("area")
        energy = 2.5 * (1.0 + 0.4 * distance) * jitter("energy")
        corner = self.manifest["platform"]["corners"][0]["name"]
        mode = self.manifest["task"]["constraints"]["modes"][0]
        at = {"corner": corner, "mode": mode}
        return [
            {"name": "setup_slack", "value": _round(slack), "unit": "ns", **at},
            {"name": "effective_period", "value": _round(period - slack), "unit": "ns", **at},
            {"name": "cell_area", "value": _round(area), "unit": "um^2"},
            {"name": "energy_per_op", "value": _round(energy), "unit": "pJ", **at},
        ]

    # -- persistence -------------------------------------------------------

    def _path(self, lease: str) -> Path:
        safe = hashlib.sha256(lease.encode("utf-8")).hexdigest()[:24]
        return self.root / f"{safe}.json"

    def _load(self, lease: str) -> dict[str, Any] | None:
        try:
            return json.loads(self._path(lease).read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None

    def _by_job(self, job: str) -> dict[str, Any]:
        lease = job.removeprefix("job-")
        held = self._load(lease)
        if held is None or held["job"] != job:
            raise WorkerError(f"unknown job {job}", transient=False)
        fault = held["fault"] or {}
        if fault.get("kind") == "forget":
            held["polls"] += 1
            self._save(held)
            raise WorkerError("the worker no longer knows this job", transient=False)
        return held

    def _save(self, job: Mapping[str, Any]) -> None:
        path = self._path(job["lease"])
        handle, temporary = tempfile.mkstemp(dir=self.root, prefix=".tmp-")
        with os.fdopen(handle, "w", encoding="utf-8") as out:
            json.dump(job, out)
        os.replace(temporary, path)


def _round(value: float) -> float:
    return float(f"{value:.6g}") if math.isfinite(value) else value
