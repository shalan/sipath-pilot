# SPDX-License-Identifier: Apache-2.0
"""What the controller needs from anything that runs a job.

The controller never runs an EDA tool. It hands a job specification to a
worker under a lease and later collects a report. Two properties make that
safe to interrupt (plan section 4, A2 and A4):

* A worker runs at most one job per lease. Submitting the same lease and
  specification again returns the job that already exists.
* A worker can be asked what it holds for a lease, so a controller that lost
  a reply finds out whether its job was ever started before it acts.

The SiPath MCP worker of PR A3 implements this interface; the simulated
worker in ``pilot.workers.sim`` implements it for offline tests.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Protocol

from pilot.canonical import digest

JOB_STATES = ("running", "succeeded", "failed", "cancelled")

_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}")
_DIGEST = re.compile(r"sha256:[0-9a-f]{64}")


class WorkerError(Exception):
    """The worker could not be reached or refused a call.

    ``transient`` says whether the same call may succeed later.
    """

    def __init__(self, message: str, transient: bool = True) -> None:
        super().__init__(message)
        self.transient = transient


class NotThisCampaign(WorkerError):
    """What the worker resolves is not what the manifest states.

    The worker reached its tool, and the tool's own record shows another
    design source, another platform, or another content of one, than the
    campaign declares. Asking again gives the same answer, and no run of the
    campaign could be attributed to its manifest. A campaign that does not
    exist yet is not created for it.
    """

    def __init__(self, message: str) -> None:
        super().__init__(message, transient=False)


class SettingsError(ValueError):
    """The worker's settings cannot be used.

    Raised when a worker is made, before it creates or runs anything. It is
    a fault of whoever wrote the settings, so it is not a ``WorkerError``:
    asking again gives the same answer.
    """


class LeaseConflict(WorkerError):
    """The lease already holds a job with a different specification."""

    def __init__(self, lease: str) -> None:
        super().__init__(f"lease {lease} holds a different job", transient=False)


@dataclass(frozen=True)
class JobSpec:
    """Everything that determines a job's result."""

    campaign: str
    manifest: str
    attempt: str
    purpose: str
    parent: str | None
    config: Mapping[str, Any]
    seed: int

    def record(self) -> dict[str, Any]:
        return {
            "campaign": self.campaign,
            "manifest": self.manifest,
            "attempt": self.attempt,
            "purpose": self.purpose,
            "parent": self.parent,
            "config": dict(self.config),
            "seed": self.seed,
        }

    def digest(self) -> str:
        return digest(self.record())


@dataclass(frozen=True)
class JobStatus:
    """What a worker holds for a lease.

    ``report`` is set once the job has succeeded. ``code`` and ``transient``
    describe a failure. ``costs`` is what the job has used so far; a time the
    worker cannot report is left out, never given as zero. ``exit_code`` is
    the exit status of the flow process, or None if the worker has none to give.
    """

    job: str
    lease: str
    spec: str
    state: str
    report: Mapping[str, Any] | None = None
    code: str | None = None
    transient: bool = False
    costs: Mapping[str, Any] = field(default_factory=dict)
    exit_code: int | None = None

    @property
    def finished(self) -> bool:
        return self.state != "running"


LEVELS = ("L0", "L1", "L2")
"""The verification levels of the plan's section 5, lowest first."""


@dataclass(frozen=True)
class Regrade:
    """What a worker found when it ran the checks of a finished attempt again.

    ``report`` is a ``pilot.job-report/v1`` of the rerun. It states only what
    was decided again: the checks the rerun decided and the measurements it
    took. A check or a measurement the rerun did not repeat is absent from
    it, so that nothing read from the attempt's first report passes for a
    result of the rerun.

    ``levels`` gives, for each check of the report, the level it reached.
    ``engines`` names the tool that decided a check, where the worker knows
    it. ``evidence`` names, per check, the objects its result rests on, by
    the keys of ``objects``, which holds their bytes.

    ``unusable`` says why the rerun is not a rerun of this attempt's own
    objects. If it is not empty, the rerun says nothing about the attempt.
    ``resources`` is what the rerun took, for the record.
    """

    report: Mapping[str, Any]
    levels: Mapping[str, str]
    engines: Mapping[str, str] = field(default_factory=dict)
    evidence: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    objects: Mapping[str, bytes] = field(default_factory=dict)
    unusable: tuple[str, ...] = ()
    resources: Mapping[str, Any] = field(default_factory=dict)


class Regrader(Protocol):
    """The optional capability of a worker to run an attempt's checks again.

    A worker that has it is asked by the independent grader for a grade above
    L0. A worker without it is graded at L0, from its stored reports. The
    attempt is named together with the job report the ledger records for it:
    the worker regrades the run that made that report and no other.
    """

    def regrade_refusal(self, attempt: str, report: Mapping[str, Any], level: str) -> str | None:
        """Why the attempt cannot be regraded at ``level``. None if it can.

        Nothing is run and nothing is written to find this out.
        """
        ...

    def regrade(self, attempt: str, report: Mapping[str, Any], level: str) -> Regrade:
        """Run the attempt's checks again at ``level``, in processes of their own.

        The run the attempt left is not changed. Raise ``WorkerError`` if the
        rerun could not be made, which says nothing about the attempt.
        """
        ...


def is_id(value: Any) -> bool:
    """Whether ``value`` can be written where a record holds an identifier."""
    return isinstance(value, str) and _ID.fullmatch(value) is not None


SIGNALS = 64
"""Largest signal number a negative exit status may stand for."""


def exit_kind(code: Any) -> str:
    """What a reported exit status says.

    One of ``absent``, ``clean``, ``error``, ``signal`` and ``malformed``. A
    worker that cannot know the status reports none, and that is a supported
    case. A status it does report is evidence: zero is a clean exit, 1 to 255
    an error, and a negative number down to ``-SIGNALS`` a process ended by
    that signal, as the operating system's own interfaces state it. Anything
    else is not an exit status, and an answer carrying it is not one the
    controller can use.
    """
    if code is None:
        return "absent"
    if not isinstance(code, int) or isinstance(code, bool):
        return "malformed"
    if code == 0:
        return "clean"
    if 1 <= code <= 255:
        return "error"
    if -SIGNALS <= code <= -1:
        return "signal"
    return "malformed"


def identity_problem(status: Any, lease: str, spec: str, job: str | None) -> str | None:
    """Why a worker's answer cannot be taken as news of one particular job.

    The controller asked about a lease, a specification and, once a job was
    dispatched, a job. An answer that names another of any of them, or that
    is not a well-formed status at all, says nothing about the attempt. It
    must never be graded. The return value is a quarantine reason.
    """
    if not isinstance(status, JobStatus):
        return "malformed_status"
    members = (status.job, status.lease, status.spec, status.state)
    if not all(isinstance(member, str) for member in members):
        return "malformed_status"
    if not _ID.fullmatch(status.job) or not _DIGEST.fullmatch(status.spec):
        return "malformed_status"
    if not isinstance(status.costs, Mapping) or not isinstance(status.transient, bool):
        return "malformed_status"
    if status.state not in JOB_STATES:
        return "unknown_state"
    if status.state == "succeeded" and exit_kind(status.exit_code) == "malformed":
        # A success is believed only with an exit status that is one, or with
        # none. For a job that failed, was cancelled or still runs, the exit
        # status decides nothing; it is recorded if it is one and left out if
        # it is not.
        return "malformed_status"
    if status.lease != lease:
        return "lease_mismatch"
    if status.spec != spec:
        return "spec_mismatch"
    if job is not None and status.job != job:
        return "job_mismatch"
    return None


REPORT = "pilot.job-report/v1"
REPORT_MEMBERS = ("run", "graph", "promoted", "checks", "measurements", "artifacts", "reports")
CONDITIONS = ("corner", "mode", "workload")


def report_problem(report: Any) -> str | None:
    """Name what is wrong with a job report, or return None.

    A report is what a successful job hands back::

        run, graph     identifiers of the design state the job produced
        promoted       whether the candidate advanced past placement
        checks         [{"name", "status"}], status pass, fail or inconclusive;
                       optionally "corner" and "mode"
        measurements   metrics, as in pilot.result/v1
        artifacts      [{"role", "digest", "bytes"}]
        reports        references a policy may cite or ask to read

    A check is identified by its name and, where given, its corner and
    mode. A measurement is identified by its name, corner, mode and workload.
    A report that states one identity twice is ambiguous, whether or not the
    two statements agree, and is refused whole: which one is read must never
    depend on their order.

    The shape is the contract ``pilot.job-report/v1``. The checks here come
    first because they name the fault in words; the schema then holds every
    member to its type, so a report this function accepts is a valid record.
    """
    if not isinstance(report, Mapping):
        return "is not an object"
    for member in REPORT_MEMBERS:
        if member not in report:
            return f"lacks '{member}'"
    for member in ("run", "graph"):
        if not isinstance(report[member], str) or not report[member]:
            return f"'{member}' is not an identifier"
    if not isinstance(report["promoted"], bool):
        return "'promoted' is not a boolean"
    for member in ("checks", "measurements", "artifacts", "reports"):
        if not isinstance(report[member], list):
            return f"'{member}' is not a list"
    for check in report["checks"]:
        if not isinstance(check, Mapping) or not isinstance(check.get("name"), str):
            return "a check has no name"
        if check.get("status") not in ("pass", "fail", "inconclusive"):
            return "a check has an unknown status"
        if any(not isinstance(check.get(member, ""), str) for member in ("corner", "mode")):
            return "a check has a condition that is not an identifier"
    identities = [
        (check["name"], check.get("corner"), check.get("mode")) for check in report["checks"]
    ]
    if len(identities) != len(set(identities)):
        return "a check is reported more than once"
    measured = []
    for metric in report["measurements"]:
        if not isinstance(metric, Mapping) or not isinstance(metric.get("name"), str):
            return "a measurement has no name"
        conditions = tuple(metric.get(member) for member in CONDITIONS)
        if any(not isinstance(value, str | None) for value in conditions):
            return "a measurement has a condition that is not an identifier"
        measured.append((metric["name"], *conditions))
    if len(measured) != len(set(measured)):
        return "a measurement is reported more than once"
    if report.get("schema") != REPORT:
        return f"does not state the contract {REPORT}"
    from pilot.contracts import check_record  # the contracts import nothing from here

    issues = check_record(dict(report), REPORT)
    if issues:
        return f"is not a valid {REPORT}: {issues[0].code} at {issues[0].pointer or '/'}"
    return None


class Worker(Protocol):
    name: str

    def environment(self) -> dict[str, Any]:
        """The effective ``pilot.execution/v1`` this worker would run under."""
        ...

    def lookup(self, lease: str) -> JobStatus | None:
        """What the worker holds for a lease, or None if it holds nothing."""
        ...

    def submit(self, lease: str, spec: JobSpec) -> JobStatus:
        """Start a job under a lease, or return the one already started.

        Raise ``LeaseConflict`` if the lease holds a different specification.
        """
        ...

    def poll(self, job: str) -> JobStatus: ...

    def cancel(self, job: str) -> JobStatus:
        """Ask for a job to stop, and say where it stands.

        The job has stopped only if the returned state is not ``running``.
        A worker that needs time to stop returns ``running`` and is polled.
        Cancelling a finished job returns it unchanged.
        """
        ...

    def read(self, attempt: str, target: str) -> str:
        """Content of one report of a finished attempt, already filtered.

        Raise a transient ``WorkerError`` if the worker cannot be reached and
        a permanent one if the report cannot be had.
        """
        ...

    def artifact(self, digest: str) -> bytes | None:
        """The bytes of an artifact one of this worker's job reports names.

        None from a worker that keeps no such file, and only then. A file
        that is kept and could not be read just now is a ``WorkerError``
        (transient): absence is a fact about the artifact, a failed read is
        not. The grader and the exporter ask, and check what they are given
        against the digest.
        """
        ...
