# SPDX-License-Identifier: Apache-2.0
"""The execution loop (plan section 4, A2 and A4).

::

    preflight -> baseline -> observe -> propose -> validate -> reserve
                               ^                                 |
                               |                                 v
                         continue or stop <- visible grade <- execute
    stop -> lock nomination

The engine holds no state of its own. Each step reads the state replayed
from the ledger, does at most one thing to the outside world, and records it.
The next step is always chosen from the recorded state alone, so stopping the
process at any point and starting it again takes the same path a single
uninterrupted run would have taken from that state.

Two rules keep an interruption from duplicating work:

* The reservation is committed before the worker is called, and it names the
  lease. A worker runs one job per lease.
* Before calling the worker for an attempt that is already reserved, the
  engine asks the worker what it holds for the lease.

Two more keep a worker's answer from being misread:

* Every answer is checked against the lease, the specification and, once
  known, the job the attempt was given. An answer about anything else is set
  aside: its attempt is quarantined and nothing in the answer is used.
* A cancellation is finished only when the worker reports the job stopped.
  Until then the attempt stays in flight and the campaign cannot close.

One attempt is in flight at a time. Parallel forks are a later increment.
"""

from __future__ import annotations

import hashlib
from collections.abc import Callable, Mapping, Sequence
from datetime import timedelta
from pathlib import Path
from typing import Any

from pilot import __version__
from pilot.canonical import MAX_SAFE_INTEGER, canonical_bytes, digest
from pilot.contracts import check_record
from pilot.contracts.manifest import execution_mismatch
from pilot.contracts.protocol import PROTOCOLS, classify_reply
from pilot.contracts.registry import contract_identity
from pilot.controller.budget import Budget, less, total
from pilot.controller.checks import VARIANT_RESERVATION, check_proposal
from pilot.controller.clock import Clock, SystemClock, interval_problem, stamp
from pilot.controller.grade import LEVEL, qualifies, visible_grade
from pilot.controller.session import HandshakeError, PolicySession, SessionLost, SessionTimeout
from pilot.controller.state import Attempt, Request, State, apply, replay
from pilot.controller.store import CampaignStore
from pilot.workers.base import (
    JobSpec,
    JobStatus,
    LeaseConflict,
    Worker,
    WorkerError,
    exit_kind,
    identity_problem,
    is_id,
    report_problem,
)

POLL_ERRORS = 3
"""Consecutive transient poll failures after which a job is given up as lost."""

WORKER_FAILURES = ("infrastructure.tool_error", "infrastructure.worker_lost")
"""Codes a worker may give for a job that failed. Any other is recorded as a tool error."""

CANCEL_POLLS = 20
"""Polls granted to a job to stop after the worker accepted its cancellation."""

WAKE_GRACE = 0.25
"""Seconds past a step deadline at which a poll may still be sent.

The wait before the last poll of a step is cut to end on the deadline, and no
real clock returns from a wait at the instant it was asked to: a sleep ends a
little late, by microseconds as a rule and by more on a busy machine. With no
allowance the poll meant for the deadline would never be sent, and a job
that ended in its last interval would always time out. A quarter of a second
is far above that lateness and a bound, not a window: a controller that wakes
later than this sends no poll, and the step is overdue whatever the job did.
"""

READ_LIMIT = 65536
"""Characters of a report delivered for one read."""

SETTLED_OUTCOMES = {"read": "read", "stop": "stopped", "abstain": "abstained"}

TIMES = ("cpu_seconds", "wall_seconds")

NOT_DISPATCHED: Mapping[str, Any] = {"status": "not_dispatched", "exit_code": None}
"""Execution of a result that no job stands behind: a reply, or work never handed over."""

REPLY_COSTS: Mapping[str, Any] = {
    "turns": 1,
    "proposals": 0,
    "promotions": 0,
    "trials": 0,
    "cpu_seconds": 0,
    "wall_seconds": 0,
}
"""Costs of a result that settles one reply of the policy without a job."""


def _exit_code(status: JobStatus | None) -> int | None:
    """The exit status a worker reported, if it is one a record can hold."""
    code = status.exit_code if status is not None else None
    if isinstance(code, int) and not isinstance(code, bool) and 0 <= code <= 255:
        return code
    return None


class EngineError(Exception):
    """The campaign cannot be run as configured."""


class _Overdue(Exception):
    """The step deadline of a job was reached with no answer that it had ended."""


class PreflightFailed(EngineError):
    """The campaign must not run here. ``mismatch`` holds pointers, never values."""

    def __init__(self, mismatch: Sequence[str], handshake: str) -> None:
        if mismatch:
            detail = "the execution environment differs at " + ", ".join(mismatch)
        else:
            detail = f"policy handshake: {handshake}"
        super().__init__(detail)
        self.mismatch = list(mismatch)
        self.handshake = handshake


def freeze(store: CampaignStore, seed: int, clock: Clock | None = None) -> None:
    """Write the first event of a campaign: the manifest is now frozen."""
    clock = clock or SystemClock()
    manifest = store.manifest
    if store.count:
        raise EngineError("the campaign is already frozen")
    if seed not in manifest["measurement"]["seeds"]:
        raise EngineError("the seed is not one the manifest declares")
    if "objective" not in manifest["measurement"]:
        raise EngineError("the manifest declares no measurement.objective to search against")
    payload = {"seed": seed, "contracts": contract_identity()}
    store.append("campaign_frozen", stamp(clock.now()), payload)


def unmetered_limit(worker: Any, manifest: Mapping[str, Any]) -> str | None:
    """The limit of the task that this worker, or kind of worker, could never enforce.

    A worker names the times it cannot report in ``unmetered``. A limit on a
    time nobody measures would never be reached, so a task that sets one is
    refused. ``worker`` may be a worker or its class, so the question can be
    asked before a campaign is created.
    """
    for time in getattr(worker, "unmetered", ()):
        limit = f"max_{time}"
        if limit in manifest["task"]["budgets"]:
            name = getattr(worker, "name", "?")
            return f"the task sets {limit}, and worker '{name}' reports no {time}"
    return None


class Engine:
    def __init__(
        self,
        store: CampaignStore,
        worker: Worker,
        policy: Sequence[str],
        *,
        clock: Clock | None = None,
        cancelled: Callable[[], bool] = lambda: False,
        poll_interval: float = 0.5,
        policy_dir: Path | None = None,
    ) -> None:
        problem = interval_problem(poll_interval)
        if problem is not None:
            # Refused here, where nothing has been read or written yet, and
            # not at the first wait, which comes after work was recorded.
            raise EngineError(f"the poll interval {problem}")
        self.store = store
        self.worker = worker
        self.policy = list(policy)
        self.clock = clock or SystemClock()
        self._signal = cancelled
        self.poll_interval = poll_interval
        self.policy_dir = policy_dir or (store.root / "policy")
        self.manifest = store.manifest
        self.task = self.manifest["task"]
        self.limits = self.task["limits"]
        self.state = State()
        self._session: PolicySession | None = None
        self._stale: set[str] = set()

    # -- entry point -------------------------------------------------------

    def run(self) -> State:
        """Run the campaign to its nomination, from wherever the ledger stands."""
        events = self.store.events()
        if not events:
            raise EngineError("the campaign is not frozen")
        # The revision is compared before the ledger is replayed. Replay holds
        # a ledger to the rules of this build, and a ledger written under
        # another revision is to be refused for being that, not for breaking a
        # rule it was never written under.
        written = events[0]["payload"].get("contracts")
        if events[0]["kind"] == "campaign_frozen" and written != contract_identity():
            raise EngineError(
                f"the ledger was written under contract revision {written['revision']} "
                f"({written['digest']}); this build implements revision "
                f"{contract_identity()['revision']} and will not continue it"
            )
        self.state = replay(events)
        if self.state.closed:
            return self.state
        self.objective = self.manifest["measurement"]["objective"]
        try:
            self._preflight()
            self._recover()
            while not self.state.closed:
                self._advance()
        finally:
            if self._session is not None:
                self._session.kill()
                self._session.close()
        return self.state

    def _cancelled(self) -> bool:
        """Whether the operator stopped the episode, now or in an earlier process.

        A stop that reached the ledger is part of the campaign. It holds for
        every later process, whether or not the signal that caused it is
        still there to be seen.
        """
        return self.state.operator_stop or self._signal()

    # -- recording ---------------------------------------------------------

    def _emit(self, kind: str, payload: Mapping[str, Any], **members: Any) -> dict[str, Any]:
        event = self.store.append(kind, stamp(self.clock.now()), payload, **members)
        apply(self.state, event)
        return event

    def _record(self, record: Mapping[str, Any], expect: str) -> str:
        """Store a record the engine built. An invalid one is an engine bug."""
        issues = check_record(dict(record), expect)
        if issues:
            first = issues[0]
            raise EngineError(f"built an invalid {expect}: {first.code} at {first.pointer or '/'}")
        return self.store.put_record(record)

    def _result(self, attempt: str, outcome: str, started: str, **members: Any) -> str:
        """Store the one ``pilot.result/v1`` of an attempt and return its digest."""
        record: dict[str, Any] = {
            "schema": "pilot.result/v1",
            "campaign": self.store.campaign,
            "attempt": attempt,
            "outcome": outcome,
            "artifacts": [],
            "measurements": [],
            "origin": "proposal",
            "revisions": {"policy": self.manifest["policy"]["build"], "harness": __version__},
            "execution": NOT_DISPATCHED,
            "costs": REPLY_COSTS,
            "retry_of": None,
            "started": started,
            "finished": stamp(self.clock.now()),
        }
        record.update({key: value for key, value in members.items() if value is not None})
        code = record.get("rejection_code")
        if code is not None:
            record["rejection_class"] = code.split(".", 1)[0]
        return self._record(record, "pilot.result/v1")

    @property
    def _budget(self):
        return self.state.budget(self.task["budgets"])

    # -- preflight ---------------------------------------------------------

    def _preflight(self) -> None:
        try:
            effective = self.worker.environment()
        except WorkerError as exc:
            raise EngineError(f"the worker cannot report its environment: {exc}") from None
        if check_record(effective, "pilot.execution/v1"):
            raise EngineError("the worker reported an invalid execution environment")
        unmetered = unmetered_limit(self.worker, self.manifest)
        if unmetered:
            raise EngineError(unmetered)
        mismatch = execution_mismatch(self.manifest["execution"], effective)
        handshake = "skipped"
        if not mismatch:
            handshake = self._handshake()
        ok = not mismatch and handshake == "ok"
        self._emit(
            "preflight",
            {
                "ok": ok,
                "execution": self.store.put_record(effective),
                "mismatch": mismatch,
                "worker": self.worker.name,
                "harness": __version__,
                "policy_command": digest(self.policy),
                "handshake": handshake,
            },
        )
        if not ok:
            raise PreflightFailed(mismatch, handshake)

    def _handshake(self) -> str:
        declared = self.manifest["policy"]
        offered = [name for name in declared["protocols"] if name in PROTOCOLS]
        if not offered:
            return "mismatch"
        hello = {
            "schema": "pilot.hello/v1",
            "campaign": self.store.campaign,
            "manifest": self.store.manifest_digest,
            "protocols": offered,
            "roles": self._roles(),
            "limits": self.limits,
        }
        session = PolicySession(self.policy, self.policy_dir, self.limits["max_reply_bytes"])
        self._session = session
        try:
            session.start()
            session.handshake(hello, self.limits["reply_deadline_seconds"], declared)
        except HandshakeError as exc:
            session.kill()
            return exc.outcome
        except SessionLost:
            return "lost"
        return "ok"

    def _roles(self) -> list[str]:
        return list(self.manifest["policy"].get("roles", ["generalist"]))

    # -- recovery ----------------------------------------------------------

    def _recover(self) -> None:
        """Settle what an earlier process left open."""
        self._stale = {a.attempt for a in self.state.attempts.values() if a.in_flight}
        opened = self.state.request
        if opened is None:
            return
        if opened.pending is None:
            # The process that was asked is gone; its answer, if any, is lost.
            self._lost(opened, "infrastructure.policy_lost", fatal=False)
            return
        # A proposal was received and recorded. Finish deciding it, by its key.
        observation = self.store.get_record(opened.observation)
        proposal = self.store.get_record(opened.pending["proposal"])
        name = f"{opened.request}.reply.{opened.replies - 1}"
        self._decide(opened, observation, proposal, opened.pending["proposal"], name, False)

    # -- the loop ----------------------------------------------------------

    def _advance(self) -> None:
        state = self.state
        attempt = state.in_flight()
        if attempt is not None:
            return self._drive(attempt)
        attempt = state.awaiting_grade()
        if attempt is not None:
            return self._grade(attempt)
        if self._cancelled():
            # Nothing is running any more; start nothing else.
            return self._nominate("cancelled")
        attempt = state.awaiting_retry()
        if attempt is not None:
            return self._reserve_retry(attempt)
        if state.baseline is None:
            if not state.attempts:
                return self._reserve("baseline", "base.0", None, {}, {"trials": 1})
            # The baseline could not be run. Say so, or say which budget ended it.
            blocked = next(reversed(state.attempts.values())).no_retry
            if blocked is None:
                return self._nominate("infrastructure")
            return self._nominate("deadline" if blocked == "episode_seconds" else "budget")
        if not state.baseline_eligible:
            return self._nominate("unqualified_baseline")
        reason = self._end_reason()
        if reason is not None:
            return self._nominate(reason)
        return self._exchange()

    def _end_reason(self) -> str | None:
        if self._cancelled():
            return "cancelled"
        if self.state.stop_requested:
            return "stopped"
        if self.state.protocol_lost:
            return "protocol_error"
        if self._budget.exhausted() is not None:
            return "budget"
        episode = self.manifest["measurement"]["timeouts"]["episode_seconds"]
        if self.state.charged.get("wall_seconds", 0) >= episode:
            return "deadline"
        return None

    def _nominate(self, reason: str) -> None:
        incumbent = self.state.incumbent
        improved = incumbent is not None and incumbent != self.state.baseline
        self._emit("nomination", {"reason": reason, "improved": improved}, attempt=incumbent)
        if self._session is not None:
            self._session.close(
                {"schema": "pilot.close/v1", "campaign": self.store.campaign, "reason": reason}
            )
            self._session = None

    # -- jobs --------------------------------------------------------------

    def _lease(self, attempt: str) -> str:
        seed = f"{self.store.manifest_digest}|{self.state.seed}|{attempt}".encode()
        return "lease-" + hashlib.sha256(seed).hexdigest()[:20]

    def _spec(self, attempt: str, purpose: str, parent: str | None, config: Mapping) -> JobSpec:
        return JobSpec(
            campaign=self.store.campaign,
            manifest=self.store.manifest_digest,
            attempt=attempt,
            purpose=purpose,
            parent=parent,
            config=config,
            seed=self.state.seed,
        )

    def _reserve(
        self,
        purpose: str,
        attempt: str,
        parent: str | None,
        config: Mapping[str, Any],
        reservation: Mapping[str, Any],
        *,
        key: str | None = None,
        proposal: str | None = None,
        retry_of: str | None = None,
    ) -> None:
        """Commit the intent to run a job, with its lease, before any worker call."""
        payload = {
            "purpose": purpose,
            "lease": self._lease(attempt),
            "spec": self._spec(attempt, purpose, parent, config).digest(),
            "config": dict(config),
            "seed": self.state.seed,
        }
        if proposal is not None:
            payload["proposal"] = proposal
        if retry_of is not None:
            payload["retry_of"] = retry_of
        self._emit(
            "reservation",
            payload,
            attempt=attempt,
            parent_attempt=parent,
            idempotency_key=key,
            reservation=dict(reservation),
        )

    @staticmethod
    def _retry_reservation(failed: Attempt) -> dict[str, int]:
        reservation = {"trials": 1}
        if failed.origin == "variant":
            reservation["promotions"] = 1
        return reservation

    def _reserve_retry(self, failed: Attempt) -> None:
        """The one retry a confirmed transient failure earns (plan section 18).

        Whether a budget can cover it was decided, and recorded, when the
        failure was: an attempt that reaches here is one the budget covers.
        """
        self._reserve(
            "retry",
            f"{failed.attempt}.r1",
            failed.parent,
            failed.config,
            self._retry_reservation(failed),
            key=failed.key,
            proposal=failed.proposal,
            retry_of=failed.attempt,
        )

    def _retry_block(self, attempt: Attempt, charge: Mapping[str, Any]) -> str | None:
        """The limit that leaves nothing for a retry of ``attempt``, or None.

        A retry is not exempt from the budget. It needs a trial, and for a
        variant a promotion, and it needs time left on every clock the task
        limits. The budget is taken as it will stand once this attempt's
        reservation is released and its use is charged.
        """
        after = Budget(
            self.task["budgets"],
            total(self.state.charged, charge),
            less(self.state.reserved, attempt.reservation),
        )
        blocked = after.shortfall(self._retry_reservation(attempt))
        if blocked is not None:
            return blocked
        for limit in ("max_cpu_seconds", "max_wall_seconds"):
            if after.spent(limit):
                return limit
        episode = self.manifest["measurement"]["timeouts"]["episode_seconds"]
        if after.charged.get("wall_seconds", 0) >= episode:
            return "episode_seconds"
        return None

    def _drive(self, attempt: Attempt) -> None:
        """Get an in-flight attempt to a job, then wait for the job."""
        recovered = attempt.attempt in self._stale
        self._stale.discard(attempt.attempt)
        if attempt.quarantined is not None:
            # An earlier process decided to set this work aside and stopped
            # before recording its end. The decision stands: the worker is not
            # asked again, because no answer could turn this into a candidate.
            return self._complete_quarantine(attempt)
        held = self._lookup(attempt)
        if held is not None:
            problem = identity_problem(held, attempt.lease, attempt.spec, attempt.job)
            if problem is not None:
                return self._quarantine(attempt, held, problem)
        if attempt.status == "reserved":
            if held is None:
                if recovered:
                    self._emit(
                        "reconciliation",
                        {"finding": "not_dispatched", "lease": attempt.lease},
                        attempt=attempt.attempt,
                    )
                if attempt.cancelling is not None or self._cancelled():
                    # The lease is settled and nothing runs under it. Start nothing.
                    return self._withdraw(attempt)
                held = self._submit(attempt)
                if held is None:
                    return None
                self._emit(
                    "dispatch",
                    {"lease": attempt.lease, "job": held.job},
                    attempt=attempt.attempt,
                )
            else:
                self._reattach(attempt, held)
        elif held is None:
            # Dispatched by an earlier process, and the worker no longer holds it.
            return self._quarantine(attempt, None, "unknown_job")
        elif recovered:
            self._reattach(attempt, held)
        return self._await(attempt, held)

    def _lookup(self, attempt: Attempt) -> JobStatus | None:
        """Ask the worker what it holds. Not knowing is a reason to stop, not to guess."""
        try:
            return self.worker.lookup(attempt.lease)
        except WorkerError as exc:
            raise EngineError(
                f"the worker cannot say what it holds for {attempt.attempt}: {exc}"
            ) from None

    def _submit(self, attempt: Attempt) -> JobStatus | None:
        spec = self._spec(attempt.attempt, attempt.purpose, attempt.parent, attempt.config)
        try:
            held = self.worker.submit(attempt.lease, spec)
        except LeaseConflict:
            # The worker refused: the lease is taken by other work. Nothing of ours ran.
            self._quarantine(attempt, None, "lease_refused")
            return None
        except WorkerError as exc:
            # The call may have started the job and lost the reply. Ask before
            # concluding anything; never submit a second time.
            held = self._lookup(attempt)
            if held is None:
                self._fail(attempt, "infrastructure.worker_lost", exc.transient, None)
                return None
        problem = identity_problem(held, attempt.lease, attempt.spec, None)
        if problem is not None:
            # Something was started, and it is not known to be this attempt.
            self._quarantine(attempt, held, problem)
            return None
        return held

    def _reattach(self, attempt: Attempt, held: JobStatus) -> None:
        """Adopt the job a worker holds for the lease. Its identity was checked."""
        self._emit(
            "reconciliation",
            {
                "finding": "collected" if held.finished else "reattached",
                "lease": attempt.lease,
                "job": held.job,
            },
            attempt=attempt.attempt,
        )

    def _poll(self, attempt: Attempt, deadline: float | None = None) -> JobStatus | None:
        """One confirmed status of the attempt's job, or None once it is settled.

        A worker that cannot be reached stops the run and leaves the attempt
        in flight. A worker that no longer knows the job, or that answers
        about another one, settles the attempt here.

        ``deadline`` is the moment, on the controller's clock, at which the
        step deadline of the job is reached. The clock is read before every
        poll, the first and each repeat: a poll is sent only while it reads
        no more than ``WAKE_GRACE`` past that moment. It is what the clock
        says on waking that counts, not how long a wait was asked for. A
        poll that failed is repeated only while the deadline lies ahead, and
        the wait before it is cut to end there. Otherwise ``_Overdue`` is
        raised: the job has no answer to a question asked in time.
        """
        errors = 0
        while True:
            if deadline is not None and self.clock.monotonic() > deadline + WAKE_GRACE:
                # Woken too late to ask. Whatever the job did meanwhile, the
                # controller did not learn it in time.
                raise _Overdue
            try:
                status = self.worker.poll(attempt.job)
            except WorkerError as exc:
                if not exc.transient:
                    if attempt.cancelling is None:
                        # The work is lost; a retry may still be due.
                        self._fail(attempt, "infrastructure.worker_lost", True, None)
                    else:
                        self._quarantine(attempt, None, "unknown_job")
                    return None
                errors += 1
                if deadline is not None and self.clock.monotonic() >= deadline:
                    # Out of time before out of patience: the job is overdue,
                    # and stopping here instead would hand it a new deadline.
                    raise _Overdue from None
                if errors >= POLL_ERRORS:
                    raise EngineError(
                        f"the worker stopped answering about {attempt.attempt}; "
                        "resume once it is reachable"
                    ) from None
                self._pause(deadline)
                continue
            problem = identity_problem(status, attempt.lease, attempt.spec, attempt.job)
            if problem is not None:
                self._quarantine(attempt, status, problem)
                return None
            return status

    def _await(self, attempt: Attempt, held: JobStatus | None = None) -> None:
        """Wait for the attempt's job and record how it ended.

        ``held`` is the answer that brought the attempt here: what ``submit``
        returned, or what ``lookup`` found. Its identity was checked. If it
        already says the job ended, that is the job's end and it is recorded
        as it stands. The worker is not asked again: it owes no second answer
        about a job it has reported finished, and a second answer could only
        lose the first or contradict it.
        """
        if attempt.cancelling is not None:
            return self._stop_job(attempt, attempt.cancelling, held)
        if held is not None and held.finished:
            return self._settle(attempt, held)
        # The step deadline is a moment on the controller's clock. No wait
        # below is asked to run past it, so a poll is due when it is reached,
        # whatever the poll interval. That poll is the last one whose answer
        # can end the job in time, and it is sent only if the controller is
        # awake for it: ``_poll`` reads the clock first. After it the
        # cancellation is recorded, and a recorded cancellation decides the
        # outcome whatever is heard later.
        deadline = self.clock.monotonic() + self.manifest["measurement"]["timeouts"]["step_seconds"]
        while True:
            if self._cancelled():
                return self._cancel(attempt, "operator")
            try:
                status = self._poll(attempt, deadline)
                if status is None:
                    return None
                if status.finished:
                    break
                self._pause(deadline)
            except _Overdue:
                return self._cancel(attempt, "deadline")
        return self._settle(attempt, status)

    def _pause(self, deadline: float | None = None) -> None:
        """Wait one poll interval, and never past ``deadline``.

        With the deadline reached there is nothing left to wait for, and
        ``_Overdue`` says so. The clock is read here, after the answer that
        led to the wait, so time a worker took to answer counts as waited.
        """
        if deadline is None:
            return self.clock.sleep(self.poll_interval)
        remaining = deadline - self.clock.monotonic()
        if remaining <= 0:
            raise _Overdue
        self.clock.sleep(min(self.poll_interval, remaining))

    def _settle(self, attempt: Attempt, status: JobStatus) -> None:
        """Record the end of a job from one confirmed answer that says it ended."""
        if status.state == "cancelled":
            return self._finish(attempt, "cancelled", status, None, False)
        if status.state == "failed":
            if status.code == "infrastructure.step_timeout":
                # The worker ended the job on a limit of its own. That is a
                # timeout of the step, and it is recorded as one.
                return self._finish(attempt, "timed_out", status, status.code, False)
            # No code, or one a result cannot state, is recorded as a tool
            # error: the job failed all the same, and that the tooling said so
            # is what is known of the cause. Whether the failure was transient
            # is a separate statement of the worker's and is kept as it is.
            code = status.code if status.code in WORKER_FAILURES else "infrastructure.tool_error"
            return self._fail(attempt, code, status.transient, status)
        if exit_kind(status.exit_code) not in ("absent", "clean"):
            # A flow that exits with an error, or is ended by a signal, has not
            # succeeded, whatever it reported. (A status that is no exit status
            # at all never gets here: the answer carrying it was quarantined.)
            # It is a failed job like any other, so what the worker said about
            # its being transient stands, as it would had the worker called
            # the job failed itself. The exit is judged before the report: a
            # process that was killed owes no usable report, and a report
            # that is missing or broken says nothing about why it ended.
            return self._fail(attempt, "infrastructure.tool_error", status.transient, status)
        if self._report_problem(status.report, attempt) is not None:
            # The flow says it ended well, or says nothing of how it ended,
            # and what it reports cannot be used. Running it again would
            # give the same report, so this is not retried.
            return self._fail(attempt, "infrastructure.tool_error", False, status)
        report = status.report
        promoted = bool(report["promoted"]) and attempt.origin == "variant"
        charge = self._charge(attempt, status, promoted)
        payload = {
            "status": "succeeded",
            "job": attempt.job,
            "report": self.store.put_record(report),
            "promoted": promoted,
        }
        if _exit_code(status) is not None:
            payload["exit_code"] = _exit_code(status)
        self._emit("completion", payload, attempt=attempt.attempt, charge=charge)
        return None

    def _report_problem(self, report: Any, attempt: Attempt) -> str | None:
        """Whether everything built from a report later can be built from this one.

        A report is recorded as a success only if the records that will be
        derived from it are valid: the attempt's result, and the observation
        a policy is shown if the attempt becomes the incumbent. A report that
        fails later would leave a campaign that can never resume.
        """
        problem = report_problem(report)
        if problem is not None:
            return problem
        probe = {
            "schema": "pilot.result/v1",
            "campaign": self.store.campaign,
            "attempt": "probe",
            "origin": "baseline",
            "outcome": "baseline",
            "artifacts": report["artifacts"],
            "measurements": report["measurements"],
            "revisions": {"policy": "probe", "harness": "probe"},
            "execution": {"status": "succeeded", "exit_code": None},
            "costs": {**REPLY_COSTS, "turns": 0},
            "retry_of": None,
            "started": "2027-01-01T00:00:00Z",
            "finished": "2027-01-01T00:00:00Z",
        }
        try:
            canonical_bytes(report)
            issues = check_record(probe, "pilot.result/v1")
            shown = self._observation_record("req-0000", attempt.attempt, report)
            shown["last"] = {
                "request": "req-0000",
                "attempt": attempt.attempt,
                "outcome": "neutral",
                "metrics": report["measurements"],
            }
            issues = issues or check_record(shown, "pilot.observation/v1")
        except (ValueError, TypeError, KeyError, AttributeError):
            return "cannot be serialized"
        return "holds a member no record can carry" if issues else None

    def _charge(
        self, attempt: Attempt, status: JobStatus | None, promoted: bool, started: bool = False
    ) -> dict:
        """What an ended attempt actually used (plan section 5: debit actual resources).

        A time is charged only if the worker reported it. A reported zero is
        kept as a zero; a time that is missing stays out of the charge, and
        the attempt's result then records it as unknown. ``status`` is only
        ever a status whose identity was confirmed. ``started`` says a job
        may have been started although no confirmed status stands for it.
        """
        charge: dict[str, Any] = {}
        if attempt.purpose == "variant":
            charge["proposals"] = 1
        ran = status is not None or attempt.job is not None or started
        charge["trials"] = 1 if ran else 0
        if promoted:
            charge["promotions"] = 1
        if status is not None:
            for name in TIMES:
                value = status.costs.get(name)
                if (
                    isinstance(value, int | float)
                    and not isinstance(value, bool)
                    and 0 <= value <= MAX_SAFE_INTEGER
                ):
                    charge[name] = value
        return charge

    def _attempt_costs(self, attempt: Attempt, charge: Mapping[str, Any]) -> dict:
        """Costs for the attempt's result: its job, plus the turn its proposal took.

        Every accounting member is stated. Where a job ran and the worker gave
        no time for it, the time is null: unknown, not zero.
        """
        ran = charge.get("trials", 0) > 0
        costs: dict[str, Any] = {
            "turns": 1 if attempt.purpose == "variant" else 0,
            "proposals": charge.get("proposals", 0),
            "promotions": charge.get("promotions", 0),
            "trials": charge.get("trials", 0),
        }
        for name in TIMES:
            costs[name] = charge.get(name, None if ran else 0)
        return costs

    def _execution(
        self,
        attempt: Attempt,
        status_name: str,
        status: JobStatus | None,
        code: str | None,
        started: bool,
    ) -> dict[str, Any]:
        """What became of the attempt's job, for its result (plan section 5: exit status)."""
        if status_name == "quarantined":
            return {"status": "quarantined", "exit_code": None}
        if status is None and attempt.job is None and not started:
            return NOT_DISPATCHED
        reported = _exit_code(status)
        if status_name in ("timed_out", "cancelled"):
            return {"status": status_name, "exit_code": reported}
        if status is None or code == "infrastructure.worker_lost":
            return {"status": "lost", "exit_code": None}
        if status.state == "succeeded" and exit_kind(status.exit_code) in ("absent", "clean"):
            # The flow finished; what it returned could not be used.
            return {"status": "succeeded", "exit_code": reported}
        # It failed, exited with an error or was ended by a signal. A signal
        # has no exit status a record can hold, so none is stated for it.
        return {"status": "failed", "exit_code": reported or None}

    def _finish(
        self,
        attempt: Attempt,
        status_name: str,
        status: JobStatus | None,
        code: str | None,
        transient: bool,
        started: bool = False,
    ) -> None:
        """Record an attempt that ended without a report to grade."""
        outcome = {
            "cancelled": "cancelled",
            "timed_out": "timed_out",
        }.get(status_name, "infrastructure_error")
        charge = self._charge(attempt, status, False, started)
        result = self._result(
            attempt.attempt,
            outcome,
            attempt.reserved_at,
            origin="baseline" if attempt.origin == "baseline" else "proposal",
            request=attempt.request,
            idempotency_key=attempt.key,
            rejection_code=code if outcome != "cancelled" else None,
            execution=self._execution(attempt, status_name, status, code, started),
            costs=self._attempt_costs(attempt, charge),
            retry_of=attempt.retry_of,
        )
        payload: dict[str, Any] = {"status": status_name, "result": result}
        if attempt.job is not None:
            payload["job"] = attempt.job
        if code is not None and outcome != "cancelled":
            payload["code"] = code
            payload["transient"] = transient
        if status_name == "failed" and transient and attempt.retry_of is None:
            blocked = self._retry_block(attempt, charge)
            if blocked is not None:
                payload["no_retry"] = blocked
        self._emit("completion", payload, attempt=attempt.attempt, charge=charge)

    def _fail(self, attempt: Attempt, code: str, transient: bool, status: JobStatus | None) -> None:
        self._finish(attempt, "failed", status, code, transient)

    def _quarantine(self, attempt: Attempt, held: Any, reason: str) -> None:
        """Set aside work whose identity cannot be confirmed. It is never rerun.

        Nothing the worker said is used: not its report, not its costs. The
        trial is charged, because a job may have run, and its time is recorded
        as unknown. The job the worker named is kept in the reconciliation
        event as a finding, and only if it is an identifier at all.

        The decision and its completion are two events. A process that stops
        between them leaves the decision in the ledger, and the next process
        completes it from there without asking the worker anything.
        """
        payload = {"finding": "quarantined", "lease": attempt.lease, "reason": reason}
        named = getattr(held, "job", None)
        if is_id(named):
            payload["job"] = named
        self._emit("reconciliation", payload, attempt=attempt.attempt)
        self._complete_quarantine(attempt)

    def _complete_quarantine(self, attempt: Attempt) -> None:
        """Record the end of an attempt whose quarantine is in the ledger."""
        # A worker that refused the lease started nothing under it. In every
        # other case a job may have run, and the trial is charged.
        started = attempt.quarantined != "lease_refused"
        self._finish(
            attempt, "quarantined", None, "infrastructure.worker_lost", False, started=started
        )

    def _withdraw(self, attempt: Attempt) -> None:
        """Cancel a reservation that never reached a worker. No job is started."""
        if attempt.cancelling is None:
            self._emit("cancellation", {"reason": "operator"}, attempt=attempt.attempt)
        self._finish(attempt, "cancelled", None, None, False)

    def _cancel(self, attempt: Attempt, reason: str) -> None:
        payload = {"reason": reason}
        if attempt.job is not None:
            payload["job"] = attempt.job
        self._emit("cancellation", payload, attempt=attempt.attempt)
        self._stop_job(attempt, reason)

    def _stop_job(self, attempt: Attempt, reason: str, held: JobStatus | None = None) -> None:
        """Ask the worker to stop the job and wait until it says the job stopped.

        The cancellation is already in the ledger, so the attempt stays in
        flight, and the campaign open, until this returns. If the worker
        cannot be reached or does not stop the job in time, the run stops
        here and a later resume comes back to this point.

        ``held`` is a confirmed answer already in hand. If it says the job
        has ended there is nothing left to stop and nothing more to ask; the
        recorded cancellation still decides how the attempt is recorded.
        """
        if held is not None and held.finished:
            status = held
        else:
            try:
                status = self.worker.cancel(attempt.job)
            except WorkerError as exc:
                if exc.transient:
                    raise EngineError(
                        f"the worker did not confirm that {attempt.attempt} was cancelled, so "
                        "its job may still be running; resume once the worker is reachable"
                    ) from None
                # The worker does not know the job any more. There is nothing to stop.
                return self._quarantine(attempt, None, "unknown_job")
            problem = identity_problem(status, attempt.lease, attempt.spec, attempt.job)
            if problem is not None:
                return self._quarantine(attempt, status, problem)
        polls = 0
        while not status.finished:
            polls += 1
            if polls > CANCEL_POLLS:
                raise EngineError(
                    f"the worker accepted the cancellation of {attempt.attempt} and its job "
                    "is still running; resume to keep waiting for it to stop"
                )
            self.clock.sleep(self.poll_interval)
            status = self._poll(attempt)
            if status is None:
                return None
        if reason == "deadline":
            self._finish(attempt, "timed_out", status, "infrastructure.step_timeout", False)
        else:
            self._finish(attempt, "cancelled", status, None, False)

    # -- grading -----------------------------------------------------------

    def _grade(self, attempt: Attempt) -> None:
        report = self.store.get_record(attempt.report)
        common = {
            "origin": "baseline" if attempt.origin == "baseline" else "proposal",
            "request": attempt.request,
            "idempotency_key": attempt.key,
            "artifacts": report["artifacts"],
            "measurements": report["measurements"],
            "execution": {"status": "succeeded", "exit_code": attempt.exit_code},
            "costs": self._attempt_costs(attempt, attempt.charge),
            "retry_of": attempt.retry_of,
        }
        if attempt.origin == "baseline":
            blockers = qualifies(self.task, self.objective, report)
            result = self._result(
                attempt.attempt,
                "check_failed" if blockers else "baseline",
                attempt.reserved_at,
                rejection_code="engineering.check_failed" if blockers else None,
                **common,
            )
            self._emit(
                "baseline",
                {"result": result, "eligible": not blockers, "failed_checks": list(blockers)},
                attempt=attempt.attempt,
            )
            return
        reference = self.state.incumbent
        incumbent = self.store.get_record(self.state.attempts[reference].report)
        grade = visible_grade(self.task, self.objective, incumbent, report)
        code = {
            "check_failed": "engineering.check_failed",
            "regressed": "engineering.regression",
        }.get(grade.outcome)
        result = self._result(
            attempt.attempt, grade.outcome, attempt.reserved_at, rejection_code=code, **common
        )
        self._emit(
            "visible_grade",
            {
                "outcome": grade.outcome,
                "level": LEVEL,
                "reference": reference,
                "log_gain": grade.log_gain,
                "failed_checks": list(grade.failed_checks),
                "incumbent": grade.improved,
                "result": result,
            },
            attempt=attempt.attempt,
        )

    # -- the policy exchange -----------------------------------------------

    def _observation_record(
        self, request: str, attempt: str, report: Mapping[str, Any]
    ) -> dict[str, Any]:
        """The observation that shows ``report`` as the incumbent's, without last or read."""
        allowed = set(self.task["allowed_edits"]["knobs"])
        knobs = [k for k in self.manifest["platform"]["knobs"] if k["name"] in allowed]
        kinds = []
        if knobs and self._budget.shortfall(VARIANT_RESERVATION) is None:
            kinds.append("variant")
        if report["reports"]:
            kinds.append("read")
        kinds += ["stop", "abstain"]
        deadline = self.clock.now() + timedelta(seconds=self.limits["reply_deadline_seconds"])
        return {
            "schema": "pilot.observation/v1",
            "campaign": self.store.campaign,
            "request": request,
            "role": self._roles()[0],
            "parent": {"run": report["run"], "graph": report["graph"], "attempt": attempt},
            "metrics": report["measurements"],
            "reports": report["reports"],
            "legal_actions": {"kinds": kinds, "knobs": knobs},
            "deadline": stamp(deadline),
            "remaining": self._budget.remaining(),
        }

    def _observation(self, request: str) -> dict[str, Any]:
        state = self.state
        incumbent = state.attempts[state.incumbent]
        report = self.store.get_record(incumbent.report)
        observation = self._observation_record(request, incumbent.attempt, report)
        if state.last is not None and state.last.get("request") is not None:
            observation["last"] = self._last()
        delivered = state.pending_read
        if delivered is not None:
            # The text was fetched and stored when the read was accepted. Nothing
            # is asked of the worker here, so a replayed request shows the same.
            observation["read"] = {
                "target": delivered["target"],
                "content": self.store.get_bytes(delivered["content"]).decode("utf-8"),
                "truncated": delivered["truncated"],
            }
        return observation

    def _last(self) -> dict[str, Any]:
        last = self.state.last
        result = self.store.get_record(last["result"])
        summary: dict[str, Any] = {"request": last["request"], "outcome": result["outcome"]}
        if "attempt" in last:
            summary["attempt"] = last["attempt"]
        if "rejection_code" in result:
            summary["rejection_code"] = result["rejection_code"]
        if result["measurements"]:
            summary["metrics"] = result["measurements"]
        return summary

    def _exchange(self) -> None:
        """Ask the policy once and settle its request."""
        request = f"req-{self.state.requests + 1:04d}"
        observation = self._observation(request)
        payload = {
            "observation": self._record(observation, "pilot.observation/v1"),
            "role": observation["role"],
        }
        if self.state.reissue is not None:
            # Lineage: this request replaces one whose reply a lost process never recorded.
            payload["reissue_of"] = self.state.reissue
        self._emit("observation", payload, request=request, parent_attempt=self.state.incumbent)
        opened = self.state.request
        try:
            self._session.send(observation)
        except SessionLost:
            return self._lost(opened, "infrastructure.policy_lost")
        while True:
            try:
                line = self._session.receive(self.limits["reply_deadline_seconds"])
            except SessionTimeout:
                return self._lost(opened, "infrastructure.policy_timeout")
            except SessionLost:
                return self._lost(opened, "infrastructure.policy_lost")
            if self._reply(opened, observation, line):
                return None

    def _reply(self, opened: Request, observation: Mapping[str, Any], line: bytes) -> bool:
        """Handle one reply line. True when the request is settled."""
        raw = self.store.put_bytes(line)
        name = f"{opened.request}.reply.{opened.replies}"
        reply = classify_reply(line, self.limits["max_reply_bytes"], "pilot.proposal/v1")
        if reply.record is None:
            pointer = reply.issues[0].pointer if reply.issues else ""
            return not self._reject(opened, reply.code, pointer, name, raw, {"turns": 1}, True)
        proposal_digest = self.store.put_record(reply.record)
        # Decide on the proposal as stored, which is what a restart would read.
        proposal = self.store.get_record(proposal_digest)
        key = proposal["idempotency_key"]
        action = proposal["action"]
        known = self.state.operations.get(key)
        payload: dict[str, Any] = {
            "reply": raw,
            "proposal": proposal_digest,
            "correction": opened.corrections,
            "kind": action["kind"],
        }
        if action["kind"] == "read":
            payload["target"] = action["target"]
        duplicate = known is not None and known["proposal"] == proposal_digest
        if duplicate:
            payload["duplicate_of"] = known["attempt"]
        self._emit(
            "proposal", payload, request=opened.request, idempotency_key=key, charge={"turns": 1}
        )
        if duplicate:
            # The stored state answers an exact repeat; nothing is dispatched.
            if self._budget.shortfall({"turns": 1}) is None:
                return False
            self._reject(opened, "policy.budget_exceeded", "", name, raw, None, False, key)
            return True
        return self._decide(opened, observation, proposal, proposal_digest, name, True, raw)

    def _decide(
        self,
        opened: Request,
        observation: Mapping[str, Any],
        proposal: Mapping[str, Any],
        proposal_digest: str,
        name: str,
        correctable: bool,
        raw: str | None = None,
    ) -> bool:
        """Check a recorded proposal and act on it. True when the request is settled."""
        key = proposal["idempotency_key"]
        refusal = check_proposal(
            proposal,
            proposal_digest,
            observation,
            self.state.operations,
            self._budget,
            self.state.keys,
        )
        if refusal is not None:
            corrected = self._reject(
                opened, refusal.code, refusal.pointer, name, raw, None, correctable, key
            )
            return not corrected
        action = proposal["action"]
        if action["kind"] == "variant":
            parent = self.state.attempts[opened.parent]
            self._reserve(
                "variant",
                f"var.{self.state.variants + 1}",
                parent.attempt,
                {**parent.config, action["knob"]: action["value"]},
                VARIANT_RESERVATION,
                key=key,
                proposal=proposal_digest,
            )
            return True
        payload: dict[str, Any] = {"status": "succeeded"}
        outcome, code = SETTLED_OUTCOMES[action["kind"]], None
        if action["kind"] == "read":
            text = self._read(opened, action["target"])
            if text is None:
                # The read was accepted and could not be delivered. It is not a read.
                outcome, code = "infrastructure_error", "infrastructure.tool_error"
                payload = {"status": "failed", "code": code, "transient": False}
            else:
                payload["content"] = self.store.put_bytes(text[:READ_LIMIT].encode("utf-8"))
                payload["truncated"] = len(text) > READ_LIMIT
        payload["result"] = self._result(
            name,
            outcome,
            opened.sent_at,
            request=opened.request,
            idempotency_key=key,
            rejection_code=code,
        )
        self._emit(
            "completion",
            payload,
            request=opened.request,
            attempt=name,
            charge={"trials": 0},  # the turn was charged with the proposal; nothing ran
        )
        return True

    def _read(self, opened: Request, target: str) -> str | None:
        """The text of one report of the request's parent, or None if it cannot be had.

        A worker that cannot be reached stops the run with the proposal still
        pending, so a resume asks again. Any other failure is final.
        """
        try:
            text = self.worker.read(opened.parent, target)
        except WorkerError as exc:
            if exc.transient:
                raise EngineError(
                    f"the worker cannot be reached to read {target}; resume once it is"
                ) from None
            return None
        if not isinstance(text, str):
            return None
        try:
            text.encode("utf-8")
        except UnicodeError:
            return None
        return text

    def _reject(
        self,
        opened: Request,
        code: str,
        pointer: str,
        name: str,
        raw: str | None,
        charge: Mapping[str, Any] | None,
        correctable: bool,
        key: str | None = None,
    ) -> bool:
        """Record a refused reply. True when a correction was sent and the wait goes on."""
        rejection_class = code.split(".", 1)[0]
        left = self.limits["max_corrections"] - opened.corrections
        turns_after = total(self.state.charged, charge or {}).get("turns", 0)
        affordable = turns_after < self.task["budgets"]["max_turns"]
        corrected = correctable and left > 0 and affordable and self._session is not None
        result = self._result(
            name,
            f"rejected_{rejection_class}",
            opened.sent_at,
            request=opened.request,
            idempotency_key=key,
            rejection_code=code,
        )
        # A pointer is sent whole or not at all: cutting one could split an escape.
        pointer = pointer if len(pointer) <= 256 else ""
        payload: dict[str, Any] = {
            "class": rejection_class,
            "code": code,
            "result": result,
            "correction": opened.corrections,
            "corrected": corrected,
        }
        if pointer:
            payload["pointer"] = pointer
        if raw is not None:
            payload["reply"] = raw
        self._emit("rejection", payload, request=opened.request, charge=charge)
        if not corrected:
            return False
        correction = {
            "schema": "pilot.correction/v1",
            "campaign": self.store.campaign,
            "request": opened.request,
            "rejection_class": rejection_class,
            "code": code,
            "corrections_left": left - 1,
        }
        if pointer:
            correction["pointer"] = pointer
        try:
            self._session.send(correction)
        except SessionLost:
            self._lost(opened, "infrastructure.policy_lost")
            return False
        return True

    def _lost(self, opened: Request, code: str, fatal: bool = True) -> None:
        """No usable reply will come for the open request. The turn is still charged."""
        outcome = "timed_out" if code == "infrastructure.policy_timeout" else "infrastructure_error"
        name = f"{opened.request}.reply.{opened.replies}"
        result = self._result(
            name,
            outcome,
            opened.sent_at,
            request=opened.request,
            rejection_code=code,
        )
        # ``fatal`` is recorded, so a restart knows the episode already ended here.
        self._emit(
            "rejection",
            {
                "class": "infrastructure",
                "code": code,
                "result": result,
                "correction": opened.corrections,
                "corrected": False,
                "fatal": fatal,
            },
            request=opened.request,
            charge={"turns": 1},
        )
        if fatal and self._session is not None:
            self._session.kill()
