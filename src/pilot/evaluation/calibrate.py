# SPDX-License-Identifier: Apache-2.0
"""Measure the noise floor of a fixture before anything is ranked on it.

Plan section 4, A5. In each thread profile the same frozen baseline is run
``repeats`` times at one seed and once at each of the other seeds, every run
fresh. Two ranges are reported per metric and per profile, and never pooled:

* the repeat range, over the runs at the repeated seed;
* the seed range, over the first scheduled run of each seed.

The composite log gain gets the same two ranges, every run measured against
one fixed reference: the first scheduled run of the repeated seed. The gating
tolerance is the larger of the two, and never less than what one reporting
step of every cost amounts to. Where that step cannot be stated, because a
cost has no resolution or one step reaches the reference value, there is no
tolerance and the composite is not calibrated.

A run that fails, or fails a required check, is kept in the report and
leaves uncalibrated whatever it was needed for. Nothing is estimated around
a missing value.

``summarize`` is pure: it turns raw runs into a report. The arithmetic is in
``pilot.contracts.noise``, which the rule that checks a report uses too, so a
report is held to the runs it lists. ``measure`` drives a worker to produce
the raw runs and can be interrupted and started again.
"""

from __future__ import annotations

import contextlib
import errno
import fcntl
import json
import os
import re
import tempfile
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from pathlib import Path
from typing import Any

from pilot.canonical import FormatError, digest, integral, same_json, strict_loads
from pilot.contracts import noise
from pilot.contracts.manifest import execution_mismatch
from pilot.contracts.registry import contract_identity
from pilot.controller.clock import interval_problem
from pilot.controller.engine import WAKE_GRACE
from pilot.controller.grade import failed_checks
from pilot.workers.base import (
    JobSpec,
    LeaseConflict,
    Worker,
    WorkerError,
    exit_kind,
    identity_problem,
    is_id,
    report_problem,
)

SCHEMA = "pilot.calibration/v1"
FINAL = ("succeeded", "failed", "cancelled")
RETRIES = 2  # new runs made for one lost run in one call, after the first
LEASES = 64  # leases one scheduled run may ever use
STOP_SECONDS = 120.0  # how long a job that passed its limit may take to stop
UNSET: Any = object()
BASELINE: Mapping[str, Any] = {}
"""The knob settings a campaign's baseline runs with: none. A noise floor is the
floor of that run, so a report measured with any other settings binds to nothing."""


class CalibrationError(Exception):
    """The calibration cannot be carried out or does not bind to a manifest."""


class Busy(CalibrationError):
    """Another calibration is at work in the directory. Nothing there was read or changed."""


def schedule(repeated_seed: int, other_seeds: Sequence[int], repeats: int) -> list[tuple[int, int]]:
    """(seed, repeat) in the order the runs are made: the repeats first."""
    return noise.scheduled(
        {"repeated_seed": repeated_seed, "other_seeds": other_seeds, "repeats": repeats}
    )


def prerequisites(manifest: Mapping[str, Any]) -> list[str]:
    """Why no noise floor can be measured for this manifest. Empty if one can.

    A manifest may be valid and still leave nothing to calibrate: the
    composite is a function of the objective's costs, and its resolution of
    theirs. These are asked before any job is made.
    """
    measurement = manifest["measurement"]
    objective = measurement.get("objective")
    if objective is None:
        return ["the manifest states no objective, so there is no composite gain to calibrate"]
    problems = []
    if len(measurement["seeds"]) < 2:
        problems.append("the manifest needs at least two seeds to measure a seed range")
    for wanted in objective["costs"]:
        if wanted["metric"] not in measurement["resolution"]:
            problems.append(
                f"the manifest states no reporting resolution for the cost '{wanted['metric']}'"
            )
    return problems


def plan_of(manifest: Mapping[str, Any], threads: Sequence[int], repeats: int) -> dict[str, Any]:
    seeds = list(manifest["measurement"]["seeds"])
    if len(seeds) < 2:
        raise CalibrationError("the manifest needs at least two seeds to measure a seed range")
    if repeats < 2:
        raise CalibrationError("a repeat range needs at least two runs")
    if not threads or len(set(threads)) != len(threads):
        raise CalibrationError("the thread profiles must be distinct")
    if any(isinstance(count, bool) or not isinstance(count, int) or count < 1 for count in threads):
        raise CalibrationError("a thread profile is a positive number of threads")
    return {
        "threads": list(threads),
        "repeats": repeats,
        "repeated_seed": seeds[0],
        "other_seeds": seeds[1:],
    }


def unbound_task(task: Mapping[str, Any]) -> dict[str, Any]:
    """The task as it is before a tolerance report is bound to it."""
    return {**task, "tolerance_report": None}


def fixture_of(
    manifest: Mapping[str, Any], worker: str, config: Mapping[str, Any], setup: Any = None
) -> dict:
    """What a report measured: the task, the platform, the scorer and the worker's own setup.

    ``setup`` is what the worker says its results depend on beyond the
    manifest: the settings that change a result and the inputs its tool
    resolved. A worker that has nothing to say gives None.
    """
    platform = manifest["platform"]
    return {
        "source": dict(manifest["task"]["source"]),
        "platform": {
            "id": platform["id"],
            "version": platform["version"],
            "digest": digest(platform),
        },
        "task": digest(unbound_task(manifest["task"])),
        "scorer": dict(manifest["measurement"]["scorer"]),
        "worker": worker,
        "config": dict(config),
        "setup": setup,
    }


def _code_of(status: Any) -> str | None:
    """The failure code a status states, if it is one. None if it states none or something else."""
    code = getattr(status, "code", None)
    return code if isinstance(code, str) and is_id(code) else None


def _overran(status: Any, limit: float) -> bool:
    """Whether a job says of itself that it has run longer than the step limit."""
    used = status.costs.get("wall_seconds")
    return isinstance(used, int | float) and not isinstance(used, bool) and used > limit


@contextlib.contextmanager
def reserved(directory: Path) -> Iterator[None]:
    """Hold a calibration directory for one writer, or raise ``Busy`` if another has it.

    The journal says what became of a lease only if one call at a time reads
    it, starts jobs and writes it: two calls that both find a lease empty
    would both take the job that one of them started for their own, and the
    later one would time it from the wrong moment. So a call holds the
    directory from before it reads the journal until it has returned, and a
    second one is refused at once, before it has looked at anything.

    The hold is an advisory lock (``flock``) on the directory itself. It is
    the operating system's: it ends with the process that has it, however
    that ends, so nothing is left to clear after a crash, and there is no
    lock file that could be removed and made again under a holder. It is not
    handed to the processes a worker starts. Two threads of one process
    exclude each other as two processes do.
    """
    try:
        directory.mkdir(parents=True, exist_ok=True)
        handle = os.open(directory, os.O_RDONLY)
    except OSError as exc:
        raise CalibrationError(
            f"{directory.name}: the directory cannot be reserved for this calibration "
            f"({exc.strerror or type(exc).__name__}); nothing is started"
        ) from None
    try:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno in (errno.EWOULDBLOCK, errno.EAGAIN, errno.EACCES):
                raise Busy(
                    f"{directory.name}: another calibration is at work in this directory; "
                    "nothing in it was read or changed, and nothing is started"
                ) from None
            raise CalibrationError(
                f"{directory.name}: the directory cannot be reserved for this calibration "
                f"({exc.strerror or type(exc).__name__}); nothing is started"
            ) from None
        yield
    finally:
        os.close(handle)


LEASES_FILE = "calibration.leases"
"""Kept in the worker's own directory, beside its jobs: what became of every
lease a calibration started a job under. The name does not end in ``.json`` on
purpose, so that no worker takes it for one of its job files."""

OPEN, SETTLED, EXCLUDED, STOPPED = "open", "settled", "excluded", "stopped"
"""What the journal says of a lease.

``open``: a job is about to be started under it, or was. ``settled``: this
code watched that job end within the step limit. ``excluded``: the job is
never a sample. ``stopped``: excluded, and seen to have ended."""

_LEASE = re.compile(r"cal-[0-9a-f]{12}-t[0-9]+-s-?[0-9]+-r[0-9]+(-a[0-9]+)?")
"""The names ``measure`` gives its leases. The journal holds no other."""
_DIGEST = re.compile(r"sha256:[0-9a-f]{64}")

_FROM: Mapping[str, tuple[str | None, ...]] = {
    OPEN: (None,),
    SETTLED: (OPEN,),
    EXCLUDED: (None, OPEN, SETTLED, EXCLUDED),
    STOPPED: (EXCLUDED, STOPPED),
}
"""What a lease may have been before it becomes each state. A lease is
opened once, so a lease name never stands for a second job; it is settled
only from open; and nothing that was excluded is ever anything else again
but stopped."""


class _Leases:
    """What became of every lease of a worker's calibration runs, kept across calls.

    A job is a sample only if this code watched it end within its limit. That
    cannot be told from the job afterwards: a run that was stopped for its
    time may answer the stop with a success and a short wall time, and a run
    nobody was watching may have taken any time at all. So eligibility is
    recorded as it is established, and never inferred:

    * a lease is written down as ``open`` before a job is started under it;
    * it becomes ``settled`` only when the job has ended in time, in the call
      that watched it from its start;
    * it becomes ``excluded`` when the job passes its limit, before the stop
      is asked for.

    A later call uses a job only if its lease is ``settled``. A lease still
    ``open`` then belongs to a call that ended before its job did, or before
    it could write the outcome down; a job under a lease that is not in the
    journal at all was started by nobody this journal knows. Neither is a
    sample: the job is stopped if it still runs and the run is made anew.
    A write that fails therefore never makes a sample: the lease just stays
    as it was. Each state is one atomic replacement of the file.

    The journal is read and written by the one call that holds the directory
    (``reserved``). Two things are checked all the same at every write,
    because a sample depends on them: the file is still the one this call
    last read or wrote, and the lease is in a state the new one can follow
    (``_FROM``). A lease is settled only by the call that opened it.

    A worker without a directory of its own has nothing that outlasts a
    call, so its journal lasts for the call only and nothing it finds from
    before is used.
    """

    def __init__(self, worker: Any) -> None:
        root = getattr(worker, "root", None)
        self.path = Path(root) / LEASES_FILE if isinstance(root, str | Path) else None
        self.entries: dict[str, dict[str, str]] = {}
        self.saved: bytes | None = None  # the file as this call last read or wrote it
        self.opened: set[str] = set()  # the leases this call opened
        if self.path is None:
            return
        try:
            self.saved = self._kept()
            kept = strict_loads(self.saved) if self.saved is not None else {}
        except (OSError, FormatError):
            kept = None
        if not isinstance(kept, dict) or not all(self._entry(*item) for item in kept.items()):
            raise CalibrationError(
                f"{self.path.name} in the worker's directory cannot be read, so which runs "
                "ended within their time limit is not known; nothing is started"
            )
        self.entries = kept

    def _kept(self) -> bytes | None:
        """The journal as it is in the directory now, or None if there is none."""
        assert self.path is not None
        try:
            return self.path.read_bytes()
        except FileNotFoundError:
            return None

    @staticmethod
    def _entry(lease: Any, entry: Any) -> bool:
        """Whether a member of the file is one this code writes: a lease of a
        calibration, one of the four states, and the digest of a specification."""
        return (
            isinstance(lease, str)
            and len(lease) <= 128
            and _LEASE.fullmatch(lease) is not None
            and isinstance(entry, dict)
            and set(entry) == {"state", "spec"}
            and isinstance(entry["state"], str)
            and entry["state"] in (OPEN, SETTLED, EXCLUDED, STOPPED)
            and isinstance(entry["spec"], str)
            and _DIGEST.fullmatch(entry["spec"]) is not None
        )

    def state(self, lease: str) -> str | None:
        return self.entries[lease]["state"] if lease in self.entries else None

    def spec(self, lease: str) -> str | None:
        """The specification the lease was recorded with, or None for a lease not recorded."""
        return self.entries[lease]["spec"] if lease in self.entries else None

    def unsettled(self) -> list[tuple[str, str, str]]:
        """The leases whose jobs are not known to have ended: lease, state and specification."""
        return [
            (lease, entry["state"], entry["spec"])
            for lease, entry in self.entries.items()
            if entry["state"] in (OPEN, EXCLUDED)
        ]

    def mark(self, lease: str, state: str, spec: str) -> str | None:
        """Record the state of a lease. Returns why it was not recorded, or None.

        A state the lease cannot take from the one it has is not recorded
        anywhere: a lease that is excluded or stopped stays so, a lease is
        opened once, and it is settled only from open, by the call that
        opened it and with the specification it was opened with.

        Otherwise what is held in memory changes whether or not the file can
        be written, so the call that could not write goes on by what it
        knows. The file is written only if it is still as this call last
        read or wrote it.
        """
        held = self.state(lease)
        ours = state != SETTLED or (lease in self.opened and self.spec(lease) == spec)
        if held not in _FROM[state] or not ours:
            return f"the lease is {held or 'not recorded'}, and that does not become {state}"
        self.entries[lease] = {"state": state, "spec": spec}
        if state == OPEN:
            self.opened.add(lease)
        if self.path is None:
            return None
        try:
            if self._kept() != self.saved:
                return "the journal was changed by something else while this call was at work"
            content = json.dumps(self.entries).encode("utf-8")
            self.path.parent.mkdir(parents=True, exist_ok=True)
            handle, name = tempfile.mkstemp(dir=self.path.parent, prefix=f".{self.path.name}.")
            try:
                with os.fdopen(handle, "wb") as out:
                    out.write(content)
                    out.flush()
                    os.fsync(out.fileno())
                os.replace(name, self.path)
            except BaseException:
                with contextlib.suppress(OSError):
                    os.unlink(name)
                raise
        except OSError as exc:
            return exc.strerror or type(exc).__name__
        self.saved = content
        return None

    def exclude(self, lease: str, spec: str, why: str) -> None:
        """Record that a lease's job is never a sample, or end the call."""
        unrecorded = self.mark(lease, EXCLUDED, spec)
        if unrecorded:
            raise CalibrationError(
                f"{lease}: {why}, but that could not be recorded ({unrecorded}); "
                "nothing more is started"
            )


def _settle_earlier(
    worker: Any, leases: _Leases, poll_seconds: float, sleep: Any, clock: Any, progress: Any
) -> None:
    """Deal with what earlier calls left unfinished, before anything is started.

    Every lease the journal holds as ``open`` was left by a call that ended
    before it saw the job end. It is excluded. Then every excluded job is
    seen to have stopped, and asked to stop if it still runs. This is done
    for all of them before the caller starts a single job, so that no new
    run is ever made beside an old one that may still be running.
    """
    pending = leases.unsettled()
    for lease, state, spec in pending:
        if state == OPEN:
            leases.exclude(lease, spec, "an earlier call did not see its job end")
    for lease, _, spec in pending:
        progress(f"{lease}: left unfinished by an earlier call; making sure it has stopped")
        _confirm_stopped(worker, lease, spec, poll_seconds, sleep, clock)
        leases.mark(lease, STOPPED, spec)  # only saves the next call the asking


def _as_recorded(leases: _Leases, lease: str, wanted: str, found: Any) -> bool:
    """Whether a job found under a lease is the sample the journal records there.

    It is if the journal holds the lease as settled, for the specification
    this run is scheduled with, and the job has ended. The job's own
    specification is held to the same one where its status is read.
    """
    return (
        leases.state(lease) == SETTLED
        and leases.spec(lease) == wanted
        and getattr(found, "state", None) in FINAL
    )


def _retire(
    worker: Any,
    leases: _Leases,
    lease: str,
    wanted: str,
    poll_seconds: float,
    sleep: Any,
    clock: Any,
) -> None:
    """Take a lease out of use for good: its job is never a sample and no longer runs."""
    leases.exclude(lease, wanted, "what is found under it is not a run recorded as ended in time")
    _confirm_stopped(worker, lease, wanted, poll_seconds, sleep, clock)
    leases.mark(lease, STOPPED, wanted)  # only saves the next call the asking


def _confirm_stopped(
    worker: Any, lease: str, wanted: str, poll_seconds: float, sleep: Any, clock: Any
) -> None:
    """Make sure the job of an excluded lease no longer runs. Its result is not looked at.

    The process that excluded it may have ended before the job did, or before
    the stop was asked for. So the job is looked up, asked to stop if it
    still runs, and waited for at most ``STOP_SECONDS``. Anything else ends
    the call: nothing is started beside a job that may still run.
    """
    try:
        held = worker.lookup(lease)
        if held is None:
            return
        asked: float | None = None
        job: str | None = None
        while True:
            problem = identity_problem(held, lease, wanted, job)
            if problem is not None:
                raise CalibrationError(
                    f"{lease}: its job is not to be used, and the worker's answer about it "
                    f"is not about that job ({problem}); nothing more is started while it "
                    "may still run"
                )
            job = held.job
            if held.state in FINAL:
                return
            now = clock()
            if asked is None:
                asked = now
                held = worker.cancel(job)
            elif now - asked >= STOP_SECONDS:
                raise CalibrationError(
                    f"{lease}: its job is not to be used and has not stopped; "
                    "nothing more is started while it may still run"
                )
            else:
                sleep(min(poll_seconds, asked + STOP_SECONDS - now))
                held = worker.poll(job)
    except WorkerError as exc:
        raise CalibrationError(f"{lease}: {exc}") from None


def setup_of(worker: Any) -> Any:
    """What a worker says its results depend on beyond the manifest, or None."""
    stated = getattr(worker, "fixture", None)
    return stated() if callable(stated) else None


# -- from raw runs to a report ------------------------------------------------


def _usable(task: Mapping[str, Any], run: Mapping[str, Any], limit: float) -> bool:
    """Whether a run may stand among the observations.

    It succeeded, its report is one, every required check passed, and the
    seed it ran at is the seed it was scheduled for. A run whose seed cannot
    be established measures nothing about seeds, whatever it reports. It
    also states no failure: a run recorded with a code, such as the one for
    a passed time limit, or with a wall time above the step limit, is not a
    sample, whatever else is recorded of it.
    """
    report = run.get("report")
    return (
        run.get("state") == "succeeded"
        and run.get("code") is None
        and not _too_long(run.get("wall_seconds"), limit)
        and report_problem(report) is None
        and not failed_checks(task, report)
        and same_json(run.get("applied_seed"), run["seed"])
    )


def _whole(value: Any) -> int | None:
    """A whole number a worker told of a run, or None for anything else it said there.

    ``True`` is not the seed 1 and not one thread. What is not a whole number
    is not recorded as one, and a run whose seed is not known is not usable.
    """
    return None if isinstance(value, bool) else integral(value)


def _too_long(wall: Any, limit: float) -> bool:
    """Whether a recorded wall time says the run took longer than the step limit."""
    return isinstance(wall, int | float) and not isinstance(wall, bool) and wall > limit


def _profile(
    manifest: Mapping[str, Any], plan: Mapping[str, Any], raw: Mapping[str, Any]
) -> tuple[dict[str, Any], list[dict[str, Any]] | None]:
    """One profile of the report, and the measurements of its reference run."""
    task = manifest["task"]
    costs = manifest["measurement"]["objective"]["costs"]
    resolution = manifest["measurement"]["resolution"]
    listed = []
    for run in sorted(raw["runs"], key=lambda run: run["index"]):
        report = run.get("report")
        usable = _usable(task, run, manifest["measurement"]["timeouts"]["step_seconds"])
        entry = {
            "index": run["index"],
            "seed": run["seed"],
            "applied_seed": _whole(run.get("applied_seed")),
            "repeat": run["repeat"],
            "job": run["job"],
            "state": run["state"],
            "usable": usable,
            "run": report["run"] if usable else run.get("run"),
            "threads": _whole(run.get("threads")),
            "wall_seconds": run.get("wall_seconds"),
            "report": digest(report) if report_problem(report) is None else None,
            "measurements": list(report["measurements"]) if usable else [],
        }
        code = run.get("code")
        if code is not None:
            # Whatever stands there says the run is not to be used. What is
            # recorded is a code: the one given if it is one, else that of a
            # tool that answered with something it should not have.
            known = isinstance(code, str) and is_id(code)
            entry["code"] = code if known else "infrastructure.tool_error"
        listed.append(entry)
    derived = noise.derive(costs, resolution, plan, listed)
    for entry, gain in zip(listed, derived["gains"], strict=True):
        entry["log_gain"] = gain
    reference = None
    if derived["reference"] is not None:
        reference = {"index": 0, "run": listed[0]["run"], "costs": derived["reference"]}
    profile = {
        "threads": raw["threads"],
        "execution": raw["execution"],
        "reference": reference,
        "runs": listed,
        "metrics": derived["metrics"],
        "log_gain": derived["log_gain"],
    }
    return profile, listed[0]["measurements"] if reference is not None else None


def summarize(
    manifest: Mapping[str, Any],
    plan: Mapping[str, Any],
    profiles: Sequence[Mapping[str, Any]],
    worker: str,
    config: Mapping[str, Any],
    created: str,
    identifier: str | None = None,
) -> dict[str, Any]:
    """Build the calibration report from the raw runs of each thread profile.

    Each raw profile may carry ``setup``, what its worker said its results
    depend on. The profiles of one report are one fixture: they must agree.
    """
    problems = prerequisites(manifest)
    if problems:
        raise CalibrationError("; ".join(problems))
    costs = manifest["measurement"]["objective"]["costs"]
    setups = [raw.get("setup") for raw in profiles]
    if not all(same_json(setup, setups[0]) for setup in setups):
        raise CalibrationError("the thread profiles were not measured with the same setup")
    built, references = [], []
    for raw in profiles:
        profile, reference = _profile(manifest, plan, raw)
        built.append(profile)
        references.append(reference)
    between = [
        {
            "threads": profile["threads"],
            "against": built[0]["threads"],
            "log_gain": noise.between(costs, references[0], reference),
        }
        for profile, reference in zip(built[1:], references[1:], strict=True)
    ]
    return {
        "schema": SCHEMA,
        "id": identifier or f"{manifest['campaign']}-noise",
        "created": created,
        "contracts": contract_identity(),
        "fixture": fixture_of(manifest, worker, config, setups[0] if setups else None),
        "objective": [dict(wanted) for wanted in costs],
        "resolution": dict(manifest["measurement"]["resolution"]),
        "plan": dict(plan),
        "profiles": built,
        "between_profiles": between,
        "gating": [
            {"threads": profile["threads"], "log_gain": profile["log_gain"]["tolerance"]}
            for profile in built
        ],
    }


# -- binding a report to a manifest --------------------------------------------


def _differing(stated: Any, found: Any, prefix: str = "") -> list[str]:
    """The members in which two setups differ, by name and never by value.

    Compared as JSON (``same_json``): ``true`` is not 1, a member that is
    absent is not one that is null, and 1 and 1.0 are one number.
    """
    if isinstance(stated, Mapping) and isinstance(found, Mapping):
        out: list[str] = []
        for key in sorted(set(stated) | set(found)):
            if key not in stated or key not in found:
                out.append(f"{prefix}{key}")
            elif not same_json(stated[key], found[key]):
                out += _differing(stated[key], found[key], f"{prefix}{key}.")
        return out
    return [prefix.rstrip(".") or "setup"]


def binding_problems(
    manifest: Mapping[str, Any],
    report: Mapping[str, Any],
    worker: str | None = None,
    setup: Any = UNSET,
) -> list[str]:
    """Why this calibration report does not stand behind this manifest. Empty if it does.

    The report must be the one the task cites, must have measured this task,
    platform, objective and scorer over the manifest's own seeds, and must
    hold a calibrated profile whose effective environment is the one the
    manifest declares. The objective's tolerance must be that profile's
    gating tolerance, no smaller. ``worker`` names the kind of worker the
    campaign runs on; the report must have been measured with the same kind,
    because a simulated worker reports whatever environment it is told to.
    ``setup`` is what the campaign's worker says its results depend on, as
    ``setup_of`` returns it; the report must have been measured with the
    same. The names of what differs are given, never the values: a setup may
    hold what should not be printed.
    """
    problems = []
    task, measurement = manifest["task"], manifest["measurement"]
    if task["tolerance_report"] != digest(report):
        problems.append("the task cites another tolerance report")
    # A report is evidence under the contracts it was written with. One of
    # another revision, or of other schemas under the same number, can still
    # be read and validated as a record; it cannot stand behind a campaign
    # that runs under these.
    if not same_json(report["contracts"], contract_identity()):
        problems.append(
            "the report was written under other contracts than the ones this version runs under"
        )
    # Every sample must have been taken within the time the campaign allows
    # a job. A run that took longer is one the campaign would have stopped.
    limit = measurement["timeouts"]["step_seconds"]
    if any(
        run["usable"] and _too_long(run["wall_seconds"], limit)
        for profile in report["profiles"]
        for run in profile["runs"]
    ):
        problems.append(
            "the report counts a run that took longer than the manifest's step limit "
            f"of {limit:g} s"
        )
    fixture = report["fixture"]
    if worker is not None and fixture["worker"] != worker:
        problems.append(
            f"the report was measured with worker '{fixture['worker']}', not '{worker}'"
        )
    seeds = list(measurement["seeds"])
    plan = report["plan"]
    if not same_json([plan["repeated_seed"], *plan["other_seeds"]], list(seeds)):
        problems.append("the report was measured over other seeds than the manifest's")
    # Everything the fixture says is held to the manifest, also what another
    # member already implies. A report that contradicts itself about what it
    # measured stands behind nothing, whichever of its statements is the true one.
    expected = fixture_of(manifest, fixture["worker"], BASELINE, fixture["setup"])
    if not same_json(fixture["task"], expected["task"]):
        problems.append("the report was measured for another task")
    if not same_json(fixture["source"], expected["source"]):
        problems.append("the report names another design source than the task's")
    if not same_json(fixture["platform"], expected["platform"]):
        problems.append("the report was measured on another platform profile")
    if not same_json(fixture["config"], expected["config"]):
        problems.append(
            "the report was measured on another baseline than the campaign's: "
            "the campaign's baseline runs with no knob set"
        )
    if not same_json(fixture["scorer"], dict(measurement["scorer"])):
        problems.append("the report was measured for another scorer or scorer revision")
    objective = measurement.get("objective")
    if objective is None:
        problems.append("the manifest states no objective for the report to stand behind")
        return problems
    if not same_json(report["objective"], [dict(wanted) for wanted in objective["costs"]]):
        problems.append("the report was measured for another objective")
    if not same_json(report["resolution"], dict(measurement["resolution"])):
        problems.append("the report was measured at another reporting resolution")
    if setup is not UNSET and not same_json(fixture["setup"], setup):
        problems.append(
            "the report was measured with another worker setup; differing: "
            + ", ".join(_differing(fixture["setup"], setup))
        )
    matching = [
        profile
        for profile in report["profiles"]
        if not execution_mismatch(manifest["execution"], profile["execution"])
    ]
    if not matching:
        problems.append("no profile of the report was run in the manifest's environment")
        return problems
    tolerance = matching[0]["log_gain"]["tolerance"]
    if tolerance is None:
        problems.append("the composite log gain is not calibrated in the manifest's profile")
    elif objective["tolerance"] < tolerance:
        problems.append("the objective's tolerance is below the measured gating tolerance")
    return problems


# -- making the runs -------------------------------------------------------------


def measure(
    manifest: Mapping[str, Any],
    plan: Mapping[str, Any],
    workers: Callable[[int], Worker],
    config: Mapping[str, Any] | None = None,
    poll_seconds: float = 1.0,
    progress: Callable[[str], None] = lambda line: None,
    sleep: Callable[[float], None] = time.sleep,
    setup: Any = None,
    clock: Callable[[], float] = time.monotonic,
) -> list[dict[str, Any]]:
    """Run the schedule in every thread profile and return the raw runs.

    ``workers(threads)`` builds the worker of a profile. A lease is a function
    of the profile, seed and repeat, and of everything the run is made with:
    the manifest, ``setup`` (whatever the caller says configures its workers),
    the environment and the setup the worker reports, and the job's whole
    specification. So calling this again with the same workers picks up the
    runs already made instead of repeating them, and calling it after a
    setting, the baseline's configuration, the design or the tool image
    changed starts afresh instead of mixing old runs into a report about
    something else. Every job gets its own lease and so its own fresh run.

    Every answer of the worker is held to the lease, the specification and
    the job it was asked about, as the engine holds it. An answer about
    something else is not news of this run: the run is recorded as
    ``quarantined`` and is not usable. A job that reports success with an
    exit status that is not one is recorded as failed.

    No job is waited for beyond the manifest's step limit. Every wait is cut
    to end at the limit, so a poll is sent when it is reached whatever the
    poll interval; an answer to that poll that the run ended is in time, and
    nothing after it is. The clock is read again after every wait: a caller
    that wakes more than the engine's ``WAKE_GRACE`` past the limit sends no
    poll at all. It is the rule the engine times a campaign's jobs by.
    A run that passes the limit is stopped and recorded
    with ``infrastructure.step_timeout`` and no report, however it then ends,
    and the schedule goes on; the profile is then not calibrated. So is a
    run that reports a wall time above the limit, whichever call returned
    it: it is overdue by its own account. Calling again makes such a run
    anew, and an overdue run is never a sample in any later call. A job that
    does not stop within ``STOP_SECONDS`` ends the call: nothing is started
    while it may still run.

    A job is a sample only if the call that started it watched it end within
    the limit and recorded that (``_Leases``). A job an earlier call left
    running is never adopted and never timed: it is stopped and its run is
    made anew under a lease of its own, as is a job found under one of this
    schedule's leases that nothing records. All of that is done first, in
    every profile, before any job is started in any of them; a job that
    cannot be seen to have stopped ends the call with nothing started.

    One call holds the directory of every profile's worker for itself from
    before it reads a journal until it returns (``reserved``). A second call
    on one of them is refused at once and changes nothing.

    One call therefore waits at most ``STOP_SECONDS`` for every job that
    earlier calls left unfinished, and then at most the number of runs,
    times one more than ``RETRIES``, times the step limit plus
    ``STOP_SECONDS``.

    A run lost to a transient fault of the infrastructure is made again under
    a lease of its own, up to ``RETRIES`` times in one call. Calling again
    walks past the lost ones and tries again, so an outage that has ended
    never leaves a profile that cannot be completed.
    """
    problems = prerequisites(manifest)
    if problems:
        raise CalibrationError("; ".join(problems))
    unusable = interval_problem(poll_seconds)
    if unusable is not None:
        raise CalibrationError(f"the poll interval {unusable}")
    made = [(threads, workers(threads)) for threads in plan["threads"]]
    roots: dict[str, Path] = {}
    for _, worker in made:
        root = getattr(worker, "root", None)
        if isinstance(root, str | Path):
            roots.setdefault(os.path.realpath(root), Path(root))
    with contextlib.ExitStack() as held:
        # Every directory, in one order whatever the order of the profiles,
        # before a journal is read. Nothing is read in a directory that
        # another call holds.
        for place in sorted(roots):
            held.enter_context(reserved(roots[place]))
        return _measure(
            manifest, plan, made, dict(config or {}), poll_seconds, progress, sleep, setup, clock
        )


def _measure(
    manifest: Mapping[str, Any],
    plan: Mapping[str, Any],
    pairs: Sequence[tuple[int, Any]],
    config: Mapping[str, Any],
    poll_seconds: float,
    progress: Callable[[str], None],
    sleep: Callable[[float], None],
    setup: Any,
    clock: Callable[[], float],
) -> list[dict[str, Any]]:
    """``measure``, for a caller that holds the directory of every worker."""
    identity = digest(manifest)
    limit = float(manifest["measurement"]["timeouts"]["step_seconds"])
    # Before anything is started, in any profile: what earlier calls left
    # unfinished is excluded and seen to have stopped. Workers that share a
    # directory share its journal.
    journals: dict[Any, _Leases] = {}
    made_workers = []
    for threads, worker in pairs:
        root = getattr(worker, "root", None)
        place = os.path.realpath(root) if isinstance(root, str | Path) else id(worker)
        if place not in journals:
            journals[place] = _Leases(worker)
            _settle_earlier(worker, journals[place], poll_seconds, sleep, clock, progress)
        made_workers.append((threads, worker, journals[place]))
    prepared = []
    for threads, worker, leases in made_workers:
        if getattr(worker, "seeded", True) is False:
            raise CalibrationError(
                "the worker sets no parameter from the seed, so runs at different seeds "
                "would be the same run: a seed range cannot be measured"
            )
        execution = worker.environment()
        if execution["threads_per_trial"] != threads:
            raise CalibrationError(f"the worker did not come up with {threads} threads")
        stated = setup_of(worker)
        details = getattr(worker, "details", None)
        planned = []
        order = schedule(plan["repeated_seed"], plan["other_seeds"], plan["repeats"])
        for index, (seed, repeat) in enumerate(order):
            spec = JobSpec(
                manifest["campaign"], identity, f"cal.{index}", "baseline", None, config, seed
            )
            wanted = spec.digest()
            made_with = digest(
                {
                    "manifest": identity,
                    "setup": setup,
                    "execution": execution,
                    "fixture": stated,
                    "spec": wanted,
                }
            )
            tag = made_with.rpartition(":")[2][:12]
            stem = f"cal-{tag}-t{threads}-s{seed}-r{repeat}"
            chain = [stem + (f"-a{again}" if again else "") for again in range(LEASES)]
            planned.append((index, seed, repeat, spec, wanted, chain))
        prepared.append((threads, worker, leases, execution, stated, details, planned))
    # Still before anything is started, and again in every profile: each
    # lease a run of this schedule may use is looked at, all of them, because
    # a call that ended between recording a lease and starting its job left a
    # gap, and the job of a later lease may be running behind it. A job the
    # journal does not record, and a recorded one that is not what was
    # recorded, was started by nobody this calibration can vouch for: it is
    # excluded and seen to have stopped.
    for _, worker, leases, _, _, _, planned in prepared:
        for _, _, _, _, wanted, chain in planned:
            for lease in chain:
                if leases.state(lease) in (EXCLUDED, STOPPED):
                    continue  # never a sample, and seen to have stopped above
                try:
                    found = worker.lookup(lease)
                except WorkerError as exc:
                    raise CalibrationError(f"{lease}: {exc}") from None
                if found is not None and not _as_recorded(leases, lease, wanted, found):
                    progress(
                        f"{lease}: holds a job that nothing records as ended in time; "
                        "making sure it has stopped"
                    )
                    _retire(worker, leases, lease, wanted, poll_seconds, sleep, clock)
    profiles = []
    for threads, worker, leases, execution, stated, details, planned in prepared:
        runs = []
        for index, seed, repeat, spec, wanted, chain in planned:
            label = f"threads={threads} seed={seed} repeat={repeat}"
            status: Any = None
            job: str | None = None
            problem: str | None = None
            timed_out = False
            made = 0
            lease = ""
            for lease in chain:
                job, timed_out, fresh = None, False, False
                state = leases.state(lease)
                if state not in (None, SETTLED):
                    # Its job is never a sample, whatever it says now. It was
                    # seen to have stopped before this profile started.
                    continue
                try:
                    held = worker.lookup(lease)
                    if state == SETTLED and held is None:
                        # Recorded as ended in time, and the worker holds
                        # nothing. The lease is not used for another job.
                        _retire(worker, leases, lease, wanted, poll_seconds, sleep, clock)
                        continue
                    if held is not None and not _as_recorded(leases, lease, wanted, held):
                        # A job the journal does not know, one it holds as
                        # ended that has not, or one recorded for another
                        # specification: not what was recorded.
                        _retire(worker, leases, lease, wanted, poll_seconds, sleep, clock)
                        continue
                    if held is None:
                        if made > RETRIES:
                            break  # enough new runs for one call; the last lost one stands
                        # Written down before the job exists. Whatever ends
                        # this call from here on, a later one knows that the
                        # job was started and that nobody saw it end in time.
                        unrecorded = leases.mark(lease, OPEN, wanted)
                        if unrecorded:
                            raise CalibrationError(
                                f"{lease}: the run could not be recorded as started "
                                f"({unrecorded}); it was not started"
                            )
                        if worker.lookup(lease) is not None:
                            # Looked at once more now that the lease is
                            # recorded: submitting would hand back whatever
                            # job is there, and this call did not start it.
                            _retire(worker, leases, lease, wanted, poll_seconds, sleep, clock)
                            continue
                        made += 1
                        fresh = True
                        held = worker.submit(lease, spec)
                    problem = identity_problem(held, lease, wanted, None)
                    if problem is None:
                        job = held.job
                    # The step limit is a moment on this clock. No wait is asked
                    # to run past it, and the clock is read again after every
                    # wait, because a wait may end late. A poll is sent only
                    # while the limit has not passed; the one sent on reaching
                    # it is the last whose answer can end the run in time. After
                    # it, or on waking past the limit, the run is stopped, and a
                    # run stopped for its time is overdue whatever is heard later.
                    deadline, asked, last = clock() + limit, None, False
                    while problem is None and held.state not in FINAL:
                        now = clock()
                        if asked is None and (
                            last or _overran(held, limit) or now > deadline + WAKE_GRACE
                        ):
                            timed_out, asked = True, now
                            # Recorded first, then stopped, then said. Whatever
                            # the stop finds, and whatever becomes of saying it,
                            # the lease is excluded; and if it cannot be written
                            # the lease stays open, which is no sample either.
                            unrecorded = leases.mark(lease, EXCLUDED, wanted)
                            held = worker.cancel(job)
                            if unrecorded:
                                raise CalibrationError(
                                    f"{lease}: the job passed its time limit and was asked to "
                                    f"stop, but that could not be recorded ({unrecorded}); "
                                    "nothing more is started"
                                )
                            progress(f"{label}: passed the step limit of {limit:g} s; stopped it")
                        elif asked is not None and now - asked >= STOP_SECONDS:
                            raise CalibrationError(
                                f"{lease}: the job passed its time limit and has not stopped; "
                                "nothing more is started while it may still run"
                            )
                        elif asked is not None:
                            sleep(min(poll_seconds, asked + STOP_SECONDS - now))
                            held = worker.poll(job)
                        else:
                            if now < deadline:
                                sleep(min(poll_seconds, deadline - now))
                                now = clock()
                                if now > deadline + WAKE_GRACE:
                                    continue  # woke too late to ask: stopped above
                            last = now >= deadline
                            held = worker.poll(job)
                        problem = identity_problem(held, lease, wanted, job)
                except LeaseConflict:
                    raise CalibrationError(f"{lease}: the worker holds other work there") from None
                except WorkerError as exc:
                    raise CalibrationError(f"{lease}: {exc}") from None
                status = held
                if problem is not None or timed_out:
                    break
                if _overran(status, limit):
                    # It ended, and by its own account after the limit.
                    timed_out = True
                    leases.exclude(lease, wanted, "the job ran past its time limit")
                    if fresh:
                        break
                    progress(f"{label}: ran past the step limit earlier; making it again")
                    continue
                if fresh:
                    # Watched from its start to its end, within the limit. Only
                    # now may a later call use it, and only if this is written.
                    unrecorded = leases.mark(lease, SETTLED, wanted)
                    if unrecorded:
                        raise CalibrationError(
                            f"{lease}: the job ended in time, but that could not be recorded "
                            f"({unrecorded}); nothing more is started"
                        )
                if status.state == "failed" and status.transient:
                    progress(f"{label}: lost ({_code_of(status) or 'no code'})")
                    continue
                if status.state == "cancelled":
                    # Stopped by someone else. Made anew.
                    progress(f"{label}: was stopped earlier; making it again")
                    continue
                break
            if status is None:
                raise CalibrationError(
                    f"{label}: every lease of this run holds a job that is not to be used; "
                    "nothing more is made for it"
                )
            run: dict[str, Any] = {"index": index, "seed": seed, "repeat": repeat}
            if problem is not None:
                # Not news of this run. The job asked about is named, never the one answered for.
                run.update(job=job or f"job-{lease}", state="quarantined", code=problem)
                run.update(run=None, threads=None, wall_seconds=None, report=None)
                run.update(applied_seed=None)
            else:
                state, code, report = status.state, status.code, status.report
                if state == "succeeded" and exit_kind(status.exit_code) not in ("absent", "clean"):
                    state, code, report = "failed", "infrastructure.tool_error", None
                if code is not None and _code_of(status) is None:
                    # A code that is not one. What it was meant to say is not
                    # known, so the run is not a sample and nothing of it is kept.
                    code, report = "infrastructure.tool_error", None
                    state = "failed" if state == "succeeded" else state
                if timed_out:
                    # Overdue, however it ended. A run that finished after its
                    # limit is not a sample: nothing of it is kept.
                    code, report = "infrastructure.step_timeout", None
                    state = "failed" if state == "succeeded" else state
                told = details(status.job) if callable(details) else {"seed": seed}
                wall = status.costs.get("wall_seconds")
                run.update(
                    job=status.job,
                    state=state,
                    code=code,
                    run=told.get("run"),
                    threads=told.get("threads"),
                    wall_seconds=wall if isinstance(wall, int | float) else None,
                    report=report,
                    applied_seed=told.get("seed"),
                )
            runs.append(run)
            progress(f"{label}: {run['state']}" + (f" ({run['code']})" if run["code"] else ""))
        profiles.append({"threads": threads, "execution": execution, "setup": stated, "runs": runs})
    return profiles
