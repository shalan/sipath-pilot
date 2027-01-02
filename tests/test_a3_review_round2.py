# SPDX-License-Identifier: Apache-2.0
"""Regression tests for the findings of the second review of PR A3 (R2-01 to R2-09).

Each section starts from the reviewer's reproduction and then pins down the
rule that closes the finding. No EDA tool is needed.
"""

from __future__ import annotations

import copy
import dataclasses
import json
import math
import sys
from pathlib import Path

import pytest

from conftest import ROOT
from pilot.cli import campaign as cli
from pilot.cli.main import main
from pilot.contracts import check_record
from pilot.evaluation import calibrate
from pilot.workers.base import WorkerError
from pilot.workers.sim import SimWorker
from pilot.workers.sipath import flow
from support.sipath import Fake, finish, manifest, spec
from test_a3_review_findings import (
    Clock,
    Counting,
    calibrated,
    events,
    sim_plan,
    sim_record,
)
from test_calibrate import (
    CREATED,
    PERIODS,
    bound,
    files,
    raw,
    run_command,
    summarize,
)
from test_sipath_worker import state_of, worker


@pytest.fixture
def fake(tmp_path):
    return Fake(tmp_path / "fake")


@pytest.fixture
def record():
    out = manifest()
    out["measurement"]["seeds"] = [1, 2, 3, 4, 5]
    out["task"]["tolerance_report"] = None
    return out


# -- R2-01: the worker that runs the campaign is the one held to the report -------------------


def changing(monkeypatch, fake: Fake, **edit) -> None:
    """Change the design just before the campaign's own worker is made."""
    create = cli._worker

    def change(*arguments, **named):
        fake.update(edit=edit)
        return create(*arguments, **named)

    monkeypatch.setattr(cli, "_worker", change)


def test_r2_01_a_design_that_changes_after_the_early_check_is_refused(
    tmp_path, fake, capsys, monkeypatch
):
    _, _, path = calibrated(tmp_path, fake, capsys)
    measured = len(fake.job_runs())
    changing(monkeypatch, fake, description=" denser")
    assert main(run_command(tmp_path, "--calibration", path)) == 3
    assert "differing: inputs.description" in capsys.readouterr().err
    # Refused before anything was dispatched: no job exists.
    assert len(fake.job_runs()) == measured
    assert not list((tmp_path / "campaign" / "worker" / "jobs").glob("*/job.json"))


def test_r2_01_resume_holds_its_own_worker_to_the_report(tmp_path, fake, capsys, monkeypatch):
    _, _, path = calibrated(tmp_path, fake, capsys)
    assert main(run_command(tmp_path, "--calibration", path)) == 0
    recorded, made = events(tmp_path / "campaign"), len(fake.job_runs())
    changing(monkeypatch, fake, description=" denser")
    capsys.readouterr()
    assert main(["resume", str(tmp_path / "campaign")]) == 3
    assert "differing: inputs.description" in capsys.readouterr().err
    assert events(tmp_path / "campaign") == recorded
    assert len(fake.job_runs()) == made


def test_r2_01_an_unchanged_design_runs_and_every_job_is_the_calibrated_one(tmp_path, fake, capsys):
    _, report, path = calibrated(tmp_path, fake, capsys)
    assert main(run_command(tmp_path, "--calibration", path)) == 0
    stated = report["fixture"]["setup"]["inputs"]["description"]
    jobs = list((tmp_path / "campaign" / "worker" / "jobs").glob("*/job.json"))
    assert jobs
    for job in jobs:
        assert json.loads(job.read_text())["plan"]["inputs"]["description"] == stated


def test_r2_01_a_worker_probes_once_and_holds_every_job_to_that_probe(tmp_path, record, fake):
    w = worker(tmp_path, record, fake)
    stated = w.fixture()
    fake.update(edit={"description": " denser"})
    # What it states does not move with the design: it is the reading it admitted.
    assert w.environment()["schema"] == "pilot.execution/v1"
    assert w.fixture() == stated
    done = finish(w, w.submit("lease-1", spec(record)).job)
    assert (done.state, done.code) == ("failed", "infrastructure.tool_error")
    assert (
        "not made from the inputs verified at preflight"
        in (state_of(tmp_path, "lease-1")["detail"])
    )
    # A new worker reads again, and states the design as it now is.
    assert worker(tmp_path / "next", record, fake).fixture() != stated


def test_r2_01_a_missing_report_is_still_refused_before_the_worker_is_made(
    tmp_path, fake, capsys, monkeypatch
):
    _, _, path = calibrated(tmp_path, fake, capsys)
    assert main(run_command(tmp_path, "--calibration", path)) == 0
    (tmp_path / "campaign" / "calibration.json").unlink()

    def never(*_, **__):
        raise AssertionError("the worker was made")

    monkeypatch.setattr(cli, "_worker", never)
    assert main(["resume", str(tmp_path / "campaign")]) == 3


# -- R2-02: a gate measured on another baseline, or for a contradictory fixture, binds nothing --


def test_r2_02_a_gate_measured_at_other_knob_settings_does_not_bind(tmp_path, fake):
    m = files(tmp_path, fake)
    w = worker(tmp_path, m, fake)
    plan = calibrate.plan_of(m, [m["execution"]["threads_per_trial"]], 2)
    cfg = {"place.density": 0.83}
    rows = calibrate.measure(m, plan, lambda _: w, config=cfg, poll_seconds=0.02)
    r = calibrate.summarize(m, plan, rows, "sipath", cfg, CREATED)
    assert not check_record(r)
    problems = calibrate.binding_problems(bound(m, r), r, "sipath", w.fixture())
    assert any("another baseline" in problem for problem in problems)


def test_r2_02_the_command_refuses_a_report_of_another_baseline(tmp_path, fake, capsys):
    m = files(tmp_path, fake)
    w = worker(tmp_path / "cal", m, fake)
    plan = calibrate.plan_of(m, [m["execution"]["threads_per_trial"]], 2)
    cfg = {"place.density": 0.83}
    rows = calibrate.measure(m, plan, lambda _: w, config=cfg, poll_seconds=0.02)
    r = calibrate.summarize(m, plan, rows, "sipath", cfg, CREATED)
    (tmp_path / "report.json").write_text(json.dumps(r))
    (tmp_path / "scored.json").write_text(json.dumps(bound(m, r)))
    made = len(fake.job_runs())
    capsys.readouterr()
    assert main(run_command(tmp_path, "--calibration", str(tmp_path / "report.json"))) == 3
    assert "another baseline" in capsys.readouterr().err
    assert not (tmp_path / "campaign").exists() and len(fake.job_runs()) == made


@pytest.mark.parametrize(
    ("member", "value", "words"),
    [
        ("source/digest", "sha256:" + "0" * 64, "another design source"),
        ("source/top", "another_top", "another design source"),
        ("platform/id", "another-platform", "another platform profile"),
        ("platform/version", "9.9", "another platform profile"),
        ("config", {"place.density": 0.5}, "another baseline"),
    ],
)
def test_r2_02_a_fixture_that_contradicts_the_manifest_binds_nothing(record, member, value, words):
    r = summarize(record, raw(record, 4, PERIODS))
    node = r["fixture"]
    *parents, last = member.split("/")
    for part in parents:
        node = node[part]
    node[last] = value
    assert check_record(r, calibrate.SCHEMA) == []
    # Citing the changed report again does not make it stand behind the manifest.
    problems = calibrate.binding_problems(bound(record, r), r)
    assert any(words in problem for problem in problems), problems


def test_r2_02_a_report_of_the_default_baseline_still_binds(record):
    r = summarize(record, raw(record, 4, PERIODS))
    assert r["fixture"]["config"] == {}
    assert calibrate.binding_problems(bound(record, r), r) == []


# -- R2-03: the stored graph and the outputs must agree with the chain -------------------------


@pytest.mark.parametrize(
    ("scenario", "words"),
    [
        ({"stored": {"empty": True}}, "does not hold the selected attempt"),
        ({"stored": {"status": {"signoff": "failed"}}}, "another status"),
        ({"stored": {"status": {"place": "failed"}}}, "another status"),
        ({"stored": {"params": {"place": {"seed": 1001}}}}, "another params"),
        ({"stored": {"metrics": {"signoff": {"cell_area_um2": 1.0}}}}, "another metrics"),
        ({"stored": {"unselected": ["cts"]}}, "does not name this attempt as selected"),
        ({"outputs_about": {"status": "failed", "files": {}}}, "get_outputs says the run's head"),
        ({"outputs_about": {"status": None}}, "get_outputs says the run's head"),
    ],
)
def test_r2_03_a_contradictory_graph_or_output_reply_measures_nothing(
    tmp_path, record, fake, scenario, words
):
    w = worker(tmp_path, record, fake)
    w.environment()
    fake.update(**scenario)
    done = finish(w, w.submit("lease-1", spec(record)).job)
    assert (done.state, done.code, done.report) == ("failed", "infrastructure.tool_error", None)
    assert words in state_of(tmp_path, "lease-1")["detail"]
    assert not (tmp_path / "worker" / "jobs" / "lease-1" / "report.json").exists()


@pytest.mark.parametrize("case", ["seed", "empty", "failed"])
def test_r2_03_the_reviewers_edited_servers_measure_nothing(tmp_path, fake, record, case):
    src = (ROOT / "tests" / "support" / "fake_sipath.py").read_text()
    line = '        Path(run["workdir"], "graph.json").write_text(json.dumps(graph))'
    assert line in src
    change = {
        "empty": 'graph["attempts"] = []',
        "failed": 'if graph["attempts"]: graph["attempts"][-1]["status"] = "failed"',
        "seed": (
            'for a in graph["attempts"]:\n'
            '            if a["step"] == "place": a["params"] = {**a["params"], "seed": 1001}'
        ),
    }[case]
    server = tmp_path / "support" / "server.py"
    server.parent.mkdir()
    server.write_text(src.replace(line, "        " + change + "\n" + line))
    w = worker(tmp_path, record, fake, server=[sys.executable, str(server)])
    w.environment()
    result = finish(w, w.submit("one", spec(record)).job)
    assert not (result.report or {}).get("measurements")
    assert result.state == "failed"


def test_r2_03_the_stored_graph_is_compared_member_by_member():
    chain = [
        {"id": "s.0", "step": "synth", "status": "selected", "parent": None, "params": {}},
        {
            "id": "p.0",
            "step": "place",
            "status": "selected",
            "parent": "s.0",
            "params": {"seed": 1},
            "metrics": {"area": 2.0},
        },
    ]
    done = [
        {"step": "synth", "status": "done", "selected": "s.0"},
        {"step": "place", "status": "done", "selected": "p.0"},
    ]
    steps = {"synth": {"selected": "s.0"}, "place": {"selected": "p.0"}}
    graph = {"head": "p.0", "attempts": copy.deepcopy(chain), "steps": steps}
    assert flow.chain_problem(chain, done, graph) is None
    # As SiPath writes it: a list. A mapping by identifier reads the same.
    keyed = {**graph, "attempts": {a["id"]: a for a in copy.deepcopy(chain)}}
    assert flow.chain_problem(chain, done, keyed) is None
    for member, value in (
        ("step", "cts"),
        ("status", "failed"),
        ("parent", "x.9"),
        ("params", {"seed": 2}),
        ("metrics", {"area": 3.0}),
    ):
        changed = copy.deepcopy(graph)
        changed["attempts"][1][member] = value
        assert f"another {member}" in flow.chain_problem(chain, done, changed)
    twice = {**graph, "attempts": [*copy.deepcopy(chain), copy.deepcopy(chain[1])]}
    assert "not distinct" in flow.chain_problem(chain, done, twice)
    assert "lists no attempts" in flow.chain_problem(chain, done, {"head": "p.0", "steps": steps})
    unnamed = {**graph, "steps": {"synth": {"selected": "s.0"}, "place": {"selected": "p.1"}}}
    assert "does not name this attempt" in flow.chain_problem(chain, done, unnamed)


def test_r2_03_a_shortened_flow_and_a_failed_step_are_still_reported(tmp_path, record, fake):
    short = worker(tmp_path, record, fake, through="place")
    done = finish(short, short.submit("lease-1", spec(record)).job)
    assert done.state == "succeeded" and done.report["graph"] == "place.0"
    fake.set(fail={"cts": "no legal tree"})
    whole = worker(tmp_path / "whole", record, fake)
    done = finish(whole, whole.submit("lease-1", spec(record)).job)
    assert done.state == "succeeded"
    assert {"name": "flow", "status": "fail"} in done.report["checks"]


# -- R2-04: only a plain true confirms the PDK lock ---------------------------------------------


UNCONFIRMED = [
    {"version": "release-1"},
    {"version": "release-1", "match": None},
    {"version": "release-1", "match": 1},
    {"version": "release-1", "match": "true"},
    {"version": "release-1", "match": False},
]


@pytest.mark.parametrize("pdk", UNCONFIRMED, ids=lambda pdk: repr(pdk.get("match", "absent")))
def test_r2_04_preflight_needs_the_lock_match_stated(tmp_path, fake, record, pdk):
    fake.set(provenance={"pdk_release": pdk})
    with pytest.raises(WorkerError, match="did not confirm that the PDK") as caught:
        worker(tmp_path, record, fake).environment()
    assert caught.value.transient is False


@pytest.mark.parametrize("pdk", UNCONFIRMED, ids=lambda pdk: repr(pdk.get("match", "absent")))
def test_r2_04_every_job_needs_the_lock_match_stated(tmp_path, fake, record, pdk):
    w = worker(tmp_path, record, fake)
    w.environment()
    fake.update(provenance={"pdk_release": pdk})
    done = finish(w, w.submit("one", spec(record)).job)
    assert (done.state, done.code, done.report) == ("failed", "infrastructure.tool_error", None)
    assert "did not confirm that the PDK" in state_of(tmp_path, "one")["detail"]


def test_r2_04_a_confirmed_installation_runs(tmp_path, fake, record):
    fake.set(provenance={"pdk_release": {"version": "release-1", "match": True}})
    w = worker(tmp_path, record, fake)
    w.environment()
    assert finish(w, w.submit("one", spec(record)).job).state == "succeeded"


# -- R2-05: an overdue run is never a sample ------------------------------------------------------


class Late(Counting):
    """A job that cannot finish before two seconds on the clock it is given."""

    def poll(self, job):
        self.config["duration_polls"] = 1 if self.clock() >= 2 else 1000
        return super().poll(job)


def late(tmp_path: Path, step: float, **settings) -> tuple[dict, dict, Late, Clock]:
    m = sim_record()
    m["measurement"]["timeouts"].update(step_seconds=step, episode_seconds=10 * step)
    clock = Clock()
    w = Late(tmp_path, m, settings)
    w.clock = clock
    return m, sim_plan(m), w, clock


@pytest.mark.parametrize("interval", [0.25, 30.0])
def test_r2_05_the_poll_interval_decides_no_sample(tmp_path, interval):
    m, plan, w, clock = late(tmp_path, 1, wall_seconds=4)
    rows = calibrate.measure(m, plan, lambda _: w, None, interval, sleep=clock.sleep, clock=clock)
    r = calibrate.summarize(m, plan, rows, "sim", {}, CREATED)
    assert check_record(r, calibrate.SCHEMA) == []
    assert r["gating"][0]["log_gain"] is None
    first = r["profiles"][0]["runs"][0]
    assert (first["usable"], first["code"]) == (False, "infrastructure.step_timeout")
    assert w.cancelled_at[0] == 1.0  # stopped when the limit was reached, whatever the interval
    # The later runs finish at once and say they took 4 s against a limit of 1 s.
    for run in r["profiles"][0]["runs"][1:]:
        assert (run["usable"], run["code"], run["report"]) == (
            False,
            "infrastructure.step_timeout",
            None,
        )
    # A second call reuses none of them as a sample.
    again = calibrate.measure(m, plan, lambda _: w, None, interval, sleep=clock.sleep, clock=clock)
    r = calibrate.summarize(m, plan, again, "sim", {}, CREATED)
    assert r["gating"][0]["log_gain"] is None
    assert not any(run["usable"] for run in r["profiles"][0]["runs"])


def test_r2_05_a_run_that_ends_by_the_poll_at_the_limit_is_in_time(tmp_path):
    m, plan, w, clock = late(tmp_path, 2, wall_seconds=0.5)
    rows = calibrate.measure(m, plan, lambda _: w, None, 30.0, sleep=clock.sleep, clock=clock)
    r = calibrate.summarize(m, plan, rows, "sim", {}, CREATED)
    assert w.cancelled == []
    assert all(run["usable"] for run in r["profiles"][0]["runs"])
    assert r["gating"][0]["log_gain"] is not None
    # One wait a run, cut to end at the limit: two seconds each, not thirty.
    assert clock.now == 2.0 * len(r["profiles"][0]["runs"])


def test_r2_05_a_success_answered_to_the_stop_is_still_overdue(tmp_path):
    class Racing(Late):
        def cancel(self, job):
            self.cancelled.append(job)
            self.cancelled_at.append(self.clock())
            self.config["duration_polls"] = 1
            return SimWorker.poll(self, job)  # the job ended just as it was stopped

    m = sim_record()
    m["measurement"]["timeouts"].update(step_seconds=1, episode_seconds=10)
    clock = Clock()
    w = Racing(tmp_path, m, {"wall_seconds": 0.5})
    w.clock = clock
    plan = sim_plan(m)
    rows = calibrate.measure(m, plan, lambda _: w, None, 0.25, sleep=clock.sleep, clock=clock)
    first = rows[0]["runs"][0]
    assert first["state"] == "failed" and first["code"] == "infrastructure.step_timeout"
    assert first["report"] is None
    r = calibrate.summarize(m, plan, rows, "sim", {}, CREATED)
    assert r["profiles"][0]["runs"][0]["usable"] is False
    assert r["gating"][0]["log_gain"] is None


class Remembering(SimWorker):
    """A simulation whose slow jobs end well, and say they took four seconds whoever asks."""

    slow = True

    def __init__(self, *arguments, **named):
        super().__init__(*arguments, **named)
        self.overdue: set[str] = set()

    def _told(self, status):
        if status is None or status.job not in self.overdue or status.state != "succeeded":
            return status
        return dataclasses.replace(status, costs={**status.costs, "wall_seconds": 4.0})

    def submit(self, lease, spec):
        status = super().submit(lease, spec)
        if self.slow:
            self.overdue.add(status.job)
        return self._told(status)

    def lookup(self, lease):
        return self._told(super().lookup(lease))

    def poll(self, job):
        return self._told(super().poll(job))


def test_r2_05_an_overdue_run_found_later_is_made_again_not_used(tmp_path):
    m = sim_record()
    m["measurement"]["timeouts"].update(step_seconds=1, episode_seconds=10)
    plan = sim_plan(m)
    w = Remembering(tmp_path, m, {"wall_seconds": 0.5})
    first = calibrate.measure(m, plan, lambda _: w, poll_seconds=0.001)[0]["runs"]
    assert {(run["state"], run["code"]) for run in first} == {
        ("failed", "infrastructure.step_timeout")
    }
    # The tool is now quick. The runs of the first call are found again by their
    # leases, finished and with a report: each stays overdue and is made anew.
    w.slow = False
    profiles = calibrate.measure(m, plan, lambda _: w, poll_seconds=0.001)
    second = profiles[0]["runs"]
    assert {run["job"] for run in first}.isdisjoint(run["job"] for run in second)
    r = calibrate.summarize(m, plan, profiles, "sim", {}, CREATED)
    assert all(run["usable"] for run in r["profiles"][0]["runs"])
    assert r["gating"][0]["log_gain"] is not None


# -- R2-06: a small positive bound is not zero ---------------------------------------------------


def test_r2_06_a_zero_gate_cannot_stand_for_a_positive_resolution(record):
    record["measurement"]["resolution"].update(effective_period=1e-14, cell_area=1e-14)
    r = summarize(record, raw(record, 4, [6.0] * 9))
    assert not check_record(r) and r["gating"][0]["log_gain"] > 0
    honest = r["gating"][0]["log_gain"]
    assert honest < 1e-12  # below the allowance that used to swallow it
    r["profiles"][0]["log_gain"].update(resolution=0, tolerance=0)
    r["gating"][0]["log_gain"] = 0
    assert check_record(r) or calibrate.binding_problems(bound(record, r), r)
    assert {issue.code for issue in check_record(r)} >= {"semantic.noise_mismatch"}


def test_r2_06_a_copied_cost_is_compared_at_its_own_scale(record):
    record["measurement"]["resolution"].update(effective_period=1e-18)
    r = summarize(record, raw(record, 4, [1e-15] * 9))
    assert check_record(r, calibrate.SCHEMA) == []
    costs = r["profiles"][0]["reference"]["costs"]
    period = next(cost for cost in costs if cost["metric"] == "effective_period")
    assert period["value"] == 1e-15
    period["value"] = 5e-13
    assert "semantic.reference_mismatch" in {issue.code for issue in check_record(r)}


@pytest.mark.parametrize("member", ["repeat_range", "seed_range"])
def test_r2_06_a_measured_range_is_not_rounded_to_zero(record, member):
    periods = [6.0 + index * 1e-13 for index in range(9)]
    r = summarize(record, raw(record, 4, periods))
    assert check_record(r, calibrate.SCHEMA) == []
    metric = next(m for m in r["profiles"][0]["metrics"] if m["metric"] == "effective_period")
    assert 0 < metric[member] < 1e-11
    metric[member] = 0.0
    assert "semantic.metrics_mismatch" in {issue.code for issue in check_record(r)}


def test_r2_06_one_step_of_a_logarithm_is_still_the_same_gain(record):
    r = summarize(record, raw(record, 4, PERIODS))
    for index in (1, 5, 8):
        nudged = copy.deepcopy(r)
        gain = nudged["profiles"][0]["runs"][index]["log_gain"]
        if gain == 0:
            continue
        nudged["profiles"][0]["runs"][index]["log_gain"] = math.nextafter(gain, math.inf)
        assert check_record(nudged, calibrate.SCHEMA) == []
    wrong = copy.deepcopy(r)
    gain = wrong["profiles"][0]["runs"][5]["log_gain"]
    wrong["profiles"][0]["runs"][5]["log_gain"] = gain * (1 + 1e-6)
    assert "semantic.gain_mismatch" in {issue.code for issue in check_record(wrong)}


# -- R2-07: an interval that cannot be slept starts nothing --------------------------------------


@pytest.mark.parametrize("delay", ["inf", "1e999", "1e40", "nan", "-1", "0", "3600.5"])
def test_r2_07_calibrate_refuses_an_unusable_poll_interval(tmp_path, capsys, delay):
    path = tmp_path / "m.json"
    path.write_text(json.dumps(sim_record()))
    out = tmp_path / "out"
    assert main(["calibrate", str(path), "--dir", str(out), "--poll-interval", delay]) == 2
    err = capsys.readouterr().err
    assert "cannot calibrate" in err and "--poll-interval must be" in err
    assert "Traceback" not in err
    assert not out.exists()


@pytest.mark.parametrize("delay", [math.inf, 1e40, math.nan, -1.0, 0.0, True, "1", None])
def test_r2_07_measure_refuses_one_before_it_asks_the_worker_anything(tmp_path, delay):
    m = sim_record()
    plan = sim_plan(m)

    def never(_):
        raise AssertionError("a worker was made")

    with pytest.raises(calibrate.CalibrationError, match="the poll interval must be"):
        calibrate.measure(m, plan, never, poll_seconds=delay)
    assert not (tmp_path / "jobs").exists()


def test_r2_07_the_longest_interval_is_accepted(tmp_path):
    m = sim_record()
    clock = Clock()
    w = SimWorker(tmp_path, m, {"wall_seconds": 0.5})
    rows = calibrate.measure(
        m, sim_plan(m), lambda _: w, None, 3600.0, sleep=clock.sleep, clock=clock
    )
    assert all(run["state"] == "succeeded" for run in rows[0]["runs"])


# -- R2-08 and R2-09: the guides say what the code and the owner say ------------------------------


def text(name: str) -> str:
    return " ".join((ROOT / name).read_text(encoding="utf-8").split())


def test_r2_08_the_contracts_guide_says_the_samples_are_recomputed():
    guide = text("docs/contracts.md")
    assert "do not recompute the ranges" not in guide
    assert "checked against itself, not against its runs" not in guide
    assert "recomputes every gain, range, resolution and tolerance" in guide
    assert "Verifying that evidence independently belongs to the grader of A4" in guide


def test_r2_09_the_guide_gives_one_rule_for_a_held_pull_request_and_one_for_stopping():
    guide = text("CONTRIBUTING.md")
    # Held: escalate once when the label is set, then leave it alone.
    assert "The agent says so on it once" not in guide
    assert "does nothing on a pull request labelled `needs-owner`" not in guide
    assert "After that neither agent posts on the held pull request" in guide
    assert "neither agent reviews, changes, comments on or merges it" in guide
    # Stopping: the same conditions wherever it is stated. Since the owner's
    # rules of 2027-01-02 there are three, and only a P1 found after a merge
    # holds the loop.
    assert "no pull request is open and no issue" not in guide
    for stop in (
        "the last approved increment is merged",
        "no merged pull request is still labelled `author:decided`",
        "no P1 issue labelled `post-merge-finding` is open",
    ):
        assert guide.count(stop) == 2
    assert "no issue labelled `post-merge-finding` is open" not in guide
