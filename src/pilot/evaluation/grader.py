# SPDX-License-Identifier: Apache-2.0
"""The independent final grade of a locked nomination, at level L0 (plan sections 4 A2, 5, 15).

The controller graded candidates while it searched. This component grades the
one it nominated, after the search has ended, and takes nothing from the
controller's own judgements: not the grade events, not the incumbent chain.
It reads the ledger to learn which attempt was nominated and which was the
baseline, and which stored report each of them ended with. Everything else it
recomputes.

Level L0 means: recomputed from stored reports, nothing rerun. For each scope
the grader

* opens the job report of the nominated attempt and of the baseline in the
  campaign's store, which hands out an object only if it has its digest;
* asks for every artifact the candidate's report names and holds each to the
  digest and the length the report states;
* decides each check of the task from what the report states for it, and
  each cost of the objective from the one measurement that is that cost;
* writes a ``pilot.verdict/v1`` record into the store and appends the
  ``final_grade`` event that cites it.

Nothing is read more favourably than it is:

* A check passes only if the report states it and every statement of it
  passes, and only if every artifact of the candidate is at hand and is the
  object the report names. With one artifact absent or changed, what the
  report says is said of objects the grader could not identify: every check
  is ``missing``, the verdict has no level and makes nothing eligible.
* A check the report does not state is ``missing``. One stated as failed in
  any corner or mode failed; one left undecided anywhere is ``inconclusive``.
* A cost that cannot be recomputed for both attempts is left out of the
  event. It is never written as a guess.
* The level is L0 and is recorded as L0. A task usually asks L1 of its
  required checks, so in the ``final`` scope an L0 verdict makes nothing
  eligible, and no L0 verdict carries a score: the verdict contract gives
  one to a ranked result only, which needs L1.

What L0 cannot establish is what a rerun would: that the checks hold on the
netlist, the parasitics and the layout themselves. It shows that the recorded
reports, read again by another component, say what the search acted on, and
that the objects they describe are the ones kept.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from pilot import __version__
from pilot.canonical import digest_bytes
from pilot.contracts import qualify_verdict
from pilot.controller.clock import stamp
from pilot.controller.grade import cost
from pilot.controller.hold import held
from pilot.controller.state import LedgerError, State, replay
from pilot.controller.store import (
    CampaignStore,
    LedgerConflict,
    ObjectCorrupt,
    ObjectMissing,
    StoreError,
)

LEVEL = "L0"
EVALUATOR = {"name": "pilot-grader", "revision": __version__}

Source = Callable[[str], bytes | None]
"""The bytes of an artifact by its digest, or None: ``Worker.artifact``."""


class GradeError(Exception):
    """The campaign cannot be graded. ``usage`` marks what the caller can put right."""

    def __init__(self, message: str, usage: bool = False) -> None:
        super().__init__(message)
        self.usage = usage


@dataclass(frozen=True)
class Graded:
    """The final grade of one scope, as the ledger holds it."""

    scope: str
    attempt: str
    #: The payload of the ``final_grade`` event.
    payload: dict[str, Any]
    sequence: int
    #: False when the ledger already held the grade and nothing was written.
    appended: bool
    #: What kept a piece of evidence from being used. Empty for a grade found recorded.
    unusable: tuple[str, ...] = ()


def scopes(store: CampaignStore) -> list[str]:
    """The grading scopes the campaign permits, in the order its manifest gives."""
    return list(store.manifest["measurement"]["verification_scope"])


def grade(store: CampaignStore, artifact: Source, scope: str, at: str | None = None) -> Graded:
    """Grade the nomination of ``store`` in ``scope`` and record it, once.

    A scope the ledger already holds a final grade for is returned as it is
    recorded, and nothing is written. ``at`` is the time of the grade, by
    default now.

    One grade or export at a time works on a campaign: the directory is held
    from before the ledger is read until the event is written, and a second
    call is refused at once (``pilot.controller.hold``).
    """
    with held(store.root):
        return _grade(store, artifact, scope, at)


def _grade(store: CampaignStore, artifact: Source, scope: str, at: str | None) -> Graded:
    events = store.events()
    try:
        state = replay(events)
    except LedgerError as exc:
        raise GradeError(f"the ledger cannot be replayed: {exc}") from exc
    if state.nomination is None:
        raise GradeError(
            "the campaign has no nomination yet; a final grade is the grade of a locked nomination",
            usage=True,
        )
    nominated = state.nomination["attempt"]
    if nominated is None:
        raise GradeError("the campaign nominated no candidate; there is nothing to grade", True)
    if scope not in scopes(store):
        raise GradeError(f"the campaign does not permit the grading scope '{scope}'", usage=True)
    if scope in state.final_grades:
        recorded = next(
            event["sequence"]
            for event in events
            if event["kind"] == "final_grade" and event["payload"]["scope"] == scope
        )
        return Graded(scope, nominated, dict(state.final_grades[scope]), recorded, False)

    moment = stamp(datetime.now(UTC)) if at is None else at
    verdict, costs, unusable = _verdict(store, state, artifact, scope, moment)
    issues = qualify_verdict(verdict, store.manifest)
    if issues:
        first = issues[0]
        raise GradeError(
            f"the verdict does not qualify against the campaign and was not recorded: "
            f"{first.code} at {first.pointer or '/'}"
        )
    payload = {
        "verdict": store.put_record(verdict),
        "scope": scope,
        "level": verdict["level"],
        "eligible": verdict["eligible"],
        "costs": costs,
    }
    try:
        sequence = store.append("final_grade", moment, payload, attempt=nominated)["sequence"]
    except LedgerConflict as exc:
        raise GradeError(f"the grade was not recorded: {exc}; run the command again") from exc
    except StoreError as exc:
        raise GradeError(f"the grade could not be recorded: {exc}") from exc
    return Graded(scope, nominated, payload, sequence, True, unusable)


def _verdict(
    store: CampaignStore, state: State, artifact: Source, scope: str, moment: str
) -> tuple[dict[str, Any], list[dict[str, Any]], tuple[str, ...]]:
    """The verdict of the nomination, the costs recomputed for it and what could not be used."""
    nominated = state.nomination["attempt"]
    name, report = _stored(store, state, nominated)
    reference = report if state.baseline == nominated else _stored(store, state, state.baseline)[1]
    if not report["artifacts"]:
        raise GradeError(
            f"the report of attempt {nominated} names no artifact; a verdict names the objects "
            "it grades"
        )
    unusable = tuple(
        problem
        for problem in (_unidentified(item, artifact) for item in report["artifacts"])
        if problem is not None
    )

    task = store.manifest["task"]
    checks = []
    for check in task["checks"]:
        status = "missing" if unusable else _stated(report, check["name"])
        checks.append(
            {
                "name": check["name"],
                "required": check["required"],
                "requested": LEVEL,
                "achieved": None if status == "missing" else LEVEL,
                "status": status,
                "evidence": [name],
            }
        )
    required = [check for check in checks if check["required"]]
    reached = bool(required) and all(check["achieved"] is not None for check in required)
    passed = reached and all(check["status"] == "pass" for check in required)
    # An L0 verdict screens in the development scope. In the final scope it makes a
    # candidate eligible only where the task asks no more than L0 of a required check.
    enough = scope == "development" or all(
        check["min_level"] == LEVEL for check in task["checks"] if check["required"]
    )
    verdict = {
        "schema": "pilot.verdict/v1",
        "campaign": store.campaign,
        "verdict": f"grade-{scope}",
        "manifest": store.manifest_digest,
        "candidate": {
            "run": report["run"],
            "graph": report["graph"],
            "attempt": nominated,
            "artifacts": report["artifacts"],
        },
        "evaluator": dict(EVALUATOR),
        "scope": scope,
        "checks": checks,
        "level": LEVEL if reached else None,
        "exclusions": [],
        "eligible": passed and enough,
        "score": None,
        "graded": moment,
    }
    objective = store.manifest["measurement"]["objective"]
    return verdict, recomputed(objective, reference, report), unusable


def recomputed(
    objective: Mapping[str, Any], reference: Mapping[str, Any], candidate: Mapping[str, Any]
) -> list[dict[str, Any]]:
    """Each cost of the objective that both reports measure, as a final grade states it."""
    out = []
    for wanted in objective["costs"]:
        before, after = cost(reference, wanted), cost(candidate, wanted)
        if before is not None and after is not None:
            out.append({**wanted, "baseline": before, "candidate": after})
    return out


def _stored(store: CampaignStore, state: State, attempt: str) -> tuple[str, dict[str, Any]]:
    """The job report an attempt ended with, by the digest the ledger records for it."""
    name = state.attempts[attempt].report
    if name is None:
        raise GradeError(f"the ledger records no report for attempt {attempt}")
    try:
        return name, store.get_record(name)
    except ObjectMissing:
        reason = "is not in the store"
    except ObjectCorrupt:
        reason = "was changed: the stored bytes do not have its digest"
    raise GradeError(f"the report of attempt {attempt}, {name}, {reason}; nothing was graded")


def _stated(report: Mapping[str, Any], name: str) -> str:
    """What a report says of one check, over every corner and mode it states it for."""
    statuses = {check["status"] for check in report["checks"] if check["name"] == name}
    if not statuses:
        return "missing"
    if "fail" in statuses:
        return "fail"
    return "pass" if statuses == {"pass"} else "inconclusive"


def _unidentified(item: Mapping[str, Any], artifact: Source) -> str | None:
    """Why an artifact a report names cannot be taken for that object. None if it can."""
    content = artifact(item["digest"])
    if content is None:
        return f"{item['role']} {item['digest']}: the worker holds no such file"
    if len(content) != item["bytes"] or digest_bytes(content) != item["digest"]:
        return f"{item['role']} {item['digest']}: the worker's file is not that object"
    return None
