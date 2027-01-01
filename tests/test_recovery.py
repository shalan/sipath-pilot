# SPDX-License-Identifier: Apache-2.0
"""Interrupt the controller at every step and require a clean recovery (plan 4, A4).

A crash is injected where it hurts: at a ledger append. ``before`` raises
before the event is written, so whatever the engine last did to the outside
world is not on record. ``after`` raises once it is written, so the record is
ahead of the engine's next action. Every event of a reference campaign is
crashed both ways; each run is then resumed by a fresh engine, a fresh worker
client and a fresh policy process, which is all a restarted controller has.
"""

from __future__ import annotations

import json
import os
import signal
import sqlite3
import subprocess
import sys
import time

import pytest

from pilot.canonical import canonical_bytes
from pilot.cli.main import main
from pilot.controller.state import LedgerError, replay
from pilot.controller.store import CampaignStore
from support.harness import (
    GRID,
    Campaign,
    check_invariants,
    fault,
    grid,
    manifest,
    scripted,
    variant,
)

STOP = {"kind": "stop", "reason": "done"}


class Crash(BaseException):
    """Stands in for the process dying: nothing may catch it and carry on."""


class CrashingStore(CampaignStore):
    crash_at: int | None = None
    mode = "after"

    def append(self, kind, at, payload, **members):
        hit = self.count == self.crash_at
        if hit and self.mode == "before":
            raise Crash(kind)
        event = super().append(kind, at, payload, **members)
        if hit:
            raise Crash(kind)
        return event


def crash(campaign: Campaign, at: int, mode: str) -> str | None:
    """Run until the append of event ``at``; return the kind it died on, if it died."""
    store = campaign.store(CrashingStore.open)
    store.crash_at, store.mode = at, mode
    try:
        campaign.engine(store).run()
    except Crash as died:
        return str(died)
    finally:
        store.close()
    return None


def resume(campaign: Campaign):
    campaign.worker = campaign.new_worker()
    return campaign.run()


SLOW = {"optimum": {"place.density": 0.6}, "duration_polls": 3}


def reference(tmp_path):
    run = Campaign(tmp_path / "reference", manifest(), grid(points=2), SLOW)
    run.run()
    return run.kinds()


def test_the_reference_campaign_covers_every_step_of_the_loop(tmp_path):
    kinds = reference(tmp_path)
    assert set(kinds) == {
        "campaign_frozen",
        "preflight",
        "reservation",
        "dispatch",
        "completion",
        "baseline",
        "observation",
        "proposal",
        "visible_grade",
        "nomination",
    }


@pytest.mark.parametrize("mode", ["before", "after"])
def test_a_crash_at_any_event_recovers_without_duplicate_work(tmp_path, mode):
    kinds = reference(tmp_path)
    findings = set()
    lost_requests = 0
    for at in range(1, len(kinds)):
        run = Campaign(tmp_path / f"{mode}-{at}", manifest(), grid(points=2), SLOW)
        died_on = crash(run, at, mode)
        assert died_on == kinds[at], "the crash landed on the intended step"
        interrupted = run.state()
        assert interrupted.count == (at if mode == "before" else at + 1)
        state = resume(run)
        assert state.closed, f"crash {mode} {kinds[at]} at {at} did not recover"
        assert check_invariants(run) == state
        # An attempt reached the worker at most once, however the crash fell.
        attempts = [job["record"]["attempt"] for job in run.jobs()]
        assert len(attempts) == len(set(attempts))
        dispatched = [e["attempt"] for e in run.of("dispatch")]
        adopted = [
            e["attempt"]
            for e in run.of("reconciliation")
            if e["payload"]["finding"] in ("reattached", "collected")
        ]
        assert len(dispatched) == len(set(dispatched))
        for attempt in attempts:
            assert attempt in dispatched or attempt in adopted
        findings.update(e["payload"]["finding"] for e in run.of("reconciliation"))
        lost_requests += run.rejection_codes().count("infrastructure.policy_lost")
    # Dying before a record is written leaves the worker ahead of the ledger; dying
    # after leaves the ledger ahead of the worker. Each needs its own recovery.
    expected = {
        "before": {"reattached", "collected"},
        "after": {"not_dispatched", "reattached"},
    }
    assert findings == expected[mode]
    assert lost_requests, "an open request was closed as lost at least once"


def test_a_reservation_without_a_dispatch_is_dispatched_once_on_resume(tmp_path):
    run = Campaign(tmp_path, manifest(), scripted(tmp_path / "s", [variant(0.6), STOP]), SLOW)
    kinds = reference(tmp_path)
    at = kinds.index("reservation", 3)  # the first variant's reservation
    assert crash(run, at, "after") == "reservation"
    assert run.state().in_flight().status == "reserved" and len(run.jobs()) == 1
    state = resume(run)
    recovered = [e for e in run.events() if e.get("attempt") == "var.1"]
    assert [e["kind"] for e in recovered][:4] == [
        "reservation",
        "reconciliation",
        "dispatch",
        "completion",
    ]
    assert recovered[1]["payload"]["finding"] == "not_dispatched"
    assert state.attempts["var.1"].outcome == "improved"


def test_a_job_started_before_its_dispatch_was_recorded_is_adopted(tmp_path):
    """The worker took the job, then the controller died before writing it down."""
    run = Campaign(tmp_path, manifest(), scripted(tmp_path / "s", [variant(0.6), STOP]), SLOW)
    kinds = reference(tmp_path)
    at = kinds.index("dispatch", 4)  # the first variant's dispatch
    assert crash(run, at, "before") == "dispatch"
    assert run.state().in_flight().status == "reserved"
    assert len(run.jobs()) == 2, "the worker already holds the job"
    resume(run)
    events = [e for e in run.events() if e.get("attempt") == "var.1"]
    assert [e["kind"] for e in events][:3] == ["reservation", "reconciliation", "completion"]
    assert events[1]["payload"]["finding"] == "reattached"
    assert events[1]["payload"]["job"] == events[2]["payload"]["job"]
    assert [job["record"]["attempt"] for job in run.jobs()].count("var.1") == 1


def test_a_finished_job_is_collected_not_rerun(tmp_path):
    run = Campaign(tmp_path, manifest(), scripted(tmp_path / "s", [variant(0.6), STOP]))
    kinds = reference(tmp_path)
    at = kinds.index("completion", 6)  # the first variant's completion
    assert crash(run, at, "before") == "completion"
    job = next(j for j in run.jobs() if j["record"]["attempt"] == "var.1")
    assert job["state"] == "succeeded", "the work finished; only the record is missing"
    resume(run)
    finding = run.of("reconciliation")[0]["payload"]
    assert finding["finding"] == "collected"
    assert [job["record"]["attempt"] for job in run.jobs()].count("var.1") == 1


def test_an_accepted_proposal_is_reconciled_by_its_key(tmp_path):
    """The proposal was recorded; the controller died before it reserved anything."""
    run = Campaign(tmp_path, manifest(), scripted(tmp_path / "s", [variant(0.6), STOP]), SLOW)
    kinds = reference(tmp_path)
    at = kinds.index("proposal")
    assert crash(run, at, "after") == "proposal"
    pending = run.state().request.pending
    assert pending["kind"] == "variant"
    resume(run)
    proposal = run.of("proposal")[0]
    reservation = run.of("reservation")[1]
    assert reservation["idempotency_key"] == proposal["idempotency_key"] == pending["key"]
    assert reservation["payload"]["proposal"] == proposal["payload"]["proposal"]
    assert not run.of("rejection"), "the recorded answer was used; nothing was lost"
    assert run.state().charged["turns"] == len(run.of("proposal"))


def test_a_request_left_open_is_charged_and_closed_as_lost(tmp_path):
    run = Campaign(tmp_path, manifest(), scripted(tmp_path / "s", [variant(0.6), STOP]))
    kinds = reference(tmp_path)
    assert crash(run, kinds.index("observation"), "after") == "observation"
    assert run.state().request.request == "req-0001"
    resume(run)
    lost = run.of("rejection")[0]
    assert lost["request"] == "req-0001"
    assert lost["payload"]["code"] == "infrastructure.policy_lost"
    assert lost["charge"] == {"turns": 1}
    assert run.of("observation")[1]["request"] == "req-0002"
    assert run.observations()[1]["last"]["outcome"] == "infrastructure_error"


def test_a_cancel_in_progress_is_finished_on_resume(tmp_path):
    record = manifest(**{"measurement/timeouts": {"step_seconds": 20, "episode_seconds": 14400}})
    sim = {"faults": [{"attempt": "var.1", "kind": "hang"}]}
    probe = Campaign(
        tmp_path / "probe", record, scripted(tmp_path / "s", [variant(0.6), STOP]), sim
    )
    probe.run()
    at = probe.kinds().index("cancellation")
    run = Campaign(tmp_path / "run", record, scripted(tmp_path / "s", [variant(0.6), STOP]), sim)
    assert crash(run, at, "after") == "cancellation"
    assert run.state().in_flight().cancelling == "deadline"
    resume(run)
    assert len(run.of("cancellation")) == 1, "it is not cancelled a second time"
    assert run.of("completion")[1]["payload"]["status"] == "timed_out"
    check_invariants(run)


def test_work_the_worker_no_longer_holds_is_quarantined_on_resume(tmp_path):
    run = Campaign(tmp_path, manifest(), scripted(tmp_path / "s", [variant(0.6), STOP]), SLOW)
    kinds = reference(tmp_path)
    assert crash(run, kinds.index("dispatch", 4), "after") == "dispatch"
    held = next(p for p in (tmp_path / "worker").glob("*.json") if "var.1" in p.read_text())
    held.unlink()  # the worker restarted and lost its session
    state = resume(run)
    assert run.of("reconciliation")[0]["payload"]["finding"] == "quarantined"
    assert state.attempts["var.1"].status == "quarantined"
    assert "var.1.r1" not in state.attempts, "ambiguous work is not run again"
    check_invariants(run)


def test_resume_is_refused_when_the_environment_changed(tmp_path):
    run = Campaign(tmp_path, manifest(), grid(points=2), SLOW)
    kinds = reference(tmp_path)
    crash(run, kinds.index("baseline"), "after")
    run.sim = {**SLOW, "environment": {"threads_per_trial": 8, "cpus_per_worker": 8}}
    from pilot.controller.engine import PreflightFailed

    before = run.state().count
    with pytest.raises(PreflightFailed) as caught:
        resume(run)
    assert caught.value.mismatch == ["/cpus_per_worker", "/threads_per_trial"]
    assert "8" not in str(caught.value)
    assert run.state().count == before + 1 and run.kinds()[-1] == "preflight"
    run.sim = SLOW
    assert resume(run).closed, "the original environment may still resume it"


# -- replay refuses histories no controller could have written ---------------


@pytest.fixture(scope="module")
def history(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("history")
    run = Campaign(tmp, manifest(), scripted(tmp / "s", [variant(0.6), variant(0.5), STOP]))
    run.run()
    return run.events()


def renumber(events):
    return [{**event, "sequence": index} for index, event in enumerate(events)]


def index_of(events, kind, nth=0):
    return [i for i, event in enumerate(events) if event["kind"] == kind][nth]


def test_replay_accepts_the_real_history(history):
    assert replay(history).closed


@pytest.mark.parametrize(
    ("name", "edit", "message"),
    [
        ("no frozen event", lambda e: renumber(e[1:]), "starts with exactly one campaign_frozen"),
        ("frozen twice", lambda e: renumber([e[0], e[0], *e[1:]]), "starts with exactly one"),
        ("a gap", lambda e: [*e[:5], *e[6:]], "out of sequence"),
        (
            "completion without reservation",
            lambda e: renumber([x for x in e if x["kind"] not in ("reservation", "dispatch")]),
            "never reserved",
        ),
        (
            "success without dispatch",
            lambda e: renumber([x for x in e if x["kind"] != "dispatch"]),
            "without a dispatch",
        ),
        (
            "two attempts in flight",
            lambda e: renumber([*e[:3], {**e[2], "attempt": "base.1"}, *e[3:]]),
            "first|in flight",
        ),
        (
            "observation before the baseline",
            lambda e: renumber([*e[:2], e[index_of(e, "observation")], *e[2:]]),
            "other than the incumbent",
        ),
        (
            "grade for an unfinished attempt",
            lambda e: renumber([x for i, x in enumerate(e) if i != index_of(e, "completion", 1)]),
            "not a finished candidate|not in flight|unsettled",
        ),
        (
            "event after the nomination",
            lambda e: renumber([*e, e[index_of(e, "observation")]]),
            "follows the nomination",
        ),
    ],
)
def test_replay_names_the_first_impossible_event(history, name, edit, message):
    with pytest.raises(LedgerError, match=message):
        replay(edit([dict(event) for event in history]))


def change(history, kind, nth, **payload):
    events = [json.loads(json.dumps(event)) for event in history]
    events[index_of(events, kind, nth)]["payload"].update(payload)
    return events


def test_replay_refuses_an_incumbent_that_did_not_improve(history):
    with pytest.raises(LedgerError, match="without an improvement"):
        replay(change(history, "visible_grade", 1, incumbent=True))


def test_replay_refuses_a_nomination_of_another_attempt(history):
    events = [dict(event) for event in history]
    events[-1] = {**events[-1], "attempt": "base.0"}
    with pytest.raises(LedgerError, match="other than the incumbent"):
        replay(events)


def test_replay_refuses_a_reservation_under_another_key(history):
    events = [dict(event) for event in history]
    at = index_of(events, "reservation", 1)
    events[at] = {**events[at], "idempotency_key": "someone-elses-key"}
    with pytest.raises(LedgerError, match="key other than"):
        replay(events)


def test_replay_refuses_a_repeat_of_work_that_was_never_accepted(history):
    events = change(history, "proposal", 0, duplicate_of="var.9")
    with pytest.raises(LedgerError, match="never accepted"):
        replay(events)


# -- the real thing: kill the process, then resume from the command line -----


def wait_for(predicate, seconds=30.0):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(0.05)
    raise AssertionError("condition not reached in time")


def kinds_on_disk(root):
    try:
        connection = sqlite3.connect(f"file:{root / 'ledger.sqlite'}?mode=ro", uri=True)
        rows = connection.execute("SELECT body FROM events ORDER BY sequence").fetchall()
        connection.close()
    except sqlite3.Error:
        return []
    return [json.loads(bytes(body))["kind"] for (body,) in rows]


def test_kill_the_controller_mid_job_then_resume(tmp_path, capsys):
    root = tmp_path / "campaign"
    (tmp_path / "manifest.json").write_bytes(canonical_bytes(manifest()))
    (tmp_path / "sim.json").write_text(json.dumps({**SLOW, "duration_polls": 40}))
    command = [
        sys.executable, "-m", "pilot", "run", str(tmp_path / "manifest.json"),
        "--dir", str(root), "--worker-config", str(tmp_path / "sim.json"),
        "--poll-interval", "0.05",
        "--", sys.executable, str(GRID), "--points", "2",
    ]  # fmt: skip
    process = subprocess.Popen(command, start_new_session=True, stderr=subprocess.PIPE)
    try:
        # Wait until the first variant is running on the worker, then kill everything.
        wait_for(lambda: kinds_on_disk(root).count("dispatch") == 2)
        os.killpg(process.pid, signal.SIGKILL)
    finally:
        process.wait(timeout=10)
        process.stderr.close()
    assert process.returncode == -signal.SIGKILL
    interrupted = kinds_on_disk(root)
    assert interrupted[-1] == "dispatch" and "nomination" not in interrupted

    assert main(["inspect", str(root), "--format", "json"]) == 0
    before = json.loads(capsys.readouterr().out)
    assert before["phase"] == "search" and before["in_flight"] == ["var.1"]

    binding = json.loads((root / "run.json").read_text())
    binding["worker"]["config"]["duration_polls"] = 2  # let the simulated jobs finish sooner
    (root / "run.json").write_text(json.dumps(binding))
    assert main(["resume", str(root)]) == 0
    capsys.readouterr()

    store = CampaignStore.open(root)
    events = store.events()
    state = replay(events)
    store.close()
    assert state.closed and state.nomination["reason"] == "stopped"
    finding = next(e for e in events if e["kind"] == "reconciliation")
    assert finding["attempt"] == "var.1" and finding["payload"]["finding"] == "reattached"
    assert [e["attempt"] for e in events if e["kind"] == "dispatch"].count("var.1") == 1
    assert len(list((root / "worker").glob("*.json"))) == len(
        [e for e in events if e["kind"] == "reservation"]
    )


def test_a_tampered_ledger_is_not_resumed(tmp_path, capsys):
    run = Campaign(tmp_path, manifest(), grid(points=1))
    run.run()
    root = tmp_path / "campaign"
    connection = sqlite3.connect(root / "ledger.sqlite")
    (body,) = connection.execute("SELECT body FROM events WHERE sequence = 5").fetchone()
    event = json.loads(bytes(body))
    event["payload"]["eligible"] = False
    connection.execute("UPDATE events SET body = ? WHERE sequence = 5", (canonical_bytes(event),))
    connection.commit()
    connection.close()
    assert main(["inspect", str(root)]) == 1
    assert "ev-000005" in capsys.readouterr().err
    assert main(["resume", str(root)]) == 1
    assert "does not verify" in capsys.readouterr().err


def test_fault_driver_is_available_to_recovery_tests(tmp_path):
    """A hung policy at the moment of a crash leaves nothing running behind."""
    limits = {"max_reply_bytes": 65536, "reply_deadline_seconds": 0.4, "max_corrections": 1}
    run = Campaign(
        tmp_path,
        manifest(**{"task/limits": limits}),
        fault(tmp_path / "s", [{"hang": True}]),
    )
    state = run.run()
    assert state.nomination["reason"] == "protocol_error"
    leftovers = subprocess.run(
        ["pgrep", "-f", str(tmp_path / "s")], capture_output=True, text=True, check=False
    )
    assert leftovers.stdout.strip() == "", "the policy process was killed"
