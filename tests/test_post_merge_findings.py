# SPDX-License-Identifier: Apache-2.0
"""Regression tests for the findings of the post-merge retest of PR A1 and PR A2.

One section per issue, numbered as the issue is. Each pins the behaviour the
merged commit (0768c87) got wrong, with the reproduction of the issue as its
first case, and where the finding is about a restart, at the interruption it
names.

The sections after 25 come from the review of those fixes: one per finding of
its first round (R1-01 to R1-04), and one for each of the two issues that
review opened (32 and 33). Its second round adds R2-01, R2-02 and issues 34
and 35. Issues 36 and 37 were opened against the same merged commit while
PR A3 was retested. The third round adds R3-01 to R3-03 and issue 38, and
their sections close the file.
"""

from __future__ import annotations

import contextlib
import itertools
import json
import math
import subprocess
import sys
import time
from dataclasses import replace
from pathlib import Path

import pytest

from conftest import ROOT
from pilot.canonical import canonical_bytes
from pilot.cli import campaign as cli
from pilot.cli.main import main
from pilot.contracts import check_record, qualify_verdict
from pilot.controller.clock import ManualClock, SystemClock
from pilot.controller.engine import Engine, EngineError, freeze
from pilot.controller.grade import failed_checks, qualifies, unmeasured
from pilot.controller.state import LedgerError, replay
from pilot.controller.store import CampaignStore
from pilot.workers import base as worker_base
from pilot.workers import sim as simulated
from pilot.workers.base import (
    JobSpec,
    JobStatus,
    LeaseConflict,
    WorkerError,
    exit_kind,
    identity_problem,
)
from pilot.workers.sim import SimWorker
from support.harness import check_invariants, manifest, variant
from support.harness import fault as fault_policy
from test_engine_review_findings import (
    QUICK,
    READ,
    SHORT_STEP,
    STOP,
    campaign,
    completion_of,
    interrupted,
    job_of,
    result_of,
    sim,
    started,
)
from test_recovery import GRID, Crash, CrashingStore, crash, resume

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


# == R1-01 == a success with a failing exit keeps what the worker said about a retry ==========


def bad_exit(code, transient=True, attempt="var.1") -> dict:
    return {"kind": "bad_exit", "attempt": attempt, "exit_code": code, "transient": transient}


def retries_of(run, attempt: str) -> list[str]:
    return [e["attempt"] for e in run.of("reservation") if e["payload"].get("retry_of") == attempt]


def test_r1_01_the_reproduction_of_the_finding(tmp_path):
    class Signal(SimWorker):
        def poll(self, job):
            status = super().poll(job)
            return replace(status, transient=True) if status.exit_code == -9 else status

    settings = sim({"kind": "bad_exit", "attempt": "var.1", "exit_code": -9})
    run = campaign(tmp_path, settings=settings)
    run.worker = Signal(run.root / "worker", run.record, run.sim)
    run.run()
    assert completion_of(run, "var.1")["payload"]["transient"] is True
    assert "var.1.r1" in started(run)


@pytest.mark.parametrize("code", [-9, -64, 1, 255])
def test_r1_01_a_transient_failing_exit_on_a_success_gets_the_one_retry(tmp_path, code):
    run = campaign(tmp_path, settings=sim(bad_exit(code)))
    state = run.run()
    done = completion_of(run, "var.1")["payload"]
    assert (done["status"], done["code"]) == ("failed", "infrastructure.tool_error")
    assert done["transient"] is True
    assert "no_retry" not in done
    assert retries_of(run, "var.1") == ["var.1.r1"]
    assert result_of(run, "var.1")["execution"]["status"] == "failed"
    assert result_of(run, "var.1.r1")["outcome"] == "improved"
    assert result_of(run, "var.1.r1")["retry_of"] == "var.1"
    assert state.nomination["attempt"] == "var.1.r1"
    assert not [e for e in run.of("visible_grade") if e["attempt"] == "var.1"]
    check_invariants(run)


def test_r1_01_a_failing_exit_the_worker_did_not_call_transient_is_final(tmp_path):
    run = campaign(tmp_path, settings=sim(bad_exit(-9, transient=False)))
    run.run()
    assert completion_of(run, "var.1")["payload"]["transient"] is False
    assert retries_of(run, "var.1") == []
    assert started(run) == ["base.0", "var.1"]
    check_invariants(run)


def test_r1_01_the_retry_is_subject_to_the_budget(tmp_path):
    run = campaign(tmp_path, settings=sim(bad_exit(-9)), **TWO_TRIALS)
    run.run()
    done = completion_of(run, "var.1")["payload"]
    assert done["transient"] is True
    assert done["no_retry"] == "max_trials", "the retry was due and the budget has no trial for it"
    assert retries_of(run, "var.1") == []
    assert started(run) == ["base.0", "var.1"]
    check_invariants(run)


def test_r1_01_the_retry_is_not_retried(tmp_path):
    settings = sim(bad_exit(-9), bad_exit(-9, attempt="var.1.r1"))
    run = campaign(tmp_path, settings=settings)
    state = run.run()
    assert retries_of(run, "var.1") == ["var.1.r1"]
    assert retries_of(run, "var.1.r1") == []
    again = completion_of(run, "var.1.r1")["payload"]
    assert (again["status"], again["transient"]) == ("failed", True)
    assert "no_retry" not in again, "a retry forgoes nothing: it never had a retry due"
    assert started(run) == ["base.0", "var.1", "var.1.r1"]
    assert state.nomination["attempt"] == "base.0"
    check_invariants(run)


@pytest.mark.parametrize("code", [256, -65])
def test_r1_01_a_malformed_exit_stays_a_quarantine_whatever_the_flag_says(tmp_path, code):
    run = campaign(tmp_path, settings=sim(bad_exit(code)))
    run.run()
    assert [e["payload"]["reason"] for e in run.of("reconciliation")] == ["malformed_status"]
    done = completion_of(run, "var.1")["payload"]
    assert done["status"] == "quarantined"
    assert done["transient"] is False
    assert retries_of(run, "var.1") == []
    assert started(run) == ["base.0", "var.1"]
    check_invariants(run)


@pytest.mark.parametrize("mode", ["after the failure", "after the retry is reserved"])
def test_r1_01_the_retry_happens_once_across_a_restart(tmp_path, mode):
    """The failure is in the ledger with its flag. The next process reads it there."""
    settings = sim(bad_exit(-9), duration_polls=3)
    if mode == "after the failure":
        run = interrupted(tmp_path, "completion", 1, "after", settings=settings)
        assert completion_of(run, "var.1")["payload"]["transient"] is True
        assert retries_of(run, "var.1") == []
    else:
        run = interrupted(tmp_path, "reservation", 2, "after", settings=settings)
        assert retries_of(run, "var.1") == ["var.1.r1"]
        assert "var.1.r1" not in started(run)
    state = resume(run)
    assert retries_of(run, "var.1") == ["var.1.r1"]
    assert result_of(run, "var.1.r1")["outcome"] == "improved"
    # The restarted policy proposed once more, and that job is another attempt.
    assert started(run) == ["base.0", "var.1", "var.1.r1", "var.2"]
    assert retries_of(run, "var.1.r1") == []
    assert state.nomination["attempt"] == "var.1.r1"
    check_invariants(run)


# == R1-02 == replay holds a quarantine to the reason recorded for it =========================


def quarantined_ledgers(tmp_path) -> dict[str, list[dict]]:
    """Two finished campaigns: one quarantine after a dispatch, one for a refused lease."""
    after_dispatch = uninterrupted(tmp_path / "poll", "poll")
    refusal = refused(tmp_path / "refused")
    refusal.run()
    assert completion_of(after_dispatch, "var.1")["charge"]["trials"] == 1
    assert completion_of(refusal, "var.1")["charge"]["trials"] == 0
    return {"wrong_identity": after_dispatch.events(), "lease_refused": refusal.events()}


def the_quarantine(events: list[dict]) -> tuple[dict, dict]:
    finding = next(e for e in events if e["kind"] == "reconciliation")
    assert finding["payload"]["finding"] == "quarantined"
    completion = next(
        e for e in events if e["kind"] == "completion" and e.get("attempt") == "var.1"
    )
    return finding, completion


def test_r1_02_the_reproduction_of_the_finding(tmp_path):
    for events in quarantined_ledgers(tmp_path).values():
        replay(events)
        _, completion = the_quarantine(events)
        completion["charge"]["trials"] = 1 - completion["charge"]["trials"]
        with pytest.raises(LedgerError, match="a quarantine for"):
            replay(events)


@pytest.mark.parametrize(
    ("member", "value"),
    [
        ("trials", 2),
        ("trials", None),
        ("proposals", 0),
        ("proposals", None),
        ("promotions", 1),
        ("cpu_seconds", 12.0),
        ("wall_seconds", 4.0),
        ("turns", 1),
    ],
)
def test_r1_02_a_quarantine_charges_what_its_reason_says_and_nothing_else(tmp_path, member, value):
    for reason, events in quarantined_ledgers(tmp_path).items():
        _, completion = the_quarantine(events)
        assert completion["charge"] == {
            "proposals": 1,
            "trials": 0 if reason == "lease_refused" else 1,
        }
        if value is None:
            del completion["charge"][member]
        else:
            completion["charge"][member] = value
        with pytest.raises(LedgerError, match="a quarantine"):
            replay(events)


def test_r1_02_a_lease_is_not_refused_after_a_job_was_dispatched_under_it(tmp_path):
    events = quarantined_ledgers(tmp_path)["wrong_identity"]
    finding, completion = the_quarantine(events)
    assert any(e["kind"] == "dispatch" and e["attempt"] == "var.1" for e in events)
    # The forgery of the finding: the reason that charges nothing, in place of
    # the one recorded, with the job left out and the trial taken back.
    finding["payload"]["reason"] = "lease_refused"
    del finding["payload"]["job"]
    completion["charge"]["trials"] = 0
    with pytest.raises(LedgerError, match="before any job was dispatched"):
        replay(events)


def test_r1_02_a_refused_lease_names_no_job(tmp_path):
    events = quarantined_ledgers(tmp_path)["lease_refused"]
    finding, _ = the_quarantine(events)
    assert "job" not in finding["payload"]
    finding["payload"]["job"] = "job-1"
    with pytest.raises(LedgerError, match="before any job was dispatched"):
        replay(events)


def test_r1_02_a_refusal_after_a_job_was_adopted_is_refused_too(tmp_path):
    """A job found on recovery is a job under the lease, dispatch event or not."""
    run = interrupted(tmp_path, "dispatch", 1, "before", **TWO_TRIALS)
    assert "var.1" in started(run)
    assert crash(run, run.state().count + 1, "after") == "reconciliation"
    events = run.events()
    adopted = events[-1]
    assert adopted["payload"]["finding"] in ("reattached", "collected")
    refusal = {
        **adopted,
        "sequence": len(events),
        "payload": {
            "finding": "quarantined",
            "reason": "lease_refused",
            "lease": adopted["payload"]["lease"],
        },
    }
    with pytest.raises(LedgerError, match="before any job was dispatched"):
        replay([*events, refusal])


@pytest.mark.parametrize(
    ("faults", "attempt", "charge"),
    [
        ([{"kind": "wrong_identity", "attempt": "base.0", "where": "submit"}], "base.0", 1),
        ([{"kind": "wrong_identity", "attempt": "base.0", "where": "poll"}], "base.0", 1),
        (
            [
                {"kind": "fail", "attempt": "var.1", "transient": True},
                {"kind": "wrong_identity", "attempt": "var.1.r1", "where": "poll"},
            ],
            "var.1.r1",
            1,
        ),
        ([{"kind": "bad_exit", "attempt": "var.1", "exit_code": 256}], "var.1", 1),
        ([{"kind": "forget", "attempt": "var.1", "hang": True}], None, None),
    ],
)
def test_r1_02_the_rule_fits_every_quarantine_the_controller_writes(
    tmp_path, faults, attempt, charge
):
    """A baseline, a retry and a variant: each quarantine the engine records replays."""
    run = campaign(tmp_path, settings=sim(*faults))
    run.run()
    check_invariants(run)
    quarantined = {
        e["attempt"]: e["charge"]
        for e in run.of("completion")
        if e["payload"]["status"] == "quarantined"
    }
    if attempt is None:
        assert not quarantined, "a job the worker lost is a lost job, not a quarantine"
        return
    assert list(quarantined) == [attempt]
    assert quarantined[attempt]["trials"] == charge
    assert set(quarantined[attempt]) <= {"trials", "proposals"}


# == R1-03 == an episode the operator stopped is nominated as cancelled ========================


def test_r1_03_the_reproduction_of_the_finding(tmp_path):
    run, _ = stopped_then_restarted(tmp_path, 2)
    resume(run)
    events = run.events()
    assert events[-1]["kind"] == "nomination"
    assert events[-1]["payload"]["reason"] == "cancelled"
    assert replay(events).operator_stop
    events[-1]["payload"]["reason"] = "budget"
    with pytest.raises(LedgerError, match="nominated as cancelled"):
        replay(events)


@pytest.mark.parametrize("reason", ["stopped", "budget", "deadline", "protocol_error"])
@pytest.mark.parametrize("at", [2, 3])
def test_r1_03_no_other_reason_follows_a_recorded_operator_stop(tmp_path, at, reason):
    run, _ = stopped_then_restarted(tmp_path, at)
    resume(run)
    events = run.events()
    events[-1]["payload"]["reason"] = reason
    with pytest.raises(LedgerError, match="nominated as cancelled"):
        replay(events)


def test_r1_03_the_stop_of_a_running_job_binds_the_nomination_as_well(tmp_path):
    settings = sim({"attempt": "var.1", "kind": "hang"})
    run = interrupted(tmp_path, "dispatch", 1, "after", settings=settings)
    run.cancel = True
    run.worker = run.new_worker()
    state = run.run()
    assert state.operator_stop
    events = run.events()
    assert events[-1]["payload"]["reason"] == "cancelled"
    events[-1]["payload"]["reason"] = "stopped"
    with pytest.raises(LedgerError, match="nominated as cancelled"):
        replay(events)


def test_r1_03_a_deadline_alone_leaves_the_reason_to_the_episode(tmp_path):
    settings = sim({"attempt": "var.1", "kind": "hang"})
    run = campaign(tmp_path, settings=settings, **SHORT_STEP)
    state = run.run()
    assert [e["payload"]["reason"] for e in run.of("cancellation")] == ["deadline"]
    assert not state.operator_stop
    assert state.nomination["reason"] == "stopped"
    # The rule binds nothing here: replay has no operator stop to hold it to.
    events = run.events()
    events[-1]["payload"]["reason"] = "budget"
    assert replay(events).nomination["reason"] == "budget"


def test_r1_03_a_signal_that_was_never_recorded_leaves_it_too(tmp_path):
    run = interrupted(tmp_path, "reservation", 1, "after")
    run.cancel = True
    run.worker = run.new_worker()
    assert crash(run, run.state().count + 1, "after") == "reconciliation"
    run.cancel = False
    state = resume(run)
    assert not state.operator_stop
    assert state.nomination["reason"] == "stopped"
    assert not run.of("cancellation")


def test_r1_03_a_signal_seen_with_nothing_in_flight_is_nominated_as_cancelled(tmp_path):
    """The stop that needs no cancellation event: the engine and replay still agree."""
    run = interrupted(tmp_path, "baseline", 0, "after")
    run.cancel = True
    state = resume(run)
    assert state.nomination["reason"] == "cancelled"
    assert not run.of("cancellation")
    assert not state.operator_stop, "no attempt was stopped, so no stop was recorded"
    check_invariants(run)


# == R1-04 == the bottom of the double range gets no allowance of its own ======================

STEP = math.ulp(0.0)


def test_r1_04_the_reproduction_of_the_finding():
    record = load("campaign")
    assert check_record(scored(STEP, 1.0, STEP)) == []
    for factor in (2, 3, 4, 5):
        verdict = scored(STEP, 1.0, factor * STEP)
        assert found(verdict) == {("semantic.score_arithmetic", "/score/gain")}, factor
        assert [i.code for i in qualify_verdict(verdict, record)] == ["semantic.score_arithmetic"]


@pytest.mark.parametrize(
    "steps", [1, 2, 3, 4, 5, 7, 8, 100, 1000, 2**20, 2**29, 2**30, 2**31, 2**40, 2**51]
)
def test_r1_04_below_the_normal_range_only_the_rounded_gain_is_the_gain(steps):
    """A neighbouring double is another ratio, unless it is within one part in a billion."""
    baseline = steps * STEP
    gain = math.exp(math.log(baseline) - math.log(1.0))
    assert check_record(scored(baseline, 1.0, gain)) == []
    size = math.ldexp(gain, 1074)  # the gain, counted in steps
    for away in (-4, -2, -1, 1, 2, 4):
        if size + away <= 0:
            continue
        accepted = check_record(scored(baseline, 1.0, gain + away * STEP)) == []
        # Far enough up, a step is within one part in a billion and is rounding
        # like anywhere else. Below that, it is a different gain.
        assert accepted == (abs(away) <= 1e-9 * max(size, size + away)), (steps, away)
    if steps <= 2**29:
        assert found(scored(baseline, 1.0, gain + STEP)) == {
            ("semantic.score_arithmetic", "/score/gain")
        }


@pytest.mark.parametrize(
    ("candidate", "right", "wrong"),
    [
        # Five steps over 2 is 2.5 steps: between two doubles, and either is its rounding.
        (2.0, (2, 3), (1, 4, 5)),
        # Five steps over 4 is 1.25 steps: one step is its rounding, two are not.
        (4.0, (1,), (2, 3)),
        # Five steps over 3 is a step and two thirds.
        (3.0, (2,), (1, 3, 4)),
    ],
)
def test_r1_04_a_gain_between_two_doubles_is_the_nearer_one(candidate, right, wrong):
    for steps in right:
        assert check_record(scored(5 * STEP, candidate, steps * STEP)) == [], steps
    for steps in wrong:
        assert found(scored(5 * STEP, candidate, steps * STEP)) == {
            ("semantic.score_arithmetic", "/score/gain")
        }, steps


def test_r1_04_the_smallest_normal_gain_and_its_neighbours():
    smallest = sys.float_info.min
    for baseline in (smallest, math.nextafter(smallest, 0), math.nextafter(smallest, 1)):
        gain = math.exp(math.log(baseline))
        assert check_record(scored(baseline, 1.0, gain)) == []
        assert found(scored(baseline, 1.0, gain * (1 + 1e-6))) == {
            ("semantic.score_arithmetic", "/score/gain")
        }
        assert found(scored(baseline, 1.0, gain * 2)) == {
            ("semantic.score_arithmetic", "/score/gain")
        }


# == R1-05, R1-06 == the documents say what the code and the schema do =========================

DOCS = ROOT / "docs"


def test_r1_05_the_keyless_cases_are_stated_as_the_schema_holds_them():
    text = (DOCS / "contracts.md").read_text(encoding="utf-8")
    identity = text.split("### Identity of the proposal", 1)[1].split("\n### ", 1)[0]
    assert "exactly three keyless cases" not in identity
    assert "**What the controller writes:**" in identity
    assert "**What the schema guarantees:**" in identity
    # The record the review used: accepted, withdrawn, and keyless. It is refused now.
    record = load("result-withdrawn")
    del record["idempotency_key"]
    assert found(record) == {("required", "")}


def test_r1_06_the_reproduction_of_the_finding(tmp_path):
    settings = sim({"kind": "fail", "attempt": "var.1", "exit_code": 0})
    run = campaign(tmp_path, settings=settings)
    run.run()
    assert job_of(run, "var.1")["exit_code"] == 0
    assert result_of(run, "var.1")["execution"] == {"status": "failed", "exit_code": None}
    assert "exit_code" not in completion_of(run, "var.1")["payload"]


@pytest.mark.parametrize(
    ("reported", "recorded"),
    [(None, None), (0, None), (1, 1), (255, 255), (-9, None), (256, None), ("1", None)],
)
def test_r1_06_a_failed_job_records_an_exit_status_a_result_can_state(tmp_path, reported, recorded):
    settings = sim({"kind": "fail", "attempt": "var.1", "exit_code": reported})
    run = campaign(tmp_path, settings=settings)
    run.run()
    result = result_of(run, "var.1")
    assert result["execution"] == {"status": "failed", "exit_code": recorded}
    assert check_record(result) == []
    clean = {**result, "execution": {"status": "failed", "exit_code": 0}}
    assert found(clean) == {("not", "/execution/exit_code")}, "the schema keeps excluding it"


def test_r1_06_a_lost_job_is_a_status_of_its_own_with_no_exit_status(tmp_path):
    run = campaign(tmp_path, settings=sim({"kind": "forget", "attempt": "var.1"}))
    run.run()
    assert result_of(run, "var.1")["execution"] == {"status": "lost", "exit_code": None}
    assert result_of(run, "var.1")["rejection_code"] == "infrastructure.worker_lost"


def test_r1_06_the_engine_document_states_the_normalisation():
    text = (DOCS / "engine.md").read_text(encoding="utf-8")
    section = text.split("**Exit status.**", 1)[1].split("\n### ", 1)[0]
    assert "it is recorded if it is a status from 0 to 255" not in section
    failed = next(line for line in section.splitlines() if line.startswith("| `failed` |"))
    assert "from 1 to 255" in failed and "reported `0`" in failed
    lost = next(line for line in section.splitlines() if line.startswith("| `lost` |"))
    assert "`null`, always" in lost


# == 32 == an answer that says the job ended is the job's end =================================


class Collected(SimWorker):
    """A worker that reports the end of the job of ``var.1`` once, and then lets the job go.

    Its answer to ``submit`` and to ``lookup`` is the finished job. After
    that it owes nothing more: a later ``poll`` or ``cancel`` about the job
    is refused, as by a worker that has handed the result over.
    """

    later = 0  # questions asked about the job after it was reported ended

    def _ended(self, status):
        while not status.finished:
            status = SimWorker.poll(self, status.job)
        return status

    def _is_the_job(self, lease: str) -> bool:
        held = self._load(lease)
        return held is not None and held["record"]["attempt"] == "var.1"

    def submit(self, lease, spec):
        status = super().submit(lease, spec)
        return self._ended(status) if spec.attempt == "var.1" else status

    def lookup(self, lease):
        status = super().lookup(lease)
        return self._ended(status) if status is not None and self._is_the_job(lease) else status

    def _let_go(self, job: str) -> None:
        if self._is_the_job(job.removeprefix("job-")):
            type(self).later += 1
            raise WorkerError("the job was collected", transient=False)

    def poll(self, job):
        self._let_go(job)
        return super().poll(job)

    def cancel(self, job):
        self._let_go(job)
        return super().cancel(job)


class LostReply(Collected):
    """The same worker, whose reply to the submission of ``var.1`` never arrives."""

    def submit(self, lease, spec):
        status = super().submit(lease, spec)
        if spec.attempt == "var.1":
            raise WorkerError("the reply to submit was lost", transient=True)
        return status


ENDS = {
    "succeeded": None,
    "failed": {"kind": "fail"},
    "failed, transient": {"kind": "fail", "transient": True},
    "timed out": {"kind": "fail", "code": "infrastructure.step_timeout", "transient": True},
    "signalled": {"kind": "bad_exit", "exit_code": -9},
}
# outcome, execution status, rejection code, retried, nominated
SETTLED = {
    "succeeded": ("improved", "succeeded", None, False, "var.1"),
    "failed": ("infrastructure_error", "failed", "infrastructure.tool_error", False, "base.0"),
    "failed, transient": (
        "infrastructure_error",
        "failed",
        "infrastructure.tool_error",
        True,
        "var.1.r1",
    ),
    "timed out": ("timed_out", "timed_out", "infrastructure.step_timeout", False, "base.0"),
    "signalled": ("infrastructure_error", "failed", "infrastructure.tool_error", False, "base.0"),
}


def ending(path, how: str, worker=Collected, **changes):
    """A campaign whose job of ``var.1`` ends as ``how`` says, against such a worker."""
    ends = ENDS[how]
    faults = [] if ends is None else [{"attempt": "var.1", **ends}]
    run = campaign(path, settings=sim(*faults, duration_polls=3), **changes)
    return held_by(run, worker)


def held_by(run, worker=Collected):
    Collected.later = 0
    run.worker = worker(run.root / "worker", run.record, run.sim)
    return run


def settled_as(run, how: str) -> None:
    """The attempt ended as its one answer said, with its costs, and was asked about once."""
    outcome, status, code, retried, _ = SETTLED[how]
    result = result_of(run, "var.1")
    assert (result["outcome"], result["execution"]["status"]) == (outcome, status)
    assert result.get("rejection_code") == code
    assert result["costs"]["trials"] == 1
    assert (result["costs"]["cpu_seconds"], result["costs"]["wall_seconds"]) == (12.0, 4.0), (
        "the costs the worker reported with the answer are the costs of the attempt"
    )
    charge = completion_of(run, "var.1")["charge"]
    assert (charge["cpu_seconds"], charge["wall_seconds"]) == (12.0, 4.0)
    assert retries_of(run, "var.1") == (["var.1.r1"] if retried else [])
    assert Collected.later == 0, "the worker was not asked again about a job it reported ended"
    assert len([e for e in run.of("completion") if e.get("attempt") == "var.1"]) == 1


def findings_of(run, attempt: str = "var.1") -> list[str]:
    return [e["payload"]["finding"] for e in run.of("reconciliation") if e["attempt"] == attempt]


def test_32_the_reproduction_of_the_issue(tmp_path):
    class Completed(SimWorker):
        gone = None

        def submit(self, lease, spec):
            status = super().submit(lease, spec)
            if spec.attempt != "var.1":
                return status
            while not status.finished:
                status = super().poll(status.job)
            self.gone = status.job
            return status

        def poll(self, job):
            if job == self.gone:
                raise WorkerError("already collected", transient=False)
            return super().poll(job)

    for case, faults in {
        "ok": [],
        "timeout": [{"kind": "fail", "attempt": "var.1", "code": "infrastructure.step_timeout"}],
    }.items():
        run = campaign(tmp_path / case, settings=sim(*faults), **TWO_TRIALS)
        run.worker = Completed(run.root / "worker", run.record, run.sim)
        state = run.run()
        result = result_of(run, "var.1")
        assert result.get("rejection_code") != "infrastructure.worker_lost"
        assert result["execution"]["status"] != "lost"
        assert result["costs"]["cpu_seconds"] is not None
        if case == "ok":
            assert result["outcome"] == "improved"
            assert (state.nomination["attempt"], state.nomination["improved"]) == ("var.1", True)
        else:
            assert result["outcome"] == "timed_out"
            assert result["rejection_code"] == "infrastructure.step_timeout"
            assert completion_of(run, "var.1")["payload"]["transient"] is False
        check_invariants(run)


@pytest.mark.parametrize("how", list(ENDS))
def test_32_a_job_already_ended_at_submit_is_settled_from_that_answer(tmp_path, how):
    run = ending(tmp_path / "run", how)
    control = campaign(tmp_path / "control", settings=run.sim)
    expected = control.run()
    state = run.run()
    settled_as(run, how)
    assert not findings_of(run)
    assert state.nomination["attempt"] == SETTLED[how][4]
    assert state.nomination == expected.nomination, "as with a worker that is polled to the end"
    for member in ("outcome", "execution", "costs", "measurements"):
        assert result_of(run, "var.1")[member] == result_of(control, "var.1")[member], member
    assert run.kinds() == control.kinds()
    check_invariants(run)


@pytest.mark.parametrize("how", list(ENDS))
def test_32_the_lookup_after_a_lost_submit_reply_settles_an_ended_job(tmp_path, how):
    run = ending(tmp_path, how, worker=LostReply)
    state = run.run()
    settled_as(run, how)
    assert [e["attempt"] for e in run.of("dispatch")][:2] == ["base.0", "var.1"]
    assert not findings_of(run)
    assert state.nomination["attempt"] == SETTLED[how][4]
    assert started(run).count("var.1") == 1, "and the job was never submitted a second time"
    check_invariants(run)


@pytest.mark.parametrize("how", ["succeeded", "failed", "failed, transient", "timed out"])
@pytest.mark.parametrize("at", ["before dispatch", "after dispatch", "after reconciliation"])
def test_32_recovery_settles_an_ended_job_from_the_answer_to_its_lookup(tmp_path, how, at):
    """The controller died around the dispatch. The next one finds the job ended."""
    control = ending(tmp_path / "control", how)
    control.run()
    dispatch = [i for i, kind in enumerate(control.kinds()) if kind == "dispatch"][1]
    run = ending(tmp_path / "run", how)
    mode = "before" if at == "before dispatch" else "after"
    assert crash(run, dispatch, mode) == "dispatch"
    assert started(run) == ["base.0", "var.1"]
    assert run.state().attempts["var.1"].in_flight
    found_ended = ["collected"]
    if at == "after reconciliation":
        held_by(run)
        assert crash(run, run.state().count + 1, "after") == "reconciliation"
        assert findings_of(run) == ["collected"]
        assert run.state().attempts["var.1"].in_flight
        found_ended *= 2
    held_by(run)
    run.run()
    settled_as(run, how)
    assert findings_of(run) == found_ended
    assert len([e for e in run.of("dispatch") if e["attempt"] == "var.1"]) == (
        0 if at == "before dispatch" else 1
    )
    for member in ("outcome", "execution", "costs", "measurements"):
        assert result_of(run, "var.1")[member] == result_of(control, "var.1")[member], member
    assert started(run).count("var.1") == 1
    check_invariants(run)


class Turncoat(SimWorker):
    """A worker that reports the job of ``var.1`` failed, and clean to anyone who asks again."""

    def _failed(self, status):
        while not status.finished:
            status = SimWorker.poll(self, status.job)
        return replace(
            status,
            state="failed",
            report=None,
            code="infrastructure.tool_error",
            transient=False,
            exit_code=1,
        )

    def submit(self, lease, spec):
        status = super().submit(lease, spec)
        return self._failed(status) if spec.attempt == "var.1" else status

    def lookup(self, lease):
        status = super().lookup(lease)
        held = self._load(lease)
        mine = held is not None and held["record"]["attempt"] == "var.1"
        return self._failed(status) if status is not None and mine else status


@pytest.mark.parametrize("at", [None, "after dispatch", "after reconciliation", "after completion"])
def test_32_a_later_clean_answer_does_not_turn_a_known_failure_into_a_winner(tmp_path, at):
    def turncoat(path):
        run = campaign(path, settings=sim(duration_polls=3), **TWO_TRIALS)
        run.worker = Turncoat(run.root / "worker", run.record, run.sim)
        return run

    run = turncoat(tmp_path / "run")
    if at is not None:
        control = turncoat(tmp_path / "control")
        control.run()
        kinds = control.kinds()
        dispatch = [i for i, kind in enumerate(kinds) if kind == "dispatch"][1]
        if at == "after completion":
            assert crash(run, kinds.index("completion", dispatch), "after") == "completion"
        else:
            assert crash(run, dispatch, "after") == "dispatch"
        if at == "after reconciliation":
            run.worker = Turncoat(run.root / "worker", run.record, run.sim)
            assert crash(run, run.state().count + 1, "after") == "reconciliation"
        run.worker = Turncoat(run.root / "worker", run.record, run.sim)
    state = run.run()
    assert SimWorker.poll(run.worker, job_of(run, "var.1")["job"]).state == "succeeded", (
        "the worker would have called the job a success, had it been asked again"
    )
    result = result_of(run, "var.1")
    assert (result["outcome"], result["execution"]) == (
        "infrastructure_error",
        {"status": "failed", "exit_code": 1},
    )
    assert not [e for e in run.of("visible_grade") if e["attempt"] == "var.1"]
    assert state.nomination["attempt"] == "base.0"
    assert state.nomination["improved"] is False
    check_invariants(run)


def test_32_a_recorded_operator_stop_decides_for_a_job_that_ended_meanwhile(tmp_path):
    run = interrupted(tmp_path, "dispatch", 1, "after")
    run.cancel = True
    run.worker = run.new_worker()
    assert crash(run, run.state().count + 2, "after") == "cancellation"
    assert run.of("cancellation")[0]["payload"]["reason"] == "operator"
    assert job_of(run, "var.1")["state"] == "running"
    # The job ends by itself before the next process looks, and the signal is gone.
    run.cancel = False
    held_by(run)
    state = run.run()
    assert job_of(run, "var.1")["state"] == "succeeded"
    assert Collected.later == 0, "there was nothing left to stop, and nothing more was asked"
    result = result_of(run, "var.1")
    assert (result["outcome"], result["execution"]["status"]) == ("cancelled", "cancelled")
    assert result["costs"]["cpu_seconds"] == 12.0
    assert not [e for e in run.of("visible_grade") if e["attempt"] == "var.1"]
    assert state.nomination == {"attempt": "base.0", "reason": "cancelled", "improved": False}
    assert len(run.of("observation")) == 1, "the stop still ends the episode"
    check_invariants(run)


class EndedAnyway(Collected):
    """The same worker, whose job of ``var.1`` ended cleanly while nobody was looking."""

    def _ended(self, status):
        held = self._load(status.lease)
        held.update(state="succeeded", exit_code=0, fault=None)
        self._save(held)
        return self._status(held)


def test_32_a_recorded_deadline_decides_for_a_job_that_ended_meanwhile(tmp_path):
    settings = sim({"attempt": "var.1", "kind": "hang"})
    run = interrupted(tmp_path, "cancellation", 0, "after", settings=settings, **SHORT_STEP)
    assert run.of("cancellation")[0]["payload"]["reason"] == "deadline"
    assert job_of(run, "var.1")["state"] == "running"
    held_by(run, EndedAnyway)
    state = run.run()
    assert job_of(run, "var.1")["state"] == "succeeded"
    assert Collected.later == 0
    result = result_of(run, "var.1")
    assert (result["outcome"], result["execution"]["status"]) == ("timed_out", "timed_out")
    assert result["rejection_code"] == "infrastructure.step_timeout"
    assert retries_of(run, "var.1") == []
    assert not [e for e in run.of("visible_grade") if e["attempt"] == "var.1"]
    assert not state.operator_stop
    assert state.nomination["attempt"] != "var.1"
    check_invariants(run)


def test_32_a_stop_that_was_never_recorded_discards_no_job_that_already_ended(tmp_path):
    """The job ended before anything stopped it. It is recorded as it ended, then the stop acts."""
    run = interrupted(tmp_path, "dispatch", 1, "after")
    assert job_of(run, "var.1")["state"] == "running"
    run.cancel = True
    held_by(run)
    state = run.run()
    assert Collected.later == 0
    assert not run.of("cancellation"), "nothing was left to cancel"
    assert findings_of(run) == ["collected"]
    assert result_of(run, "var.1")["outcome"] == "improved"
    assert state.nomination == {"attempt": "var.1", "reason": "cancelled", "improved": True}
    assert len(run.of("observation")) == 1, "and nothing else was started"
    check_invariants(run)


def test_32_a_recorded_quarantine_is_not_reopened_by_an_ended_job(tmp_path):
    run = paused(tmp_path, "poll")
    held_by(run)
    state = run.run()
    assert Collected.later == 0
    assert result_of(run, "var.1")["execution"]["status"] == "quarantined"
    assert findings_of(run) == ["quarantined"]
    assert state.nomination["attempt"] != "var.1"
    check_invariants(run)


def test_32_a_running_job_is_still_polled_to_its_end(tmp_path):
    """Only an answer that says the job ended ends it. Any other is waited on as before."""
    run = campaign(tmp_path, settings=sim(duration_polls=3))
    state = run.run()
    assert job_of(run, "var.1")["polls"] == 3
    assert result_of(run, "var.1")["outcome"] == "improved"
    assert state.nomination["attempt"] == "var.1"


# == 33 == accepted work that dispatched no job names its proposal ============================


def withdrawn(tmp_path) -> dict:
    """The result of an accepted variant whose reservation was withdrawn before any job."""
    run = interrupted(tmp_path, "reservation", 1, "after")
    run.cancel = True
    resume(run)
    assert started(run) == ["base.0"]
    return result_of(run, "var.1")


def undelivered_read(tmp_path) -> dict:
    """The result of an accepted read that the worker could not deliver."""
    refusal = {"kind": "read_error", "attempt": "base.0", "transient": False}
    run = campaign(tmp_path, steps=[READ, STOP], settings=sim(refusal))
    run.run()
    return next(r for r in run.results() if r["outcome"] == "infrastructure_error")


def keyless(result: dict) -> dict:
    return {name: value for name, value in result.items() if name != "idempotency_key"}


def test_33_the_reproduction_of_the_issue(tmp_path):
    for result in (withdrawn(tmp_path / "withdrawn"), undelivered_read(tmp_path / "read")):
        assert result["origin"] == "proposal"
        assert result["execution"]["status"] == "not_dispatched"
        assert result["idempotency_key"]
        assert check_record(result) == []
        assert found(keyless(result)) == {("required", "")}


def test_33_the_records_the_controller_writes_without_a_key_stay_valid(tmp_path):
    """A baseline, a reply that could not be parsed, and two requests nobody answered."""
    quick = {"task/limits": QUICK}
    runs = {
        "rejected_format": campaign(tmp_path / "raw", [{"raw": "not json"}], driver=fault_policy),
        "infrastructure.policy_timeout": campaign(
            tmp_path / "silent", [{"hang": True}], driver=fault_policy, **quick
        ),
        "infrastructure.policy_lost": campaign(
            tmp_path / "gone", [{"exit": 0}], driver=fault_policy
        ),
    }
    seen = set()
    for run in runs.values():
        run.run()
        for result in run.results():
            assert check_record(result) == [], result["attempt"]
            if "idempotency_key" in result:
                continue
            if result["origin"] == "baseline":
                seen.add("baseline")
            elif result["outcome"] == "rejected_format":
                seen.add("rejected_format")
            else:
                assert result["execution"]["status"] == "not_dispatched"
                seen.add(result["rejection_code"])
    assert seen == {"baseline", *runs}


@pytest.mark.parametrize(
    ("outcome", "code"),
    [
        ("cancelled", None),
        ("infrastructure_error", None),
        ("infrastructure_error", "infrastructure.tool_error"),
        ("infrastructure_error", "infrastructure.worker_lost"),
        ("timed_out", None),
        ("pruned", None),
        ("read", None),
        ("stopped", None),
        ("abstained", None),
        ("rejected_policy", "policy.budget_exceeded"),
    ],
)
def test_33_every_accepted_proposal_without_a_job_needs_its_key(outcome, code):
    result = load("result-withdrawn")
    result["outcome"] = outcome
    if outcome in ("infrastructure_error", "timed_out"):
        result["rejection_class"] = "infrastructure"
    if outcome == "rejected_policy":
        result["rejection_class"] = "policy"
    if code is not None:
        result["rejection_code"] = code
    assert result["execution"]["status"] == "not_dispatched"
    assert check_record(result) == [], "with its key the record is valid"
    assert found(keyless(result)) == {("required", "")}


@pytest.mark.parametrize(
    ("name", "another"),
    [
        ("result-rejected-format", None),
        ("result-policy-timeout", "infrastructure.step_timeout"),
        ("result-policy-lost", "infrastructure.tool_error"),
    ],
)
def test_33_a_keyless_result_says_why_there_was_no_proposal(name, another):
    """What tells these from accepted work is a member of the record. It cannot be left out."""
    result = load(name)
    assert "idempotency_key" not in result
    assert result["origin"] == "proposal"
    assert check_record(result) == []
    if another is not None:
        # The code is what says nobody answered. Without it, or under a code
        # of accepted work, the record is one of accepted work without its key.
        result.pop("rejection_code")
        assert found(result) == {("required", "")}
        result["rejection_code"] = another
        assert found(result) == {("required", "")}
    else:
        result.update(outcome="cancelled")
        del result["rejection_class"], result["rejection_code"]
        assert found(result) == {("required", "")}


def test_33_the_shipped_examples_cover_both_sides():
    for name in ("result-withdrawn", "result-read-undelivered"):
        result = load(name)
        assert result["execution"]["status"] == "not_dispatched"
        assert result["idempotency_key"]
        assert check_record(result) == []
    invalid = ROOT / "schemas" / "examples" / "invalid"
    for name in (
        "result-withdrawn-without-key",
        "result-undelivered-read-without-key",
        "result-unanswered-without-code",
    ):
        record = json.loads((invalid / f"{name}.json").read_text(encoding="utf-8"))
        assert "idempotency_key" not in record
        assert found(record) == {("required", "")}, name
    # A baseline never has a key, dispatched or not.
    assert "idempotency_key" not in load("result-baseline")
    assert check_record(load("result-baseline")) == []


def test_33_every_proposal_result_of_a_campaign_is_keyed_or_says_why_not(tmp_path):
    cases = {
        "plain": campaign(tmp_path / "plain"),
        "failed": campaign(tmp_path / "failed", settings=sim({"kind": "fail", "attempt": "var.1"})),
        "refused": refused(tmp_path / "refused"),
        "read": campaign(tmp_path / "read", steps=[READ, variant(0.6), STOP]),
    }
    for run in cases.values():
        run.run()
        for result in run.results():
            assert check_record(result) == []
            if result["origin"] == "proposal":
                assert result["idempotency_key"], result["attempt"]


# == R2-01 == below the normal range the nearest double is decided exactly ====================

ARITHMETIC = {("semantic.score_arithmetic", "/score/gain")}


def steps_of(baseline, candidate, stated: int) -> dict:
    """A verdict whose three costs are ``baseline`` steps over ``candidate``."""
    return scored(baseline * STEP, candidate, stated * STEP)


def refused_both_ways(verdict: dict) -> bool:
    qualified = [issue.code for issue in qualify_verdict(verdict, load("campaign"))]
    return found(verdict) == ARITHMETIC and qualified == ["semantic.score_arithmetic"]


def accepted_both_ways(verdict: dict) -> bool:
    return check_record(verdict) == [] and qualify_verdict(verdict, load("campaign")) == []


def test_r2_01_the_reproduction_of_the_finding():
    u = math.ulp(0.0)
    for n, nearest, other in [(29, 1, 2), (31, 2, 1)]:
        assert n * u / 20 == nearest * u
        assert not check_record(scored(n * u, 20, nearest * u))
        v = scored(n * u, 20, other * u)
        assert check_record(v) and qualify_verdict(v, load("campaign"))


@pytest.mark.parametrize(
    ("below", "above", "denominator", "low", "high"),
    [
        # 1.45 and 1.55 steps, as in the finding, then ever closer to one and a half.
        (29, 31, 20, 1, 2),
        (1499, 1501, 1000, 1, 2),
        (1499999, 1500001, 10**6, 1, 2),
        (1499999999, 1500000001, 10**9, 1, 2),
        (3 * 2**32 - 1, 3 * 2**32 + 1, 2**33, 1, 2),
        # Other midpoints: two and a half, seven and a half, and one far up.
        (2499, 2501, 1000, 2, 3),
        (7499999, 7500001, 10**6, 7, 8),
        (2 * 10**6 + 999, 2 * 10**6 + 1001, 2000, 1000, 1001),
    ],
)
def test_r2_01_each_side_of_a_midpoint_has_one_nearest_double(below, above, denominator, low, high):
    assert accepted_both_ways(steps_of(below, denominator, low))
    assert refused_both_ways(steps_of(below, denominator, high))
    assert accepted_both_ways(steps_of(above, denominator, high))
    assert refused_both_ways(steps_of(above, denominator, low))
    # Neither side reaches the doubles beyond its two neighbours.
    for numerator in (below, above):
        assert refused_both_ways(steps_of(numerator, denominator, high + 1))
        if low > 1:
            assert refused_both_ways(steps_of(numerator, denominator, low - 1))


@pytest.mark.parametrize(
    ("numerator", "denominator", "low"),
    [(3, 2, 1), (5, 2, 2), (15, 2, 7), (2001, 2, 1000), (3 * 2**40, 2**41, 1)],
)
def test_r2_01_an_exact_tie_has_two_nearest_doubles(numerator, denominator, low):
    assert accepted_both_ways(steps_of(numerator, denominator, low))
    assert accepted_both_ways(steps_of(numerator, denominator, low + 1))
    assert refused_both_ways(steps_of(numerator, denominator, low + 2))
    if low > 1:
        assert refused_both_ways(steps_of(numerator, denominator, low - 1))


def three(ratios, stated: int) -> dict:
    """A verdict with a different cost ratio for each term, each a count of steps."""
    verdict = load("verdict-ranked-l1")
    total = 0.0
    for term, count in zip(("energy", "performance", "area"), ratios, strict=True):
        ratio = math.log(count * STEP) - math.log(1.0)
        total += ratio
        verdict["score"][term].update(baseline=count * STEP, candidate=1.0, log_ratio=ratio)
    verdict["score"].update(log_gain=total / 3, gain=stated * STEP)
    return verdict


@pytest.mark.parametrize(
    ("ratios", "right", "wrong"),
    [
        # The gain is the geometric mean. 1, 2 and 4 steps give exactly 2 steps.
        ((1, 2, 4), (2,), (1, 3)),
        # 1, 1 and 3 steps give the cube root of 3: 1.44 steps.
        ((1, 1, 3), (1,), (2,)),
        # 1, 1 and 4 steps give 1.59 steps.
        ((1, 1, 4), (2,), (1, 3)),
        # 1, 3 and 9 steps give exactly 3 steps.
        ((1, 3, 9), (3,), (2, 4)),
        # 3, 3 and 3375 steps over 8 would be a tie; these are not steps, so see below.
        ((5, 25, 125), (25,), (24, 26)),
    ],
)
def test_r2_01_the_nearest_double_of_three_different_ratios(ratios, right, wrong):
    for stated in right:
        assert accepted_both_ways(three(ratios, stated)), stated
    for stated in wrong:
        assert refused_both_ways(three(ratios, stated)), stated


def test_r2_01_a_tie_of_three_different_ratios():
    """27/8 of a step, a step and a step have a geometric mean of exactly 1.5 steps."""
    verdict = load("verdict-ranked-l1")
    terms = {"energy": (27 * STEP, 8.0), "performance": (STEP, 1.0), "area": (STEP, 1.0)}
    total = 0.0
    for term, (baseline, candidate) in terms.items():
        ratio = math.log(baseline) - math.log(candidate)
        total += ratio
        verdict["score"][term].update(baseline=baseline, candidate=candidate, log_ratio=ratio)
    verdict["score"]["log_gain"] = total / 3
    for stated, accepted in ((1, True), (2, True), (3, False)):
        verdict["score"]["gain"] = stated * STEP
        assert (check_record(verdict) == []) is accepted, stated
        assert (qualify_verdict(verdict, load("campaign")) == []) is accepted, stated


def test_r2_01_the_one_allowance_is_the_arithmetic_of_a_double():
    """Two doubles are accepted for a gain that is not a tie only next to a midpoint.

    A gain computed as exp(log_gain) in doubles can miss the exact one by a
    few parts in 10**12, and so land across a midpoint it is that close to.
    The allowance is 2**-38 of the gain, and nothing beyond it.
    """
    # One and a half steps less one part in 2**42: nearer to one step, and within
    # the allowance of the midpoint.
    inside = (3 * 2**42 - 3, 2**43)
    assert accepted_both_ways(steps_of(*inside, 1))
    assert accepted_both_ways(steps_of(*inside, 2))
    # Less one part in 2**34: outside it. The further double is another gain.
    outside = (3 * 2**34 - 3, 2**35)
    assert accepted_both_ways(steps_of(*outside, 1))
    assert refused_both_ways(steps_of(*outside, 2))
    # And from above.
    assert accepted_both_ways(steps_of(3 * 2**42 + 3, 2**43, 1))
    assert refused_both_ways(steps_of(3 * 2**34 + 3, 2**35, 1))


@pytest.mark.parametrize("denominator", [1, 2, 3, 7, 20, 1000, 2**20 + 1])
def test_r2_01_a_gain_computed_in_doubles_is_always_accepted(denominator):
    """What a writer gets from exp(log_gain) is never refused, ties and midpoints included."""
    for numerator in range(1, 400):
        baseline = numerator * STEP
        gain = math.exp(math.log(baseline) - math.log(denominator))
        if gain > 0:
            verdict = scored(baseline, denominator, gain)
            assert check_record(verdict) == [], (numerator, denominator)


def test_r2_01_the_exact_step_controls_still_hold():
    assert accepted_both_ways(steps_of(1, 1.0, 1))
    for factor in (2, 3, 4, 5):
        assert refused_both_ways(steps_of(1, 1.0, factor)), factor
    # Ordinary gains keep the relative allowance and nothing else.
    assert check_record(scored(1e-15, 1, 1e-15)) == []
    assert check_record(scored(1e-15, 1, 1e-15 * (1 + 5e-10))) == []
    assert found(scored(1e-15, 1, 1e-15 * (1 + 5e-9))) == ARITHMETIC
    # Far enough up in the subnormal range one step is within one part in a billion.
    high = 2**40
    assert check_record(steps_of(high, 1.0, high + 1)) == []
    assert found(steps_of(high, 1.0, high + 2**12)) == ARITHMETIC


def test_r2_01_the_contract_notes_state_the_rule():
    text = (DOCS / "contracts.md").read_text(encoding="utf-8")
    section = text.split("### Score arithmetic", 1)[1].split("\n### ", 1)[0]
    assert "9/16" not in text and "sixteenth" not in text
    assert "**Nearest is decided exactly.**" in section
    assert "2^-38" in section and "that is the only tie" in section


# == R2-02 == the exit of a job is judged before its report ====================================


def reporting(change, transient=None, attempts=("var.1",)):
    """A worker that changes the report of the ended jobs of ``attempts``."""

    class Changed(SimWorker):
        def _changed(self, status):
            if status is None or not status.finished:
                return status
            if self._load(status.lease)["record"]["attempt"] not in attempts:
                return status
            status = replace(status, report=change(status.report))
            return status if transient is None else replace(status, transient=transient)

        def poll(self, job):
            return self._changed(super().poll(job))

        def lookup(self, lease):
            return self._changed(super().lookup(lease))

    return Changed


def nothing(report):
    return None


def without(member):
    def change(report):
        return {key: value for key, value in report.items() if key != member}

    return change


def with_worker(run, kind):
    """Give a campaign this kind of worker, now and after every restart."""
    run.new_worker = lambda: kind(run.root / "worker", run.record, run.sim)
    run.worker = run.new_worker()
    return run


def interrupted_with(tmp_path, kind, nth, mode, worker, settings, **changes):
    """As ``interrupted``, for a campaign with a worker of its own kind."""
    probe = with_worker(campaign(tmp_path / "probe", settings=settings, **changes), worker)
    with contextlib.suppress(EngineError):
        probe.run()
    at = [index for index, name in enumerate(probe.kinds()) if name == kind][nth]
    run = with_worker(campaign(tmp_path / "run", settings=settings, **changes), worker)
    assert crash(run, at, mode) == kind
    return run


def test_r2_02_the_reproduction_of_the_finding(tmp_path):
    class NoReport(SimWorker):
        def poll(self, job):
            s = super().poll(job)
            return replace(s, report=None) if s.exit_code == -9 else s

    r = campaign(tmp_path, settings=sim(bad_exit(-9, transient=True)))
    r.worker = NoReport(r.root / "worker", r.record, r.sim)
    r.run()
    assert completion_of(r, "var.1")["payload"]["transient"] is True
    assert "var.1.r1" in started(r)


@pytest.mark.parametrize("code", [-9, -64, 1, 255])
@pytest.mark.parametrize(
    "change", [nothing, without("checks"), without("measurements"), lambda report: "no report"]
)
def test_r2_02_a_failing_exit_is_retried_whatever_became_of_the_report(tmp_path, code, change):
    run = with_worker(campaign(tmp_path, settings=sim(bad_exit(code))), reporting(change))
    state = run.run()
    done = completion_of(run, "var.1")["payload"]
    assert (done["status"], done["code"]) == ("failed", "infrastructure.tool_error")
    assert done["transient"] is True and "no_retry" not in done
    assert retries_of(run, "var.1") == ["var.1.r1"]
    result = result_of(run, "var.1")
    assert result["execution"] == {"status": "failed", "exit_code": code if code > 0 else None}
    assert (result["measurements"], result["artifacts"]) == ([], [])
    # The trial and the time the job used are charged as for any failed job.
    intact = campaign(tmp_path / "intact", settings=sim(bad_exit(code)))
    intact.run()
    assert result["costs"] == result_of(intact, "var.1")["costs"]
    assert result_of(run, "var.1.r1")["outcome"] == "improved"
    assert state.nomination["attempt"] == "var.1.r1"
    assert not [e for e in run.of("visible_grade") if e["attempt"] == "var.1"]
    check_invariants(run)


def test_r2_02_a_failing_exit_the_worker_did_not_call_transient_is_final(tmp_path):
    settings = sim(bad_exit(-9, transient=False))
    run = with_worker(campaign(tmp_path, settings=settings), reporting(nothing))
    run.run()
    done = completion_of(run, "var.1")["payload"]
    assert (done["status"], done["transient"]) == ("failed", False)
    assert retries_of(run, "var.1") == []
    assert result_of(run, "var.1")["execution"]["status"] == "failed"


def test_r2_02_the_retry_is_bounded_and_subject_to_the_budget(tmp_path):
    # Both the attempt and its retry are killed and report nothing: one retry, no more.
    twice = sim(bad_exit(-9), bad_exit(-9, attempt="var.1.r1"))
    both = reporting(nothing, attempts=("var.1", "var.1.r1"))
    run = with_worker(campaign(tmp_path / "twice", settings=twice), both)
    run.run()
    assert retries_of(run, "var.1") == ["var.1.r1"]
    assert retries_of(run, "var.1.r1") == []
    assert completion_of(run, "var.1.r1")["payload"]["transient"] is True
    # With no trial left there is no retry, and the completion says why.
    tight = campaign(
        tmp_path / "tight", settings=sim(bad_exit(-9)), **{"task/budgets/max_trials": 2}
    )
    with_worker(tight, reporting(nothing)).run()
    done = completion_of(tight, "var.1")["payload"]
    assert done["transient"] is True and done["no_retry"] == "max_trials"
    assert retries_of(tight, "var.1") == []


@pytest.mark.parametrize("mode", ["after the failure", "after the retry is reserved"])
def test_r2_02_the_retry_happens_once_across_a_restart(tmp_path, mode):
    settings = sim(bad_exit(-9), duration_polls=3)
    kind = reporting(nothing)
    if mode == "after the failure":
        run = interrupted_with(tmp_path, "completion", 1, "after", kind, settings)
        assert completion_of(run, "var.1")["payload"]["transient"] is True
        assert retries_of(run, "var.1") == []
    else:
        run = interrupted_with(tmp_path, "reservation", 2, "after", kind, settings)
        assert retries_of(run, "var.1") == ["var.1.r1"]
    resume(run)
    assert retries_of(run, "var.1") == ["var.1.r1"]
    assert result_of(run, "var.1.r1")["outcome"] == "improved"
    assert retries_of(run, "var.1.r1") == []
    check_invariants(run)


def test_r2_02_a_killed_job_found_by_a_restarted_controller_is_settled_the_same(tmp_path):
    """The lookup of a new process finds the job ended by a signal, with no report."""
    settings = sim(bad_exit(-9), duration_polls=1)
    run = interrupted_with(tmp_path, "dispatch", 1, "after", reporting(nothing), settings)
    held = run.worker.lookup(job_of(run, "var.1")["lease"])
    while not held.finished:
        run.worker.poll(held.job)
        held = run.worker.lookup(job_of(run, "var.1")["lease"])
    assert (held.exit_code, held.report) == (-9, None)
    resume(run)
    done = completion_of(run, "var.1")["payload"]
    assert (done["status"], done["transient"]) == ("failed", True)
    assert retries_of(run, "var.1") == ["var.1.r1"]
    check_invariants(run)


@pytest.mark.parametrize("exit_code", [0, None])
@pytest.mark.parametrize("change", [nothing, without("checks")])
def test_r2_02_a_clean_or_unknown_exit_still_needs_a_usable_report(tmp_path, exit_code, change):
    """Running the job again would report the same, whatever the worker says of it."""
    settings = sim(bad_exit(exit_code, transient=True))
    kind = reporting(change, transient=True)
    run = with_worker(campaign(tmp_path, settings=settings), kind)
    run.run()
    done = completion_of(run, "var.1")["payload"]
    assert (done["status"], done["code"]) == ("failed", "infrastructure.tool_error")
    assert done["transient"] is False
    assert retries_of(run, "var.1") == []
    assert result_of(run, "var.1")["execution"] == {"status": "succeeded", "exit_code": exit_code}
    assert result_of(run, "var.1")["outcome"] == "infrastructure_error"


@pytest.mark.parametrize("code", [256, -65, "1", 1.5, True])
def test_r2_02_a_malformed_exit_stays_a_quarantine_with_or_without_a_report(tmp_path, code):
    run = with_worker(campaign(tmp_path, settings=sim(bad_exit(code))), reporting(nothing))
    run.run()
    found_ = [e["payload"] for e in run.of("reconciliation") if e["attempt"] == "var.1"]
    assert [p["reason"] for p in found_ if p["finding"] == "quarantined"] == ["malformed_status"]
    assert result_of(run, "var.1")["execution"] == {"status": "quarantined", "exit_code": None}
    assert retries_of(run, "var.1") == []


def test_r2_02_an_intact_report_with_a_clean_exit_is_still_graded(tmp_path):
    run = with_worker(campaign(tmp_path), reporting(lambda report: report))
    state = run.run()
    assert result_of(run, "var.1")["outcome"] == "improved"
    assert state.nomination["attempt"] == "var.1"


# == 34 == a reply that gave no proposal caused no accepted work ===============================

NO_PROPOSAL = ("result-policy-timeout", "result-policy-lost", "result-rejected-format")
ACCEPTED_WORK = ("proposals", "trials", "promotions")


def test_34_the_reproduction_of_the_issue():
    for name in ("result-policy-timeout", "result-rejected-format"):
        valid = load(name)
        assert not check_record(valid)
        for member in (*ACCEPTED_WORK, "retry_of"):
            changed = json.loads(json.dumps(valid))
            if member == "retry_of":
                changed[member] = "var.1"
            else:
                changed["costs"][member] = 1
            assert check_record(changed), (name, member)
    lost = load("result-policy-timeout")
    lost.update(
        outcome="infrastructure_error",
        rejection_code="infrastructure.policy_lost",
        idempotency_key="already-keyed",
    )
    lost["execution"]["status"] = "failed"
    lost["costs"].update(proposals=1, trials=1)
    assert check_record(lost)


@pytest.mark.parametrize("name", NO_PROPOSAL)
@pytest.mark.parametrize("member", ACCEPTED_WORK)
@pytest.mark.parametrize("charge", [1, 2, 7])
def test_34_no_accepted_work_is_charged_to_a_reply_that_gave_no_proposal(name, member, charge):
    record = load(name)
    assert check_record(record) == []
    record["costs"][member] = charge
    assert found(record) == {("semantic.no_proposal_charged", f"/costs/{member}")}
    # Adding a key does not make the statement true.
    record["idempotency_key"] = "already-keyed"
    assert ("semantic.no_proposal_charged", f"/costs/{member}") in found(record)


@pytest.mark.parametrize("name", NO_PROPOSAL)
def test_34_a_reply_that_gave_no_proposal_is_no_retry(name):
    record = load(name)
    record["retry_of"] = "var.1"
    assert found(record) == {("semantic.no_proposal_retry", "/retry_of")}


@pytest.mark.parametrize("status", ["failed", "succeeded", "cancelled", "lost", "quarantined"])
def test_34_a_lost_policy_dispatched_nothing(status):
    record = load("result-policy-lost")
    record["execution"] = {"status": status, "exit_code": None}
    # A dispatched job needs a key, so the record is given one: the job itself is the fault.
    record["idempotency_key"] = "already-keyed"
    assert found(record) == {("semantic.no_proposal_with_job", "/execution/status")}
    # Without the key the schema refuses it first, as it did before.
    del record["idempotency_key"]
    assert found(record) == {("required", "")}


def test_34_the_other_two_already_refused_a_job_and_still_do():
    timeout = load("result-policy-timeout")
    timeout["execution"] = {"status": "timed_out", "exit_code": None}
    timeout["idempotency_key"] = "already-keyed"
    assert found(timeout) == {("semantic.timeout_with_job", "/rejection_code")}
    unparsed = load("result-rejected-format")
    unparsed["execution"] = {"status": "failed", "exit_code": None}
    unparsed["idempotency_key"] = "already-keyed"
    assert found(unparsed) == {("const", "/execution/status")}


def test_34_every_contradiction_is_reported_on_its_own_member():
    record = load("result-policy-lost")
    record["costs"].update(proposals=1, trials=1, promotions=1)
    record["retry_of"] = "var.1"
    record["execution"] = {"status": "failed", "exit_code": None}
    record["idempotency_key"] = "already-keyed"
    assert found(record) == {
        ("semantic.no_proposal_with_job", "/execution/status"),
        ("semantic.no_proposal_charged", "/costs/proposals"),
        ("semantic.no_proposal_charged", "/costs/trials"),
        ("semantic.no_proposal_charged", "/costs/promotions"),
        ("semantic.no_proposal_retry", "/retry_of"),
    }


@pytest.mark.parametrize("name", NO_PROPOSAL)
def test_34_the_turn_and_the_tokens_of_a_lost_reply_are_still_charged(name):
    record = load(name)
    record["costs"].update(turns=1, tokens_in=1840, tokens_out=212, wall_seconds=30.0)
    record["revisions"]["model"] = "model-2027-01"
    record["sampling"] = {"constrained": None}
    issues = found(record)
    assert not {code for code, _ in issues if code.startswith("semantic.no_proposal")}, issues


def test_34_accepted_work_keeps_its_charges_and_its_lineage():
    """Retries, withdrawn reservations and reads followed a proposal that was read."""
    for name in ("result-withdrawn", "result-read-undelivered", "result-improved"):
        assert check_record(load(name)) == [], name
    retry = load("result-improved")
    retry.update(attempt="place.1.r1", retry_of="place.1")
    assert check_record(retry) == []
    failed = load("result-improved")
    failed.update(
        outcome="infrastructure_error",
        rejection_class="infrastructure",
        rejection_code="infrastructure.tool_error",
        retry_of="place.0",
        measurements=[],
        artifacts=[],
    )
    failed["execution"] = {"status": "failed", "exit_code": 1}
    assert check_record(failed) == []
    withdrawn = load("result-withdrawn")
    withdrawn["costs"]["proposals"] = 1
    assert check_record(withdrawn) == []


def test_34_what_the_controller_writes_for_an_unusable_reply_is_valid(tmp_path):
    """A reply that is not JSON, a policy that is silent and one that dies: a turn each."""
    runs = [
        campaign(tmp_path / "raw", [{"raw": "not json"}], driver=fault_policy),
        campaign(
            tmp_path / "silent", [{"hang": True}], driver=fault_policy, **{"task/limits": QUICK}
        ),
        campaign(tmp_path / "gone", [{"exit": 0}], driver=fault_policy),
    ]
    seen = set()
    for run in runs:
        run.run()
        for result in run.results():
            assert check_record(result) == [], result["attempt"]
            code = result.get("rejection_code")
            if result["outcome"] != "rejected_format" and code not in (
                "infrastructure.policy_timeout",
                "infrastructure.policy_lost",
            ):
                continue
            seen.add(code if result["outcome"] != "rejected_format" else "rejected_format")
            costs = result["costs"]
            assert (costs["turns"], costs["proposals"], costs["trials"]) == (1, 0, 0)
            assert costs["promotions"] == 0 and result["retry_of"] is None
            assert result["execution"]["status"] == "not_dispatched"
    assert seen == {
        "rejected_format",
        "infrastructure.policy_timeout",
        "infrastructure.policy_lost",
    }


def test_34_a_campaign_with_retries_and_reads_still_writes_valid_results(tmp_path):
    """The rule reaches no result that followed an accepted proposal."""
    retried = campaign(tmp_path / "retried", settings=sim(bad_exit(-9)))
    retried.run()
    assert result_of(retried, "var.1.r1")["retry_of"] == "var.1"
    read = campaign(tmp_path / "read", [READ, variant(0.6), STOP])
    read.run()
    assert "read" in {result["outcome"] for result in read.results()}
    for run in (retried, read):
        for result in run.results():
            assert check_record(result) == [], result["attempt"]


def test_34_the_examples_show_each_contradiction():
    expected = json.loads((ROOT / "schemas/examples/invalid/expected.json").read_text())
    for kind in ("unanswered", "unparsed"):
        for member in ACCEPTED_WORK:
            entry = expected[f"result-{kind}-charged-{member}.json"]
            assert entry["code"] == "semantic.no_proposal_charged"
        assert expected[f"result-{kind}-as-a-retry.json"]["code"] == "semantic.no_proposal_retry"
    lost = expected["result-policy-lost-with-job.json"]
    assert lost["code"] == "semantic.no_proposal_with_job"


# == 35 == a quarantined result never carries the worker's exit status =========================


def test_35_the_reproduction_of_the_issue(tmp_path):
    fault = {"attempt": "var.1", "kind": "wrong_identity", "where": "lookup"}
    run = interrupted(
        tmp_path, "dispatch", 1, "after", settings=sim(fault), **{"task/budgets/max_trials": 2}
    )
    job = job_of(run, "var.1")
    status = run.worker.poll(job["job"])
    while not status.finished:
        status = run.worker.poll(job["job"])
    seen = run.worker.lookup(job["lease"])
    # The answer reports a clean exit, under another identity.
    assert (seen.state, seen.exit_code) == ("succeeded", 0)
    assert seen.job != job["job"]
    resume(run)
    assert result_of(run, "var.1")["execution"] == {"status": "quarantined", "exit_code": None}


@pytest.mark.parametrize("where", ["submit", "lookup", "poll", "cancel"])
def test_35_no_quarantine_records_an_exit_status(tmp_path, where):
    """Whichever call the foreign answer came from, and whatever exit status it carried."""
    fault = {"attempt": "var.1", "kind": "wrong_identity", "where": where, "exit_code": 0}
    if where == "lookup":
        run = interrupted(tmp_path, "dispatch", 1, "after", settings=sim(fault))
        resume(run)
    elif where == "cancel":
        run = campaign(tmp_path, settings=sim({**fault, "hang": True}), **SHORT_STEP)
        run.run()
    else:
        run = campaign(tmp_path, settings=sim(fault))
        run.run()
    assert result_of(run, "var.1")["execution"] == {"status": "quarantined", "exit_code": None}
    assert "exit_code" not in completion_of(run, "var.1")["payload"]


@pytest.mark.parametrize("code", [256, -65, "0"])
def test_35_a_malformed_status_is_quarantined_without_an_exit_status(tmp_path, code):
    run = campaign(tmp_path, settings=sim(bad_exit(code)))
    run.run()
    assert result_of(run, "var.1")["execution"] == {"status": "quarantined", "exit_code": None}


def test_35_the_two_tables_of_the_engine_document_agree():
    text = (DOCS / "engine.md").read_text(encoding="utf-8")
    first = text.split("Each result records what became of its job in `execution`:", 1)[1]
    first = first.split("**Exit status.**", 1)[0]
    row = next(line for line in first.splitlines() if "`quarantined`" in line and "|" in line)
    assert "`null`, always" in row and "As reported" not in row
    assert "As reported, else `null`" not in first
    second = text.split("What is recorded of an exit status depends", 1)[1].split("\n**", 1)[0]
    row = next(line for line in second.splitlines() if line.startswith("| `quarantined`"))
    assert "`null`" in row


def test_r2_the_recovery_notes_say_what_the_ledger_cannot_bring_back():
    text = (DOCS / "engine.md").read_text(encoding="utf-8")
    recovery = text.split("\n## Recovery", 1)[1].split("\n## ", 1)[0]
    assert "**What recovery cannot bring back.**" in recovery
    assert "did not live to record" in recovery


# == 36 == an interval that cannot be slept is refused before anything exists ===============

TOO_LONG = "must be at most 3600 seconds"
NOT_POSITIVE = "must be a positive number of seconds"
UNUSABLE = [
    ("inf", TOO_LONG),
    ("1e999", TOO_LONG),
    ("1e40", TOO_LONG),
    ("3600.5", TOO_LONG),
    ("nan", NOT_POSITIVE),
    ("-1", NOT_POSITIVE),
    ("0", NOT_POSITIVE),
    ("-inf", NOT_POSITIVE),
]
POLICY = [sys.executable, str(GRID), "--points", "2"]
FIVE_POLLS = {"optimum": {"place.density": 0.6}, "duration_polls": 5}


def run_command(tmp_path, interval: str) -> tuple[list[str], Path]:
    (tmp_path / "manifest.json").write_bytes(canonical_bytes(manifest()))
    (tmp_path / "sim.json").write_text(json.dumps(FIVE_POLLS), encoding="utf-8")
    root = tmp_path / "campaign"
    command = [
        "run", str(tmp_path / "manifest.json"), "--dir", str(root),
        "--worker-config", str(tmp_path / "sim.json"), "--poll-interval", interval,
        "--", *POLICY,
    ]  # fmt: skip
    if interval == "-inf":
        # Written apart, this one reads as an option and never reaches the check.
        command[6:8] = ["--poll-interval=-inf"]
    return command, root


def no_worker(monkeypatch, ledger=False):
    """Make any use of a worker, and on request of the ledger, a failure of the test."""

    def refuse(*_args, **_kwargs):
        raise AssertionError("the command went on to use what it should not have touched")

    monkeypatch.setattr(SimWorker, "__init__", refuse)
    if ledger:
        monkeypatch.setattr(CampaignStore, "open", refuse)


@pytest.mark.parametrize(("value", "reason"), UNUSABLE)
def test_36_run_refuses_an_interval_it_could_not_sleep(
    tmp_path, capsys, monkeypatch, value, reason
):
    """The issue's values: a usage error, no campaign directory and no job."""
    command, root = run_command(tmp_path, value)
    no_worker(monkeypatch)
    assert main(command) == 2
    assert capsys.readouterr().err.strip() == f"--poll-interval {reason}"
    assert not root.exists(), "nothing was created, so nothing is left to resume"


def test_36_a_usable_interval_runs_and_is_saved_as_given(tmp_path, capsys):
    from pilot.controller.clock import MAX_POLL_SECONDS

    command, root = run_command(tmp_path, "0.01")
    assert main(command) == 0
    assert json.loads((root / "run.json").read_text(encoding="utf-8"))["poll_interval"] == 0.01
    assert main(["resume", str(root)]) == 0, "a closed campaign with a usable binding resumes"
    assert "nominated" in capsys.readouterr().out
    assert MAX_POLL_SECONDS == 3600 and f"at most {MAX_POLL_SECONDS:g}" in TOO_LONG


@pytest.mark.parametrize(
    ("value", "reason"),
    [
        (0.01, None),
        (1, None),
        (3600, None),
        (3600.0, None),
        (5e-324, None),
        (3600.0000001, TOO_LONG),
        (1e40, TOO_LONG),
        (10**400, TOO_LONG),
        (math.inf, TOO_LONG),
        (math.nan, NOT_POSITIVE),
        (0, NOT_POSITIVE),
        (-0.0, NOT_POSITIVE),
        (-1, NOT_POSITIVE),
        (-math.inf, NOT_POSITIVE),
        (True, NOT_POSITIVE),
        ("1", NOT_POSITIVE),
        (None, NOT_POSITIVE),
        ([1], NOT_POSITIVE),
    ],
)
def test_36_one_check_says_what_an_interval_must_be(value, reason):
    from pilot.controller.clock import interval_problem

    assert interval_problem(value) == reason


@pytest.mark.parametrize("value", [math.inf, 1e40, 3600.5, math.nan, 0, -1])
def test_36_the_engine_refuses_the_interval_before_it_touches_the_campaign(tmp_path, value):
    """Whoever builds the engine: it is refused where nothing has been recorded yet."""
    run = campaign(tmp_path)
    with pytest.raises(EngineError, match="the poll interval must be"):
        run.run(poll_interval=value)
    assert run.kinds() == ["campaign_frozen"] and not run.jobs()


def in_flight_on_disk(tmp_path) -> Path:
    """A campaign directory as ``pilot run`` leaves it when it dies with its first job running."""
    root = tmp_path / "campaign"
    record = manifest()
    binding = {
        "policy": POLICY,
        "worker": {"kind": "sim", "config": FIVE_POLLS},
        "poll_interval": 0.01,
    }
    store = CampaignStore.create(root, record)
    (root / "run.json").write_text(json.dumps(binding, indent=2) + "\n", encoding="utf-8")
    freeze(store, 1)
    store.close()
    store = CrashingStore.open(root)
    store.crash_at, store.mode = 3, "after"
    try:
        with pytest.raises(Crash, match="dispatch"):
            Engine(store, SimWorker(root / "worker", record, FIVE_POLLS), POLICY).run()
    finally:
        store.close()
    return root


def on_disk(root) -> dict:
    """Everything a refused command must leave as it was."""
    store = CampaignStore.open(root)
    try:
        events = store.events()
    finally:
        store.close()
    jobs = {path.name: path.read_bytes() for path in sorted((root / "worker").glob("*.json"))}
    return {"events": events, "jobs": jobs, "policy": (root / "policy").exists()}


def save_interval(root, text: str) -> None:
    """Put ``text`` where the saved interval is, as JSON text, which may be no number."""
    binding = json.loads((root / "run.json").read_text(encoding="utf-8"))
    binding["poll_interval"] = "@@"
    saved = json.dumps(binding, indent=2).replace('"@@"', text)
    (root / "run.json").write_text(saved + "\n", encoding="utf-8")


@pytest.mark.parametrize(
    ("saved", "reason"),
    [
        ("Infinity", TOO_LONG),
        ("1e999", TOO_LONG),
        ("1e+40", TOO_LONG),
        ("3600.5", TOO_LONG),
        ("NaN", NOT_POSITIVE),
        ("-1", NOT_POSITIVE),
        ("0", NOT_POSITIVE),
        ("-Infinity", NOT_POSITIVE),
        ('"0.5"', NOT_POSITIVE),
        ("null", NOT_POSITIVE),
        ("true", NOT_POSITIVE),
    ],
)
def test_36_resume_refuses_a_saved_interval_before_any_side_effect(
    tmp_path, capsys, monkeypatch, saved, reason
):
    """What an earlier build saved, and anything an edit could leave there."""
    root = in_flight_on_disk(tmp_path)
    save_interval(root, saved)
    before = on_disk(root)
    assert [event["kind"] for event in before["events"]][-1] == "dispatch"
    with monkeypatch.context() as patched:
        no_worker(patched, ledger=True)
        assert main(["resume", str(root)]) == 2
    message = capsys.readouterr().err.strip()
    assert f'"poll_interval" in run.json {reason}' in message
    assert "correct the value" in message and "Traceback" not in message
    assert message.count("\n") == 0, "one line says what to do"
    assert on_disk(root) == before

    # Correcting the one value is all it takes, and the job that was running is not sent again.
    save_interval(root, "0.01")
    assert main(["resume", str(root)]) == 0
    after = on_disk(root)
    assert [event["kind"] for event in after["events"]].count("dispatch") == 3
    assert after["events"][: len(before["events"])] == before["events"]
    assert len(after["jobs"]) == 3 and set(before["jobs"]) <= set(after["jobs"])


def test_36_a_binding_without_an_interval_keeps_the_default(tmp_path, capsys):
    root = in_flight_on_disk(tmp_path)
    binding = json.loads((root / "run.json").read_text(encoding="utf-8"))
    del binding["poll_interval"]
    (root / "run.json").write_text(json.dumps(binding), encoding="utf-8")
    assert main(["resume", str(root)]) == 0
    capsys.readouterr()


def test_36_a_directory_without_a_ledger_is_still_reported_as_that(tmp_path, capsys):
    (tmp_path / "run.json").write_text('{"policy": ["x"], "poll_interval": -1}', encoding="utf-8")
    assert main(["resume", str(tmp_path)]) == 1
    assert "does not exist" in capsys.readouterr().err


def test_36_the_option_and_the_document_state_the_range(capsys):
    with pytest.raises(SystemExit):
        main(["run", "--help"])
    assert "above 0, at most 3600" in " ".join(capsys.readouterr().out.split())
    text = (DOCS / "engine.md").read_text(encoding="utf-8")
    commands = text.split("\n## Commands", 1)[1].split("\n## ", 1)[0]
    assert "[--poll-interval SECONDS]" in commands
    for phrase in (
        "above 0 and at most 3600",
        "before the campaign directory exists",
        "before it opens the ledger",
        "exits with status 2",
    ):
        assert phrase in commands, phrase


# == 37 == the step deadline does not move with the poll interval ===========================

STEP_OF_ONE = {"measurement/timeouts": {"step_seconds": 1, "episode_seconds": 100}}
CADENCES = [0.25, 0.5, 1.0, 30.0, 3600.0]


def on_a_clock(run, seconds, deaf=lambda elapsed: False, obeys=True, clock=None):
    """Make each job of ``run`` end ``seconds`` after its start on the controller's clock.

    How often the job is polled changes nothing about when it ends, which is
    what a real job is like. The clock of the campaign moves only when the
    controller waits. Returned is every poll and cancel the worker received,
    with the time since the job was submitted. ``deaf`` says at which of
    those times a poll goes unanswered, and a worker that does not obey
    leaves a job running when asked to cancel it. Another ``clock`` than a
    manual one makes the waits real.
    """
    clock = run.clock = clock or ManualClock()
    began: dict[str, float] = {}
    calls: list[tuple[str, float]] = []

    class Timed(SimWorker):
        def _age(self, job: str) -> float:
            elapsed = clock.monotonic() - began[job]
            self.config["duration_polls"] = 1 if elapsed >= seconds else 10**9
            return elapsed

        def submit(self, lease, spec):
            status = super().submit(lease, spec)
            began.setdefault(status.job, clock.monotonic())
            return status

        def lookup(self, lease):
            status = super().lookup(lease)
            if status is not None and status.state == "running":
                self._age(status.job)
                SimWorker.poll(self, status.job)  # what the job did meanwhile
            return super().lookup(lease)

        def poll(self, job):
            elapsed = self._age(job)
            calls.append(("poll", elapsed))
            if deaf(elapsed):
                raise WorkerError("the worker did not answer", transient=True)
            return super().poll(job)

        def cancel(self, job):
            calls.append(("cancel", self._age(job)))
            if deaf(calls[-1][1]):
                raise WorkerError("the worker did not answer", transient=True)
            return super().cancel(job) if obeys else SimWorker.poll(self, job)

    with_worker(run, Timed)
    return calls


def timed(tmp_path, seconds, **options):
    run = campaign(tmp_path, **STEP_OF_ONE)
    return run, on_a_clock(run, seconds, **options)


def of_the_baseline(calls):
    """The calls about the first job, which starts when the clock reads zero."""
    rest = calls[1:]
    end = next((i + 1 for i, call in enumerate(rest) if call == ("poll", 0.0)), len(calls))
    return calls[:end]


def timed_out(run, attempt="base.0"):
    completion = completion_of(run, attempt)["payload"]
    result = result_of(run, attempt)
    return (
        completion["status"] == "timed_out"
        and completion["code"] == "infrastructure.step_timeout"
        and result["outcome"] == "timed_out"
        and result["execution"]["status"] == "timed_out"
    )


@pytest.mark.parametrize("interval", [0.25, 30.0])
def test_37_the_reproduction_of_the_issue(tmp_path, interval):
    """A job that needs two seconds, a deadline of one: the cadence decides nothing."""
    run, calls = timed(tmp_path, 2)
    state = run.run(poll_interval=interval)
    assert timed_out(run) and state.baseline is None
    assert [at for call, at in calls if call == "cancel"] == [1.0]
    assert run.clock.monotonic() == 1.0, "the controller did not wait past the deadline"
    check_invariants(run)


@pytest.mark.parametrize("seconds", [0.5, 1.0, 1.25, 2.0, 500.0])
@pytest.mark.parametrize("interval", CADENCES)
def test_37_whether_a_job_was_in_time_does_not_depend_on_the_cadence(tmp_path, interval, seconds):
    run, calls = timed(tmp_path, seconds)
    run.run(poll_interval=interval)
    assert result_of(run, "base.0")["outcome"] == ("baseline" if seconds <= 1 else "timed_out")
    polls = [at for call, at in of_the_baseline(calls) if call == "poll"]
    assert max(polls) <= 1.0, "no poll is sent after the one made at the deadline"
    assert ("cancel", 1.0) in calls or seconds <= 1
    check_invariants(run)


@pytest.mark.parametrize("interval", [0.25, 30.0])
def test_37_an_answer_in_time_is_kept(tmp_path, interval):
    """The control: a job that ends in time is scored, and is not waited for any longer."""
    run, calls = timed(tmp_path, 0.5)
    state = run.run(poll_interval=interval)
    assert state.baseline == "base.0" and state.closed
    assert [result["outcome"] for result in run.results()][:2] == ["baseline", "improved"]
    assert not [call for call in calls if call[0] == "cancel"] and not run.of("cancellation")
    assert max(at for _call, at in calls) <= 1.0


def test_37_the_poll_made_at_the_deadline_is_the_last_that_can_end_a_job_in_time(tmp_path):
    """The rule the engine document states, at its edge."""
    run, calls = timed(tmp_path / "at", 1.0)
    run.run(poll_interval=30)
    assert of_the_baseline(calls) == [("poll", 0.0), ("poll", 1.0)]
    assert result_of(run, "base.0")["outcome"] == "baseline"

    run, calls = timed(tmp_path / "after", 1.25)
    run.run(poll_interval=30)
    assert calls == [("poll", 0.0), ("poll", 1.0), ("cancel", 1.0)]
    assert timed_out(run)


def test_37_a_wait_is_cut_to_what_is_left_of_the_step(tmp_path):
    run, calls = timed(tmp_path, 2)
    run.run(poll_interval=0.75)
    assert calls == [("poll", 0.0), ("poll", 0.75), ("poll", 1.0), ("cancel", 1.0)]


def test_37_a_poll_that_failed_is_not_repeated_past_the_deadline(tmp_path):
    """The retry of a transient failure is a wait like any other."""
    run, calls = timed(tmp_path, 2, deaf=lambda elapsed: elapsed == 0.0)
    run.run(poll_interval=30)
    assert calls == [("poll", 0.0), ("poll", 1.0), ("cancel", 1.0)]
    assert timed_out(run)


def test_37_a_repeated_poll_answered_in_time_still_counts(tmp_path):
    run, calls = timed(tmp_path, 0.5, deaf=lambda elapsed: elapsed == 0.0)
    state = run.run(poll_interval=30)
    assert of_the_baseline(calls)[:2] == [("poll", 0.0), ("poll", 1.0)]
    assert result_of(run, "base.0")["outcome"] == "baseline" and state.closed


def test_37_a_poll_that_fails_at_the_deadline_ends_the_step(tmp_path):
    """Nothing says the job ended in time, so the controller does not ask again."""
    run, calls = timed(tmp_path, 0.5, deaf=lambda elapsed: elapsed == 1.0)
    # The job had ended, and the cancel call is what says so. It is a timeout all the same.
    with pytest.raises(EngineError, match="may still be running"):
        run.run(poll_interval=30)
    assert calls == [("poll", 0.0), ("poll", 1.0), ("cancel", 1.0)]
    assert run.of("cancellation")[0]["payload"]["reason"] == "deadline"
    run.clock.advance(5)
    resume(run)
    assert timed_out(run) and job_of(run, "base.0")["state"] == "succeeded"


def test_37_a_worker_silent_up_to_the_deadline_is_a_timeout_and_not_a_new_start(tmp_path):
    """Out of time before out of patience: stopping there would hand the job a new step."""
    run, calls = timed(tmp_path, 2, deaf=lambda elapsed: elapsed < 1.0)
    with pytest.raises(EngineError, match="stopped answering"):
        run.run(poll_interval=0.25)
    assert [at for _call, at in calls] == [0.0, 0.25, 0.5] and not run.of("cancellation")

    run, calls = timed(tmp_path / "longer", 2, deaf=lambda elapsed: elapsed < 1.0)
    run.run(poll_interval=0.75)
    assert calls == [("poll", 0.0), ("poll", 0.75), ("poll", 1.0), ("cancel", 1.0)]
    assert timed_out(run)

    run, calls = timed(tmp_path / "silent", 2, deaf=lambda elapsed: True)
    with pytest.raises(EngineError, match="may still be running"):
        run.run(poll_interval=0.75)
    assert calls[-1] == ("cancel", 1.0) and len(calls) == 4
    assert run.of("cancellation")[0]["payload"]["reason"] == "deadline"


def test_37_a_later_answer_does_not_turn_an_overdue_job_into_a_success(tmp_path):
    """The worker does not stop the job, and the job then reports a clean success."""
    run, calls = timed(tmp_path, 5, obeys=False)
    state = run.run(poll_interval=30)
    assert calls == [("poll", 0.0), ("poll", 1.0), ("cancel", 1.0), ("poll", 31.0)]
    assert job_of(run, "base.0")["state"] == "succeeded"
    assert timed_out(run) and state.baseline is None
    assert not [e for e in run.of("grade") if e.get("attempt") == "base.0"]
    check_invariants(run)


def test_37_the_wait_for_a_cancelled_job_to_stop_keeps_its_own_count(tmp_path):
    """Confirmation is not part of the step: it is polled at the full interval, 20 times."""
    run, calls = timed(tmp_path, 10_000, obeys=False)
    with pytest.raises(EngineError, match="still running"):
        run.run(poll_interval=30)
    assert [at for call, at in calls if call == "poll"][2:] == [1.0 + 30 * n for n in range(1, 21)]
    run.clock.advance(20_000)
    resume(run)
    assert timed_out(run) and job_of(run, "base.0")["state"] == "succeeded"


def killed_at(tmp_path, kind, mode, seconds, **options):
    """A campaign on a clock whose controller died at its first event of ``kind``."""
    probe, _calls = timed(tmp_path / "probe", seconds)
    with contextlib.suppress(EngineError):
        probe.run(**options)
    at = probe.kinds().index(kind)
    run, calls = timed(tmp_path / "run", seconds)
    store = run.store(CrashingStore.open)
    store.crash_at, store.mode = at, mode
    try:
        with pytest.raises(Crash, match=kind):
            run.engine(store, **options).run()
    finally:
        store.close()
    return run, calls


@pytest.mark.parametrize("interval", [0.25, 30.0])
def test_37_a_restart_while_the_cancellation_is_pending_keeps_the_timeout(tmp_path, interval):
    """The cancellation is recorded, the process dies, and the job ends cleanly meanwhile."""
    run, calls = killed_at(tmp_path, "cancellation", "after", 2, poll_interval=interval)
    assert not [call for call in calls if call[0] == "cancel"], "the worker was never asked"
    run.clock.advance(60)
    asked = len(calls)
    run.worker = run.new_worker()
    state = run.run(poll_interval=interval)
    assert job_of(run, "base.0")["state"] == "succeeded"
    assert timed_out(run) and state.baseline is None and state.closed
    assert calls[asked:] == [], "the answer that found the job ended is the confirmation"
    assert run.of("reconciliation")[0]["payload"]["finding"] == "collected"
    check_invariants(run)


@pytest.mark.parametrize(("wait", "ended"), [(0.5, "cancelled"), (400, "succeeded")])
@pytest.mark.parametrize("interval", [0.25, 30.0])
def test_37_a_cancellation_the_worker_did_not_confirm_keeps_the_timeout(
    tmp_path, interval, wait, ended
):
    """Resumed while the job still runs, or after it ended by itself: a timeout both times."""
    run, calls = timed(tmp_path, 2, deaf=lambda elapsed: elapsed == 1.0)
    with pytest.raises(EngineError, match="may still be running"):
        run.run(poll_interval=interval)
    assert run.state().in_flight().cancelling == "deadline"
    asked = len(calls)
    run.clock.advance(wait)
    run.worker = run.new_worker()
    state = run.run(poll_interval=interval)
    assert job_of(run, "base.0")["state"] == ended
    assert calls[asked:] == ([("cancel", 1.5)] if ended == "cancelled" else [])
    assert timed_out(run) and state.baseline is None and state.closed
    assert len(run.of("cancellation")) == 1 and len(run.of("completion")) == 1


def test_37_the_step_of_an_adopted_job_is_counted_from_its_adoption(tmp_path):
    """Adoption starts a wait, and that wait is bounded like the first one."""
    run, calls = killed_at(tmp_path / "running", "dispatch", "after", 2, poll_interval=30)
    run.worker = run.new_worker()
    run.run(poll_interval=30)
    assert run.of("reconciliation")[0]["payload"]["finding"] == "reattached"
    assert calls == [("poll", 0.0), ("poll", 1.0), ("cancel", 1.0)] and timed_out(run)

    # Ended while no controller was waiting: the answer that finds it settles it (issue 32).
    run, calls = killed_at(tmp_path / "ended", "dispatch", "after", 2, poll_interval=30)
    run.clock.advance(50)
    run.worker = run.new_worker()
    run.run(poll_interval=30)
    assert run.of("reconciliation")[0]["payload"]["finding"] == "collected"
    assert result_of(run, "base.0")["outcome"] == "baseline"
    assert ("poll", 50.0) not in calls


def test_37_a_final_answer_to_submit_is_in_time(tmp_path):
    """Issue 32 and this one together: nothing is waited for, so nothing is overdue."""
    run = campaign(tmp_path, settings=sim(duration_polls=0), **STEP_OF_ONE)
    run.clock = ManualClock()
    state = run.run(poll_interval=3600)
    assert state.closed and state.baseline == "base.0" and run.clock.monotonic() == 0.0


def test_37_the_engine_document_says_what_in_time_means():
    text = (DOCS / "engine.md").read_text(encoding="utf-8")
    rule = text.split("**In time.**", 1)[1].split("\n\n", 1)[0]
    for phrase in (
        "cut to the time that is left",
        "the poll sent when the deadline is reached",
        "whatever the poll interval",
        "cannot see when a job ended",
    ):
        assert phrase in rule, phrase
    clocks = text.split("### Two clocks", 1)[1].split("\n### ", 1)[0]
    assert "**In time.**" in clocks


# == R3-01 == a poll is sent only if the controller is awake for it ========================


def waking_late(run, late, when=lambda asked: True):
    """Make the controller of ``run`` wake ``late`` seconds after it asked to."""
    sleep = run.clock.sleep
    run.clock.sleep = lambda seconds: sleep(seconds + (late if when(seconds) else 0))


@pytest.mark.parametrize("lose_first", [False, True])
def test_r3_01_the_reproduction_of_the_finding(tmp_path, lose_first):
    """A step of one second, a job of two, and a controller that sleeps two seconds too long."""
    run, calls = timed(tmp_path, 2, deaf=lambda elapsed: lose_first and elapsed == 0)
    waking_late(run, 2)
    state = run.run(poll_interval=0.25)
    assert timed_out(run), (of_the_baseline(calls), result_of(run, "base.0")["outcome"])
    assert calls == [("poll", 0.0), ("cancel", 2.25)], "no poll was sent on waking"
    assert run.of("cancellation")[0]["payload"]["reason"] == "deadline"
    assert state.baseline is None and state.closed
    check_invariants(run)


@pytest.mark.parametrize("interval", [0.25, 30.0])
def test_r3_01_a_late_wake_is_a_timeout_even_if_the_job_is_found_done(tmp_path, interval):
    """The cancel call is what finds the finished job. It finishes a timeout."""
    run, calls = timed(tmp_path, 0.5, obeys=False)
    waking_late(run, 2)
    state = run.run(poll_interval=interval)
    assert [call for call, _at in calls] == ["poll", "cancel"]
    assert job_of(run, "base.0")["state"] == "succeeded"
    assert timed_out(run) and state.baseline is None
    assert not [e for e in run.of("grade") if e.get("attempt") == "base.0"]
    check_invariants(run)


@pytest.mark.parametrize(
    ("late", "sent"),
    [(0.0, True), (0.001, True), (0.125, True), (0.25, True), (0.2500001, False), (0.5, False)],
)
def test_r3_01_the_allowance_for_waking_late_is_a_bound(tmp_path, late, sent):
    """The poll due at the deadline is sent up to a quarter second late, and not later."""
    run, calls = timed(tmp_path, 0.5)
    waking_late(run, late)
    run.run(poll_interval=30)
    first = of_the_baseline(calls)
    if sent:
        assert first == [("poll", 0.0), ("poll", 1.0 + late)]
        assert result_of(run, "base.0")["outcome"] == "baseline"
    else:
        assert first[:2] == [("poll", 0.0), ("cancel", 1.0 + late)] and timed_out(run)


def test_r3_01_a_poll_sent_within_the_allowance_is_the_last(tmp_path):
    """Still running when asked a little late: no second question, whatever the interval."""
    run, calls = timed(tmp_path, 1.2)
    waking_late(run, 0.125)
    run.run(poll_interval=0.0625)
    asked = [at for call, at in calls if call == "poll"]
    assert max(asked) <= 1.25 and len([at for at in asked if at >= 1.0]) == 1
    assert calls[-1][0] == "cancel" and timed_out(run)


def test_r3_01_an_ordinary_wait_that_overruns_the_deadline_is_overdue_too(tmp_path):
    """Not only the wait that was cut: any wake past the deadline sends no poll."""
    run, calls = timed(tmp_path, 0.6)
    waking_late(run, 0.75, when=lambda asked: run.clock.monotonic() == 0.5)
    run.run(poll_interval=0.25)
    assert calls == [("poll", 0.0), ("poll", 0.25), ("poll", 0.5), ("cancel", 1.5)]
    assert timed_out(run)

    # Late, and still before the deadline: nothing is lost.
    run, calls = timed(tmp_path / "early", 0.6)
    waking_late(run, 0.4, when=lambda asked: run.clock.monotonic() == 0.25)
    run.run(poll_interval=0.25)
    assert of_the_baseline(calls) == [("poll", 0.0), ("poll", 0.25), ("poll", 0.9)]
    assert result_of(run, "base.0")["outcome"] == "baseline"


def test_r3_01_a_failed_poll_is_not_repeated_on_waking_late(tmp_path):
    """The wait before a repeat is a wait like any other."""
    run, calls = timed(tmp_path, 0.6, deaf=lambda elapsed: elapsed == 0.75)
    waking_late(run, 2, when=lambda asked: run.clock.monotonic() == 0.75)
    run.run(poll_interval=0.75)
    assert calls == [("poll", 0.0), ("poll", 0.75), ("cancel", 3.0)]
    assert timed_out(run)


@pytest.mark.parametrize("interval", [0.25, 30.0])
def test_r3_01_a_restart_after_a_late_wake_keeps_the_timeout(tmp_path, interval):
    """The cancellation the late wake recorded decides, whoever finishes it."""
    probe, _calls = timed(tmp_path / "probe", 2)
    waking_late(probe, 2)
    probe.run(poll_interval=interval)
    at = probe.kinds().index("cancellation")
    run, calls = timed(tmp_path / "run", 2)
    waking_late(run, 2)
    store = run.store(CrashingStore.open)
    store.crash_at, store.mode = at, "after"
    try:
        with pytest.raises(Crash, match="cancellation"):
            run.engine(store, poll_interval=interval).run()
    finally:
        store.close()
    assert calls == [("poll", 0.0)]
    run.worker = run.new_worker()
    state = run.run(poll_interval=interval)
    assert job_of(run, "base.0")["state"] == "succeeded"
    assert timed_out(run) and state.baseline is None and state.closed
    check_invariants(run)


REAL_STEP = {"measurement/timeouts": {"step_seconds": 0.5, "episode_seconds": 100}}


@pytest.mark.parametrize(("seconds", "outcome"), [(0.2, "baseline"), (30.0, "timed_out")])
def test_r3_01_on_a_real_clock_the_poll_due_at_the_deadline_is_sent(tmp_path, seconds, outcome):
    """A real sleep ends after the deadline, never on it. The allowance is what sends the poll."""
    run = campaign(tmp_path, [STOP], **REAL_STEP)
    calls = on_a_clock(run, seconds, clock=SystemClock())
    began = time.monotonic()
    run.run(poll_interval=30)
    assert time.monotonic() - began < 10, "the interval of thirty seconds was never slept"
    assert result_of(run, "base.0")["outcome"] == outcome
    polls = [at for call, at in calls if call == "poll"]
    assert len(polls) == 2 and polls[0] < 0.1
    assert 0.5 <= polls[1] <= 0.5 + 0.25 + 0.1, "sent on waking, just past the deadline"
    assert [call for call, _at in calls].count("cancel") == (outcome == "timed_out")


def test_r3_01_the_engine_document_states_the_allowance():
    from pilot.controller.engine import WAKE_GRACE

    assert WAKE_GRACE == 0.25
    text = (DOCS / "engine.md").read_text(encoding="utf-8")
    rule = text.split("**In time.**", 1)[1].split("\n\n", 1)[0]
    for phrase in (
        "reads the clock before every poll",
        "a quarter of a second",
        "wakes later than that",
        "never returns from a wait at the instant",
    ):
        assert phrase in rule, phrase


# == R3-02, 38 == the smallest gain is decided on the costs too ============================

OUT_OF_RANGE = {("semantic.score_out_of_range", "/score/gain")}


def mixed(pairs, stated: int) -> dict:
    """A verdict whose terms are ``(baseline steps, candidate)`` pairs, stated in steps."""
    verdict = load("verdict-ranked-l1")
    total = 0.0
    for term, (count, candidate) in zip(("energy", "performance", "area"), pairs, strict=True):
        ratio = math.log(count * STEP) - math.log(candidate)
        total += ratio
        verdict["score"][term].update(baseline=count * STEP, candidate=candidate, log_ratio=ratio)
    verdict["score"].update(log_gain=total / 3, gain=stated * STEP)
    return verdict


def out_of_range_both_ways(verdict: dict) -> bool:
    qualified = [issue.code for issue in qualify_verdict(verdict, load("campaign"))]
    return found(verdict) == OUT_OF_RANGE and qualified == ["semantic.score_out_of_range"]


def test_r3_02_the_reproduction_of_the_finding():
    d = math.nextafter(4.0, 0.0)
    assert (2 * STEP) / d == STEP
    assert accepted_both_ways(steps_of(2, d, 1))
    assert accepted_both_ways(steps_of(1, 2, 1))
    assert accepted_both_ways(steps_of(2, 4, 1))
    assert check_record(steps_of(1, 3, 1))


def test_38_the_reproduction_of_the_issue():
    """Its four rows: two spellings of half a step, a gain just above it and one below."""
    above = math.nextafter(4.0, 0.0)
    for count, candidate in [(1, 2), (2, 4), (2, above)]:
        assert accepted_both_ways(steps_of(count, candidate, 1)), (count, candidate)
    assert out_of_range_both_ways(steps_of(1, 3, 1))


@pytest.mark.parametrize(
    ("count", "candidate"),
    [(1, 2), (2, 4), (3, 6), (5, 10), (1024, 2048), (2**51, 2.0**52), (1, 2.0), (7, 14.0)],
)
def test_38_every_spelling_of_half_a_step_is_the_same_tie(count, candidate):
    """Half a step lies between zero and one step. Zero is no gain, so one step it is."""
    assert accepted_both_ways(steps_of(count, candidate, 1))
    assert refused_both_ways(steps_of(count, candidate, 2))
    assert check_record(steps_of(count, candidate, 0)), "a gain of zero is never stated"


@pytest.mark.parametrize(
    ("count", "candidate", "stated"),
    [
        (2, math.nextafter(4.0, 0.0), 1),
        (1, math.nextafter(2.0, 0.0), 1),
        (3, 4, 1),
        (1, 1, 1),
        (5, 4, 1),
        (7, 4, 2),
        (1, 1.5, 1),
    ],
)
def test_38_a_gain_above_half_a_step_has_its_nearest_double(count, candidate, stated):
    assert accepted_both_ways(steps_of(count, candidate, stated))
    assert refused_both_ways(steps_of(count, candidate, stated + 1))


@pytest.mark.parametrize(
    ("count", "candidate"),
    [(1, 3), (1, 2.5), (1, 2.0 + 2.0**-30), (2, 4.0 + 2.0**-28), (1, 1e10), (1, 9e15), (3, 7)],
)
def test_38_a_gain_below_half_a_step_still_underflows(count, candidate):
    """True underflow: zero is the nearest double, and zero is no gain."""
    for stated in (1, 2):
        assert out_of_range_both_ways(steps_of(count, candidate, stated)), stated


def test_38_the_allowance_at_the_first_midpoint_is_the_one_of_every_midpoint():
    """A writer's doubles can miss by 2**-38 of the gain, at the bottom as anywhere below."""
    assert accepted_both_ways(steps_of(1, 2.0 + 2.0**-40, 1)), "inside the allowance"
    assert out_of_range_both_ways(steps_of(1, 2.0 + 2.0**-34, 1)), "outside it"
    assert accepted_both_ways(steps_of(1, math.nextafter(2.0, 3.0), 1))


@pytest.mark.parametrize(
    ("pairs", "verdict"),
    [
        # Three different ratios whose geometric mean is exactly half a step.
        ([(1, 1), (1, 2), (1, 4)], "accepted"),
        ([(2, 1), (1, 4), (1, 4)], "accepted"),
        ([(4, 1), (1, 8), (1, 4)], "accepted"),
        # The same, with ratios whose logarithms do not add up to the tie in doubles:
        # in some order of the terms the exponential of their mean is zero.
        ([(2, 4), (1, 3), (3, 4)], "accepted"),
        ([(3, 6), (1, 3), (3, 4)], "accepted"),
        ([(1, 3), (3, 4), (3, math.nextafter(6.0, 0.0))], "accepted"),
        # Just above half a step, and well above it.
        ([(1, 1), (1, 2), (1, math.nextafter(4.0, 0.0))], "accepted"),
        ([(1, 1), (1, 2), (1, 3)], "accepted"),
        ([(8, 1), (1, 2), (1, 16)], "accepted"),
        # Below it: a quarter of a step, and a hair under the half.
        ([(1, 1), (1, 2), (1, 32)], "out of range"),
        ([(1, 1), (1, 2), (1, 4.0 + 2.0**-26)], "out of range"),
        ([(1, 2), (1, 3), (1, 5)], "out of range"),
    ],
)
def test_38_three_different_ratios_are_decided_on_their_product(pairs, verdict):
    for order in itertools.permutations(pairs):
        record = mixed(order, 1)
        if verdict == "accepted":
            assert accepted_both_ways(record), order
            assert refused_both_ways(mixed(order, 2)), order
        else:
            assert out_of_range_both_ways(record), order


def test_38_the_rest_of_the_range_is_as_it_was():
    """Ordinary gains, the normal range and the upper limit do not go through the new test."""
    assert accepted_both_ways(scored(2.0, 1.0, 2.0))
    assert accepted_both_ways(scored(1e-290, 1e10, 1e-300))
    assert refused_both_ways(scored(1e-290, 1e10, 1.001e-300))
    assert out_of_range_both_ways(scored(1e15, 1e-15, 1.0)), "above the largest number"
    assert accepted_both_ways(scored(1e-300, 1e15, 1e-315)), "small, and far above half a step"
    text = (DOCS / "contracts.md").read_text(encoding="utf-8")
    assert "below half a step" in text and "is decided on the cost ratios" in text


# == R3-03 == resume runs with the binding it checked ======================================


def watched(monkeypatch) -> tuple[list, list]:
    """Every ledger the command opened or created, and every one it closed."""
    made, closed = [], []
    init, close = CampaignStore.__init__, CampaignStore.close

    def remember(self, *args, **kwargs):
        init(self, *args, **kwargs)
        made.append(self)

    def forget(self):
        closed.append(self)
        close(self)

    monkeypatch.setattr(CampaignStore, "__init__", remember)
    monkeypatch.setattr(CampaignStore, "close", forget)
    return made, closed


def all_closed(stores) -> bool:
    made, closed = stores
    return bool(made) and all(any(store is one for one in closed) for store in made)


def edited_while_opening(monkeypatch, root, text):
    """Rewrite the saved interval at the moment the ledger is opened."""
    original = CampaignStore.open

    def open_after_edit(path):
        save_interval(root, text)
        return original(path)

    monkeypatch.setattr(CampaignStore, "open", staticmethod(open_after_edit))


def test_r3_03_the_reproduction_of_the_finding(tmp_path, monkeypatch):
    root = in_flight_on_disk(tmp_path)
    edited_while_opening(monkeypatch, root, "1e40")
    assert main(["resume", str(root)]) in (0, 2)


@pytest.mark.parametrize("text", ["1e40", "NaN", "-1", "null", '"soon"', "3600.5"])
def test_r3_03_resume_runs_with_the_binding_it_checked(tmp_path, capsys, monkeypatch, text):
    """The file changes while the ledger opens. The run uses what it read and checked."""
    root = in_flight_on_disk(tmp_path)
    before = on_disk(root)
    with monkeypatch.context() as patched:
        edited_while_opening(patched, root, text)
        stores = watched(patched)
        assert main(["resume", str(root)]) == 0
        assert all_closed(stores)
    output = capsys.readouterr()
    assert "nominated" in output.out and "Traceback" not in output.err
    after = on_disk(root)
    assert [event["kind"] for event in after["events"]].count("dispatch") == 3
    assert after["events"][: len(before["events"])] == before["events"]
    # The edit is still in the file, and the next command refuses it on entry.
    assert main(["resume", str(root)]) == 2
    assert '"poll_interval" in run.json' in capsys.readouterr().err


def test_r3_03_a_binding_that_turns_valid_while_opening_is_still_the_one_refused(
    tmp_path, capsys, monkeypatch
):
    """The other direction: what was read is what is judged."""
    root = in_flight_on_disk(tmp_path)
    save_interval(root, "1e40")
    before = on_disk(root)
    with monkeypatch.context() as patched:
        edited_while_opening(patched, root, "0.01")
        assert main(["resume", str(root)]) == 2
    assert "must be at most 3600 seconds" in capsys.readouterr().err
    assert on_disk(root) == before


def frozen_on_disk(tmp_path) -> Path:
    """A campaign directory that was frozen and never run: no worker directory yet."""
    root = tmp_path / "campaign"
    store = CampaignStore.create(root, manifest())
    freeze(store, 1)
    store.close()
    return root


@pytest.mark.parametrize("interval", [math.inf, 1e40, math.nan, 0, -1, "1", None])
def test_r3_03_execute_refuses_an_unusable_binding_before_the_worker_is_made(
    tmp_path, capsys, monkeypatch, interval
):
    """Whoever hands it over: a controlled status, a closed ledger and no worker."""
    root = frozen_on_disk(tmp_path)
    binding = {
        "policy": POLICY,
        "worker": {"kind": "sim", "config": {}},
        "poll_interval": interval,
    }
    stores = watched(monkeypatch)
    no_worker(monkeypatch)
    assert cli._execute(root, CampaignStore.open(root), binding) == 2
    assert all_closed(stores)
    error = capsys.readouterr().err
    assert '"poll_interval" must be' in error and "Traceback" not in error
    assert not (root / "worker").exists() and not (root / "policy").exists()


def test_r3_03_a_refusal_of_the_engine_is_a_status_and_not_a_traceback(
    tmp_path, capsys, monkeypatch
):
    """The engine refuses in its constructor. The command reports it and closes the ledger."""
    root = in_flight_on_disk(tmp_path)
    before = on_disk(root)

    def refuse(*_args, **_kwargs):
        raise EngineError("the poll interval must be at most 3600 seconds")

    with monkeypatch.context() as patched:
        patched.setattr(cli, "Engine", refuse)
        stores = watched(patched)
        assert main(["resume", str(root)]) == 2
        assert all_closed(stores)
    error = capsys.readouterr().err
    assert "cannot be run as it was started" in error and "at most 3600" in error
    assert on_disk(root) == before


@pytest.mark.parametrize("worker", [None, "sim", {}, {"kind": "sim"}, []])
def test_r3_03_a_worker_that_cannot_be_made_is_a_status_and_the_ledger_is_closed(
    tmp_path, capsys, monkeypatch, worker
):
    """A binding without its worker, or with one that is no settings at all.

    Since the first review of PR 41 the file alone shows this, so the command
    refuses before it opens the ledger: there is none left to close.
    """
    root = in_flight_on_disk(tmp_path)
    binding = json.loads((root / "run.json").read_text(encoding="utf-8"))
    del binding["worker"]
    if worker is not None:
        binding["worker"] = worker
    (root / "run.json").write_text(json.dumps(binding), encoding="utf-8")
    before = on_disk(root)
    stores = watched(monkeypatch)
    assert main(["resume", str(root)]) == 2
    assert stores == ([], []), "no ledger was opened"
    error = capsys.readouterr().err
    assert "the worker's settings cannot be used" in error and "Traceback" not in error
    assert on_disk(root) == before


def test_r3_03_run_closes_the_ledger_it_could_not_freeze(tmp_path, capsys, monkeypatch):
    command, root = run_command(tmp_path, "0.01")
    assert not root.exists()

    def refuse(*_args, **_kwargs):
        raise EngineError("the seed is not one of the manifest's")

    monkeypatch.setattr(cli, "freeze", refuse)
    stores = watched(monkeypatch)
    assert main(command) == 2
    assert all_closed(stores)
    assert "cannot start the campaign" in capsys.readouterr().err


# == 39 == the simulated worker's settings are checked before anything is started ============

SIM_POLICY = [sys.executable, str(GRID), "--name", "grid", "--build", "0.1.0"]


def sim_command(tmp_path, settings, text: str | None = None) -> tuple[list[str], Path]:
    """``pilot run`` of the example campaign with ``settings`` as the worker's."""
    (tmp_path / "manifest.json").write_bytes(canonical_bytes(manifest()))
    written = json.dumps(settings) if text is None else text
    (tmp_path / "sim.json").write_text(written, encoding="utf-8")
    root = tmp_path / "campaign"
    command = [
        "run", str(tmp_path / "manifest.json"), "--dir", str(root),
        "--worker-config", str(tmp_path / "sim.json"), "--poll-interval", "0.01",
        "--", *SIM_POLICY,
    ]  # fmt: skip
    return command, root


def ledger_of(root) -> list[dict]:
    store = CampaignStore.open(root)
    try:
        return store.events()
    finally:
        store.close()


def test_39_the_reproduction_of_the_finding(tmp_path, capsys):
    """Its three rows: two settings that cannot be used, and the control that can."""
    for number, settings in enumerate(({"environment": None}, {"duration_polls": "2"})):
        (tmp_path / str(number)).mkdir()
        command, root = sim_command(tmp_path / str(number), settings)
        assert main(command) == 2
        error = capsys.readouterr().err
        assert "the worker's settings cannot be used" in error and "Traceback" not in error
        assert next(iter(settings)) in error
        assert not root.exists(), "a refusal leaves no campaign behind"
    (tmp_path / "control").mkdir()
    command, root = sim_command(tmp_path / "control", {"duration_polls": 2})
    assert main(command) == 0
    events = ledger_of(root)
    assert len(events) == 40 and events[-1]["kind"] == "nomination"
    assert main(["resume", str(root)]) == 0
    assert ledger_of(root) == events


def a_fault(kind: str, **members) -> dict:
    return {"faults": [{"attempt": "var.1", "kind": kind, **members}]}


def a_rule(**members) -> dict:
    return {
        "violations": [{"knob": "place.density", "above": 0.8, "check": "sta.setup", **members}]
    }


def without(settings: dict, table: str, member: str) -> dict:
    entry = dict(settings[table][0])
    del entry[member]
    return {table: [entry]}


UNUSABLE_SETTINGS = [
    # The two of the finding, and their kin.
    ({"environment": None}, '"environment" must be an object'),
    ({"environment": []}, '"environment" must be an object'),
    ({"environment": "arm64"}, '"environment" must be an object'),
    ({"duration_polls": "2"}, '"duration_polls" must be a whole number from 0 to'),
    ({"duration_polls": 2.0}, '"duration_polls" must be a whole number from 0 to'),
    ({"duration_polls": 1.5}, '"duration_polls" must be a whole number from 0 to'),
    ({"duration_polls": True}, '"duration_polls" must be a whole number from 0 to'),
    ({"duration_polls": None}, '"duration_polls" must be a whole number from 0 to'),
    ({"duration_polls": [2]}, '"duration_polls" must be a whole number from 0 to'),
    ({"duration_polls": -1}, '"duration_polls" must be a whole number from 0 to'),
    # Times and the share of noise.
    ({"cpu_seconds": "12"}, '"cpu_seconds" must be a finite number from 0 to'),
    ({"cpu_seconds": True}, '"cpu_seconds" must be a finite number from 0 to'),
    ({"cpu_seconds": -1}, '"cpu_seconds" must be a finite number from 0 to'),
    ({"wall_seconds": None}, '"wall_seconds" must be a finite number from 0 to'),
    ({"wall_seconds": {}}, '"wall_seconds" must be a finite number from 0 to'),
    ({"noise": "0.01"}, '"noise" must be a finite number from 0 to'),
    ({"noise": -0.01}, '"noise" must be a finite number from 0 to'),
    ({"noise": False}, '"noise" must be a finite number from 0 to'),
    # The knob tables.
    ({"optimum": [0.6]}, '"optimum" must be an object'),
    ({"optimum": {"place.density": "0.6"}}, '"optimum" must give a finite number'),
    ({"optimum": {"place.density": True}}, '"optimum" must give a finite number'),
    ({"optimum": {"place.density": None}}, '"optimum" must give a finite number'),
    ({"optimum": {"place.densty": 0.6}}, "names a knob the platform does not have"),
    ({"optimum": {"synth.strategy": 1}}, "names a knob that is not numeric"),
    ({"defaults": 3}, '"defaults" must be an object'),
    ({"defaults": {"place.density": "0.6"}}, '"defaults" must give a finite number'),
    ({"defaults": {"no.such.knob": 1}}, "names a knob the platform does not have"),
    # Checks that fail by rule.
    ({"violations": {}}, '"violations" must be a list'),
    ({"violations": ["sta.setup"]}, '"violations" entry 0: must be an object'),
    (a_rule(above="0.8"), '"above" must be a finite number'),
    (a_rule(below=True), '"below" must be a finite number'),
    (a_rule(knob=3), '"knob" must be a name'),
    (a_rule(check=None), '"check" must be a name'),
    (a_rule(over=0.9), "a rule reads only knob, above, below, check; 1 other member was given"),
    (without(a_rule(), "violations", "above"), 'must state "above" or "below"'),
    (without(a_rule(), "violations", "check"), '"check" must be a name'),
    # Faults.
    ({"faults": {}}, '"faults" must be a list'),
    ({"faults": ["hang"]}, '"faults" entry 0: must be an object'),
    (a_fault("explode"), "unknown fault kind"),
    (a_fault(["hang"]), "unknown fault kind"),
    (a_fault(None), "unknown fault kind"),
    (without(a_fault("forget"), "faults", "attempt"), '"attempt" must name the attempt'),
    (a_fault("forget", attempt=3), '"attempt" must name the attempt'),
    (a_fault("no_promotion", atempt="var.1"), 'a "no_promotion" fault reads only'),
    (a_fault("no_promotion", polls=2), 'a "no_promotion" fault reads only'),
    (a_fault("fail", hang=0), '"hang" must be true or false'),
    (a_fault("fail", hang=None), '"hang" must be true or false'),
    (a_fault("check_fail"), '"check" must name the check that fails'),
    (a_fault("check_fail", check=["drc"]), '"check" must name the check that fails'),
    (a_fault("wrong_identity", where="read"), '"where" must be one of'),
    (a_fault("wrong_identity", where=None), '"where" must be one of'),
    (a_fault("cancel_slow", polls="2"), '"polls" must be a whole number'),
    (a_fault("cancel_slow", polls=-1), '"polls" must be a whole number'),
    (a_fault("cancel_slow", polls=True), '"polls" must be a whole number'),
    (a_fault("cancel_error", times="1"), '"times" must be a whole number'),
    (a_fault("cancel_error", times=1.5), '"times" must be a whole number'),
    (a_fault("read_error", times=None), '"times" must be a whole number'),
    (a_fault("read_error", times=-2), '"times" must be a whole number'),
    (a_fault("unmetered", times="cpu_seconds"), '"times" must be a list of'),
    (a_fault("unmetered", times=["cpu"]), '"times" must be a list of'),
    (a_fault("unmetered", times=3), '"times" must be a list of'),
    (a_fault("patch_report"), '"patch" must be an object'),
    (a_fault("patch_report", patch=[1]), '"patch" must be an object'),
    (a_fault("measure", metric="cell_area"), 'a "measure" fault must state value, unit'),
    (a_fault("measure", metric=3, value=1, unit="um^2"), '"metric" must name a metric'),
    # A name the worker does not read.
    ({"duration_pols": 2}, "unknown settings: the worker reads only"),
    ({"seed": 1, "threads": 4}, "2 other members were given"),
]


@pytest.mark.parametrize(
    ("settings", "reason"), UNUSABLE_SETTINGS, ids=lambda value: str(value)[:48]
)
def test_39_run_refuses_unusable_settings_before_the_campaign_exists(
    tmp_path, capsys, monkeypatch, settings, reason
):
    command, root = sim_command(tmp_path, settings)
    stores = watched(monkeypatch)
    assert main(command) == 2
    error = capsys.readouterr().err
    assert "the worker's settings cannot be used" in error and reason in error
    assert "Traceback" not in error
    assert not root.exists() and stores == ([], []), "no directory, no ledger"
    assert sorted(path.name for path in tmp_path.iterdir()) == ["manifest.json", "sim.json"]


@pytest.mark.parametrize(
    ("settings", "reason"), UNUSABLE_SETTINGS, ids=lambda value: str(value)[:48]
)
def test_39_the_worker_refuses_them_when_it_is_made_and_creates_nothing(tmp_path, settings, reason):
    from pilot.workers.base import SettingsError

    with pytest.raises(SettingsError) as refusal:
        SimWorker(tmp_path / "worker", manifest(), settings)
    assert reason in str(refusal.value) and isinstance(refusal.value, ValueError)
    assert not (tmp_path / "worker").exists()


@pytest.mark.parametrize("text", ["null", "[]", '"sim"', "3", "true"])
def test_39_settings_that_are_no_object_are_refused_as_that(tmp_path, capsys, text):
    command, root = sim_command(tmp_path, None, text)
    assert main(command) == 2
    assert "the worker's settings are not an object" in capsys.readouterr().err
    assert not root.exists()


@pytest.mark.parametrize("value", [math.nan, math.inf, -math.inf])
@pytest.mark.parametrize("name", ["cpu_seconds", "wall_seconds", "noise"])
def test_39_a_number_that_is_not_finite_is_no_setting(tmp_path, name, value):
    """Not reachable from a settings file, which holds no such number. Refused all the same."""
    with pytest.raises(ValueError, match=f'"{name}" must be a finite number'):
        SimWorker(tmp_path / "worker", manifest(), {name: value})
    with pytest.raises(ValueError, match='"optimum" must give a finite number'):
        SimWorker(tmp_path / "worker", manifest(), {"optimum": {"place.density": value}})
    with pytest.raises(ValueError, match='"above" must be a finite number'):
        SimWorker(tmp_path / "worker", manifest(), a_rule(above=value))
    assert not (tmp_path / "worker").exists()


SAVED_UNUSABLE = [
    ({"environment": None}, '"environment" must be an object'),
    ({"duration_polls": "2"}, '"duration_polls" must be a whole number'),
    ({**FIVE_POLLS, "duration_polls": 2.5}, '"duration_polls" must be a whole number'),
    ({**FIVE_POLLS, "cpu_seconds": "12"}, '"cpu_seconds" must be a finite number'),
    (a_fault("cancel_slow", polls="2"), '"polls" must be a whole number'),
    ({**FIVE_POLLS, "duration_pols": 2}, "unknown settings"),
    ([], '"worker" in run.json must be an object that holds'),
    ("sim", '"worker" in run.json must be an object that holds'),
]


def save_settings(root, settings) -> None:
    binding = json.loads((root / "run.json").read_text(encoding="utf-8"))
    binding["worker"]["config"] = settings
    (root / "run.json").write_text(json.dumps(binding, indent=2) + "\n", encoding="utf-8")


@pytest.mark.parametrize(("settings", "reason"), SAVED_UNUSABLE, ids=lambda value: str(value)[:40])
def test_39_resume_refuses_saved_settings_it_cannot_use_and_changes_nothing(
    tmp_path, capsys, monkeypatch, settings, reason
):
    root = in_flight_on_disk(tmp_path)
    save_settings(root, settings)
    before = on_disk(root)
    assert before["events"][-1]["kind"] == "dispatch" and len(before["jobs"]) == 1, "in flight"
    with monkeypatch.context() as patched:
        stores = watched(patched)
        for _again in range(2):  # refused the same way every time, and nothing adds up
            assert main(["resume", str(root)]) == 2
            error = capsys.readouterr().err
            assert "the worker's settings cannot be used" in error and reason in error
            assert "run.json" in error and "Traceback" not in error
        assert stores[0] == stores[1], "a ledger that was opened was closed again"
    assert on_disk(root) == before, "no event, no poll of the job, no policy started"
    # Corrected, the same command goes on from where the campaign stood.
    save_settings(root, FIVE_POLLS)
    assert main(["resume", str(root)]) == 0
    events = ledger_of(root)
    assert events[: len(before["events"])] == before["events"]
    assert events[-1]["kind"] == "nomination"
    dispatched = [event["kind"] for event in events].count("dispatch")
    assert dispatched == len(on_disk(root)["jobs"]) > 1, "no job was made twice"


USABLE_SETTINGS = [
    {},
    {"duration_polls": 0},
    {"duration_polls": 2},
    {"duration_polls": 10**9},
    {"cpu_seconds": 0, "wall_seconds": 1e9, "noise": 0.01},
    {"cpu_seconds": 130.5, "wall_seconds": 4},
    {"optimum": {"place.density": 0.6}, "defaults": {"place.density": 1, "synth.strategy": "x"}},
    {"defaults": {"route.antenna_repair": True}},
    {"environment": {}},
    {"environment": {"threads_per_trial": 64, "images": None, "anything": [1, "two"]}},
    {"violations": []},
    a_rule(),
    a_rule(below=0.4),
    {"violations": [{"knob": "place.density", "below": 0, "check": "no.such.check"}]},
    {"faults": []},
    a_fault("hang"),
    a_fault("forget", hang=True),
    a_fault("check_fail", check="drc"),
    a_fault("unmetered", times=["cpu_seconds", "wall_seconds"]),
    a_fault("unmetered"),
    a_fault("cancel_error", times=-1, hang=True),
    a_fault("cancel_error", times=0),
    a_fault("cancel_slow", polls=0, hang=True),
    a_fault("cancel_ignored", hang=True),
    a_fault("wrong_identity", where="submit"),
    a_fault("wrong_identity"),
    a_fault("patch_report", patch={}),
    a_fault("read_error", times=3, transient=True),
    a_fault("measure", metric="cell_area", value=1.0, unit="um^2"),
    # What a fault only passes on may be anything: it is there to be malformed.
    a_fault("fail", code=7, transient="yes", exit_code="x"),
    a_fault("fail", code=None, exit_code=None),
    a_fault("bad_exit", exit_code=True, transient=1),
    a_fault("bad_exit", exit_code=3.5),
    a_fault("measure", metric="cell_area", value=None, unit=3),
    a_fault("patch_report", patch={"promoted": "no", "checks": 3, "no.such.member": None}),
]


@pytest.mark.parametrize("settings", USABLE_SETTINGS, ids=lambda value: str(value)[:48])
def test_39_settings_the_worker_can_use_are_accepted(tmp_path, settings):
    from pilot.workers.sim import settings_problem

    assert settings_problem(settings, manifest()) is None
    SimWorker(tmp_path / "worker", manifest(), settings)
    assert (tmp_path / "worker").is_dir()
    assert cli._worker_fault("sim", manifest(), settings) is None


def test_39_no_settings_at_all_are_the_defaults(tmp_path):
    assert SimWorker(tmp_path / "a", manifest()).config == {}
    assert SimWorker(tmp_path / "b", manifest(), None).config == {}


def test_39_every_fault_kind_and_every_setting_has_its_rule():
    """A kind or a setting added later must say what it reads, or this fails."""
    from pilot.workers import sim

    assert set(sim.FAULT_MEMBERS) == set(sim.FAULTS)
    header = sim.__doc__.split("Configuration", 1)[1]
    for name in sim.SETTINGS:
        assert f"    {name} " in header, name


def test_39_the_check_is_apart_from_the_poll_interval(tmp_path, capsys):
    """Both are refused before the directory exists, each under its own name."""
    command, root = sim_command(tmp_path, {"duration_polls": "2"})
    command[command.index("0.01")] = "inf"
    assert main(command) == 2
    error = capsys.readouterr().err
    assert "--poll-interval" in error and "duration_polls" not in error
    assert not root.exists()


def test_39_the_engine_document_states_the_check():
    text = (DOCS / "engine.md").read_text(encoding="utf-8")
    rule = text.split("**The settings are checked before anything is started.**", 1)[1]
    rule = rule.split("\n## ", 1)[0]
    for phrase in (
        "before it creates its directory",
        "A whole number of at least 0",
        "True and false are not numbers",
        "exit status 2",
        "starts no job and appends no event",
        "Correcting the settings in `run.json`",
        "apart from the one of `--poll-interval`",
    ):
        assert phrase in rule, phrase


# == 40 == the first rounding interval, as the contracts guide now describes it ==============

ALLOWANCE = 2.0**-38


@pytest.mark.parametrize(
    ("baseline", "candidate", "one", "two", "underflow"),
    [
        # The rows of the issue: steps over a divisor, then whether one step is
        # accepted, whether two are, and whether the gain is out of range.
        (1, 2, True, False, False),  # half a step: one positive nearest double
        (1, 1, True, False, False),  # inside the first interval
        (3, 2, True, True, False),  # one and a half: both are nearest
        (7, 4, False, True, False),  # 1.75 steps: the general rule
        (2, 1, False, True, False),
        (1, 2 + 2**-40, True, False, False),  # just below half, within the allowance
        (1, 3, False, False, True),  # a third of a step: true underflow
    ],
)
def test_40_the_numerical_controls_of_the_issue(baseline, candidate, one, two, underflow):
    stated_one = steps_of(baseline, candidate, 1)
    assert accepted_both_ways(stated_one) is one
    assert accepted_both_ways(steps_of(baseline, candidate, 2)) is two
    assert out_of_range_both_ways(stated_one) is underflow
    assert out_of_range_both_ways(steps_of(baseline, candidate, 2)) is underflow


def test_40_the_ends_of_the_first_interval_are_where_the_guide_puts_them():
    # The lower end: (1/2) / (1 + 2^-38) steps is 1 step over 2 + 2^-37.
    assert accepted_both_ways(steps_of(1, 2 + 2 * ALLOWANCE, 1)), "the end itself"
    assert out_of_range_both_ways(steps_of(1, 2 + 4 * ALLOWANCE, 1)), "beyond the allowance"
    assert not accepted_both_ways(steps_of(1, 2, 2)), "half a step is never two steps"
    # The upper end: (3/2) / (1 - 2^-38) steps is 3 steps over 2 - 2^-37.
    assert accepted_both_ways(steps_of(3, 2 - 2 * ALLOWANCE, 1)), "the end itself"
    assert accepted_both_ways(steps_of(3, 2 - 2 * ALLOWANCE, 2))
    assert not accepted_both_ways(steps_of(3, 2 - 4 * ALLOWANCE, 1)), "beyond the allowance"
    assert accepted_both_ways(steps_of(3, 2 - 4 * ALLOWANCE, 2))
    # Above it the general rule: 2.5 steps is two or three, 2.25 only two.
    assert [accepted_both_ways(steps_of(5, 2, n)) for n in (1, 2, 3)] == [False, True, True]
    assert [accepted_both_ways(steps_of(9, 4, n)) for n in (1, 2, 3)] == [False, True, False]


def test_40_the_contracts_guide_describes_the_first_interval():
    text = (DOCS / "contracts.md").read_text(encoding="utf-8")
    rule = text.split("**The smallest gain.**", 1)[1].split("\nA stated `gain`", 1)[0]
    assert "It is the nearest double of every gain from half a step upwards" not in text
    for phrase in (
        "*The first rounding interval* runs from half a step to one and a half steps",
        "only one positive nearest double",
        "Both are nearest, and either is accepted",
        "`(1/2) / (1 + 2^-38)` steps to `(3/2) / (1 - 2^-38)` steps",
        "just below half a step, within 3.6e-12 of it, can still be stated as one step",
        "A gain of 1.75 steps or of 2 steps is two steps and not one",
        "*True underflow*",
        "One third of a step",
        "`semantic.score_out_of_range`",
    ):
        assert phrase in rule, phrase


# == 41 r1-01 == the saved binding is read once, strictly, and checked before any progress ===


def save_raw(root, raw: str) -> None:
    """Put ``raw``, which is JSON text, where the worker's settings are in run.json."""
    binding = json.loads((root / "run.json").read_text(encoding="utf-8"))
    binding["worker"]["config"] = "@@"
    saved = json.dumps(binding).replace('"@@"', raw)
    (root / "run.json").write_text(saved, encoding="utf-8")


def refused_twice(root, capsys, *expected: str) -> str:
    """Two resumes, both refused with status 2, that change nothing. What the last one said."""
    before = on_disk(root)
    assert before["events"][-1]["kind"] == "dispatch" and len(before["jobs"]) == 1, "in flight"
    error = ""
    for _again in range(2):
        assert main(["resume", str(root)]) == 2
        error = capsys.readouterr().err
        assert "run.json" in error and "pilot resume" in error and "Traceback" not in error
        for phrase in expected:
            assert phrase in error, phrase
    assert on_disk(root) == before, "no event, no poll of the job, no policy started"
    return error


def goes_on_from(root, before) -> list[dict]:
    """Resume a repaired campaign: the job that was in flight is the one that finishes, once."""
    assert main(["resume", str(root)]) == 0
    now = on_disk(root)
    events = now["events"]
    assert events[: len(before["events"])] == before["events"]
    assert events[-1]["kind"] == "nomination"
    dispatched = [event["attempt"] for event in events if event["kind"] == "dispatch"]
    assert len(dispatched) == len(set(dispatched)) == len(now["jobs"]), "no job was made twice"
    assert set(before["jobs"]) <= set(now["jobs"]), "the original job is still the attempt's"
    assert main(["resume", str(root)]) == 0
    assert on_disk(root) == now, "and a further resume adds nothing"
    return events


R1_01_ROWS = [
    # The four rows of the finding: the text of the saved settings, and what is said of it.
    ('{"optimum":{"place.density":1e200}}', "format.integer_out_of_range"),
    ('{"cpu_seconds":1' + "0" * 400 + "}", "format.integer_out_of_range"),
    ('{"duration_polls":"bad","duration_polls":1}', "format.duplicate_key"),
    ("null", "the worker's settings cannot be used"),
]


@pytest.mark.parametrize(("raw", "reason"), R1_01_ROWS, ids=lambda value: str(value)[:32])
def test_41r1_01_the_reproduction_of_the_finding(tmp_path, capsys, raw, reason):
    root = in_flight_on_disk(tmp_path)
    original = (root / "run.json").read_bytes()
    before = on_disk(root)
    save_raw(root, raw)
    refused_twice(root, capsys, reason)
    (root / "run.json").write_bytes(original)
    events = goes_on_from(root, before)
    assert len(events) == 24, "as the campaign ends when nothing was ever wrong with it"


NOT_THE_FILE_RUN_WROTE = [
    # Text that reads differently to different readers, or not at all.
    ('{"policy": ["x"], "policy": ["y"], "worker": {"kind": "sim", "config": {}}}', "duplicate"),
    ('{"policy": ["x"], "worker": {"kind": "sim", "config": {"noise": NaN}}}', "format."),
    ('{"policy": ["x"], "worker": {"kind": "sim", "config": {"noise": Infinity}}}', "format."),
    ('{"policy": ["x"], "worker": {"kind": "sim", "config": {"noise": 1e999}}}', "format."),
    ('{"policy": ["x"], "worker": {"kind": "sim", "config": {"noise": 1e16}}}', "format."),
    ('{"policy": ["x"], "worker": {"kind": "sim", "config": {}}', "format."),
    ("", "format."),
    ("[]", "run.json must hold an object"),
    ('"sim"', "run.json must hold an object"),
    ("null", "run.json must hold an object"),
    # Strict JSON, and not a binding.
    ("{}", '"policy" in run.json must be the policy command'),
    ('{"worker": {"kind": "sim", "config": {}}}', '"policy" in run.json must be'),
    ('{"policy": "x", "worker": {"kind": "sim", "config": {}}}', '"policy" in run.json must be'),
    ('{"policy": [], "worker": {"kind": "sim", "config": {}}}', '"policy" in run.json must be'),
    ('{"policy": [1], "worker": {"kind": "sim", "config": {}}}', '"policy" in run.json must be'),
    ('{"policy": ["x"]}', '"worker" in run.json must be an object'),
    ('{"policy": ["x"], "worker": null}', '"worker" in run.json must be an object'),
    ('{"policy": ["x"], "worker": {"kind": "sim"}}', '"worker" in run.json must be an object'),
    ('{"policy": ["x"], "worker": {"kind": "sim", "config": null}}', '"worker" in run.json'),
    ('{"policy": ["x"], "worker": {"kind": "sim", "config": []}}', '"worker" in run.json'),
    ('{"policy": ["x"], "worker": {"kind": "sim", "config": 0}}', '"worker" in run.json'),
    ('{"policy": ["x"], "worker": {"kind": 7, "config": {}}}', "names no worker"),
    ('{"policy": ["x"], "worker": {"kind": "other", "config": {}}}', "names no worker"),
]


@pytest.mark.parametrize(
    ("text", "reason"), NOT_THE_FILE_RUN_WROTE, ids=lambda value: str(value)[:44]
)
def test_41r1_01_a_file_that_is_no_binding_is_refused_before_the_ledger_is_opened(
    tmp_path, capsys, monkeypatch, text, reason
):
    root = in_flight_on_disk(tmp_path)
    original = (root / "run.json").read_bytes()
    before = on_disk(root)
    (root / "run.json").write_text(text, encoding="utf-8")
    with monkeypatch.context() as patched:
        stores = watched(patched)
        for _again in range(2):
            assert main(["resume", str(root)]) == 2
            error = capsys.readouterr().err
            assert reason in error and "run.json" in error and "Traceback" not in error
            assert "Nothing was started or changed" in error
        assert stores == ([], []), "the file alone shows it: no ledger was opened"
    assert on_disk(root) == before
    (root / "run.json").write_bytes(original)
    goes_on_from(root, before)


def test_41r1_01_whatever_run_can_write_is_a_binding():
    """Also an empty word in the policy command, and a worker kind left out."""
    for policy in (["x"], ["x", ""], ["x", "--flag", "a b"]):
        for worker in ({"kind": "sim", "config": {}}, {"config": {"noise": 0}}):
            for interval in ({}, {"poll_interval": 0.01}, {"poll_interval": 3600}):
                binding = {"policy": policy, "worker": worker, **interval}
                assert cli._binding_problem(binding) is None, binding


def test_41r1_01_bytes_that_are_no_text_are_refused_as_well(tmp_path, capsys):
    root = in_flight_on_disk(tmp_path)
    (root / "run.json").write_bytes(b'{"policy": ["\xff"]}')
    refused_twice(root, capsys, "is not the strict JSON that 'pilot run' wrote")


@pytest.mark.parametrize("interval", ["NaN", "Infinity", "-Infinity", "1e999", "0", '"1"', "4000"])
def test_41r1_01_the_interval_keeps_its_own_words(tmp_path, capsys, interval):
    """Also where a strict reader refuses the number, and whatever else is wrong in the file."""
    root = in_flight_on_disk(tmp_path)
    save_interval(root, interval)
    error = refused_twice(root, capsys, '"poll_interval" in run.json must be')
    assert "format." not in error
    save_raw(root, "null")  # the worker's settings are wrong too: the interval is told first
    error = refused_twice(root, capsys, '"poll_interval" in run.json must be')
    assert "the worker's settings" not in error


def test_41r1_01_a_directory_without_a_ledger_is_still_reported_as_that(tmp_path, capsys):
    for text in ("{", '{"a": 1, "a": 2}', '{"policy": ["x"], "worker": null}'):
        (tmp_path / "run.json").write_text(text, encoding="utf-8")
        assert main(["resume", str(tmp_path)]) == 1
        assert "does not exist" in capsys.readouterr().err


def test_41r1_01_a_campaign_without_its_binding_was_not_started_here(tmp_path, capsys):
    root = in_flight_on_disk(tmp_path)
    (root / "run.json").unlink()
    before = on_disk(root)
    assert main(["resume", str(root)]) == 2
    assert "no run.json; the campaign was not started here" in capsys.readouterr().err
    assert on_disk(root) == before


def test_41r1_01_the_snapshot_that_was_checked_is_the_one_that_runs(tmp_path, monkeypatch):
    """The file is read once. Turning bad while the ledger is opened, it changes nothing."""
    root = in_flight_on_disk(tmp_path)
    before = on_disk(root)
    reads, read_bytes, lenient = [], Path.read_bytes, []
    original = CampaignStore.open

    def counted(self):
        if self.name == "run.json":
            reads.append(self)
        return read_bytes(self)

    def open_after_edit(path):
        save_raw(root, "null")
        return original(path)

    with monkeypatch.context() as patched:
        patched.setattr(Path, "read_bytes", counted)
        patched.setattr(cli, "_binding", lambda _root: lenient.append(1) or {})
        patched.setattr(CampaignStore, "open", staticmethod(open_after_edit))
        assert main(["resume", str(root)]) == 0
    assert len(reads) == 1 and not lenient, "run.json is read once, by the strict reader"
    events = ledger_of(root)
    assert events[: len(before["events"])] == before["events"] and len(events) == 24
    # The edit is still in the file, and the next command refuses it on entry.
    assert main(["resume", str(root)]) == 2
    assert ledger_of(root) == events


HUGE = 10**400

OF_ANY_SIZE = [
    {"duration_polls": HUGE},
    {"cpu_seconds": HUGE},
    {"cpu_seconds": -HUGE},
    {"wall_seconds": HUGE},
    {"noise": HUGE},
    {"optimum": {"place.density": HUGE}},
    {"optimum": {"place.density": -HUGE}},
    {"defaults": {"place.density": HUGE}},
    a_rule(above=HUGE),
    a_rule(below=-HUGE),
    a_fault("cancel_slow", polls=HUGE),
    a_fault("cancel_error", times=HUGE),
    a_fault("read_error", times=-HUGE),
    # One past the largest, as a whole number and as a double, and doubles far beyond it.
    {"duration_polls": 2**53},
    {"cpu_seconds": 2**53},
    {"wall_seconds": 2.0**53},
    {"noise": 1e16},
    {"optimum": {"place.density": 1e200}},
    {"defaults": {"place.density": -1e200}},
    a_rule(above=1e300),
    a_fault("cancel_slow", polls=2**53),
]


@pytest.mark.parametrize("settings", OF_ANY_SIZE, ids=lambda value: str(value)[:40])
def test_41r1_01_a_number_of_any_size_is_answered_for_and_refused(tmp_path, settings):
    """No check raises on a whole number too large for a double: it says what is wrong."""
    for record in (None, manifest()):
        problem = simulated.settings_problem(settings, record)
        assert problem is not None and str(2**53 - 1) in problem
        assert "10000000000" not in problem, "the number itself is not repeated"
    with pytest.raises(worker_base.SettingsError):
        SimWorker(tmp_path / "worker", manifest(), settings)
    assert not (tmp_path / "worker").exists()


@pytest.mark.parametrize(
    "settings",
    [
        {"cpu_seconds": 2**53 - 1, "wall_seconds": 9007199254740990.0},
        {"duration_polls": 2**53 - 1, "faults": []},
        a_rule(above=2**53 - 1, below=-(2**53 - 1)),
        a_fault("cancel_slow", polls=2**53 - 1),
        a_fault("cancel_error", times=2**53 - 1),
    ],
    ids=lambda value: str(value)[:40],
)
def test_41r1_01_the_largest_number_itself_is_a_setting(settings):
    assert simulated.settings_problem(settings, manifest()) is None


def test_41r1_01_the_constructor_still_takes_no_settings(tmp_path):
    """``None`` in Python is "no settings". ``null`` in run.json is not: see the rows above."""
    assert simulated.settings_problem(None, manifest()) is None
    assert SimWorker(tmp_path / "a", manifest()).config == {}
    assert SimWorker(tmp_path / "b", manifest(), None).config == {}


def test_41r1_01_the_engine_document_states_how_the_binding_is_read():
    text = " ".join((DOCS / "engine.md").read_text(encoding="utf-8").split())
    for phrase in (
        "`pilot resume` reads `run.json` once",
        "a repeated key, a number that is not finite or beyond 2^53 - 1",
        'An explicit `null` there is not "no settings"',
        "before the ledger is opened",
        "No number is larger in magnitude than 2^53 - 1",
        "is picked up where it was, once",
    ):
        assert phrase in text, phrase


# == 41 r1-02 == a refusal never repeats what was supplied ===================================

MARKER = "SYNTHETIC_SENTINEL_41"


def a_marked_fault(kind: str, **members) -> dict:
    return {
        "faults": [
            {"attempt": "base.0", "kind": "hang"},
            {"attempt": "var.1", "kind": kind, **members},
        ]
    }


def a_marked_rule(**members) -> dict:
    rule = {"knob": "place.density", "above": 0.8, "check": "sta.setup", **members}
    return {"violations": [dict(rule, above=0.9), dict(rule, above=0.95), rule]}


MARKED = [
    # Every place a value can stand in the settings, each holding the marker, and every
    # place a name can stand that the worker does not define.
    {MARKER: 1},
    {MARKER: MARKER, "duration_polls": 1},
    {"duration_polls": MARKER},
    {"duration_polls": [MARKER]},
    {"duration_polls": {MARKER: 1}},
    {"cpu_seconds": MARKER},
    {"wall_seconds": [MARKER]},
    {"noise": MARKER},
    {"optimum": MARKER},
    {"optimum": [MARKER]},
    {"optimum": {MARKER: 0.5}},
    {"optimum": {"place.density": MARKER}},
    {"optimum": {"place.density": [MARKER]}},
    {"optimum": {"synth.strategy": MARKER}},
    {"defaults": MARKER},
    {"defaults": {MARKER: 1}},
    {"defaults": {"place.density": MARKER}},
    {"defaults": {"place.density": {MARKER: MARKER}}},
    {"environment": MARKER},
    {"environment": [MARKER]},
    {"violations": MARKER},
    {"violations": {MARKER: MARKER}},
    {"violations": [MARKER]},
    {"violations": [[MARKER]]},
    a_marked_rule(**{MARKER: 1}),
    a_marked_rule(knob=[MARKER]),
    a_marked_rule(knob={MARKER: 1}),
    a_marked_rule(check=[MARKER]),
    a_marked_rule(above=MARKER),
    a_marked_rule(below=MARKER),
    a_marked_rule(below=[MARKER]),
    {"faults": MARKER},
    {"faults": {MARKER: MARKER}},
    {"faults": [MARKER]},
    {"faults": [[MARKER]]},
    {"faults": [{"attempt": MARKER, "kind": MARKER}]},
    {"faults": [{"attempt": [MARKER], "kind": "hang"}]},
    {"faults": [{"kind": "hang", MARKER: MARKER}]},
    a_marked_fault(MARKER),
    a_marked_fault([MARKER]),
    a_marked_fault("hang", **{MARKER: 1}),
    a_marked_fault("no_promotion", hang=MARKER),
    a_marked_fault("no_promotion", polls=MARKER),
    a_marked_fault("check_fail", check=[MARKER]),
    a_marked_fault("check_fail", check={MARKER: 1}),
    a_marked_fault("wrong_identity", where=MARKER),
    a_marked_fault("wrong_identity", where=[MARKER]),
    a_marked_fault("cancel_slow", polls=MARKER),
    a_marked_fault("cancel_error", times=MARKER),
    a_marked_fault("read_error", times=[MARKER]),
    a_marked_fault("unmetered", times=MARKER),
    a_marked_fault("unmetered", times=[MARKER]),
    a_marked_fault("unmetered", times=["cpu_seconds", MARKER]),
    a_marked_fault("patch_report", patch=MARKER),
    a_marked_fault("patch_report", patch=[MARKER]),
    a_marked_fault("measure", metric=MARKER),
    a_marked_fault("measure", metric=[MARKER], value=1, unit="ns"),
    a_marked_fault("measure", value=MARKER, unit=MARKER),
]


@pytest.mark.parametrize("settings", MARKED, ids=lambda value: str(value)[:48])
def test_41r1_02_no_refusal_repeats_what_was_supplied(tmp_path, capsys, settings):
    """``run`` and ``resume`` of the same settings: the whole of what they print is searched."""
    problem = simulated.settings_problem(settings, manifest())
    assert problem is not None and MARKER not in problem
    assert MARKER not in (simulated.settings_problem(settings) or ""), (
        "nor without a platform to hold to"
    )
    with pytest.raises(worker_base.SettingsError) as refusal:
        SimWorker(tmp_path / "worker", manifest(), settings)
    assert MARKER not in str(refusal.value)
    (tmp_path / "run").mkdir()
    command, root = sim_command(tmp_path / "run", settings)
    assert main(command) == 2
    printed = capsys.readouterr()
    assert "the worker's settings cannot be used" in printed.err
    assert MARKER not in printed.err + printed.out
    assert not root.exists()
    root = in_flight_on_disk(tmp_path)
    save_settings(root, settings)
    before = on_disk(root)
    assert main(["resume", str(root)]) == 2
    printed = capsys.readouterr()
    assert "the worker's settings cannot be used" in printed.err
    assert "run.json" in printed.err and "pilot resume" in printed.err
    assert MARKER not in printed.err + printed.out
    assert on_disk(root) == before


def test_41r1_02_the_marker_stood_in_every_setting_and_every_fault_member():
    """A setting or a fault member added later must be added to the list above."""
    written = json.dumps(MARKED)
    for name in simulated.SETTINGS:
        assert f'"{name}": "{MARKER}"' in written or f'"{name}": ["{MARKER}"]' in written, name
    members = {member for kind in simulated.FAULT_MEMBERS.values() for member in kind}
    passed_on = {"code", "transient", "value", "unit"}  # only handed to the controller
    for name in (members | {"hang", "kind", "attempt"}) - passed_on:
        assert f'"{name}": "{MARKER}"' in written or f'"{name}": ["{MARKER}"]' in written, name


MARKED_FILES = [
    # The whole file, where it is not the settings object that was asked for.
    MARKER,
    json.dumps(MARKER),
    json.dumps([MARKER]),
    f'{{"{MARKER}": 1, "{MARKER}": 2}}',
    f'{{"environment": {{"{MARKER}": "{MARKER}", "{MARKER}": 0}}}}',
    f'{{"noise": {MARKER}}}',
    f'{{"environment": {{"tool": "{MARKER}\\ud800"}}}}',  # an unpaired surrogate
]


@pytest.mark.parametrize("text", MARKED_FILES, ids=lambda value: str(value)[:48])
def test_41r1_02_a_file_that_cannot_be_read_is_not_repeated_either(tmp_path, capsys, text):
    (tmp_path / "run").mkdir()
    command, root = sim_command(tmp_path / "run", None, text)
    assert main(command) == 2
    printed = capsys.readouterr()
    assert MARKER not in printed.err + printed.out and "Traceback" not in printed.err
    assert not root.exists()
    root = in_flight_on_disk(tmp_path)
    save_raw(root, text)
    before = on_disk(root)
    assert main(["resume", str(root)]) == 2
    printed = capsys.readouterr()
    assert "run.json" in printed.err and "Traceback" not in printed.err
    assert MARKER not in printed.err + printed.out
    assert on_disk(root) == before


@pytest.mark.parametrize(
    "member",
    [
        {"worker": MARKER},
        {"worker": [MARKER]},
        {"worker": {"kind": MARKER, "config": {}}},
        {"worker": {"kind": "sim", "config": MARKER}},
        {"worker": {"kind": "sim", "config": {}, MARKER: MARKER}, "policy": MARKER},
        {"policy": [MARKER, 1]},
        {"policy": {MARKER: MARKER}},
        {"poll_interval": MARKER},
        {"poll_interval": [MARKER]},
    ],
    ids=lambda value: str(value)[:48],
)
def test_41r1_02_nor_is_any_other_member_of_the_binding(tmp_path, capsys, member):
    root = in_flight_on_disk(tmp_path)
    binding = json.loads((root / "run.json").read_text(encoding="utf-8"))
    (root / "run.json").write_text(json.dumps({**binding, **member}), encoding="utf-8")
    before = on_disk(root)
    assert main(["resume", str(root)]) == 2
    printed = capsys.readouterr()
    assert "run.json" in printed.err and MARKER not in printed.err + printed.out
    assert on_disk(root) == before


def test_41r1_02_a_refusal_still_says_where_and_what_and_what_to_do(tmp_path, capsys):
    """The setting, the entry's index, what is expected, and the way on."""
    settings = a_marked_rule(above=MARKER)
    assert simulated.settings_problem(settings, manifest()) == (
        '"violations" entry 2: "above" must be a finite number of magnitude at most '
        "9007199254740991"
    )
    assert simulated.settings_problem(a_marked_fault("cancel_slow", polls=MARKER), manifest()) == (
        '"faults" entry 1: "polls" must be a whole number from 0 to 9007199254740991'
    )
    assert simulated.settings_problem({MARKER: 1, "seed": 2, "noise": 0}, manifest()) == (
        "unknown settings: the worker reads only duration_polls, cpu_seconds, wall_seconds, "
        "optimum, defaults, noise, violations, faults, environment; 2 other members were given"
    )
    assert simulated.settings_problem(a_marked_fault("hang", **{MARKER: 1}), manifest()) == (
        '"faults" entry 1: a "hang" fault reads only attempt, kind, hang, exit_code; '
        "1 other member was given"
    )
    assert simulated.settings_problem({"optimum": {MARKER: 0.5}}, manifest()) == (
        '"optimum" names a knob the platform does not have; its knobs are place.density, '
        "route.antenna_repair, synth.strategy"
    )
    root = in_flight_on_disk(tmp_path)
    save_settings(root, settings)
    assert main(["resume", str(root)]) == 2
    error = capsys.readouterr().err
    assert '"violations" entry 2: "above" must be a finite number' in error
    assert "No job was started; correct them in run.json, then run 'pilot resume'" in error


def test_41r1_02_only_a_worker_s_own_refusal_is_printed(tmp_path, capsys, monkeypatch):
    """Any other exception may carry what was supplied in its text, so its text is not shown."""

    def refuse(self, *_args, **_kwargs):
        raise TypeError(f"unhashable value: {MARKER}")

    saved = in_flight_on_disk(tmp_path)
    before = on_disk(saved)
    monkeypatch.setattr(SimWorker, "__init__", refuse)
    (tmp_path / "run").mkdir()
    command, root = sim_command(tmp_path / "run", {})
    assert main(command) == 2
    printed = capsys.readouterr()
    assert "the worker's settings cannot be used" in printed.err and MARKER not in printed.err
    assert not root.exists()
    root = saved
    assert main(["resume", str(root)]) == 2
    printed = capsys.readouterr()
    assert "the worker's settings cannot be used" in printed.err and MARKER not in printed.err
    assert on_disk(root) == before


def test_41r1_02_the_engine_document_states_the_rule():
    text = " ".join((DOCS / "engine.md").read_text(encoding="utf-8").split())
    for phrase in (
        "**A refusal names the setting and never repeats what was supplied.**",
        "It holds no value from the settings and no name from them either",
        "An unknown setting is counted, not named",
    ):
        assert phrase in text, phrase


# == 41 r1-03 == the overlap at one and a half steps reaches both ways =======================


@pytest.mark.parametrize(
    ("baseline", "candidate", "one", "two"),
    [
        # Just below one and a half steps, inside the first interval: the allowance of the
        # two-step statement reaches in here, so both pass.
        (3, 2 + ALLOWANCE, True, True),  # 1.4999999999973 steps
        (3, 2 + 2 * ALLOWANCE, True, True),  # the inside edge of the overlap
        (3, 2 + 4 * ALLOWANCE, True, False),  # further inside: one step, and only one
        (149, 100, True, False),
        # The same distances above it, where the one-step statement reaches out.
        (3, 2 - ALLOWANCE, True, True),
        (3, 2 - 2 * ALLOWANCE, True, True),
        (3, 2 - 4 * ALLOWANCE, False, True),
        (151, 100, False, True),
    ],
)
def test_41r1_03_both_statements_pass_within_the_allowance_on_either_side(
    baseline, candidate, one, two
):
    assert accepted_both_ways(steps_of(baseline, candidate, 1)) is one
    assert accepted_both_ways(steps_of(baseline, candidate, 2)) is two


def test_41r1_03_the_overlap_is_the_same_at_the_next_midpoint():
    assert [accepted_both_ways(steps_of(5, 2 + ALLOWANCE, n)) for n in (2, 3)] == [True, True]
    assert [accepted_both_ways(steps_of(5, 2 + 8 * ALLOWANCE, n)) for n in (2, 3)] == [True, False]


def test_41r1_03_far_up_the_relative_tolerance_reaches_further_than_half_a_step():
    """Two billion steps: one part in a billion of that is two steps."""
    passed = [
        stated
        for stated in range(2_000_000_000 - 4, 2_000_000_000 + 5)
        if accepted_both_ways(steps_of(2_000_000_000, 1, stated))
    ]
    assert passed == list(range(2_000_000_000 - 2, 2_000_000_000 + 3))
    # Where half a step is still the wider of the two, only the nearest statement passes.
    assert [accepted_both_ways(steps_of(1000, 1, n)) for n in (999, 1000, 1001)] == [
        False,
        True,
        False,
    ]


def test_41r1_03_the_guide_and_the_docstring_say_so():
    from pilot.contracts import semantic

    text = (DOCS / "contracts.md").read_text(encoding="utf-8")
    rule = text.split("**The smallest gain.**", 1)[1].split("\nA stated `gain`", 1)[0]
    assert "and no other statement of it is accepted" not in rule
    for phrase in (
        "except within the allowance at its upper end",
        "two steps are accepted from `(3/2) / (1 + 2^-38)` steps",
        "within 3.6e-12 of one and a half steps, on either side",
        "just below one and a half, two steps are accepted as well as one",
        "At 1.4999999999973 steps both pass",
        "at 1.49999999999 steps for example, only one step does",
        "or within one part in a billion of the stated gain, whichever reaches further",
        "a gain of two billion steps may be stated up to two steps off, and not three",
    ):
        assert phrase in rule, phrase
    said = " ".join(semantic._underflows.__doc__.split())
    assert "every gain from half a step up" not in said
    assert "from half a step to one and a half steps" in said


# == 42 == a job saved by an older version with a fault this version refuses =================

JOB_OF_6F1B758 = (
    '{"job": "job-lease-3f518893fe79f6cf029d", "lease": "lease-3f518893fe79f6cf029d", '
    '"spec": "sha256:8ddb67e45f8c34ca87a692f679f356869a0b83c7fbc8d1e34be50dcb1fd68767", '
    '"record": {"campaign": "demo-01", "manifest": '
    '"sha256:d418cc6b39a41a682cfd0cf66133262a3c394d6979a4ac650cd9252ad4fb610d", '
    '"attempt": "base.0", "purpose": "baseline", "parent": null, "config": {}, "seed": 1}, '
    '"polls": 1, "state": "succeeded", "fault": {"kind": "check_fail", "attempt": "base.0"}, '
    '"exit_code": 0}'
)
"""The job file the reproduction of the issue left behind on 6f1b758, byte for byte."""


def in_flight_at(tmp_path, attempt: str, record: dict | None = None) -> Path:
    """A campaign directory as a run leaves it when it dies with the job of ``attempt`` running."""
    record = record or manifest()
    binding = {
        "policy": POLICY,
        "worker": {"kind": "sim", "config": FIVE_POLLS},
        "poll_interval": 0.01,
    }

    def begun(root) -> Path:
        store = CampaignStore.create(root, record)
        (root / "run.json").write_text(json.dumps(binding, indent=2) + "\n", encoding="utf-8")
        freeze(store, 1)
        store.close()
        return root

    def run_in(store, root):
        worker = SimWorker(root / "worker", record, FIVE_POLLS)
        Engine(store, worker, POLICY, poll_interval=0.001).run()

    # Where that dispatch stands in the ledger: the same in every run of this campaign.
    reference = begun(tmp_path / "reference")
    store = CampaignStore.open(reference)
    try:
        run_in(store, reference)
        at = next(
            event["sequence"]
            for event in store.events()
            if event["kind"] == "dispatch" and event["attempt"] == attempt
        )
    finally:
        store.close()
    root = begun(tmp_path / "campaign")
    store = CrashingStore.open(root)
    store.crash_at, store.mode = at, "after"
    try:
        with pytest.raises(Crash, match="dispatch"):
            run_in(store, root)
    finally:
        store.close()
    return root


def as_an_older_version_saved(root, attempt: str, fault, state: str = "succeeded") -> dict:
    """Rewrite the job of ``attempt`` as 6f1b758 left one: its fault saved unchecked.

    ``succeeded`` is a job that version polled to its end before it read the
    fault and raised. ``running`` is one it had only just submitted.
    """
    for path in (root / "worker").glob("*.json"):
        job = json.loads(path.read_text(encoding="utf-8"))
        if job["record"]["attempt"] == attempt:
            break
    else:
        raise AssertionError(f"no job of {attempt}")
    saved = {**job, "fault": fault}
    if state == "succeeded":
        saved.update(polls=1, state="succeeded", exit_code=0)
    path.write_text(json.dumps(saved), encoding="utf-8")
    return saved


def ended(events, attempt: str) -> list[dict]:
    return [
        event["payload"]
        for event in events
        if event["kind"] == "completion" and event.get("attempt") == attempt
    ]


def dispatched(events) -> list[str]:
    return [event["attempt"] for event in events if event["kind"] == "dispatch"]


def resumed_to_one_outcome(root, attempt: str, saved: dict) -> list[dict]:
    """Three resumes. The first records the one outcome; the others add nothing."""
    before = on_disk(root)
    assert main(["resume", str(root)]) == 0
    first = on_disk(root)
    events = first["events"]
    assert events[: len(before["events"])] == before["events"]
    assert ended(events, attempt) == [
        {
            "code": "infrastructure.tool_error",
            "job": saved["job"],
            "result": ended(events, attempt)[0]["result"],
            "status": "failed",
            "transient": False,
        }
    ], "one completion, under the job it was started as, failed for the tool's reasons"
    assert dispatched(events).count(attempt) == 1, "no second job for the attempt"
    assert len(dispatched(events)) == len(set(dispatched(events))) == len(first["jobs"])
    for name, text in before["jobs"].items():
        assert first["jobs"][name] == text, "the job file is the evidence, and is not changed"
    added = [event["kind"] for event in events[len(before["events"]) :]]
    assert added.count("preflight") == 1, "one resume, one preflight"
    assert events[-1]["kind"] == "nomination"
    for _again in range(2):
        assert main(["resume", str(root)]) == 0
        assert on_disk(root) == first, "the ledger is stable after the one recorded outcome"
    return events


def test_42_the_fixture_is_a_job_file_as_the_older_version_wrote_it(tmp_path):
    root = in_flight_on_disk(tmp_path)
    saved = as_an_older_version_saved(root, "base.0", {"kind": "check_fail", "attempt": "base.0"})
    old = json.loads(JOB_OF_6F1B758)
    assert list(saved) == list(old) and list(saved["record"]) == list(old["record"])
    for member in ("polls", "state", "fault", "exit_code"):
        assert saved[member] == old[member], member
    assert simulated._fault_problem(old["fault"]) == '"check" must name the check that fails'


def test_42_the_reproduction_of_the_issue(tmp_path, capsys):
    """Begun on 6f1b758 with a ``check_fail`` fault without its check, binding since corrected."""
    root = in_flight_on_disk(tmp_path)
    save_settings(root, {})
    saved = as_an_older_version_saved(root, "base.0", {"kind": "check_fail", "attempt": "base.0"})
    events = resumed_to_one_outcome(root, "base.0", saved)
    assert "Traceback" not in capsys.readouterr().err
    assert [event["kind"] for event in events[4:]] == [
        "preflight",
        "reconciliation",
        "completion",
        "nomination",
    ]
    assert events[-1]["payload"] == {"improved": False, "reason": "infrastructure"}
    assert not [event for event in events if event["kind"] == "baseline"], "no report was made up"


REFUSED_NOW = [
    # The three of the issue.
    {"kind": "check_fail"},
    {"kind": "measure", "metric": "cell_area", "unit": "um^2"},
    {"kind": "unmetered", "times": None},
    # And the rest of what that version saved without a word.
    {"kind": "check_fail", "check": None},
    {"kind": "measure"},
    {"kind": "unmetered", "times": "cpu_seconds"},
    {"kind": "explode"},
    {"kind": None},
    {"kind": "no_promotion", "atempt": "base.0"},
    {"kind": "wrong_identity", "where": "read"},
    {"kind": "wrong_identity", "where": ["poll"]},
    {"kind": "cancel_slow", "polls": "2"},
    {"kind": "cancel_error", "times": None},
    {"kind": "read_error", "times": 1.5},
    {"kind": "patch_report"},
    {"kind": "patch_report", "patch": [["promoted", False]]},
    {"kind": "bad_report", "hang": 0},
    {"kind": "forget", "polls": 10**400},
]


@pytest.mark.parametrize("state", ["succeeded", "running"])
@pytest.mark.parametrize("fault", REFUSED_NOW, ids=lambda value: str(value)[:44])
def test_42_a_baseline_with_a_fault_this_version_refuses_is_recorded_once(tmp_path, fault, state):
    root = in_flight_on_disk(tmp_path)
    saved = as_an_older_version_saved(root, "base.0", {**fault, "attempt": "base.0"}, state)
    events = resumed_to_one_outcome(root, "base.0", saved)
    assert events[-1]["payload"] == {"improved": False, "reason": "infrastructure"}


@pytest.mark.parametrize("state", ["succeeded", "running"])
@pytest.mark.parametrize("fault", REFUSED_NOW[:3], ids=lambda value: str(value)[:44])
def test_42_a_later_attempt_is_recorded_once_and_the_campaign_goes_on(tmp_path, fault, state):
    root = in_flight_at(tmp_path, "var.1")
    saved = as_an_older_version_saved(root, "var.1", {**fault, "attempt": "var.1"}, state)
    events = resumed_to_one_outcome(root, "var.1", saved)
    assert dispatched(events)[:2] == ["base.0", "var.1"] and len(dispatched(events)) > 2
    later = [ended(events, attempt)[0]["status"] for attempt in dispatched(events)[2:]]
    assert later and set(later) == {"succeeded"}, "the attempts after it ran as usual"
    assert events[-1]["payload"]["reason"] == "stopped"


@pytest.mark.parametrize(
    ("attempt", "fault", "kinds"),
    [
        # The valid controls: the same files with a fault this version accepts, or none.
        ("base.0", None, ["preflight", "reconciliation", "completion", "baseline"]),
        (
            "base.0",
            {"kind": "check_fail", "attempt": "base.0", "check": "sta.setup"},
            ["preflight", "reconciliation", "completion", "baseline", "nomination"],
        ),
        (
            "var.1",
            {"kind": "check_fail", "attempt": "var.1", "check": "sta.setup"},
            ["preflight", "reconciliation", "completion", "visible_grade"],
        ),
        (
            "var.1",
            {"kind": "measure", "attempt": "var.1", "metric": "cell_area", "value": 1, "unit": "m"},
            ["preflight", "reconciliation", "completion", "visible_grade"],
        ),
        (
            "var.1",
            {"kind": "unmetered", "attempt": "var.1", "times": []},
            ["preflight", "reconciliation", "completion", "visible_grade"],
        ),
    ],
    ids=lambda value: str(value)[:44],
)
def test_42_a_saved_fault_this_version_accepts_acts_as_it_always_did(
    tmp_path, attempt, fault, kinds
):
    root = in_flight_at(tmp_path, attempt)
    saved = as_an_older_version_saved(root, attempt, fault)
    before = on_disk(root)
    assert main(["resume", str(root)]) == 0
    first = on_disk(root)
    events = first["events"]
    assert [event["kind"] for event in events[len(before["events"]) :]][: len(kinds)] == kinds
    (completion,) = ended(events, attempt)
    assert completion["status"] == "succeeded" and completion["job"] == saved["job"]
    assert len(dispatched(events)) == len(set(dispatched(events)))
    assert events[-1]["kind"] == "nomination"
    assert main(["resume", str(root)]) == 0
    assert on_disk(root) == first


def a_spec(attempt: str = "var.1", **config) -> JobSpec:
    return JobSpec("demo-01", "sha256:" + "ab" * 32, attempt, "variant", "base.0", config, 1)


def a_job(worker, lease: str = "lease-1", attempt: str = "var.1"):
    spec = a_spec(attempt)
    return spec, worker.submit(lease, spec)


def job_file(worker) -> Path:
    (path,) = worker.root.glob("*.json")
    return path


@pytest.mark.parametrize("state", ["succeeded", "running"])
@pytest.mark.parametrize("fault", REFUSED_NOW, ids=lambda value: str(value)[:44])
def test_42_the_worker_never_acts_on_a_saved_fault_it_would_refuse(tmp_path, fault, state):
    """Every call answers, the same way each time, and the file stays as it was found."""
    worker = SimWorker(tmp_path / "worker", manifest(), {"duration_polls": 3})
    spec, status = a_job(worker)
    saved = json.loads(job_file(worker).read_text(encoding="utf-8"))
    saved["fault"] = {**fault, "attempt": "var.1"}
    if state == "succeeded":
        saved.update(polls=3, state="succeeded", exit_code=0)
    job_file(worker).write_text(json.dumps(saved), encoding="utf-8")
    found = job_file(worker).read_bytes()
    answers = []
    for again in (worker, SimWorker(tmp_path / "worker", manifest(), {"duration_polls": 0})):
        answers += [
            again.lookup("lease-1"),
            again.submit("lease-1", spec),
            again.poll(status.job),
            again.poll(status.job),
            again.cancel(status.job),
            again.lookup("lease-1"),
        ]
        with pytest.raises(WorkerError) as unread:
            again.read("var.1", "var.1/sta/setup")
        assert unread.value.transient is False
    assert all(answer == answers[0] for answer in answers)
    answer = answers[0]
    assert (answer.job, answer.lease, answer.spec) == (status.job, "lease-1", status.spec)
    assert (answer.state, answer.code, answer.transient) == (
        "failed",
        "infrastructure.tool_error",
        False,
    )
    assert answer.report is None and answer.exit_code is None
    assert identity_problem(answer, "lease-1", spec.digest(), status.job) is None
    assert job_file(worker).read_bytes() == found, "never advanced, stopped or rewritten"
    assert again.submissions == [], "and never submitted again"


@pytest.mark.parametrize(
    ("state", "fault", "members"),
    [
        # As an older version left them (review round 4 of pull request 41 holds a file to
        # that): it failed a job only under a "fail" fault, with the outcome that fault
        # names, and it cancelled a job under any fault, with no outcome.
        (
            "failed",
            {
                "kind": "fail",
                "code": "infrastructure.timeout",
                "transient": True,
                "exit_code": 7,
                "nonsense": 1,
            },
            {"polls": 1, "code": "infrastructure.timeout", "transient": True, "exit_code": 7},
        ),
        ("cancelled", {"kind": "check_fail"}, {"cancel_requested": True}),
    ],
)
def test_42_a_job_that_had_already_ended_badly_is_answered_as_it_was_saved(
    tmp_path, state, fault, members
):
    worker = SimWorker(tmp_path / "worker", manifest(), {})
    _spec, status = a_job(worker)
    saved = json.loads(job_file(worker).read_text(encoding="utf-8"))
    saved.update(state=state, fault={**fault, "attempt": "var.1"}, **members)
    assert simulated._fault_problem(saved["fault"]) is not None
    job_file(worker).write_text(json.dumps(saved), encoding="utf-8")
    found = job_file(worker).read_bytes()
    answer = worker.poll(status.job)
    assert answer == worker.lookup("lease-1") == worker.cancel(status.job)
    assert answer.state == state and answer.report is None
    if state == "failed":
        assert (answer.code, answer.transient, answer.exit_code) == (
            "infrastructure.timeout",
            True,
            7,
        )
    assert job_file(worker).read_bytes() == found


NOT_AS_THE_WORKER_WRITES_IT = [
    # Members of a job file, other than its fault, that the worker computes with.
    {"polls": "1"},
    {"polls": -1},
    {"polls": None},
    {"polls": 1.0},
    {"polls": 10**400},
    {"state": "done"},
    {"state": None},
    {"state": ["running"]},
    {"fault": "hang"},
    {"fault": []},
    {"cancel_errors": "1"},
    {"read_errors": [1]},
    {"stopping": 1.5},
    {"stopping": True},
]


def unlike_the_worker_s(path: Path, members: dict) -> bytes:
    job = {**json.loads(path.read_text(encoding="utf-8")), **members}
    path.write_text(json.dumps(job), encoding="utf-8")
    return path.read_bytes()


@pytest.mark.parametrize("members", NOT_AS_THE_WORKER_WRITES_IT, ids=str)
def test_42_nor_on_any_other_member_it_computes_with(tmp_path, members):
    """The state and the counts, as the fault: checked before they are read."""
    worker = SimWorker(tmp_path / "worker", manifest(), {"duration_polls": 2})
    spec, status = a_job(worker)
    found = unlike_the_worker_s(job_file(worker), members)
    answers = [
        worker.lookup("lease-1"),
        worker.submit("lease-1", spec),
        worker.poll(status.job),
        worker.cancel(status.job),
    ]
    assert all(answer == answers[0] for answer in answers)
    assert (answers[0].state, answers[0].code, answers[0].transient, answers[0].report) == (
        "failed",
        "infrastructure.tool_error",
        False,
        None,
    )
    assert (answers[0].job, answers[0].lease, answers[0].spec) == (
        status.job,
        "lease-1",
        status.spec,
    )
    with pytest.raises(WorkerError):
        worker.read("var.1", "var.1/sta/setup")
    assert job_file(worker).read_bytes() == found


@pytest.mark.parametrize("missing", ["polls", "state", "fault"])
def test_42_nor_on_a_job_file_that_lacks_one_of_them(tmp_path, missing):
    worker = SimWorker(tmp_path / "worker", manifest(), {})
    _spec, status = a_job(worker)
    job = json.loads(job_file(worker).read_text(encoding="utf-8"))
    del job[missing]
    job_file(worker).write_text(json.dumps(job), encoding="utf-8")
    found = job_file(worker).read_bytes()
    answer = worker.poll(status.job)
    assert answer == worker.lookup("lease-1") == worker.cancel(status.job)
    assert (answer.state, answer.code, answer.transient) == (
        "failed",
        "infrastructure.tool_error",
        False,
    )
    assert job_file(worker).read_bytes() == found


@pytest.mark.parametrize("members", [{"polls": "1"}, {"state": "done"}, {"stopping": 1.5}], ids=str)
def test_42_such_a_job_is_recorded_once_as_well(tmp_path, members):
    root = in_flight_on_disk(tmp_path)
    (path,) = (root / "worker").glob("*.json")
    unlike_the_worker_s(path, members)
    events = resumed_to_one_outcome(root, "base.0", json.loads(path.read_text(encoding="utf-8")))
    assert events[-1]["payload"] == {"improved": False, "reason": "infrastructure"}


NAMES_NO_JOB = [
    "",
    "{",
    "[]",
    "null",
    '{"job": 1}',
    '{"job": "job-lease-1", "lease": "lease-1", "spec": "sha256:00"}',
    '{"job": "job-lease-1", "lease": "lease-1", "spec": "sha256:00", "record": {"attempt": 1}}',
    '{"job": "job-lease-2", "lease": "lease-2", "spec": "sha256:00", '
    '"record": {"attempt": "var.1", "config": {}, "seed": 1}}',  # another lease's
]


@pytest.mark.parametrize("text", NAMES_NO_JOB, ids=lambda value: str(value)[:40])
def test_42_a_file_that_names_no_job_is_not_guessed_at(tmp_path, text):
    """The worker cannot say what it holds, and says that: the one error its callers expect."""
    worker = SimWorker(tmp_path / "worker", manifest(), {})
    spec, status = a_job(worker)
    job_file(worker).write_text(text, encoding="utf-8")
    for call in (
        lambda: worker.lookup("lease-1"),
        lambda: worker.submit("lease-1", spec),
        lambda: worker.poll(status.job),
        lambda: worker.cancel(status.job),
        lambda: worker.read("var.1", "var.1/sta/setup"),
    ):
        with pytest.raises(WorkerError) as refusal:
            call()
        assert refusal.value.transient is False
    assert job_file(worker).read_text(encoding="utf-8") == text
    assert worker.submissions == ["lease-1"], "and nothing is started in its place"


def test_42_the_controller_stops_for_such_a_file_and_starts_nothing(tmp_path, capsys):
    """Not knowing is a reason to stop, not to guess: a stop, with its status, and no job."""
    root = in_flight_on_disk(tmp_path)
    (path,) = (root / "worker").glob("*.json")
    original = path.read_bytes()
    path.write_text("{", encoding="utf-8")
    before = on_disk(root)
    for _again in range(2):
        assert main(["resume", str(root)]) == 4
        error = capsys.readouterr().err
        assert "the worker cannot say what it holds for base.0" in error
        assert "the ledger is intact" in error and "Traceback" not in error
    now = on_disk(root)
    assert now["jobs"] == before["jobs"] and dispatched(now["events"]) == ["base.0"]
    added = [event["kind"] for event in now["events"][len(before["events"]) :]]
    assert added == ["preflight", "preflight"], "what every stopped resume records, and no more"
    path.write_bytes(original)  # the file back as it was: the job is found and finishes, once
    assert main(["resume", str(root)]) == 0
    events = ledger_of(root)
    assert dispatched(events).count("base.0") == 1 and ended(events, "base.0")[0]["status"] == (
        "succeeded"
    )


def test_42_the_saved_fault_is_held_to_the_rule_for_a_supplied_one(tmp_path):
    """One rule: what ``--worker-config`` would refuse is what a job file is not trusted with."""
    worker = SimWorker(tmp_path / "worker", manifest(), {})
    a_job(worker)
    saved = json.loads(job_file(worker).read_text(encoding="utf-8"))  # a job, whole
    for fault in REFUSED_NOW:
        entry = {**fault, "attempt": "var.1"}
        assert simulated._fault_problem(entry) is not None, fault
        assert simulated.settings_problem({"faults": [entry]}, manifest()) is not None, fault
        assert not SimWorker._usable({**saved, "fault": entry}), fault
    assert SimWorker._usable({**saved, "fault": None})
    forget = {"kind": "forget", "attempt": "var.1"}
    assert SimWorker._usable({**saved, "polls": 3, "fault": forget})  # it only counts calls


def test_42_the_engine_document_tells_the_two_repairs_apart():
    """R1-04: correcting the binding is one thing, a job with a saved fault is another."""
    text = " ".join((DOCS / "engine.md").read_text(encoding="utf-8").split())
    assert "Correcting the settings in `run.json` makes the campaign resumable again." not in text
    for phrase in (
        "**Correcting the binding does not correct a job.**",
        "[#42](https://github.com/shalan/sipath-pilot/issues/42)",
        "a `check_fail` without its `check`, a `measure` without its `value`, an `unmetered` "
        "fault whose `times` is `null`",
        "answered as `failed` with `infrastructure.tool_error`, not transient",
        "Its file is not changed",
        "no second job is dispatched for the attempt",
        "Another `resume` adds nothing",
        "cannot be corrected and is not to be edited",
        "it holds the state and the counts of the file to what it writes itself",
        "A file in the worker's directory that names no job at all",
        "the controller stops with exit status 4",
    ):
        assert phrase in text, phrase


test_41r1_04_the_repair_instructions_tell_the_binding_from_a_saved_job = (
    test_42_the_engine_document_tells_the_two_repairs_apart
)


def test_41r1_04_the_reproduction_of_the_finding(tmp_path, capsys):
    """An older campaign, its binding corrected: the saved job no longer raises on resume."""
    root = in_flight_on_disk(tmp_path)
    save_settings(root, a_fault("check_fail"))  # as the older version saved it, unchecked
    as_an_older_version_saved(root, "base.0", {"kind": "check_fail", "attempt": "base.0"})
    before = on_disk(root)
    assert main(["resume", str(root)]) == 2, "first the binding: nothing happens until it is right"
    error = capsys.readouterr().err
    assert '"faults" entry 0: "check" must name the check that fails' in error
    assert on_disk(root) == before
    save_settings(root, {})
    for _again in range(2):
        assert main(["resume", str(root)]) == 0, "then the job: recorded, not raised"
    events = ledger_of(root)
    added = [event["kind"] for event in events[len(before["events"]) :]]
    assert added == ["preflight", "reconciliation", "completion", "nomination"]
    assert ended(events, "base.0")[0]["code"] == "infrastructure.tool_error"


# == 43 == the numbers the simulated costs are computed from, taken together =================


def narrow() -> dict:
    """The campaign of the issue: a legal knob whose range is 1e-155 wide."""
    record = manifest()
    record["platform"]["knobs"][0].update(min=0, max=1e-155)
    return record


def run_of(tmp_path, record, settings) -> tuple[list[str], Path]:
    command, root = sim_command(tmp_path, settings)
    (tmp_path / "manifest.json").write_bytes(canonical_bytes(record))
    return command, root


def in_flight_with(tmp_path, record, settings) -> Path:
    """A campaign of ``record`` with its first job in flight and ``settings`` saved for it.

    The job is started by a worker with no settings, as a version that did
    not check would have started it with these.
    """
    root = tmp_path / "campaign"
    binding = {
        "policy": SIM_POLICY,
        "worker": {"kind": "sim", "config": settings},
        "poll_interval": 0.01,
    }
    store = CampaignStore.create(root, record)
    (root / "run.json").write_text(json.dumps(binding, indent=2) + "\n", encoding="utf-8")
    freeze(store, 1)
    store.close()
    store = CrashingStore.open(root)
    store.crash_at, store.mode = 3, "after"
    try:
        with pytest.raises(Crash, match="dispatch"):
            Engine(store, SimWorker(root / "worker", record, {}), SIM_POLICY).run()
    finally:
        store.close()
    return root


def test_43_the_reproduction_of_the_issue(tmp_path, capsys):
    """The initial run and two resumes of the example, and what they leave."""
    record, settings = narrow(), {"optimum": {"place.density": 1}}
    assert check_record(record) == [], "the campaign is a legal one"
    (tmp_path / "run").mkdir()
    command, root = run_of(tmp_path / "run", record, settings)
    assert main(command) == 2
    error = capsys.readouterr().err
    assert "the worker's settings cannot be used" in error and "Traceback" not in error
    assert "the simulated costs could exceed 1000000000000000" in error
    assert 'The knob farthest from its optimum is "place.density"' in error
    assert not root.exists(), "refused before anything was started"
    # A campaign an older version began with them, its first job in flight.
    root = in_flight_with(tmp_path, record, settings)
    before = on_disk(root)
    error = refused_twice(root, capsys, "the simulated costs could exceed")
    assert "No job was started" in error
    # Brought nearer, the optimum is usable, and the job that was in flight finishes once.
    save_settings(root, {"optimum": {"place.density": 1e-150}})
    goes_on_from(root, before)


@pytest.mark.parametrize(
    "settings",
    [
        {},
        {"optimum": {"place.density": 5e-156}},
        {"optimum": {"place.density": 1e-150}, "noise": 0.05},  # a hundred thousand spans out
        {"defaults": {"place.density": 1e-155}, "duration_polls": 2},
    ],
    ids=str,
)
def test_43_the_narrow_campaign_runs_with_settings_at_its_own_scale(tmp_path, settings):
    command, root = run_of(tmp_path, narrow(), settings)
    assert main(command) == 0
    events = ledger_of(root)
    assert events[-1]["kind"] == "nomination" and len(dispatched(events)) > 1
    assert {ended(events, attempt)[0]["status"] for attempt in dispatched(events)} == {"succeeded"}
    for _again in range(2):
        assert main(["resume", str(root)]) == 0
        assert ledger_of(root) == events


@pytest.mark.parametrize(
    "settings",
    [
        # Ordinary optima outside the range of the knob, which is 0.3 to 0.9.
        {"optimum": {"place.density": 5.0}},
        {"optimum": {"place.density": -3}},
        {"optimum": {"place.density": 1000.0}, "noise": 0.1},
        {"optimum": {"place.density": 1_000_000}},
        {"defaults": {"place.density": 400.0}},
    ],
    ids=str,
)
def test_43_the_well_scaled_control_with_an_optimum_outside_the_range(tmp_path, settings):
    command, root = sim_command(tmp_path, settings)
    assert main(command) == 0
    events = ledger_of(root)
    assert events[-1]["kind"] == "nomination"
    assert {ended(events, attempt)[0]["status"] for attempt in dispatched(events)} == {"succeeded"}
    assert main(["resume", str(root)]) == 0
    assert ledger_of(root) == events


def knob_of(low, high, kind: str = "number") -> dict:
    record = manifest()
    record["platform"]["knobs"][0].update(type=kind, min=low, max=high)
    return record


TOGETHER = [
    # (the knob's range, the settings, whether they can be used together)
    ((0.3, 0.9), {"optimum": {"place.density": 0.9 + 0.6 * 1.8e6}}, True),
    ((0.3, 0.9), {"optimum": {"place.density": 0.9 + 0.6 * 1.9e6}}, False),
    ((0.3, 0.9), {"optimum": {"place.density": 0.3 - 0.6 * 1.9e6}}, False),
    ((0.3, 0.9), {"optimum": {"place.density": 0.9 + 0.6 * 1.0e6}, "noise": 0.5}, True),
    ((0.3, 0.9), {"optimum": {"place.density": 0.9 + 0.6 * 1.0e6}, "noise": 9.0}, False),
    ((0.3, 0.9), {"noise": 9.0e11}, True),
    ((0.3, 0.9), {"noise": 1.1e12}, False),
    ((0.3, 0.9), {"defaults": {"place.density": 0.6 + 0.6 * 1.8e6}}, True),
    ((0.3, 0.9), {"defaults": {"place.density": 0.6 - 0.6 * 1.9e6}}, False),
    ((0, 1e-155), {"optimum": {"place.density": 1}}, False),
    ((0, 1e-155), {"optimum": {"place.density": 1e-149}}, True),
    ((0, 1e-155), {"optimum": {"place.density": 1e-148}}, False),
    ((0, 5e-324), {}, True),
    ((0, 5e-324), {"optimum": {"place.density": 5e-318}}, True),
    ((0, 5e-324), {"optimum": {"place.density": 1e-300}}, False),
    ((-(2**53 - 1), 2**53 - 1), {"optimum": {"place.density": 2**53 - 1}}, True),
    ((2**53 - 2, 2**53 - 1), {"optimum": {"place.density": -(2**53 - 1)}}, False),
    # A knob with one value only has a span of one, as the costs take it.
    ((0.5, 0.5), {"optimum": {"place.density": 1.0e6}}, True),
    ((0.5, 0.5), {"optimum": {"place.density": 2.0e6}}, False),
    ((7, 7), {"defaults": {"place.density": 2_000_000}}, False),
]


@pytest.mark.parametrize(("bounds", "settings", "usable"), TOGETHER, ids=lambda value: str(value))
def test_43_the_bounds_the_optimum_the_defaults_and_the_noise_are_checked_together(
    tmp_path, bounds, settings, usable
):
    """And where they are accepted, the costs at the ends of the range are what was promised."""
    record = knob_of(
        *bounds, "integer" if all(isinstance(end, int) for end in bounds) else "number"
    )
    problem = simulated.settings_problem(settings, record)
    assert (problem is None) is usable, problem
    if not usable:
        assert "the simulated costs could exceed 1000000000000000" in problem
        # Noise that is too much by itself is said to be that, and no knob is to blame.
        assert '"place.density"' in problem or "even with every knob at its optimum" in problem
        with pytest.raises(worker_base.SettingsError):
            SimWorker(tmp_path / "worker", record, settings)
        return
    worker = SimWorker(tmp_path / "worker", record, settings)
    for value in (*bounds, None):
        config = {} if value is None else {"place.density": value}
        for seed in (1, 2, 3):
            for metric in worker._measure(config, seed):
                assert math.isfinite(metric["value"]) and abs(metric["value"]) <= 2**53 - 1


def test_43_settings_that_pass_each_alone_are_what_the_rule_is_for():
    """Every number of the issue is an ordinary one. Only together are they out of reach."""
    settings = {"optimum": {"place.density": 1}}
    assert simulated.settings_problem(settings) is None
    assert simulated.settings_problem(settings, manifest()) is None
    assert simulated.settings_problem({}, narrow()) is None
    assert simulated.settings_problem(settings, narrow()) is not None


def uncomputable(*_args, **_kwargs):
    raise OverflowError("(34, 'Result too large')")


def by_zero(*_args, **_kwargs):
    raise ZeroDivisionError("float division by zero")


def no_value(*_args, **_kwargs):
    raise ValueError("math domain error")


def infinite(*_args, **_kwargs):
    return [{"name": "cell_area", "value": math.inf, "unit": "um^2"}]


def not_a_number(*_args, **_kwargs):
    return [{"name": "cell_area", "value": math.nan, "unit": "um^2"}]


def test_43_a_job_whose_costs_cannot_be_computed_fails_and_the_command_does_not(
    tmp_path, capsys, monkeypatch
):
    """The second line, with the first taken away: the example of the issue, run and resumed."""
    monkeypatch.setattr(simulated, "_domain_problem", lambda *_args: None, raising=False)
    command, root = run_of(tmp_path, narrow(), {"optimum": {"place.density": 1}})
    assert main(command) == 0
    assert "Traceback" not in capsys.readouterr().err
    first = on_disk(root)
    events = first["events"]
    assert [event["kind"] for event in events[3:]] == ["dispatch", "completion", "nomination"]
    (completion,) = ended(events, "base.0")
    assert (completion["status"], completion["code"], completion["transient"]) == (
        "failed",
        "infrastructure.tool_error",
        False,
    )
    assert events[-1]["payload"] == {"improved": False, "reason": "infrastructure"}
    for _again in range(2):
        assert main(["resume", str(root)]) == 0
        assert on_disk(root) == first, "the same answer on every replay, and nothing added"


@pytest.mark.parametrize("failure", [uncomputable, by_zero, no_value, infinite, not_a_number])
def test_43_no_call_of_the_worker_raises_for_arithmetic(tmp_path, monkeypatch, failure):
    """Whatever the arithmetic does, ``submit``, ``lookup``, ``poll`` and ``cancel`` answer."""
    worker = SimWorker(tmp_path / "worker", manifest(), {"duration_polls": 1})
    spec, status = a_job(worker)
    assert status.state == "running"
    monkeypatch.setattr(SimWorker, "_costs", failure)
    answers = [worker.poll(status.job)]
    ended_as = job_file(worker).read_bytes()
    assert json.loads(ended_as)["state"] == "succeeded", "the job itself ran to its end"
    for again in (worker, SimWorker(tmp_path / "worker", manifest(), {"duration_polls": 1})):
        answers += [
            again.lookup("lease-1"),
            again.submit("lease-1", spec),
            again.poll(status.job),
            again.cancel(status.job),
        ]
        with pytest.raises(WorkerError) as unread:
            again.read("var.1", "var.1/sta/setup")
        assert unread.value.transient is False
    assert all(answer == answers[0] for answer in answers), "deterministic"
    answer = answers[0]
    assert (answer.state, answer.code, answer.transient, answer.report, answer.exit_code) == (
        "failed",
        "infrastructure.tool_error",
        False,
        None,
        None,
    )
    assert (answer.job, answer.lease) == (status.job, "lease-1")
    assert job_file(worker).read_bytes() == ended_as


def test_43_a_configuration_beyond_the_platform_s_range_is_a_failed_job_too(tmp_path):
    """The real arithmetic, not a stand-in: what the check cannot see is caught when it happens."""
    record = narrow()
    worker = SimWorker(tmp_path / "worker", record, {})
    spec = a_spec("var.1", **{"place.density": 1.0})
    status = worker.submit("lease-1", spec)
    for _poll in range(3):
        status = worker.poll(status.job)
    assert (status.state, status.code, status.transient) == (
        "failed",
        "infrastructure.tool_error",
        False,
    )
    inside = a_spec("var.2", **{"place.density": 5e-156})
    status = worker.submit("lease-2", inside)
    assert worker.poll(status.job).state == "succeeded"


def test_43_a_time_that_has_no_finite_value_is_left_out(tmp_path):
    worker = SimWorker(tmp_path / "worker", manifest(), {})
    _spec, status = a_job(worker)
    worker.config["cpu_seconds"] = 10**400  # behind the worker's back
    worker.config["wall_seconds"] = math.inf
    assert worker.poll(status.job).costs == {}
    worker.config["wall_seconds"] = 4
    assert worker.poll(status.job).costs == {"wall_seconds": 4.0}


def test_43_the_engine_document_states_the_rule_and_the_second_line():
    text = " ".join((DOCS / "engine.md").read_text(encoding="utf-8").split())
    for phrase in (
        "**The settings and the platform are checked together.**",
        "exactly, in rational arithmetic",
        "at either end of its range or at its default",
        "Settings are refused unless that is at most 10^15",
        "about 1.8 million spans beyond the range",
        "**A job whose costs cannot be computed fails; the call does not.**",
        "no exception leaves `submit`, `lookup`, `poll` or `cancel`",
        "in the same way on every call and in every later process",
    ):
        assert phrase in text, phrase
