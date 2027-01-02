# SPDX-License-Identifier: Apache-2.0
"""Campaign state as a function of the ledger.

``replay`` folds an ordered list of ledger events into a ``State``. The
controller keeps no other record of where a campaign stands: after a crash it
opens the store, replays the ledger and continues from the result. Replay
reads events only. It runs no tool, asks no policy and needs no object from
the store, which is what separates replaying a ledger from a fresh run (plan
section 4, A4).

The fold also rejects a sequence of events that no controller could have
written, such as a completion for an attempt that was never reserved, and
names the event at which the history stops making sense.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

from pilot.canonical import integral
from pilot.contracts.evidence import GENESIS
from pilot.controller.budget import Budget, Resources, less, total

IN_FLIGHT = ("reserved", "dispatched")
FINISHED = ("succeeded", "failed", "timed_out", "cancelled", "quarantined")


class LedgerError(Exception):
    """The ledger holds a transition that cannot follow the ones before it."""

    def __init__(self, sequence: int, message: str) -> None:
        super().__init__(f"event {sequence}: {message}")
        self.sequence = sequence
        self.reason = message


@dataclass
class Attempt:
    """One job handed to a worker: the baseline, a variant or a retry."""

    attempt: str
    purpose: str
    origin: str
    parent: str | None
    key: str | None
    request: str | None
    lease: str
    spec: str
    config: dict[str, Any]
    seed: int
    reservation: Resources
    proposal: str | None
    retry_of: str | None
    reserved_at: str
    charge: Resources = field(default_factory=dict)
    status: str = "reserved"
    job: str | None = None
    report: str | None = None
    result: str | None = None
    code: str | None = None
    transient: bool = False
    promoted: bool = False
    exit_code: int | None = None
    no_retry: str | None = None
    cancelling: str | None = None
    quarantined: str | None = None
    graded: bool = False
    outcome: str | None = None
    log_gain: float | None = None

    @property
    def in_flight(self) -> bool:
        return self.status in IN_FLIGHT

    @property
    def awaiting_grade(self) -> bool:
        return self.status == "succeeded" and not self.graded

    @property
    def retryable(self) -> bool:
        """A confirmed transient failure, not itself a retry, that a budget can still cover."""
        return (
            self.status == "failed"
            and self.transient
            and self.retry_of is None
            and self.no_retry is None
        )


@dataclass
class Request:
    """A request for a reply that a policy has not yet settled."""

    request: str
    parent: str
    role: str
    observation: str
    sent_at: str
    replies: int = 0
    corrections: int = 0
    # Set by an accepted proposal until the event that settles it arrives.
    pending: dict[str, Any] | None = None
    read: dict[str, Any] | None = None


@dataclass
class State:
    campaign: str | None = None
    manifest: str | None = None
    seed: int | None = None
    contracts: dict[str, Any] | None = None
    count: int = 0
    head: str | None = None
    preflight_ok: bool | None = None
    attempts: dict[str, Attempt] = field(default_factory=dict)
    # Every accepted action by its idempotency key, whatever its kind.
    operations: dict[str, dict[str, Any]] = field(default_factory=dict)
    # The first proposal received under each key, accepted or refused.
    keys: dict[str, str] = field(default_factory=dict)
    baseline: str | None = None
    baseline_eligible: bool = False
    incumbent: str | None = None
    request: Request | None = None
    requests: int = 0
    variants: int = 0
    charged: Resources = field(default_factory=dict)
    reserved: Resources = field(default_factory=dict)
    last: dict[str, Any] | None = None
    # A delivered read the next observation carries: target, content digest, truncated.
    pending_read: dict[str, Any] | None = None
    stop_requested: bool = False
    operator_stop: bool = False
    # The policy timed out or was lost mid-episode. The episode ends; nothing more is asked.
    protocol_lost: bool = False
    # A request whose reply an earlier controller process lost, to be asked again.
    reissue: str | None = None
    retried: set[str] = field(default_factory=set)
    nomination: dict[str, Any] | None = None
    # The independent grade of the nomination in each grading scope, then the
    # bundles exported, in the order they were recorded.
    final_grades: dict[str, dict[str, Any]] = field(default_factory=dict)
    exports: list[dict[str, Any]] = field(default_factory=list)
    # The digest of every event, by sequence: an export names an interval of them.
    digests: list[str] = field(default_factory=list)

    @property
    def closed(self) -> bool:
        return self.nomination is not None

    def budget(self, limits: Mapping[str, Any]) -> Budget:
        return Budget(limits, dict(self.charged), dict(self.reserved))

    def in_flight(self) -> Attempt | None:
        for attempt in self.attempts.values():
            if attempt.in_flight:
                return attempt
        return None

    def awaiting_grade(self) -> Attempt | None:
        for attempt in self.attempts.values():
            if attempt.awaiting_grade:
                return attempt
        return None

    def awaiting_retry(self) -> Attempt | None:
        for attempt in self.attempts.values():
            if attempt.retryable and attempt.attempt not in self.retried:
                return attempt
        return None


def replay(events: Iterable[Mapping[str, Any]]) -> State:
    """Fold events into a state. Raise ``LedgerError`` at the first impossible one."""
    state = State()
    for event in events:
        apply(state, event)
    return state


def apply(state: State, event: Mapping[str, Any]) -> None:
    """Advance ``state`` by one event, in place."""
    sequence = event["sequence"]
    kind = event["kind"]

    def refuse(message: str) -> LedgerError:
        return LedgerError(sequence, message)

    if sequence != state.count:
        raise refuse("is out of sequence")
    if (state.count == 0) != (kind == "campaign_frozen"):
        raise refuse("a ledger starts with exactly one campaign_frozen event")
    if state.closed and kind not in _AFTER_NOMINATION:
        raise refuse(f"{kind} follows the nomination")

    handler = _HANDLERS.get(kind)
    if handler is None:
        raise refuse(f"{kind} is not written by this controller")
    handler(state, event, refuse)

    if "charge" in event:
        state.charged = total(state.charged, event["charge"])
    state.count = sequence + 1
    state.head = event["digest"]
    state.digests.append(event["digest"])


def _attempt(state: State, event: Mapping[str, Any], refuse: Any) -> Attempt:
    name = event.get("attempt")
    if name not in state.attempts:
        raise refuse("names an attempt that was never reserved")
    return state.attempts[name]


def _open_request(state: State, event: Mapping[str, Any], refuse: Any) -> Request:
    if state.request is None or state.request.request != event.get("request"):
        raise refuse("does not belong to the open request")
    return state.request


def _settle(state: State, summary: dict[str, Any]) -> None:
    """Close the open request, if any, and remember what the next observation reports."""
    state.request = None
    state.last = summary


def _frozen(state: State, event: Mapping[str, Any], refuse: Any) -> None:
    state.campaign = event["campaign"]
    state.manifest = event["manifest"]
    state.seed = event["payload"]["seed"]
    state.contracts = dict(event["payload"]["contracts"])


def _preflight(state: State, event: Mapping[str, Any], refuse: Any) -> None:
    state.preflight_ok = event["payload"]["ok"]


def _reservation(state: State, event: Mapping[str, Any], refuse: Any) -> None:
    payload = event["payload"]
    name = event["attempt"]
    purpose = payload["purpose"]
    if name in state.attempts:
        raise refuse("reserves an attempt twice")
    if state.in_flight() is not None:
        raise refuse("reserves while another attempt is in flight")
    if state.operator_stop:
        raise refuse("reserves work after the operator stopped the episode")
    key = event.get("idempotency_key")
    request = None
    origin = purpose
    if purpose == "baseline":
        if state.attempts:
            raise refuse("the baseline is reserved first")
    elif purpose == "variant":
        opened = state.request
        if opened is None or opened.pending is None or opened.pending["kind"] != "variant":
            raise refuse("no accepted variant proposal is waiting for a reservation")
        if key is None or key != opened.pending["key"]:
            raise refuse("reserves under a key other than the accepted proposal's")
        if key in state.operations:
            raise refuse("reuses an idempotency key")
        if payload.get("proposal") != opened.pending["proposal"]:
            raise refuse("reserves a proposal other than the accepted one")
        if event.get("parent_attempt") != opened.parent:
            raise refuse("forks from an attempt other than the request's parent")
        request = opened.request
        state.variants += 1
        state.operations[key] = {
            "proposal": payload["proposal"],
            "attempt": name,
            "request": request,
        }
        state.request = None
    else:
        original = state.attempts.get(payload.get("retry_of"))
        if original is None or not original.retryable or original.attempt in state.retried:
            raise refuse("retries an attempt that is not awaiting a retry")
        state.retried.add(original.attempt)
        key, request, origin = original.key, original.request, original.origin
    state.attempts[name] = Attempt(
        attempt=name,
        purpose=purpose,
        origin=origin,
        parent=event.get("parent_attempt"),
        key=key,
        request=request,
        lease=payload["lease"],
        spec=payload["spec"],
        config=dict(payload["config"]),
        seed=payload["seed"],
        reservation=dict(event["reservation"]),
        proposal=payload.get("proposal"),
        retry_of=payload.get("retry_of"),
        reserved_at=event["at"],
    )
    state.reserved = total(state.reserved, event["reservation"])


def _dispatch(state: State, event: Mapping[str, Any], refuse: Any) -> None:
    attempt = _attempt(state, event, refuse)
    if attempt.status != "reserved":
        raise refuse("dispatches an attempt that is not merely reserved")
    if attempt.quarantined is not None:
        raise refuse("dispatches an attempt that was quarantined")
    if state.operator_stop:
        raise refuse("dispatches a job after the operator stopped the episode")
    if event["payload"]["lease"] != attempt.lease:
        raise refuse("dispatches under a lease other than the reserved one")
    attempt.status = "dispatched"
    attempt.job = event["payload"]["job"]


def _reconciliation(state: State, event: Mapping[str, Any], refuse: Any) -> None:
    attempt = _attempt(state, event, refuse)
    if not attempt.in_flight:
        raise refuse("reconciles an attempt that is not in flight")
    payload = event["payload"]
    if payload["lease"] != attempt.lease:
        raise refuse("reconciles under a lease other than the reserved one")
    if attempt.quarantined is not None:
        # The decision to set the work aside stands. Nothing found later undoes it.
        raise refuse("reconciles an attempt that was already quarantined")
    if payload["finding"] == "quarantined":
        if payload["reason"] == "lease_refused" and (
            attempt.status != "reserved" or "job" in payload
        ):
            # The one quarantine that charges no trial says the worker took
            # nothing under the lease. It cannot follow a job under that lease.
            raise refuse("a lease is refused only before any job was dispatched under it")
        attempt.quarantined = payload["reason"]
    if payload["finding"] in ("reattached", "collected"):
        if "job" not in payload:
            raise refuse("reattaches without naming the job")
        attempt.status = "dispatched"
        attempt.job = payload["job"]


def _cancellation(state: State, event: Mapping[str, Any], refuse: Any) -> None:
    attempt = _attempt(state, event, refuse)
    if not attempt.in_flight:
        raise refuse("cancels an attempt that is not in flight")
    attempt.cancelling = event["payload"]["reason"]
    if attempt.cancelling == "operator":
        # The operator stopped the episode, not one job. It stays stopped for
        # every later process, whether or not the signal is still there.
        state.operator_stop = True


def _completion(state: State, event: Mapping[str, Any], refuse: Any) -> None:
    payload = event["payload"]
    name = event["attempt"]
    if "request" in event:
        _reply_completion(state, event, refuse)
        return
    attempt = _attempt(state, event, refuse)
    if not attempt.in_flight:
        raise refuse("completes an attempt that is not in flight")
    status = payload["status"]
    if (status == "quarantined") != (attempt.quarantined is not None):
        # Work that was set aside ends as quarantined and as nothing else, and
        # nothing ends as quarantined without the finding that set it aside.
        raise refuse("a quarantine is completed exactly when it was decided")
    if status == "succeeded":
        if attempt.status != "dispatched" or "report" not in payload or "job" not in payload:
            raise refuse("succeeds without a dispatch and a report")
        if attempt.cancelling is not None:
            raise refuse("succeeds after its cancellation was recorded")
    elif "result" not in payload:
        raise refuse("ends an attempt without a grade and without a result")
    if "job" in payload and payload["job"] != attempt.job:
        raise refuse("completes a job other than the one dispatched for the attempt")
    if "no_retry" in payload and not (
        status == "failed" and payload.get("transient") and attempt.retry_of is None
    ):
        raise refuse("forgoes a retry that was never due")
    if status == "quarantined":
        _quarantine_charge(attempt, event["charge"], refuse)
    attempt.status = status
    attempt.no_retry = payload.get("no_retry")
    attempt.report = payload.get("report")
    attempt.result = payload.get("result")
    attempt.code = payload.get("code")
    attempt.transient = payload.get("transient", False)
    attempt.promoted = payload.get("promoted", False)
    attempt.exit_code = payload.get("exit_code")
    attempt.charge = dict(event["charge"])
    state.reserved = less(state.reserved, attempt.reservation)
    if status != "succeeded" and attempt.origin != "baseline" and not attempt.retryable:
        state.last = {
            "request": attempt.request,
            "attempt": name,
            "result": attempt.result,
        }


def _quarantine_charge(attempt: Attempt, charge: Mapping[str, Any], refuse: Any) -> None:
    """Hold the charge of a quarantine to the reason that was recorded for it.

    A quarantine uses nothing the worker said, so it charges no time and no
    promotion. It charges the trial, because a job may have run, in every
    case but one: a lease the worker refused started nothing. Beside the
    trial it charges the proposal, if the attempt carried one out. A ledger
    that charged otherwise would make a trial appear or disappear on replay.
    """
    trials = 0 if attempt.quarantined == "lease_refused" else 1
    if charge.get("trials") != trials:
        raise refuse(
            f"a quarantine for '{attempt.quarantined}' charges {trials} trial"
            + ("" if trials == 1 else "s")
        )
    if charge.get("proposals", 0) != (1 if attempt.purpose == "variant" else 0):
        raise refuse("a quarantine charges the proposal of a variant and of nothing else")
    if set(charge) - {"trials", "proposals"}:
        raise refuse("a quarantine charges nothing the worker reported")


def _reply_completion(state: State, event: Mapping[str, Any], refuse: Any) -> None:
    """An accepted read, stop or abstention: settled without a worker."""
    opened = _open_request(state, event, refuse)
    pending = opened.pending
    if pending is None or pending["kind"] == "variant":
        raise refuse("completes a reply that is not an accepted read, stop or abstention")
    payload = event["payload"]
    if "result" not in payload:
        raise refuse("a settled reply cites its result")
    key = pending["key"]
    if key in state.operations:
        raise refuse("reuses an idempotency key")
    delivered = payload["status"] == "succeeded"
    if pending["kind"] == "read":
        if delivered != ("content" in payload):
            raise refuse("a read is delivered exactly when it succeeds")
        if delivered:
            state.pending_read = {
                "target": pending["target"],
                "content": payload["content"],
                "truncated": payload.get("truncated", False),
            }
    elif not delivered or "content" in payload:
        raise refuse("only a read can fail or deliver content")
    elif pending["kind"] == "stop":
        state.stop_requested = True
    state.operations[key] = {
        "proposal": pending["proposal"],
        "attempt": event["attempt"],
        "request": opened.request,
    }
    _settle(
        state,
        {"request": opened.request, "attempt": event["attempt"], "result": payload["result"]},
    )


def _baseline(state: State, event: Mapping[str, Any], refuse: Any) -> None:
    attempt = _attempt(state, event, refuse)
    if attempt.origin != "baseline" or not attempt.awaiting_grade:
        raise refuse("is not a finished baseline attempt")
    if state.baseline is not None:
        raise refuse("records a second baseline")
    attempt.graded = True
    attempt.outcome = "baseline"
    attempt.result = event["payload"]["result"]
    state.baseline = attempt.attempt
    state.baseline_eligible = event["payload"]["eligible"]
    if state.baseline_eligible:
        state.incumbent = attempt.attempt


def _observation(state: State, event: Mapping[str, Any], refuse: Any) -> None:
    if state.request is not None:
        raise refuse("opens a request while another is open")
    if state.incumbent is None or event["parent_attempt"] != state.incumbent:
        raise refuse("observes an attempt other than the incumbent")
    if state.in_flight() or state.awaiting_grade() or state.awaiting_retry():
        raise refuse("observes while an attempt is unsettled")
    if state.protocol_lost:
        raise refuse("asks a policy that was lost for the rest of the episode")
    if state.operator_stop:
        raise refuse("asks the policy after the operator stopped the episode")
    if event["payload"].get("reissue_of") != state.reissue:
        raise refuse("misstates the request it asks again")
    state.reissue = None
    state.requests += 1
    state.request = Request(
        request=event["request"],
        parent=event["parent_attempt"],
        role=event["payload"]["role"],
        observation=event["payload"]["observation"],
        sent_at=event["at"],
        # What this request delivers. If it is never answered, the request
        # that replaces it delivers the same.
        read=state.pending_read,
    )
    state.pending_read = None


def _proposal(state: State, event: Mapping[str, Any], refuse: Any) -> None:
    opened = _open_request(state, event, refuse)
    if opened.pending is not None:
        raise refuse("arrives while an accepted proposal is unsettled")
    payload = event["payload"]
    opened.replies += 1
    state.keys.setdefault(event["idempotency_key"], payload["proposal"])
    if "duplicate_of" in payload:
        known = state.operations.get(event["idempotency_key"])
        if known is None or known["proposal"] != payload["proposal"]:
            raise refuse("claims to repeat an operation that was never accepted")
        return
    opened.pending = {
        "kind": payload["kind"],
        "key": event["idempotency_key"],
        "proposal": payload["proposal"],
        "target": payload.get("target"),
    }


def _rejection(state: State, event: Mapping[str, Any], refuse: Any) -> None:
    opened = _open_request(state, event, refuse)
    payload = event["payload"]
    if payload["class"] == "policy":
        if opened.replies == 0:
            raise refuse("rejects a proposal that was never received")
    else:
        if opened.pending is not None:
            raise refuse("rejects a reply after a proposal was accepted")
        opened.replies += 1
    opened.pending = None
    if payload["corrected"]:
        opened.corrections += 1
        return
    if payload["class"] == "infrastructure":
        if payload.get("fatal", False):
            state.protocol_lost = True
        else:
            state.reissue = opened.request
            # The request that replaces this one goes to a process that never
            # saw it. It delivers what this one delivered.
            state.pending_read = opened.read
    _settle(state, {"request": opened.request, "result": payload["result"]})


def _visible_grade(state: State, event: Mapping[str, Any], refuse: Any) -> None:
    attempt = _attempt(state, event, refuse)
    if attempt.origin != "variant" or not attempt.awaiting_grade:
        raise refuse("grades an attempt that is not a finished candidate")
    payload = event["payload"]
    if payload["reference"] != state.incumbent:
        raise refuse("compares with an attempt other than the incumbent")
    if payload["incumbent"] and payload["outcome"] != "improved":
        raise refuse("replaces the incumbent without an improvement")
    attempt.graded = True
    attempt.outcome = payload["outcome"]
    attempt.log_gain = payload["log_gain"]
    attempt.result = payload["result"]
    if payload["incumbent"]:
        state.incumbent = attempt.attempt
    state.last = {"request": attempt.request, "attempt": attempt.attempt, "result": attempt.result}


def _nomination(state: State, event: Mapping[str, Any], refuse: Any) -> None:
    if state.in_flight() is not None:
        raise refuse("nominates while an attempt is in flight")
    if state.awaiting_grade() is not None:
        raise refuse("nominates while a finished attempt awaits its grade")
    if state.request is not None and state.request.pending is not None:
        raise refuse("nominates while an accepted proposal is unsettled")
    nominated = event.get("attempt")
    if nominated != state.incumbent:
        raise refuse("nominates an attempt other than the incumbent")
    if event["payload"]["improved"] != (nominated is not None and nominated != state.baseline):
        raise refuse("misstates whether the nomination improves on the baseline")
    if state.operator_stop and event["payload"]["reason"] != "cancelled":
        # Nothing follows a recorded operator stop but the nomination it leads
        # to. A stop that never reached the ledger, and a job that was stopped
        # on its deadline, are not operator stops and bind nothing here.
        raise refuse("an episode the operator stopped is nominated as cancelled")
    state.request = None
    state.nomination = {"attempt": nominated, **event["payload"]}


def _final_grade(state: State, event: Mapping[str, Any], refuse: Any) -> None:
    """The independent grade of the locked nomination: one in each grading scope."""
    if state.nomination is None:
        raise refuse("grades before the nomination is locked")
    nominated = state.nomination["attempt"]
    if nominated is None:
        raise refuse("grades a campaign that nominated no candidate")
    if event.get("attempt") != nominated:
        raise refuse("grades an attempt other than the nominated one")
    scope = event["payload"]["scope"]
    if scope in state.final_grades:
        raise refuse(f"grades the {scope} scope a second time")
    state.final_grades[scope] = dict(event["payload"])


def _export(state: State, event: Mapping[str, Any], refuse: Any) -> None:
    """A bundle written from this ledger: it carries a graded nomination and earlier events."""
    if not state.final_grades:
        raise refuse("exports before the nomination has a final grade")
    ledger = event["payload"]["ledger"]
    first, last = integral(ledger["first_sequence"]), integral(ledger["last_sequence"])
    if first is None or last is None or not 0 <= first <= last < state.count:
        raise refuse("exports an interval that does not end before it")
    start = GENESIS if first == 0 else state.digests[first - 1]
    if ledger["start_prev"] != start or ledger["head"] != state.digests[last]:
        raise refuse("exports an interval that is not part of this ledger")
    state.exports.append({"sequence": event["sequence"], **event["payload"]})


_HANDLERS = {
    "campaign_frozen": _frozen,
    "preflight": _preflight,
    "reservation": _reservation,
    "dispatch": _dispatch,
    "reconciliation": _reconciliation,
    "cancellation": _cancellation,
    "completion": _completion,
    "baseline": _baseline,
    "observation": _observation,
    "proposal": _proposal,
    "rejection": _rejection,
    "visible_grade": _visible_grade,
    "nomination": _nomination,
    "final_grade": _final_grade,
    "export": _export,
}
_AFTER_NOMINATION = ("preflight", "final_grade", "export", "charge")
