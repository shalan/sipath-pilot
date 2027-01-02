# SPDX-License-Identifier: Apache-2.0
"""Regression tests for the findings of the third review of PR A3 (R3-01 to R3-09).

Each section starts from the reviewer's reproduction and then pins down the
rule that closes the finding. No EDA tool is needed. R3-10 corrected a count
in the pull request's description and has no test.
"""

from __future__ import annotations

import copy
import dataclasses
import json
import math
import os
from pathlib import Path

import pytest

from conftest import ROOT
from pilot.canonical import digest
from pilot.cli import campaign as cli
from pilot.cli.main import main
from pilot.contracts import check_record
from pilot.contracts.registry import contract_identity
from pilot.evaluation import calibrate
from pilot.workers.base import WorkerError
from pilot.workers.sim import SimWorker
from pilot.workers.sipath import flow
from support.sipath import Fake, finish, manifest, spec
from test_a3_review_findings import Clock, Counting, calibrated, events, sim_plan, sim_record
from test_calibrate import (
    CREATED,
    PERIODS,
    bound,
    calibrate_command,
    files,
    raw,
    run_command,
    summarize,
)
from test_sipath_worker import state_of, worker

MARK = "SYNTHETIC_SENTINEL"


@pytest.fixture
def fake(tmp_path):
    return Fake(tmp_path / "fake")


@pytest.fixture
def record():
    out = manifest()
    out["measurement"]["seeds"] = [1, 2, 3, 4, 5]
    out["task"]["tolerance_report"] = None
    return out


# -- R3-01: a cited report is required whatever is in the directory ---------------------------


def during_worker_creation(monkeypatch, action) -> None:
    make = cli._worker

    def change(root, store, binding):
        action(root)
        return make(root, store, binding)

    monkeypatch.setattr(cli, "_worker", change)


def move_away(root: Path) -> None:
    (root / cli.CALIBRATION).rename(root / "moved.json")


@pytest.mark.parametrize("design_changes", [True, False])
def test_r3_01_run_refuses_when_the_copy_goes_while_the_worker_is_made(
    tmp_path, fake, capsys, monkeypatch, design_changes
):
    _, _, path = calibrated(tmp_path, fake, capsys)
    made = len(fake.job_runs())

    def action(root):
        move_away(root)
        if design_changes:
            fake.update(edit={"description": " denser"})

    during_worker_creation(monkeypatch, action)
    assert main(run_command(tmp_path, "--calibration", path)) == 3
    assert "copy of it is gone" in capsys.readouterr().err
    assert len(fake.job_runs()) == made
    assert events(tmp_path / "campaign") == 1  # frozen, and nothing after it


def test_r3_01_resume_refuses_the_same_and_goes_on_once_the_copy_is_back(
    tmp_path, fake, capsys, monkeypatch
):
    _, _, path = calibrated(tmp_path, fake, capsys)
    assert main(run_command(tmp_path, "--calibration", path)) == 0
    root = tmp_path / "campaign"
    recorded, made = events(root), len(fake.job_runs())
    with monkeypatch.context() as patched:
        during_worker_creation(patched, move_away)
        assert main(["resume", str(root)]) == 3
    assert "copy of it is gone" in capsys.readouterr().err
    assert (events(root), len(fake.job_runs())) == (recorded, made)
    # Not there when the command starts: refused before the worker is made.
    assert main(["resume", str(root)]) == 3
    assert (events(root), len(fake.job_runs())) == (recorded, made)
    (root / "moved.json").rename(root / cli.CALIBRATION)
    assert main(["resume", str(root)]) == 0
    assert len(fake.job_runs()) == made


def test_r3_01_a_copy_exchanged_while_the_worker_is_made_is_refused(
    tmp_path, fake, capsys, monkeypatch
):
    _, report, path = calibrated(tmp_path, fake, capsys)
    made = len(fake.job_runs())

    def exchange(root):
        other = copy.deepcopy(report)
        other["created"] = "2027-02-02T02:02:02Z"
        (root / cli.CALIBRATION).write_text(json.dumps(other))

    during_worker_creation(monkeypatch, exchange)
    assert main(run_command(tmp_path, "--calibration", path)) == 3
    assert "is not the report that was checked" in capsys.readouterr().err
    assert len(fake.job_runs()) == made


def test_r3_01_the_campaign_records_which_report_it_was_started_with(tmp_path, fake, capsys):
    _, report, path = calibrated(tmp_path, fake, capsys)
    assert main(run_command(tmp_path, "--calibration", path)) == 0
    root = tmp_path / "campaign"
    saved = json.loads((root / "run.json").read_text())
    assert saved["calibration"] == digest(report)
    # Another valid report in its place is not the one the campaign was started with.
    recorded = events(root)
    other = copy.deepcopy(report)
    other["created"] = "2027-02-02T02:02:02Z"
    (root / cli.CALIBRATION).write_text(json.dumps(other))
    capsys.readouterr()
    assert main(["resume", str(root)]) == 3
    assert events(root) == recorded


def test_r3_01_a_worker_that_changed_is_refused_on_resume(tmp_path, fake, capsys, monkeypatch):
    _, _, path = calibrated(tmp_path, fake, capsys)
    assert main(run_command(tmp_path, "--calibration", path)) == 0
    root = tmp_path / "campaign"
    recorded, made = events(root), len(fake.job_runs())
    during_worker_creation(monkeypatch, lambda _: fake.update(edit={"description": " denser"}))
    capsys.readouterr()
    assert main(["resume", str(root)]) == 3
    assert "differing: inputs.description" in capsys.readouterr().err
    assert (events(root), len(fake.job_runs())) == (recorded, made)


# -- R3-02: an overdue lease stays excluded across calls --------------------------------------


class Racing(SimWorker):
    """A job that answers the stop with its own success."""

    def cancel(self, job):
        return super().poll(job)


def short_step() -> tuple[dict, dict]:
    m = sim_record()
    m["measurement"]["timeouts"].update(step_seconds=1, episode_seconds=10)
    return m, sim_plan(m)


def measured(m, p, w, interval=30.0):
    c = Clock()
    rows = calibrate.measure(m, p, lambda _: w, poll_seconds=interval, sleep=c.sleep, clock=c)
    r = calibrate.summarize(m, p, rows, "sim", {}, CREATED)
    assert not check_record(r)
    return r


def test_r3_02_a_timed_out_job_is_not_a_sample_after_a_restart(tmp_path):
    m, p = short_step()
    settings = {"duration_polls": 2, "wall_seconds": 0.5}
    first = measured(m, p, Racing(tmp_path, m, settings))
    runs = first["profiles"][0]["runs"]
    assert not any(run["usable"] for run in runs) and first["gating"][0]["log_gain"] is None
    kept = json.loads((tmp_path / calibrate.LEASES_FILE).read_text())
    assert len(kept) == len(runs) == 9
    assert {entry["state"] for entry in kept.values()} == {"excluded"}

    again = Racing(tmp_path, m, settings)
    second = measured(m, p, again)
    before = {run["job"] for run in runs}
    # Every run was made anew. None of the old jobs stands behind anything.
    assert len(again.submissions) == 9
    assert before.isdisjoint(run["job"] for run in second["profiles"][0]["runs"])
    assert not any(run["usable"] for run in second["profiles"][0]["runs"])

    # A tool that is now quick: the new leases give samples, the old ones never do.
    quick = SimWorker(tmp_path, m, {"duration_polls": 0, "wall_seconds": 0.5})
    third = measured(m, p, quick)
    assert all(run["usable"] for run in third["profiles"][0]["runs"])
    assert third["gating"][0]["log_gain"] is not None
    assert before.isdisjoint(run["job"] for run in third["profiles"][0]["runs"])


def test_r3_02_the_exclusion_is_written_before_the_stop_is_asked_for(tmp_path):
    class Dying(SimWorker):
        def cancel(self, job):
            raise SystemExit("the process ends here")

    m, p = short_step()
    with pytest.raises(SystemExit):
        measured(m, p, Dying(tmp_path, m, {"duration_polls": 1000, "wall_seconds": 0.5}))
    kept = json.loads((tmp_path / calibrate.LEASES_FILE).read_text())
    assert [entry["state"] for entry in kept.values()] == ["excluded"]
    # The job still runs: nobody stopped it. The next call stops it first,
    # never uses it, and makes the run under another lease.
    w = Counting(tmp_path, m, {"duration_polls": 0, "wall_seconds": 0.5})
    old = w.lookup(next(iter(kept)))
    assert old.state == "running"
    r = measured(m, p, w)
    assert w.cancelled[0] == old.job
    assert old.job not in {run["job"] for run in r["profiles"][0]["runs"]}
    assert all(run["usable"] for run in r["profiles"][0]["runs"])


def test_r3_02_a_job_that_reports_no_time_stays_excluded_too(tmp_path):
    class Silent(Racing):
        """Says nothing of how long a job took."""

        def _quiet(self, status):
            if status is None:
                return None
            costs = {k: v for k, v in status.costs.items() if k != "wall_seconds"}
            return dataclasses.replace(status, costs=costs)

        def submit(self, lease, job):
            return self._quiet(super().submit(lease, job))

        def lookup(self, lease):
            return self._quiet(super().lookup(lease))

        def poll(self, job):
            return self._quiet(SimWorker.poll(self, job))

        def cancel(self, job):
            return self._quiet(SimWorker.poll(self, job))

    m, p = short_step()
    first = measured(m, p, Silent(tmp_path, m, {"duration_polls": 2}))
    before = {run["job"] for run in first["profiles"][0]["runs"]}
    assert not any(run["usable"] for run in first["profiles"][0]["runs"])
    second = measured(m, p, Silent(tmp_path, m, {"duration_polls": 0}))
    assert before.isdisjoint(run["job"] for run in second["profiles"][0]["runs"])
    assert all(run["usable"] for run in second["profiles"][0]["runs"])


def test_r3_02_runs_that_ended_in_time_are_reused_by_a_later_call(tmp_path):
    m, p = short_step()
    first = measured(m, p, SimWorker(tmp_path, m, {"duration_polls": 1, "wall_seconds": 0.5}), 0.25)
    assert first["gating"][0]["log_gain"] is not None
    kept = json.loads((tmp_path / calibrate.LEASES_FILE).read_text())
    assert [entry["state"] for entry in kept.values()] == ["settled"] * 9
    again = SimWorker(tmp_path, m, {"duration_polls": 1, "wall_seconds": 0.5})
    second = measured(m, p, again, 0.25)
    assert again.submissions == []
    assert [run["job"] for run in second["profiles"][0]["runs"]] == [
        run["job"] for run in first["profiles"][0]["runs"]
    ]
    assert second["gating"] == first["gating"]


@pytest.mark.parametrize(
    "content",
    [
        "not json",
        '{"a": 1}',
        "[1, 2]",
        '["a", "a"',
        '{"a": {"state": "settled"}}',
        '{"a": {"state": "done", "spec": "s"}}',
        '{"a": {"state": "settled", "spec": "s"}, "a": {"state": "open", "spec": "s"}}',
        '{"a": {"state": "settled", "spec": "s", "more": 1}}',
    ],
)
def test_r3_02_a_list_that_cannot_be_read_starts_nothing(tmp_path, content):
    m, p = short_step()
    (tmp_path / calibrate.LEASES_FILE).write_text(content)
    w = SimWorker(tmp_path, m, {"duration_polls": 0, "wall_seconds": 0.5})
    with pytest.raises(calibrate.CalibrationError, match="cannot be read"):
        calibrate.measure(m, p, lambda _: w, poll_seconds=0.25)
    assert w.submissions == []


def test_r3_02_an_exclusion_that_cannot_be_written_ends_the_call_after_the_stop(
    tmp_path, monkeypatch
):
    real = os.replace

    def refuse(source, target, **more):
        # The run is recorded as started; what cannot be written is its exclusion.
        if str(target).endswith(calibrate.LEASES_FILE) and "excluded" in Path(source).read_text():
            raise OSError(28, "No space left on device")
        return real(source, target, **more)

    monkeypatch.setattr(os, "replace", refuse)
    m, p = short_step()
    w, c = Counting(tmp_path, m, {"duration_polls": 1000, "wall_seconds": 0.5}), Clock()
    with pytest.raises(calibrate.CalibrationError, match="could not be recorded"):
        calibrate.measure(m, p, lambda _: w, poll_seconds=30, sleep=c.sleep, clock=c)
    assert len(w.cancelled) == 1  # asked to stop all the same
    assert len(w.submissions) == 1  # and nothing more was started
    assert not list(tmp_path.glob(f".{calibrate.LEASES_FILE}.*"))  # nothing half written


def test_r3_02_a_stopped_job_that_will_not_stop_ends_the_next_call(tmp_path):
    class Deaf(SimWorker):
        def cancel(self, job):
            return super().lookup(self._lease_of[job])

        def submit(self, lease, job):
            status = super().submit(lease, job)
            self._lease_of = {**getattr(self, "_lease_of", {}), status.job: lease}
            return status

        def lookup(self, lease):
            status = super().lookup(lease)
            if status is not None:
                self._lease_of = {**getattr(self, "_lease_of", {}), status.job: lease}
            return status

    m, p = short_step()
    settings = {"duration_polls": 10**6, "wall_seconds": 0.5}
    c = Clock()
    w = Deaf(tmp_path, m, settings)
    with pytest.raises(calibrate.CalibrationError, match="has not stopped"):
        calibrate.measure(m, p, lambda _: w, poll_seconds=30, sleep=c.sleep, clock=c)
    again, c = Deaf(tmp_path, m, settings), Clock()
    with pytest.raises(calibrate.CalibrationError, match="has not stopped"):
        calibrate.measure(m, p, lambda _: again, poll_seconds=30, sleep=c.sleep, clock=c)
    assert again.submissions == []  # nothing is made beside a job that may still run


# -- R3-03: the stored graph is compared as JSON, not as Python --------------------------------


def test_r3_03_a_graph_that_records_the_seed_as_true_measures_nothing(tmp_path, record, fake):
    w = worker(tmp_path, record, fake)
    w.environment()
    fake.update(stored={"params": {"place": {"seed": True}}})
    result = finish(w, w.submit("lease-1", spec(record)).job)
    assert (result.state, result.code, result.report) == (
        "failed",
        "infrastructure.tool_error",
        None,
    )
    assert "another params" in state_of(tmp_path, "lease-1")["detail"]


def chain_of_one(**members):
    attempt = {
        "id": "p.0",
        "step": "place",
        "parent": None,
        "params": {"seed": 1, "density": 0.5, "flags": [1, "a", None]},
        "status": "selected",
        "metrics": {"area": 2.0, "ok": True},
        **members,
    }
    done = [{"step": "place", "status": "done", "selected": "p.0"}]
    graph = {"steps": {"place": {"selected": "p.0"}}, "head": "p.0"}
    return attempt, done, graph


def test_r3_03_an_attempt_kept_under_another_identifier_is_not_that_attempt():
    a, done, graph = chain_of_one()
    assert flow.chain_problem([a], done, {**graph, "attempts": {"p.0": dict(a)}}) is None
    problem = flow.chain_problem([a], done, {**graph, "attempts": {"p.9": dict(a)}})
    assert "another identifier than its own" in problem
    both = {"p.0": dict(a), "p.9": dict(a)}
    assert flow.chain_problem([a], done, {**graph, "attempts": both})
    nameless = [{key: value for key, value in a.items() if key != "id"}]
    assert "without an identifier" in flow.chain_problem([a], done, {**graph, "attempts": nameless})


@pytest.mark.parametrize(
    ("member", "stored"),
    [
        ("params", {"seed": True, "density": 0.5, "flags": [1, "a", None]}),
        ("params", {"seed": 1, "density": 0.5, "flags": [True, "a", None]}),
        ("params", {"seed": 1, "density": 0.5, "flags": [1, "a", False]}),
        ("params", {"seed": "1", "density": 0.5, "flags": [1, "a", None]}),
        ("params", {"seed": 1, "density": 0.5, "flags": [1, "a"]}),
        ("params", {"seed": 1, "density": 0.5}),
        ("metrics", {"area": 2.0, "ok": 1}),
        ("metrics", {"area": 2.0, "ok": True, "more": None}),
        ("parent", False),
        ("parent", 0),
        ("status", True),
    ],
)
def test_r3_03_values_of_another_json_type_are_other_values(member, stored):
    a, done, graph = chain_of_one()
    kept = {**a, member: stored}
    problem = flow.chain_problem([a], done, {**graph, "attempts": [kept]})
    assert f"another {member}" in problem


def test_r3_03_one_number_in_two_spellings_is_one_number():
    a, done, graph = chain_of_one()
    kept = {**a, "params": {"seed": 1.0, "density": 0.5, "flags": [1.0, "a", None]}}
    kept["metrics"] = {"ok": True, "area": 2}  # another order of keys, and 2 for 2.0
    assert flow.chain_problem([a], done, {**graph, "attempts": [kept]}) is None
    assert flow.same_json({"a": [1, {"b": None}]}, {"a": [1.0, {"b": None}]})
    for one, other in [(True, 1), (False, 0), (None, 0), (None, False), ("1", 1), ([1], (1,))]:
        assert not flow.same_json(one, other) and not flow.same_json(other, one)


# -- R3-04: timeout evidence in a report is never counted -----------------------------------


@pytest.mark.parametrize(
    "change",
    [
        {"wall_seconds": 1801},
        {"wall_seconds": 1800.001},
        {"code": "infrastructure.step_timeout"},
        {"code": "infrastructure.tool_error"},
    ],
)
@pytest.mark.parametrize("index", [0, 4, 7])
def test_r3_04_a_run_over_the_limit_or_with_a_code_is_not_summarised_as_a_sample(
    record, change, index
):
    assert record["measurement"]["timeouts"]["step_seconds"] == 1800
    r = summarize(record, raw(record, 4, PERIODS, **{f"run{index}": change}))
    assert check_record(r, calibrate.SCHEMA) == []
    run = r["profiles"][0]["runs"][index]
    assert run["usable"] is False and run["measurements"] == []
    assert r["profiles"][0]["log_gain"]["calibrated"] is False
    assert r["gating"][0]["log_gain"] is None
    assert calibrate.binding_problems(bound(record, r), r)


def test_r3_04_a_run_at_the_limit_is_a_sample(record):
    r = summarize(record, raw(record, 4, PERIODS, run0={"wall_seconds": 1800}))
    assert r["profiles"][0]["runs"][0]["usable"] is True
    assert calibrate.binding_problems(bound(record, r), r) == []


def test_r3_04_a_usable_run_may_state_no_code(record):
    r = summarize(record, raw(record, 4, PERIODS))
    assert check_record(r, calibrate.SCHEMA) == []
    r["profiles"][0]["runs"][3]["code"] = "infrastructure.step_timeout"
    issues = check_record(r, calibrate.SCHEMA)
    assert [(i.code, i.pointer) for i in issues] == [
        ("semantic.unusable_run", "/profiles/0/runs/3/code")
    ]


def test_r3_04_a_report_does_not_bind_under_a_shorter_step_limit(record):
    r = summarize(record, raw(record, 4, PERIODS, run5={"wall_seconds": 90.0}))
    assert calibrate.binding_problems(bound(record, r), r) == []
    tight = bound(record, r)
    tight["measurement"]["timeouts"]["step_seconds"] = 60
    problems = calibrate.binding_problems(tight, r)
    assert problems == [
        "the report counts a run that took longer than the manifest's step limit of 60 s"
    ]


@pytest.mark.parametrize("fixture", ["gcd8", "gcd8-power"])
def test_r3_04_the_recorded_reports_bind_as_recorded_and_not_under_one_second(fixture, monkeypatch):
    folder = ROOT / "benchmarks" / "evidence" / fixture
    m = json.loads((folder / "campaign.json").read_text())
    r = json.loads((folder / "calibration.json").read_text())
    setup = r["fixture"]["setup"]
    assert check_record(r) == [] and check_record(m) == []
    # They were recorded under revision 6. Under a later one that is all that keeps them
    # from binding (R3-05); under their own contracts they bind as they did.
    assert r["contracts"]["revision"] == 6 != contract_identity()["revision"]
    assert calibrate.binding_problems(m, r, "sipath", setup) == [
        "the report was written under other contracts than the ones this version runs under"
    ]
    monkeypatch.setattr(calibrate, "contract_identity", lambda: r["contracts"])
    assert calibrate.binding_problems(m, r, "sipath", setup) == []
    m["measurement"]["timeouts"]["step_seconds"] = 1
    assert any("step limit" in p for p in calibrate.binding_problems(m, r, "sipath", setup))
    r["profiles"][0]["runs"][0]["code"] = "infrastructure.step_timeout"
    assert "semantic.unusable_run" in {issue.code for issue in check_record(r)}


# -- R3-05: a report binds only under the contracts this version runs under ------------------


@pytest.mark.parametrize(
    "contracts",
    [
        {"revision": contract_identity()["revision"] - 1},
        {"revision": contract_identity()["revision"] + 1},
        {"digest": "sha256:" + "0" * 64},
        {"revision": 1, "digest": "sha256:" + "0" * 64},
    ],
)
def test_r3_05_a_report_of_other_contracts_binds_nothing(record, contracts):
    r = summarize(record, raw(record, 4, PERIODS))
    assert r["contracts"] == contract_identity()
    assert calibrate.binding_problems(bound(record, r), r) == []
    r["contracts"].update(contracts)
    problems = calibrate.binding_problems(bound(record, r), r)
    assert problems == [
        "the report was written under other contracts than the ones this version runs under"
    ]


def test_r3_05_the_command_refuses_such_a_report_before_a_campaign_exists(tmp_path, fake, capsys):
    record, report, _ = calibrated(tmp_path, fake, capsys)
    report["contracts"]["digest"] = "sha256:" + "1" * 64
    (tmp_path / "other.json").write_text(json.dumps(report))
    (tmp_path / "scored.json").write_text(json.dumps(bound(record, report)))
    made = len(fake.job_runs())
    assert main(run_command(tmp_path, "--calibration", str(tmp_path / "other.json"))) == 3
    assert "other contracts" in capsys.readouterr().err
    assert not (tmp_path / "campaign").exists() and len(fake.job_runs()) == made


# -- R3-06: the probe's status must be about the probe's job -----------------------------------


@pytest.mark.parametrize(
    "about",
    [
        {"id": "alien", "run_id": "alien", "kind": "run_step other"},
        {"id": "alien"},
        {"run_id": "alien"},
        {"kind": "run_step place"},
        {"id": None},
        {"kind": None},
    ],
)
def test_r3_06_preflight_refuses_a_status_about_another_job(tmp_path, record, fake, about):
    fake.set(status_about=about)
    w = worker(tmp_path, record, fake)
    with pytest.raises(WorkerError, match="did not answer about the probe's own job") as caught:
        w.environment()
    assert caught.value.transient is False
    # Stopped and cleaned up: the job was asked to stop and no probe run is left.
    assert fake.calls("cancel_job")
    assert not list((tmp_path / "worker").glob("probe*"))


def test_r3_06_a_status_about_the_probe_is_accepted(tmp_path, record, fake):
    assert worker(tmp_path, record, fake).environment()["schema"] == "pilot.execution/v1"


# -- R3-07: the probe's limit is a moment, not a count of sleeps ----------------------------


def test_r3_07_a_probe_cannot_oversleep_its_limit_and_succeed(tmp_path, record, fake):
    fake.set(seconds={"default": 0.125})
    w = worker(tmp_path, record, fake, poll_seconds=0.6, timeouts={"probe": 0.05})
    with pytest.raises(WorkerError, match="did not finish in time"):
        w.environment()
    assert fake.calls("cancel_job")


def test_r3_07_a_probe_that_ends_within_its_limit_succeeds_without_sleeping_past_it(
    tmp_path, record, fake
):
    import time

    fake.set(seconds={"default": 0.125})
    w = worker(tmp_path, record, fake, poll_seconds=0.2, timeouts={"probe": 20})
    began = time.monotonic()
    assert w.environment()["schema"] == "pilot.execution/v1"
    assert time.monotonic() - began < 15
    assert not fake.calls("cancel_job")


# -- R3-08: the worker's own waits are numbers that can be waited --------------------------


UNSLEEPABLE = [10**12, 10**400, math.inf, math.nan, 0, -1, True, "1", None, 3600.5]


@pytest.mark.parametrize("poll", UNSLEEPABLE, ids=repr)
def test_r3_08_the_worker_refuses_a_wait_it_cannot_sleep(record, fake, poll):
    refusal = cli._worker_fault("sipath", record, fake.settings(poll_seconds=poll))
    if poll is None:
        return  # not a setting at all: refused as JSON null or taken as the default
    assert refusal is not None and refusal[1] == 2
    assert "'poll_seconds' must be" in refusal[0]


@pytest.mark.parametrize("limit", [10**12, 10**400, math.inf, math.nan, 0, -1, True, "1"], ids=repr)
@pytest.mark.parametrize("name", ["start", "call", "cancel", "probe", "handover"])
def test_r3_08_the_worker_refuses_a_time_limit_it_cannot_wait_for(record, fake, name, limit):
    refusal = cli._worker_fault("sipath", record, fake.settings(timeouts={name: limit}))
    assert refusal is not None and refusal[1] == 2
    assert f"timeout '{name}' must be a positive number of seconds" in refusal[0]


def test_r3_08_ordinary_waits_are_accepted(record, fake):
    settings = fake.settings(poll_seconds=3600, timeouts={"probe": 86400, "call": 0.5})
    assert cli._worker_fault("sipath", record, settings) is None


@pytest.mark.parametrize("command", ["run", "calibrate"])
def test_r3_08_the_commands_refuse_it_before_anything_exists(tmp_path, fake, capsys, command):
    record = files(tmp_path, fake)
    (tmp_path / "scored.json").write_text(json.dumps(record))
    (tmp_path / "worker.json").write_text(json.dumps(fake.settings(poll_seconds=10**12)))
    argv = run_command(tmp_path) if command == "run" else calibrate_command(tmp_path)
    asked = len(fake.calls())  # building the manifest asked the server what it runs
    capsys.readouterr()
    assert main(argv) == 2
    err = capsys.readouterr().err
    assert "'poll_seconds' must be at most 3600 seconds" in err and "Traceback" not in err
    assert not (tmp_path / "campaign").exists() and not (tmp_path / "cal").exists()
    assert len(fake.calls()) == asked


def test_r3_08_resume_refuses_saved_settings_with_such_a_wait(tmp_path, fake, capsys):
    record = files(tmp_path, fake)
    (tmp_path / "scored.json").write_text(json.dumps(record))
    assert main(run_command(tmp_path)) == 0
    root = tmp_path / "campaign"
    saved = json.loads((root / "run.json").read_text())
    good = copy.deepcopy(saved)
    saved["worker"]["config"]["poll_seconds"] = 10**12
    (root / "run.json").write_text(json.dumps(saved))
    recorded, calls = events(root), len(fake.calls())
    capsys.readouterr()
    assert main(["resume", str(root)]) == 2
    assert "'poll_seconds' must be at most 3600 seconds" in capsys.readouterr().err
    assert (events(root), len(fake.calls())) == (recorded, calls)
    (root / "run.json").write_text(json.dumps(good))
    assert main(["resume", str(root)]) == 0


@pytest.mark.parametrize(
    "change",
    [
        {MARK: 1},
        {"server": [f"/nowhere/{MARK}"]},
        {"server": [MARK]},
        {"seed_parameters": [MARK]},
        {"seed_parameters": ["place.seed", f"{MARK}.{MARK}.{MARK}"]},
        {"timeouts": {MARK: 1}},
        {"env": {MARK: 1}},
        {"mode": f"{MARK} {MARK}"},
        {"threads": MARK},
        {"design": ""},
    ],
    ids=lambda change: next(iter(change)),
)
def test_r3_08_a_refusal_repeats_nothing_that_was_supplied(record, fake, change):
    settings = {**fake.settings(), **change}
    refusal = cli._worker_fault("sipath", record, settings)
    assert refusal is not None and refusal[1] == 2
    assert MARK not in refusal[0]


# -- R3-09: a positive resolution is never reported as zero ----------------------------------


def test_r3_09_a_step_too_small_to_tell_apart_leaves_the_profile_uncalibrated(record):
    record["measurement"]["resolution"].update(
        effective_period=math.ulp(0.0), cell_area=math.ulp(0.0)
    )
    assert not check_record(record)
    r = summarize(record, raw(record, 4, [6.0] * 9))
    assert check_record(r, calibrate.SCHEMA) == []
    composite = r["profiles"][0]["log_gain"]
    assert (composite["calibrated"], composite["resolution"], composite["tolerance"]) == (
        False,
        None,
        None,
    )
    assert r["gating"][0]["log_gain"] is None
    assert calibrate.binding_problems(bound(record, r), r)
    # Stating the zero that the division used to give is stating what the runs do not give.
    composite.update(calibrated=True, resolution=0.0, tolerance=0.0)
    r["gating"][0]["log_gain"] = 0.0
    assert "semantic.noise_mismatch" in {issue.code for issue in check_record(r)}


@pytest.mark.parametrize("step", [1e-300, 1e-17, 1e-9])
def test_r3_09_a_tiny_step_that_can_be_told_apart_is_a_positive_bound(record, step):
    record["measurement"]["resolution"].update(effective_period=step, cell_area=step)
    r = summarize(record, raw(record, 4, [6.0] * 9))
    assert check_record(r, calibrate.SCHEMA) == []
    composite = r["profiles"][0]["log_gain"]
    assert composite["calibrated"] is True and composite["resolution"] > 0
    assert r["gating"][0]["log_gain"] == composite["tolerance"] > 0
    assert calibrate.binding_problems(bound(record, r), r) == []


def test_r3_09_one_cost_with_such_a_step_is_enough_to_leave_no_bound(record):
    record["measurement"]["resolution"].update(effective_period=math.ulp(0.0), cell_area=0.01)
    r = summarize(record, raw(record, 4, [6.0] * 9))
    assert r["profiles"][0]["log_gain"]["resolution"] is None
    assert r["gating"][0]["log_gain"] is None
