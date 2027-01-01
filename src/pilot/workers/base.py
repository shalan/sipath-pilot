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

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Protocol

from pilot.canonical import digest

JOB_STATES = ("running", "succeeded", "failed", "cancelled")


class WorkerError(Exception):
    """The worker could not be reached or refused a call.

    ``transient`` says whether the same call may succeed later.
    """

    def __init__(self, message: str, transient: bool = True) -> None:
        super().__init__(message)
        self.transient = transient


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


REPORT_MEMBERS = ("run", "graph", "promoted", "checks", "measurements", "artifacts", "reports")


def report_problem(report: Any) -> str | None:
    """Name what is wrong with a job report, or return None.

    A report is what a successful job hands back::

        run, graph     identifiers of the design state the job produced
        promoted       whether the candidate advanced past placement
        checks         [{"name", "status"}], status pass, fail or inconclusive
        measurements   metrics, as in pilot.result/v1
        artifacts      [{"role", "digest", "bytes"}]
        reports        references a policy may cite or ask to read

    This shape is provisional until the SiPath worker of PR A3 binds it.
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
        """Stop a job. Cancelling a finished job returns it unchanged."""
        ...

    def read(self, attempt: str, target: str) -> str:
        """Content of one report of a finished attempt, already filtered."""
        ...
