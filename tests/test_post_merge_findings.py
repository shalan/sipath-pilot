# SPDX-License-Identifier: Apache-2.0
"""Regression tests for the findings of the post-merge retest of PR A1 and PR A2.

One section per issue, numbered as the issue is. Each pins the behaviour the
merged commit (0768c87) got wrong, with the reproduction of the issue as its
first case, and where the finding is about a restart, at the interruption it
names.
"""

from __future__ import annotations

import itertools
import json
import math
import subprocess
import sys

import pytest

from conftest import ROOT
from pilot.contracts import check_record, qualify_verdict
from pilot.controller.grade import failed_checks, qualifies, unmeasured
from pilot.controller.state import LedgerError, replay
from pilot.workers.base import JobStatus, LeaseConflict, exit_kind, identity_problem
from pilot.workers.sim import SimWorker
from support.harness import check_invariants, variant
from test_engine_review_findings import (
    READ,
    SHORT_STEP,
    STOP,
    campaign,
    completion_of,
    interrupted,
    result_of,
    sim,
    started,
)
from test_recovery import crash, resume

VALID = ROOT / "schemas" / "examples" / "valid"


def load(name: str) -> dict:
    return json.loads((VALID / f"{name}.json").read_text(encoding="utf-8"))


def found(record: dict) -> set[tuple[str, str]]:
    return {(issue.code, issue.pointer) for issue in check_record(record)}


# == 16 == a recorded quarantine is final across restarts ===================================

TWO_TRIALS = {"task/budgets/max_trials": 2}


def quarantining(where: str) -> dict:
    fault = {"attempt": "var.1", "kind": "wrong_identity", "where": where}
    return {"settings": sim(fault, duration_polls=3), **TWO_TRIALS}


def until_the_job_runs(path, where: str):
    """A campaign whose controller died once the job of ``var.1`` was dispatched."""
    run = interrupted(path, "dispatch", 1, "after", **quarantining(where))
    run.cancel = where == "cancel"
    run.worker = run.new_worker()
    return run


def uninterrupted(path, where: str):
    """The campaign in which the quarantine and its completion were written together."""
    if where in ("submit", "poll"):
        run = campaign(path, **quarantining(where))
        run.run()
    else:
        run = until_the_job_runs(path, where)
        run.run()
    return run


def paused(path, where: str):
    """The same campaign, its controller dead right after it recorded the quarantine."""
    if where in ("submit", "poll"):
        run = interrupted(path, "reconciliation", 0, "after", **quarantining(where))
    else:
        run = until_the_job_runs(path, where)
        # lookup: preflight, then the finding. cancel: preflight, the job found
        # running, the stop requested, then the finding in the answer to it.
        offset = 1 if where == "lookup" else 3
        assert crash(run, run.state().count + offset, "after") == "reconciliation"
    assert run.events()[-1]["payload"]["finding"] == "quarantined"
    return run


@pytest.mark.parametrize("where", ["submit", "poll", "lookup", "cancel"])
def test_16_a_quarantine_interrupted_before_its_completion_stays_a_quarantine(tmp_path, where):
    """The decision is in the ledger. A later, well-formed answer must not undo it."""
    control = uninterrupted(tmp_path / "control", where)
    run = paused(tmp_path / "paused", where)
    pending = run.state().attempts["var.1"]
    assert pending.quarantined is not None
    assert pending.in_flight, "the quarantine was decided and not yet completed"

    # The next process sees a worker that answers correctly, and no stop signal.
    run.sim = {**run.sim, "faults": []}
    run.cancel = False
    state = resume(run)

    findings = [e["payload"]["finding"] for e in run.of("reconciliation")]
    assert findings.count("quarantined") == 1, "the decision is recorded exactly once"
    assert findings[-1] == "quarantined", "and nothing was reconciled after it"
    assert len([e for e in run.of("completion") if e.get("attempt") == "var.1"]) == 1
    completion = completion_of(run, "var.1")
    assert completion["payload"]["status"] == "quarantined"
    assert completion["charge"]["trials"] == 1
    result = result_of(run, "var.1")
    assert result["outcome"] == "infrastructure_error"
    assert result["execution"] == {"status": "quarantined", "exit_code": None}
    assert result["measurements"] == []
    assert not run.of("visible_grade"), "quarantined work is never graded"
    assert not [e for e in run.of("reservation") if e["payload"].get("retry_of") == "var.1"]
    assert state.nomination == control.state().nomination
    assert state.nomination["attempt"] == "base.0"
    assert state.charged["trials"] == control.state().charged["trials"] == 2
    check_invariants(run)


def test_16_the_reproduction_of_the_issue(tmp_path):
    options = quarantining("submit")
    control = campaign(tmp_path / "control", **options).run()
    run = interrupted(tmp_path / "paused", "reconciliation", 0, "after", **options)
    assert run.of("reconciliation")[0]["payload"]["finding"] == "quarantined"
    state = resume(run)
    assert state.nomination == control.nomination
    assert [e["payload"]["finding"] for e in run.of("reconciliation")] == ["quarantined"]
    assert result_of(run, "var.1")["outcome"] == "infrastructure_error"
    # The worker was not asked again about work that was already set aside.
    assert state.charged["trials"] == 2


def test_16_replay_refuses_a_ledger_that_revives_quarantined_work(tmp_path):
    run = interrupted(tmp_path, "reconciliation", 0, "after", **quarantining("submit"))
    events = run.events()
    quarantine = events[-1]
    assert quarantine["payload"]["finding"] == "quarantined"

    def after(kind: str, payload: dict, **members) -> list[dict]:
        event = {**quarantine, "sequence": len(events), "kind": kind, "payload": payload, **members}
        return [*events, event]

    lease = quarantine["payload"]["lease"]
    with pytest.raises(LedgerError, match="already quarantined"):
        replay(after("reconciliation", {"finding": "reattached", "lease": lease, "job": "job-1"}))
    with pytest.raises(LedgerError, match="was quarantined"):
        replay(after("dispatch", {"lease": lease, "job": "job-1"}))
    with pytest.raises(LedgerError, match="exactly when it was decided"):
        replay(
            after(
                "completion",
                {"status": "succeeded", "job": "job-1", "report": "sha256:" + "0" * 64},
                charge={"trials": 1},
            )
        )


class Refusing(SimWorker):
    """A worker that holds the lease of ``var.1`` for other work."""

    def submit(self, lease, spec):
        if spec.attempt == "var.1":
            raise LeaseConflict(lease)
        return super().submit(lease, spec)


def refused(tmp_path):
    run = campaign(tmp_path, **TWO_TRIALS)
    run.worker = Refusing(run.root / "worker", run.record, run.sim)
    return run


def test_16_a_refused_lease_started_nothing_and_says_so_after_a_restart(tmp_path):
    """The one quarantine that charges no trial keeps charging none when completed later."""
    control = refused(tmp_path / "control")
    control.run()
    assert [e["payload"].get("reason") for e in control.of("reconciliation")] == ["lease_refused"]
    assert completion_of(control, "var.1")["charge"]["trials"] == 0
    assert result_of(control, "var.1")["execution"]["status"] == "quarantined"
    assert started(control) == ["base.0"]

    run = refused(tmp_path / "paused")
    assert crash(run, control.kinds().index("reconciliation"), "after") == "reconciliation"
    # The next process has a worker that would accept the submission. It is not asked.
    resume(run)
    assert completion_of(run, "var.1")["charge"]["trials"] == 0
    assert result_of(run, "var.1")["execution"]["status"] == "quarantined"
    assert "var.1" not in started(run)
    assert [e["payload"].get("reason") for e in run.of("reconciliation")] == ["lease_refused"]
    check_invariants(run)


# == 17 == an operator stop holds for the whole episode =====================================


def stopped_then_restarted(tmp_path, at: int):
    """A campaign whose operator stop reached the ledger, restarted without the signal."""
    run = interrupted(tmp_path, "reservation", 1, "after")
    run.cancel = True
    run.worker = run.new_worker()
    kind = crash(run, run.state().count + at, "after")
    run.cancel = False  # the signal is gone; the record of it is not
    return run, kind


def test_17_a_recorded_stop_starts_nothing_after_a_restart_without_the_signal(tmp_path):
    run, kind = stopped_then_restarted(tmp_path, 2)
    assert kind == "cancellation"
    assert run.state().operator_stop
    state = resume(run)
    assert started(run) == ["base.0"], "the baseline is the only job that ever ran"
    assert [e["attempt"] for e in run.of("dispatch")] == ["base.0"]
    assert state.charged["trials"] == 1
    assert state.nomination == {"attempt": "base.0", "reason": "cancelled", "improved": False}
    assert len(run.of("observation")) == 1, "the policy was not asked again"
    check_invariants(run)


def test_17_a_stop_interrupted_after_its_completion_still_ends_the_episode(tmp_path):
    run, kind = stopped_then_restarted(tmp_path, 3)
    assert kind == "completion"
    assert result_of(run, "var.1")["outcome"] == "cancelled"
    state = resume(run)
    assert started(run) == ["base.0"]
    assert state.nomination == {"attempt": "base.0", "reason": "cancelled", "improved": False}
    assert len(run.of("observation")) == 1
    check_invariants(run)


def test_17_a_job_stopped_by_the_operator_ends_the_episode_after_a_restart(tmp_path):
    """The stop of a running job is the same stop: nothing follows it but the nomination."""
    settings = sim({"attempt": "var.1", "kind": "hang"})
    run = interrupted(tmp_path, "dispatch", 1, "after", settings=settings)
    run.cancel = True
    run.worker = run.new_worker()
    assert crash(run, run.state().count + 2, "after") == "cancellation"
    assert run.of("cancellation")[0]["payload"]["reason"] == "operator"
    run.cancel = False
    state = resume(run)
    assert started(run) == ["base.0", "var.1"]
    assert result_of(run, "var.1")["outcome"] == "cancelled"
    assert state.nomination == {"attempt": "base.0", "reason": "cancelled", "improved": False}
    assert len(run.of("observation")) == 1
    check_invariants(run)


def test_17_a_signal_that_never_reached_the_ledger_stops_nothing(tmp_path):
    """Only a recorded stop is part of the campaign. One that was never written is not."""
    run = interrupted(tmp_path, "reservation", 1, "after")
    run.cancel = True
    run.worker = run.new_worker()
    assert crash(run, run.state().count + 1, "after") == "reconciliation"
    assert not run.state().operator_stop
    run.cancel = False
    state = resume(run)
    assert state.nomination["reason"] == "stopped"
    assert state.nomination["attempt"] == "var.1"


def test_17_a_step_deadline_is_not_an_operator_stop(tmp_path):
    settings = sim({"attempt": "var.1", "kind": "hang"})
    run = campaign(tmp_path, settings=settings, **SHORT_STEP)
    state = run.run()
    assert [e["payload"]["reason"] for e in run.of("cancellation")] == ["deadline"]
    assert not state.operator_stop
    assert result_of(run, "var.1")["outcome"] == "timed_out"
    # The episode went on: the policy was asked again and stopped it itself.
    assert len(run.of("observation")) == 2
    assert state.nomination["reason"] == "stopped"


def test_17_replay_refuses_work_after_a_recorded_operator_stop(tmp_path):
    run, _ = stopped_then_restarted(tmp_path, 3)
    events = run.events()
    reservation = next(e for e in events if e["kind"] == "reservation" and e["attempt"] == "var.1")
    again = {**reservation, "sequence": len(events), "attempt": "var.2"}
    with pytest.raises(LedgerError, match="after the operator stopped"):
        replay([*events, again])
    observation = next(e for e in events if e["kind"] == "observation")
    asked = {**observation, "sequence": len(events), "request": "req-0002"}
    with pytest.raises(LedgerError, match="after the operator stopped"):
        replay([*events, asked])


def test_17_a_ledger_of_another_revision_is_refused_for_its_revision(tmp_path, monkeypatch):
    """The rules above bind ledgers of this revision. An older one is refused as older.

    Replay holds a ledger to this build's rules, so the revision is compared
    first. Otherwise a campaign written before a rule existed would be
    reported as breaking it, and never as what it is.
    """
    from pilot.controller import engine

    run = campaign(tmp_path)
    run.run()
    other = {"revision": 4, "digest": "sha256:" + "4" * 64}
    monkeypatch.setattr(engine, "contract_identity", lambda: other)

    def never(events):
        raise AssertionError("the ledger was replayed before its revision was compared")

    monkeypatch.setattr(engine, "replay", never)
    with pytest.raises(engine.EngineError, match="written under contract revision"):
        run.run()


# == 18 == an exit status that is reported is evidence ======================================


@pytest.mark.parametrize(
    ("code", "kind"),
    [
        (None, "absent"),
        (0, "clean"),
        (1, "error"),
        (255, "error"),
        (-9, "signal"),
        (-64, "signal"),
        (-65, "malformed"),
        (256, "malformed"),
        (True, "malformed"),
        (0.0, "malformed"),
        ("0", "malformed"),
    ],
)
def test_18_an_exit_status_is_classified_before_it_is_normalised(code, kind):
    assert exit_kind(code) == kind
    status = JobStatus(
        job="job-1", lease="lease-1", spec="sha256:" + "a" * 64, state="succeeded", exit_code=code
    )
    problem = identity_problem(status, "lease-1", "sha256:" + "a" * 64, "job-1")
    assert problem == ("malformed_status" if kind == "malformed" else None)


@pytest.mark.parametrize(
    ("code", "execution", "wins"),
    [
        (None, {"status": "succeeded", "exit_code": None}, True),
        (0, {"status": "succeeded", "exit_code": 0}, True),
        (1, {"status": "failed", "exit_code": 1}, False),
        (-9, {"status": "failed", "exit_code": None}, False),
        (256, {"status": "quarantined", "exit_code": None}, False),
    ],
)
def test_18_a_success_with_a_bad_exit_status_is_not_graded(tmp_path, code, execution, wins):
    settings = sim({"kind": "bad_exit", "attempt": "var.1", "exit_code": code})
    run = campaign(tmp_path, settings=settings)
    state = run.run()
    result = result_of(run, "var.1")
    assert result["execution"] == execution
    assert (state.nomination["attempt"] == "var.1") is wins
    if wins:
        assert result["outcome"] == "improved"
    else:
        assert result["outcome"] == "infrastructure_error"
        assert not run.of("visible_grade"), "a bad exit never reaches visible grading"
        if code == 256:
            assert [e["payload"]["reason"] for e in run.of("reconciliation")] == [
                "malformed_status"
            ]
    check_invariants(run)


@pytest.mark.parametrize("code", [256, -65, "1", 1.5])
def test_18_the_exit_status_of_a_job_that_did_not_succeed_decides_nothing(tmp_path, code):
    """A failed job is a failed job. What it says its exit status was does not set it aside."""
    for state in ("failed", "cancelled", "running"):
        status = JobStatus(
            job="job-1", lease="lease-1", spec="sha256:" + "a" * 64, state=state, exit_code=code
        )
        assert identity_problem(status, "lease-1", "sha256:" + "a" * 64, "job-1") is None
    fault = {"kind": "fail", "attempt": "var.1", "transient": True, "exit_code": code}
    run = campaign(tmp_path, settings=sim(fault))
    state = run.run()
    assert not run.of("reconciliation"), "nothing was quarantined"
    result = result_of(run, "var.1")
    assert result["execution"] == {"status": "failed", "exit_code": None}
    assert result["rejection_code"] == "infrastructure.tool_error"
    retries = [e for e in run.of("reservation") if e["payload"].get("retry_of") == "var.1"]
    assert len(retries) == 1, "the transient failure got its one retry"
    assert state.nomination is not None
    check_invariants(run)


@pytest.mark.parametrize("code", [-9, 256])
def test_18_a_bad_exit_stays_ungraded_after_a_restart(tmp_path, code):
    settings = sim({"kind": "bad_exit", "attempt": "var.1", "exit_code": code})
    run = interrupted(tmp_path, "dispatch", 1, "after", settings=settings)
    state = resume(run)
    assert result_of(run, "var.1")["outcome"] == "infrastructure_error"
    assert not [e for e in run.of("visible_grade") if e["attempt"] == "var.1"]
    assert not [e for e in run.of("reservation") if e["payload"].get("retry_of") == "var.1"]
    # The restarted policy proposed again, and that job is another attempt.
    assert state.nomination["attempt"] != "var.1"
    check_invariants(run)


# == 19 == one metric missing in two conditions is one blocker ===============================

TWO_MODES = [dict(metric="energy_per_op", unit="pJ", mode=mode) for mode in ("func", "scan")]
IN_TWO_MODES = {
    "task/constraints/modes": ["func", "scan"],
    "measurement/objective/costs": TWO_MODES,
}


def test_19_blockers_are_named_once(tmp_path):
    record = campaign(tmp_path, **IN_TWO_MODES).record
    objective, task = record["measurement"]["objective"], record["task"]
    report = {"checks": [], "measurements": []}
    assert unmeasured(objective, report) == ("energy_per_op",)
    blockers = qualifies(task, objective, report)
    assert len(blockers) == len(set(blockers))
    assert blockers.count("objective.energy_per_op") == 1
    doubled = {**task, "checks": [*task["checks"], *task["checks"]]}
    assert len(failed_checks(doubled, report)) == len(set(failed_checks(doubled, report)))


def test_19_a_check_and_a_missing_metric_of_one_name_are_one_blocker(tmp_path):
    """Found in the author's review of the fix: the two lists were each unique, their sum not."""
    record = campaign(tmp_path / "probe").record
    named = {"name": "objective.effective_period", "required": True}
    checks = [*record["task"]["checks"], {**record["task"]["checks"][0], **named}]
    empty = {"measurements": [], "checks": []}
    settings = sim({"attempt": "var.1", "kind": "patch_report", "patch": empty})
    run = campaign(tmp_path / "run", settings=settings, **{"task/checks": checks})
    assert check_record(run.record) == []
    blockers = qualifies(run.record["task"], run.record["measurement"]["objective"], empty)
    assert blockers.count("objective.effective_period") == 1
    assert len(blockers) == len(set(blockers))
    state = run.run()
    grade = next(e for e in run.of("visible_grade") if e["attempt"] == "var.1")["payload"]
    assert grade["outcome"] == "check_failed"
    assert grade["failed_checks"].count("objective.effective_period") == 1
    assert resume(run).nomination == state.nomination
    check_invariants(run)


def test_19_a_metric_whose_blocker_could_not_be_named_is_refused_at_validation(tmp_path):
    """``objective.<metric>`` is an identifier. A metric too long for that never gets to run."""
    for length, accepted in ((118, True), (119, False)):
        record = campaign(tmp_path / str(length)).record
        name = "m" * length
        record["measurement"]["objective"]["costs"][1]["metric"] = name
        record["measurement"]["resolution"][name] = 0.01
        codes = {(issue.code, issue.pointer) for issue in check_record(record)}
        wanted = ("semantic.cost_name_too_long", "/measurement/objective/costs/1/metric")
        assert (wanted not in codes) is accepted
        assert (codes == set()) is accepted


def test_19_a_baseline_without_either_condition_is_unqualified_and_the_campaign_ends(tmp_path):
    run = campaign(tmp_path, **IN_TWO_MODES)
    assert check_record(run.record) == []
    state = run.run()
    assert state.nomination == {
        "attempt": None,
        "reason": "unqualified_baseline",
        "improved": False,
    }
    baseline = run.of("baseline")[0]["payload"]
    assert baseline["eligible"] is False
    assert baseline["failed_checks"].count("objective.energy_per_op") == 1
    assert result_of(run, "base.0")["outcome"] == "check_failed"
    jobs = len(run.jobs())
    assert resume(run).nomination == state.nomination
    assert len(run.jobs()) == jobs, "reopening dispatched nothing again"
    check_invariants(run)


def test_19_a_variant_missing_both_conditions_gets_a_failed_grade(tmp_path):
    both = [
        {"name": "energy_per_op", "value": 4.0, "unit": "pJ", "mode": mode}
        for mode in ("func", "scan")
    ]
    settings = sim(
        {"attempt": "base.0", "kind": "patch_report", "patch": {"measurements": both}},
        {"attempt": "var.1", "kind": "patch_report", "patch": {"measurements": []}},
    )
    run = campaign(tmp_path, settings=settings, **IN_TWO_MODES)
    state = run.run()
    assert run.of("baseline")[0]["payload"]["eligible"] is True
    grade = run.of("visible_grade")[0]["payload"]
    assert grade["outcome"] == "check_failed"
    assert grade["failed_checks"].count("objective.energy_per_op") == 1
    assert state.nomination["attempt"] == "base.0"
    jobs = len(run.jobs())
    assert resume(run).nomination == state.nomination
    assert len(run.jobs()) == jobs
    check_invariants(run)


# == 20 == a failed job settles, whatever code the worker gave ================================


@pytest.mark.parametrize("attempt", ["base.0", "var.1"])
@pytest.mark.parametrize(
    ("code", "outcome", "recorded", "status"),
    [
        (
            "infrastructure.tool_error",
            "infrastructure_error",
            "infrastructure.tool_error",
            "failed",
        ),
        (
            "infrastructure.worker_lost",
            "infrastructure_error",
            "infrastructure.worker_lost",
            "lost",
        ),
        ("infrastructure.step_timeout", "timed_out", "infrastructure.step_timeout", "timed_out"),
        ("infrastructure.other", "infrastructure_error", "infrastructure.tool_error", "failed"),
        ("engineering.check_failed", "infrastructure_error", "infrastructure.tool_error", "failed"),
        ("not a code", "infrastructure_error", "infrastructure.tool_error", "failed"),
        (None, "infrastructure_error", "infrastructure.tool_error", "failed"),
    ],
)
def test_20_a_failed_job_settles_under_a_code_a_result_can_state(
    tmp_path, attempt, code, outcome, recorded, status
):
    run = campaign(tmp_path, settings=sim({"kind": "fail", "attempt": attempt, "code": code}))
    state = run.run()
    result = result_of(run, attempt)
    assert (result["outcome"], result["rejection_code"]) == (outcome, recorded)
    assert result["execution"]["status"] == status
    assert check_record(result) == []
    assert completion_of(run, attempt)["charge"]["trials"] == 1
    assert state.nomination is not None
    # Reopening a settled campaign changes nothing, however often.
    events, jobs = len(run.events()), len(run.jobs())
    for _ in range(2):
        assert resume(run).nomination == state.nomination
    assert (len(run.events()), len(run.jobs())) == (events, jobs)
    check_invariants(run)


def test_20_an_unknown_code_keeps_what_the_worker_said_about_a_retry(tmp_path):
    fault = {"kind": "fail", "attempt": "var.1", "code": "infrastructure.other", "transient": True}
    run = campaign(tmp_path, settings=sim(fault))
    state = run.run()
    retries = [e for e in run.of("reservation") if e["payload"].get("retry_of") == "var.1"]
    assert len(retries) == 1, "a transient failure is retried once, whatever its code"
    for result in run.results():
        assert check_record(result) == []
    assert result_of(run, "var.1")["rejection_code"] == "infrastructure.tool_error"
    assert state.nomination is not None
    assert resume(run).nomination == state.nomination
    check_invariants(run)


def test_20_a_worker_side_timeout_is_not_retried(tmp_path):
    settings = sim(
        {
            "kind": "fail",
            "attempt": "var.1",
            "code": "infrastructure.step_timeout",
            "transient": True,
        }
    )
    run = campaign(tmp_path, settings=settings)
    run.run()
    assert not [e for e in run.of("reservation") if e["payload"].get("retry_of")]
    assert completion_of(run, "var.1")["payload"]["status"] == "timed_out"


# == 21 == a request that replaces an unanswered one delivers the same read ===================

READ_THEN_VARIANT = [READ, variant(0.6), STOP]


def reads_of(run) -> list[tuple[str, str | None, dict | None]]:
    return [
        (event["request"], event["payload"].get("reissue_of"), observation.get("read"))
        for observation, event in zip(run.observations(), run.of("observation"), strict=True)
    ]


class Counting(SimWorker):
    """A worker that counts how often a report is fetched from it."""

    fetched = 0

    def read(self, attempt, target):
        type(self).fetched += 1
        return super().read(attempt, target)


def test_21_the_replacement_of_an_unanswered_request_carries_its_read(tmp_path):
    run = interrupted(tmp_path, "observation", 1, "after", steps=[READ, STOP, STOP])
    Counting.fetched = 0
    run.worker = Counting(run.root / "worker", run.record, run.sim)
    assert crash(run, run.state().count + 2, "after") == "observation"
    assert Counting.fetched == 0, "the stored text is delivered; the report is not fetched again"
    first, unanswered, replacement = reads_of(run)
    assert first[2] is None
    assert unanswered[2] == {
        "target": READ["target"],
        "content": f"simulated report {READ['target']} for base.0\n",
        "truncated": False,
    }
    assert replacement[1] == unanswered[0], "the replacement names the request it replaces"
    assert replacement[0] != unanswered[0], "under an identifier of its own"
    assert replacement[2] == unanswered[2], "the same target, text and truncation flag"
    old, new = run.observations()[1:]
    assert new["deadline"] > old["deadline"], "with a deadline of its own"
    assert new["remaining"]["turns"] == old["remaining"]["turns"] - 1, "and the budget as it is"
    assert new["last"]["outcome"] == "infrastructure_error"
    assert run.of("rejection")[0]["charge"] == {"turns": 1}, "the lost turn is still charged"
    resume(run)
    check_invariants(run)


def test_21_an_unrelated_later_request_does_not_repeat_the_read(tmp_path):
    run = interrupted(tmp_path, "observation", 1, "after", steps=READ_THEN_VARIANT)
    resume(run)
    rows = reads_of(run)
    # The restarted policy starts its script again: it reads, then proposes a
    # variant. The request after the variant's grade answers no read.
    kinds = [e["payload"]["kind"] for e in run.of("proposal")]
    after_variant = kinds.index("variant") + 1 + 1  # one request was never answered
    assert rows[after_variant][2] is None
    assert rows[after_variant][1] is None
    check_invariants(run)


def test_21_the_read_survives_repeated_interruptions(tmp_path):
    run = interrupted(tmp_path, "observation", 1, "after", steps=READ_THEN_VARIANT)
    # Die again right after the replacement was asked, and once more after the next.
    for _ in range(2):
        run.worker = run.new_worker()
        assert crash(run, run.state().count + 2, "after") == "observation"
    resume(run)
    rows = reads_of(run)
    assert rows[1][2] is not None
    for earlier, later in itertools.pairwise(rows[1:5]):
        assert later[1] == earlier[0]
        assert later[2] == rows[1][2]
    check_invariants(run)


def test_21_the_read_is_kept_with_the_request_that_delivers_it(tmp_path):
    run = interrupted(tmp_path, "observation", 1, "after", steps=READ_THEN_VARIANT)
    state = run.state()
    assert state.request is not None
    assert state.request.read is not None
    assert state.request.read["target"] == READ["target"]
    assert state.pending_read is None, "it is delivered once; the open request remembers it"


# == 22 == a dispatched proposal names its key ===============================================


def test_22_the_reproduction_of_the_issue():
    step = load("result-step-timeout")
    step.pop("idempotency_key")
    assert found(step) == {("required", "")}
    never_answered = load("result-policy-timeout")
    assert "idempotency_key" not in never_answered
    assert check_record(never_answered) == []


@pytest.mark.parametrize(
    ("status", "outcome", "code"),
    [
        ("timed_out", "timed_out", "infrastructure.step_timeout"),
        ("cancelled", "cancelled", None),
        ("failed", "infrastructure_error", "infrastructure.tool_error"),
        ("lost", "infrastructure_error", "infrastructure.worker_lost"),
        ("quarantined", "infrastructure_error", "infrastructure.worker_lost"),
    ],
)
def test_22_every_dispatched_proposal_needs_its_key(status, outcome, code):
    result = load("result-step-timeout")
    result.update(outcome=outcome, execution={"status": status, "exit_code": None})
    if code is None:
        result.pop("rejection_code", None)
        result.pop("rejection_class", None)
    else:
        result.update(rejection_code=code, rejection_class="infrastructure")
    assert check_record(result) == [], "with its key the record is valid"
    result.pop("idempotency_key")
    assert found(result) == {("required", "")}


def test_22_what_never_carried_out_a_proposal_stays_keyless():
    assert check_record(load("result-baseline")) == []
    assert "idempotency_key" not in load("result-baseline")
    assert check_record(load("result-rejected-format")) == []
    assert "idempotency_key" not in load("result-rejected-format")
    # A baseline job that failed is dispatched and is no proposal.
    failed = load("result-baseline")
    failed.update(
        outcome="infrastructure_error",
        rejection_class="infrastructure",
        rejection_code="infrastructure.tool_error",
        execution={"status": "failed", "exit_code": 1},
        measurements=[],
        artifacts=[],
    )
    assert check_record(failed) == []


def test_22_the_engine_writes_the_key_on_every_dispatched_proposal(tmp_path):
    for index, fault in enumerate(
        (
            {"kind": "fail", "attempt": "var.1", "code": "infrastructure.tool_error"},
            {"kind": "fail", "attempt": "var.1", "code": "infrastructure.step_timeout"},
            {"kind": "wrong_identity", "attempt": "var.1", "where": "poll"},
        )
    ):
        run = campaign(tmp_path / str(index), settings=sim(fault))
        run.run()
        result = result_of(run, "var.1")
        assert result["execution"]["status"] != "not_dispatched"
        assert result["idempotency_key"]


# == 23 == a gain is compared at its own scale ===============================================


def scored(baseline: float, candidate: float, gain: float) -> dict:
    verdict = load("verdict-ranked-l1")
    ratio = math.log(baseline) - math.log(candidate)
    for term in ("energy", "performance", "area"):
        verdict["score"][term].update(baseline=baseline, candidate=candidate, log_ratio=ratio)
    verdict["score"].update(log_gain=ratio, gain=gain)
    return verdict


def test_23_the_reproduction_of_the_issue():
    record = load("campaign")
    assert check_record(scored(1e-15, 1, 1e-15)) == []
    for reported in (5e-10, 1e-5):
        verdict = scored(1e-15, 1, reported)
        assert found(verdict) == {("semantic.score_arithmetic", "/score/gain")}
        assert [i.code for i in qualify_verdict(verdict, record)] == ["semantic.score_arithmetic"]


@pytest.mark.parametrize(
    ("baseline", "candidate"),
    [
        (1.0, 1.0),
        (1.0, 0.9),
        (0.9, 1.0),
        (812.5, 770.25),
        (1e-15, 1.0),
        (1.0, 1e15),
        (1e-300, 1.0),
        (1e-320, 1.0),
        (5e-324, 1.0),
        (1.0, 1e-15),
        (9007199254740991.0, 9007199254740991.0),
        (4503599627370496.0, 1.0),
        (1.0, 9007199254740991.0),
        (5e-324, 5e-324),
    ],
)
def test_23_the_correctly_rounded_gain_is_accepted_and_a_different_one_is_not(baseline, candidate):
    ratio = math.log(baseline) - math.log(candidate)
    gain = math.exp(ratio)
    assert gain > 0
    assert check_record(scored(baseline, candidate, gain)) == []
    # One part in a million is not rounding at any scale.
    for wrong in (gain * (1 + 1e-6), gain * (1 - 1e-6), gain * 2, gain / 2):
        if wrong == gain or wrong <= 0:
            continue  # below the normal range a relative step can be no step at all
        assert found(scored(baseline, candidate, wrong)) == {
            ("semantic.score_arithmetic", "/score/gain")
        }, (gain, wrong)


def test_23_rounding_in_the_last_places_is_still_accepted():
    gain = math.exp(math.log(812.5) - math.log(770.25))
    for nearly in (math.nextafter(gain, 0), math.nextafter(gain, 2), gain * (1 + 1e-12)):
        assert check_record(scored(812.5, 770.25, nearly)) == []
    # Just below the normal range a last place is still far below one part in a billion.
    low = math.exp(math.log(1e-310))
    for nearly in (math.nextafter(low, 0), math.nextafter(low, 1)):
        assert check_record(scored(1e-310, 1.0, nearly)) == []


def test_23_logarithms_keep_their_allowance_around_zero():
    verdict = scored(1.0, 1.0, 1.0)
    verdict["score"]["energy"]["log_ratio"] = 1e-12
    assert check_record(verdict) == []


# == 24 == a model-backed reply says what its sampling was ===================================


def model_backed() -> dict:
    result = load("result-improved")
    result["revisions"]["model"] = "example-model"
    result["costs"].update(tokens_in=20, tokens_out=11)
    return result


def test_24_the_reproduction_of_the_issue():
    assert check_record(load("result-improved")) == [], "a model-free record needs no sampling"
    result = model_backed()
    assert found(result) == {("required", "")}
    result["sampling"] = {"constrained": None}
    assert check_record(result) == []


@pytest.mark.parametrize("constrained", [True, False, None])
def test_24_each_of_the_three_states_is_a_statement(constrained):
    result = model_backed()
    result["sampling"] = {"constrained": constrained}
    assert check_record(result) == []


@pytest.mark.parametrize("sampling", [{}, {"settings": {"temperature": 0}}, None, "unknown"])
def test_24_sampling_without_the_constrained_state_is_refused(sampling):
    result = model_backed()
    result["sampling"] = sampling
    assert check_record(result) != []


def test_24_a_request_a_model_never_answered_says_unknown():
    never = load("result-policy-timeout")
    never["revisions"]["model"] = "example-model"
    never["costs"].update(tokens_in=0, tokens_out=0)
    assert found(never) == {("required", "")}
    never["sampling"] = {"constrained": None}
    assert check_record(never) == []


def test_24_the_shipped_model_backed_example_states_it():
    example = load("result-model-backed")
    assert example["sampling"]["constrained"] is None
    assert check_record(example) == []


# == 25 == the README's demonstration says what the command does ==============================


def test_25_the_readme_states_the_totals_the_demonstration_records(tmp_path):
    command = [
        sys.executable,
        "-m",
        "pilot",
        "run",
        str(VALID / "campaign.json"),
        "--dir",
        str(tmp_path / "demo"),
        "--",
        sys.executable,
        str(ROOT / "policies" / "grid" / "policy.py"),
        "--name",
        "grid-density",
        "--build",
        "0.1.0a1",
    ]
    done = subprocess.run(command, capture_output=True, text=True, check=True, timeout=120)
    charged = next(line for line in done.stdout.splitlines() if line.startswith("charged"))
    assert "proposals=2, promotions=2, trials=3" in charged
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    section = readme.split("## Run a simulated campaign", 1)[1].split("\n## ", 1)[0]
    assert "after three trials" in section
    assert "two trials" not in section
    assert "19 events" in section
    assert "events       19" in done.stdout
    assert "nomination   var.2" in done.stdout
