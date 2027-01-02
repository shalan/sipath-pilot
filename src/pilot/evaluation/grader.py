# SPDX-License-Identifier: Apache-2.0
"""The independent final grade of a locked nomination (plan sections 4 A2, 5, 15).

The controller graded candidates while it searched. This component grades the
one it nominated, after the search has ended, and takes nothing from the
controller's own judgements: not the grade events, not the incumbent chain.
It reads the ledger to learn which attempt was nominated and which was the
baseline, and which stored report each of them ended with. Everything else it
recomputes.

There is one final grade per scope, and it is made at one level.

Level L0 means: recomputed from stored reports, nothing rerun. The grader

* opens the job report of the nominated attempt and of the baseline in the
  campaign's store, which hands out an object only if it has its digest;
* asks for every artifact the candidate's report names and holds each to the
  digest and the length the report states;
* decides each check of the task from what the report states for it, and
  each cost of the objective from the one measurement that is that cost;
* writes a ``pilot.verdict/v1`` record into the store and appends the
  ``final_grade`` event that cites it.

Level L1 means: the checks were run again, in processes of their own, on the
candidate's own objects. The grader does all of the above, and then asks the
worker to run the nominated attempt's checks again
(``pilot.workers.base.Regrader``). What the worker hands back is a job report
of the rerun, which the grader stores, and the files the rerun's results rest
on, which it stores too. Then

* a check the rerun decided is read from the rerun's report, is recorded at
  the level the rerun reached, names its engine where the worker knows it,
  and cites the rerun's report and files;
* a check the rerun did not decide is read from the stored report, as at L0,
  and is recorded as achieved at L0. It was asked at L1, so if it is a
  required check the verdict makes nothing eligible;
* the candidate's side of each cost is what the rerun measured. A cost the
  rerun did not measure is left out. The baseline is not run again: its side
  is read from its stored report;
* a score is written only where the verdict contract gives one: the
  candidate is eligible, every required check reached L1 and the level its
  task sets, the task has a tolerance report, and the objective is one cost
  each in the platform's units of energy, time and area.

A worker that cannot run anything again is graded at L0. Asked for L1, the
grader refuses before it writes anything and says why.

Nothing is read more favourably than it is:

* A check passes only if the report states it and every statement of it
  passes, and only if every artifact of the candidate is at hand and is the
  object the report names. With one artifact absent or changed, what the
  report says is said of objects the grader could not identify: every check
  is ``missing``, the verdict has no level and makes nothing eligible. The
  same holds at L1 when the rerun was not a rerun of the candidate's objects,
  for example when it wrote another layout.
* A check the report does not state is ``missing``. One stated as failed in
  any corner or mode failed; one left undecided anywhere is ``inconclusive``.
* A cost that cannot be recomputed for both attempts is left out of the
  event. It is never written as a guess.
* The level recorded is the lowest a required check reached. A task usually
  asks L1 of its required checks, so in the ``final`` scope an L0 verdict
  makes nothing eligible, and no L0 verdict carries a score.

What L0 cannot establish is what a rerun would: that the checks hold on the
netlist, the parasitics and the layout themselves. It shows that the recorded
reports, read again by another component, say what the search acted on, and
that the objects they describe are the ones kept.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from pilot import __version__
from pilot.canonical import digest_bytes
from pilot.contracts import qualify_verdict
from pilot.contracts.registry import written_elsewhere
from pilot.contracts.semantic import log_ratio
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
from pilot.workers.base import LEVELS, Regrade, Regrader, WorkerError, report_problem

LEVEL = "L0"
"""The level of a grade made from the stored reports alone."""
RERUN = "L1"
"""The level of a grade whose checks were run again. No grade above it is made here."""
EVALUATOR = {"name": "pilot-grader", "revision": __version__}
SCORE_UNITS = (("energy", "energy"), ("performance", "time"), ("area", "area"))
"""The terms of a score and the platform unit each is stated in (plan section 15)."""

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
    #: The level that was asked of every check.
    asked: str = LEVEL
    #: Why the grade was not asked at a higher level, where the level was left to the grader.
    note: str | None = None
    #: What a rerun took, as the worker states it. Empty where nothing was rerun.
    resources: Mapping[str, Any] = field(default_factory=dict)


def scopes(store: CampaignStore) -> list[str]:
    """The grading scopes the campaign permits, in the order its manifest gives."""
    return list(store.manifest["measurement"]["verification_scope"])


def grade(
    store: CampaignStore,
    artifact: Source,
    scope: str,
    at: str | None = None,
    level: str | None = None,
    regrader: Regrader | None = None,
) -> Graded:
    """Grade the nomination of ``store`` in ``scope`` and record it, once.

    ``level`` is the level asked of every check: ``L0`` or ``L1``. Left out,
    it is the highest level ``regrader`` can run the nominated attempt's
    checks again at, and ``L0`` where there is none or it cannot. ``regrader``
    is the worker's capability to run checks again, if it has one.

    A scope the ledger already holds a final grade for is returned as it is
    recorded, and nothing is written. ``at`` is the time of the grade, by
    default now.

    One grade or export at a time works on a campaign: the directory is held
    from before the ledger is read until the event is written, and a second
    call is refused at once (``pilot.controller.hold``).
    """
    (done,) = grade_scopes(store, artifact, [scope], at, level, regrader)
    return done


def grade_scopes(
    store: CampaignStore,
    artifact: Source,
    wanted: Sequence[str],
    at: str | None = None,
    level: str | None = None,
    regrader: Regrader | None = None,
    each: Callable[[Graded], None] | None = None,
) -> list[Graded]:
    """Grade the nomination in each scope of ``wanted``, as one command on the campaign.

    The campaign directory is held once, from before the ledger is read for
    the first scope until the event of the last is written, so a second grade
    or export is refused on entry for as long as this one is at work, and not
    only while one scope is written. ``each`` is called with every grade as
    it is made. A scope that cannot be graded ends the call; the scopes
    before it stay graded.
    """
    if level not in (None, LEVEL, RERUN):
        raise GradeError(f"no grade is made at {level}: the levels are {LEVEL} and {RERUN}", True)
    done = []
    with held(store.root):
        for scope in wanted:
            done.append(_grade(store, artifact, scope, at, level, regrader))
            if each is not None:
                each(done[-1])
    return done


def _grade(
    store: CampaignStore,
    artifact: Source,
    scope: str,
    at: str | None,
    level: str | None,
    regrader: Regrader | None,
) -> Graded:
    events = store.events()
    # Before the ledger is replayed and before anything is written, as the engine does.
    elsewhere = written_elsewhere(events)
    if elsewhere is not None:
        raise GradeError(f"{elsewhere}. Nothing was written")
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
        payload = dict(state.final_grades[scope])
        asked = _asked(store, payload["verdict"])
        if level is not None and asked is not None and asked != level:
            raise GradeError(
                f"the {scope} scope already holds its final grade, which was asked at {asked}; "
                "a scope is graded once, and nothing was written",
                usage=True,
            )
        return Graded(scope, nominated, payload, recorded, False, asked=asked or LEVEL)

    name, report = _stored(store, state, nominated)
    asked, note = _level(level, regrader, nominated, report)
    moment = stamp(datetime.now(UTC)) if at is None else at
    verdict, costs, unusable, resources = _verdict(
        store, state, artifact, scope, moment, asked, regrader, name, report
    )
    issues = qualify_verdict(verdict, store.manifest)
    if issues:
        first = issues[0]
        raise GradeError(
            f"the verdict does not qualify against the campaign and was not recorded: "
            f"{first.code} at {first.pointer or '/'}"
        )
    payload = {
        "verdict": _write(scope, "the verdict", store.put_record, verdict),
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
    return Graded(scope, nominated, payload, sequence, True, unusable, asked, note, resources)


def _asked(store: CampaignStore, verdict: str) -> str | None:
    """The level a recorded verdict's checks were asked at. None if it cannot be read."""
    try:
        checks = store.get_record(verdict)["checks"]
        return max((check["requested"] for check in checks), key=LEVELS.index)
    except (StoreError, KeyError, TypeError, ValueError):
        return None


def _level(
    level: str | None, regrader: Regrader | None, attempt: str, report: Mapping[str, Any]
) -> tuple[str, str | None]:
    """The level to ask of every check, and why it is not higher where that was left open.

    Nothing is run to find out. A level that was asked for and cannot be had
    is refused here, before anything is written.
    """
    if level == LEVEL:
        return LEVEL, None
    if regrader is None:
        reason: str | None = "the worker runs no check again"
    else:
        try:
            reason = regrader.regrade_refusal(attempt, report, RERUN)
        except WorkerError as exc:
            reason = str(exc)
    if reason is None:
        return RERUN, None
    if level is None:
        return LEVEL, reason
    raise GradeError(
        f"the nomination cannot be graded at {RERUN}: {reason}. Nothing was written; "
        f"at {LEVEL} it is graded from its stored reports",
        usage=True,
    )


def _verdict(
    store: CampaignStore,
    state: State,
    artifact: Source,
    scope: str,
    moment: str,
    asked: str,
    regrader: Regrader | None,
    name: str,
    report: Mapping[str, Any],
) -> tuple[dict[str, Any], list[dict[str, Any]], tuple[str, ...], Mapping[str, Any]]:
    """The verdict of the nomination, its costs, what could not be used and what a rerun took."""
    nominated = state.nomination["attempt"]
    reference = report if state.baseline == nominated else _stored(store, state, state.baseline)[1]
    if not report["artifacts"]:
        raise GradeError(
            f"the report of attempt {nominated} names no artifact; a verdict names the objects "
            "it grades"
        )
    unusable = tuple(
        problem
        for problem in (_unidentified(item, artifact, scope) for item in report["artifacts"])
        if problem is not None
    )

    # Above L0 the checks are run again, unless the objects to run them on are not at hand.
    again: Regrade | None = None
    rerun: str | None = None
    kept: dict[str, str] = {}
    if asked != LEVEL and not unusable:
        assert regrader is not None
        again = _rerun(regrader, nominated, report, asked)
        rerun = _write(scope, "the report of the rerun", store.put_record, dict(again.report))
        kept = {
            key: _write(scope, "the evidence of the rerun", store.put_bytes, content)
            for key, content in again.objects.items()
        }
        unusable = tuple(again.unusable)

    task = store.manifest["task"]
    rank = LEVELS.index
    checks = []
    for check in task["checks"]:
        evidence, engine = [name], None
        if unusable:
            status, achieved = "missing", None
            evidence += [rerun] if rerun is not None else []
        elif again is not None and _stated(again.report, check["name"]) != "missing":
            assert rerun is not None
            status = _stated(again.report, check["name"])
            achieved = again.levels[check["name"]]
            cited = [kept[key] for key in again.evidence.get(check["name"], ()) if key in kept]
            evidence = list(dict.fromkeys([rerun, *cited]))
            engine = again.engines.get(check["name"])
        else:
            status = _stated(report, check["name"])
            achieved = None if status == "missing" else LEVEL
        entry = {
            "name": check["name"],
            "required": check["required"],
            "requested": asked,
            "achieved": achieved,
            "status": status,
            "evidence": evidence,
        }
        if engine is not None:
            entry["engine"] = engine
        checks.append(entry)
    required = [check for check in checks if check["required"]]
    reached = bool(required) and all(check["achieved"] is not None for check in required)
    lowest = min((check["achieved"] for check in required), key=rank) if reached else None
    passed = reached and all(
        check["status"] == "pass" and rank(check["achieved"]) >= rank(asked) for check in required
    )
    # In the final scope a candidate is eligible only where every required check
    # reached the level its task sets for it. In the development scope a verdict
    # below that level screens.
    minimum = {check["name"]: check["min_level"] for check in task["checks"]}
    enough = reached and all(
        rank(check["achieved"]) >= rank(minimum[check["name"]]) for check in required
    )
    eligible = passed and (scope == "development" or enough)

    objective = store.manifest["measurement"]["objective"]
    if asked == LEVEL:
        costs = recomputed(objective, reference, report)
    elif again is not None and not unusable:
        costs = recomputed(objective, reference, again.report)
    else:
        costs = []  # nothing was measured again, and nothing else is a cost of this grade
    ranked = eligible and enough and lowest is not None and rank(lowest) >= rank(RERUN)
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
        "level": lowest,
        "exclusions": [],
        "eligible": eligible,
        "score": scored(store.manifest, costs) if ranked else None,
        "graded": moment,
    }
    return verdict, costs, unusable, again.resources if again is not None else {}


def _rerun(regrader: Regrader, attempt: str, report: Mapping[str, Any], level: str) -> Regrade:
    """Have the worker run the attempt's checks again, and hold what it hands back to its form."""
    try:
        again = regrader.regrade(attempt, report, level)
    except WorkerError as exc:
        raise GradeError(
            f"the checks of attempt {attempt} could not be run again, and nothing was "
            f"recorded: {exc}"
        ) from exc
    problem = report_problem(again.report)
    if problem is None:
        stated = {check["name"] for check in again.report["checks"]}
        bad = [
            name
            for name in stated
            if again.levels.get(name) not in LEVELS
            or LEVELS.index(again.levels[name]) > LEVELS.index(level)
        ]
        if bad:
            problem = f"states no level, or one above {level}, for {sorted(bad)}"
    if problem is not None:
        raise GradeError(
            f"what the worker handed back for the rerun of attempt {attempt} {problem}; "
            "nothing was recorded"
        )
    return again


def scored(manifest: Mapping[str, Any], costs: list[dict[str, Any]]) -> dict[str, Any] | None:
    """The score of a ranked verdict, or None where its costs are not the three a score has.

    A score has one term each for energy, performance and area (plan section
    15). It is written where the objective has exactly three costs, all three
    were recomputed, and one of them is stated in each of the platform's
    units of energy, time and area. Any other objective has no score.
    """
    if manifest["task"]["tolerance_report"] is None:
        return None
    if len(costs) != 3 or len(manifest["measurement"]["objective"]["costs"]) != 3:
        return None
    units = manifest["platform"]["units"]
    score: dict[str, Any] = {}
    total = 0.0
    for term, unit in SCORE_UNITS:
        found = [cost for cost in costs if cost["unit"] == units[unit]]
        if len(found) != 1 or not (found[0]["baseline"] > 0 and found[0]["candidate"] > 0):
            return None
        ratio = log_ratio(found[0]["baseline"], found[0]["candidate"])
        total += ratio
        score[term] = {
            "baseline": found[0]["baseline"],
            "candidate": found[0]["candidate"],
            "unit": found[0]["unit"],
            "log_ratio": ratio,
        }
    try:
        gain = math.exp(total / 3)
    except OverflowError:
        return None
    if gain <= 0.0 or math.isinf(gain):
        return None
    return {**score, "log_gain": total / 3, "gain": gain}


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


def _write(scope: str, what: str, put: Callable[[Any], str], content: Any) -> str:
    """Write one object of a grade into the campaign's store, or say which could not be."""
    try:
        return put(content)
    except (OSError, StoreError) as exc:
        reason = exc.strerror if isinstance(exc, OSError) and exc.strerror else str(exc)
        raise GradeError(
            f"{what} of the {scope} scope could not be written to the campaign's store "
            f"({reason}); the scope is not graded, and the command can be run again"
        ) from exc


def _unidentified(item: Mapping[str, Any], artifact: Source, scope: str) -> str | None:
    """Why an artifact a report names cannot be taken for that object. None if it can.

    An artifact the worker does not hold is one thing: the grade says so, and
    is recorded. One the worker could not read just now is another: nothing
    is known of it, the next read may give it, and a grade made now would
    stand for good. So that is a failure of the command, and the scope stays
    ungraded.
    """
    try:
        content = artifact(item["digest"])
    except (WorkerError, OSError) as exc:
        raise GradeError(
            f"the {item['role']} artifact of the nomination could not be read, which says "
            f"nothing of whether it is kept: {exc}. The {scope} scope is not graded; run the "
            "command again"
        ) from exc
    if content is None:
        return f"{item['role']} {item['digest']}: the worker holds no such file"
    if len(content) != item["bytes"] or digest_bytes(content) != item["digest"]:
        return f"{item['role']} {item['digest']}: the worker's file is not that object"
    return None
