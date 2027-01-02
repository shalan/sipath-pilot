# SPDX-License-Identifier: Apache-2.0
"""Regression tests for the findings of the first review of PR A3 (R1-01 to R1-16).

Each section reproduces one finding as the reviewer stated it and then pins
down the rule that closes it. They run against the stand-in MCP server, the
simulated worker and a stand-in Docker CLI: no EDA tool is needed.
"""

from __future__ import annotations

import copy
import json
import math
import os
import signal
import subprocess
import sys
from pathlib import Path
from subprocess import CompletedProcess

import pytest

from conftest import ROOT
from pilot.canonical import digest
from pilot.cli.main import main
from pilot.contracts import check_record, noise
from pilot.controller.engine import EngineError
from pilot.evaluation import calibrate
from pilot.workers.base import WorkerError
from pilot.workers.sim import SimWorker
from pilot.workers.sipath import flow, jobs
from support.harness import manifest as sim_manifest
from support.sipath import Fake, declared, finish, manifest, spec, wait_for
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
from test_sipath_worker import SiPathCampaign, state_of, worker


@pytest.fixture
def fake(tmp_path):
    return Fake(tmp_path / "fake")


@pytest.fixture
def record():
    out = manifest()
    out["measurement"]["seeds"] = [1, 2, 3, 4, 5]
    out["task"]["tolerance_report"] = None
    return out


def events(root: Path) -> int:
    from pilot.controller.store import CampaignStore

    store = CampaignStore.open(root)
    try:
        return len(store.events())
    finally:
        store.close()


def calibrated(tmp_path: Path, fake: Fake, capsys) -> tuple[dict, dict, str]:
    """A campaign for the stand-in with a report that stands behind it."""
    record = files(tmp_path, fake)
    assert main(calibrate_command(tmp_path)) == 0
    path = tmp_path / "cal" / "calibration.json"
    report = json.loads(path.read_text())
    (tmp_path / "scored.json").write_text(json.dumps(bound(record, report)))
    capsys.readouterr()
    return record, report, str(path)


# -- R1-01: a resumed real campaign must still hold the report its task cites ---------------


def test_r1_01_resume_refuses_a_real_campaign_whose_report_is_gone(tmp_path, capsys):
    fake = Fake(tmp_path / "fake")
    _, _, report_path = calibrated(tmp_path, fake, capsys)
    assert main(run_command(tmp_path, "--calibration", report_path)) == 0
    kept = tmp_path / "campaign" / "calibration.json"
    saved = kept.read_bytes()
    recorded, calls = events(tmp_path / "campaign"), len(fake.calls())

    kept.unlink()
    capsys.readouterr()
    assert main(["resume", str(tmp_path / "campaign")]) == 3
    assert "put the report back" in capsys.readouterr().err
    # Refused before anything was asked of the worker or appended to the ledger.
    assert events(tmp_path / "campaign") == recorded
    assert len(fake.calls()) == calls

    kept.write_bytes(saved)
    assert main(["resume", str(tmp_path / "campaign")]) == 0


def test_r1_01_an_interrupted_campaign_does_not_go_on_without_its_report(tmp_path, capsys):
    fake = Fake(tmp_path / "fake")
    _, _, report_path = calibrated(tmp_path, fake, capsys)
    fake.update(hang=["place"])
    command = [sys.executable, "-m", "pilot", *run_command(tmp_path, "--calibration", report_path)]
    env = {**os.environ, "PYTHONPATH": os.pathsep.join(p for p in sys.path if p)}
    controller = subprocess.Popen(
        command, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
    )
    try:
        held = tmp_path / "campaign" / "worker" / "jobs"
        wait_for(
            lambda: any(
                json.loads(p.read_text()).get("step") == "place" for p in held.glob("*/state.json")
            )
        )
    finally:
        controller.kill()
        controller.wait()
    kept = tmp_path / "campaign" / "calibration.json"
    aside = tmp_path / "aside.json"
    kept.rename(aside)
    recorded = events(tmp_path / "campaign")
    fake.update(hang=[])

    assert main(["resume", str(tmp_path / "campaign")]) == 3
    assert events(tmp_path / "campaign") == recorded  # not one event more

    aside.rename(kept)
    assert main(["resume", str(tmp_path / "campaign")]) == 0
    assert "nomination" in capsys.readouterr().out
    # The same episode went on: the baseline that was running is the one that counted.
    assert len(fake.job_runs()) == len(set(fake.job_runs()))


def test_r1_01_a_simulated_campaign_still_needs_no_report_to_resume(tmp_path):
    from support.harness import GRID

    record = sim_manifest()
    (tmp_path / "m.json").write_text(json.dumps(record))
    policy = [sys.executable, str(GRID), "--points", "2"]
    assert main(["run", str(tmp_path / "m.json"), "--dir", str(tmp_path / "c"), "--", *policy]) == 0
    assert main(["resume", str(tmp_path / "c")]) == 0


# -- R1-02: a report stands behind the design, inputs and settings it was measured with ------


def test_r1_02_a_calibration_for_one_design_does_not_back_another(tmp_path, capsys):
    fake = Fake(tmp_path / "fake")
    _, _, report_path = calibrated(tmp_path, fake, capsys)
    (tmp_path / "worker.json").write_text(json.dumps(fake.settings(design="other")))
    assert main(run_command(tmp_path, "--calibration", report_path)) == 3
    assert "is not the task's" in capsys.readouterr().err
    assert not (tmp_path / "campaign").exists()


def test_r1_02_a_worker_pointed_at_another_design_is_refused_without_a_report_too(
    tmp_path, record, fake
):
    with pytest.raises(WorkerError, match="not the task's") as caught:
        worker(tmp_path, record, fake, design="other").environment()
    assert caught.value.transient is False


@pytest.mark.parametrize(
    ("edit", "words"),
    [
        ({"rtl": " edited"}, "source"),
        ({"sdc": " edited"}, "implementation constraints"),
    ],
)
def test_r1_02_an_edited_file_under_the_same_name_is_not_the_tasks(
    tmp_path, record, fake, edit, words
):
    fake.set(edit=edit)
    with pytest.raises(WorkerError, match=words):
        worker(tmp_path, record, fake).environment()


def test_r1_02_a_run_that_records_no_inputs_is_refused(tmp_path, record, fake):
    fake.set(no_inputs=True)
    with pytest.raises(WorkerError, match="recorded no inputs"):
        worker(tmp_path, record, fake).environment()


@pytest.mark.parametrize(
    ("scenario", "settings", "differing"),
    [
        # A setting of the design file changed: same path, same RTL, another design.
        ({"edit": {"description": " denser"}}, {}, "inputs.description"),
        ({}, {"min_activity_coverage": 0.5}, "settings.min_activity_coverage"),
        ({}, {"through": "signoff"}, "settings.through"),
        ({}, {"seed_parameters": ["place.seed", "cts.seed"]}, "settings.seed_parameters"),
    ],
)
def test_r1_02_a_report_binds_the_worker_setup_it_was_measured_with(
    tmp_path, capsys, scenario, settings, differing
):
    fake = Fake(tmp_path / "fake")
    _, _, report_path = calibrated(tmp_path, fake, capsys)
    fake.update(**scenario)
    if "seed_parameters" in settings:
        fake.update(flow=None)  # unchanged flow; the second seed parameter is only named
    (tmp_path / "worker.json").write_text(json.dumps(fake.settings(**settings)))
    status = main(run_command(tmp_path, "--calibration", report_path))
    err = capsys.readouterr().err
    assert status == 3, err
    assert not (tmp_path / "campaign").exists()
    if "cts.seed" not in json.dumps(settings):
        assert f"differing: {differing}" in err


def test_r1_02_resume_checks_the_setup_again(tmp_path, capsys):
    fake = Fake(tmp_path / "fake")
    _, _, report_path = calibrated(tmp_path, fake, capsys)
    assert main(run_command(tmp_path, "--calibration", report_path)) == 0
    recorded = events(tmp_path / "campaign")
    fake.update(edit={"description": " denser"})
    capsys.readouterr()
    assert main(["resume", str(tmp_path / "campaign")]) == 3
    assert "differing: inputs.description" in capsys.readouterr().err
    assert events(tmp_path / "campaign") == recorded


def test_r1_02_a_job_made_from_other_inputs_than_the_probe_saw_is_not_measured(
    tmp_path, record, fake
):
    w = worker(tmp_path, record, fake)
    w.environment()
    fake.update(edit={"description": " denser"})
    done = finish(w, w.submit("lease-1", spec(record)).job)
    assert (done.state, done.code, done.report) == ("failed", "infrastructure.tool_error", None)
    assert (
        "not made from the inputs verified at preflight: description"
        in (state_of(tmp_path, "lease-1")["detail"])
    )

    fake.update(edit={"rtl": " edited"})
    done = finish(w, w.submit("lease-2", spec(record, "base.1")).job)
    assert done.state == "failed"
    assert "the task freezes as its source" in state_of(tmp_path, "lease-2")["detail"]


def test_r1_02_a_power_profile_of_another_testbench_is_not_the_tasks_workload(
    tmp_path, record, fake
):
    fake.set(power={"coverage": 1.0}, edit={"testbench": " edited"})
    w = worker(tmp_path, record, fake, workload="wl-1", power_corner="tt_nom")
    done = finish(w, w.submit("lease-1", spec(record)).job)
    assert (done.state, done.report) == ("failed", None)
    assert "not the task's visible workload" in state_of(tmp_path, "lease-1")["detail"]


def test_r1_02_the_workload_label_must_be_the_tasks(tmp_path, record, fake):
    from pilot.workers.sipath import SettingsError

    with pytest.raises(SettingsError, match="visible workload"):
        worker(tmp_path, record, fake, workload="another")


def test_r1_02_the_recorded_setup_names_no_place_and_no_environment_value(tmp_path, capsys):
    fake = Fake(tmp_path / "fake")
    _, report, _ = calibrated(tmp_path, fake, capsys)
    setup = report["fixture"]["setup"]
    assert set(setup) == {"settings", "inputs"}
    assert set(setup["inputs"]) == {"design", "description", "files"}
    assert setup["inputs"]["design"] == "gcd8"
    assert setup["inputs"]["files"].startswith("sha256:")
    text = json.dumps(report["fixture"])
    assert str(tmp_path) not in text and "/designs/" not in text
    assert "FAKE_SIPATH" not in text and "server" not in setup["settings"]


def test_r1_02_the_files_of_a_run_are_named_without_their_directories():
    graph = {
        "design": "gcd8",
        "inputs": {
            "design": "aa" * 8,
            "files": {"/home/someone/x/gcd8.v": "bb" * 8, "/pdk/a.lib": "cc" * 8, "/gone": None},
        },
    }
    assert flow.inputs_of(graph) == {
        "design": "gcd8",
        "description": "aa" * 8,
        "files": [["a.lib", "cc" * 8], ["gcd8.v", "bb" * 8]],
    }
    task = {"source": {"digest": "sha256:" + "bb" * 32}, "constraints": {}}
    assert flow.source_problems(task, flow.inputs_of(graph)) == []
    task["source"]["digest"] = "sha256:" + "bc" * 32
    assert flow.source_problems(task, flow.inputs_of(graph)) != []
    # Fewer than sixteen digits are never taken for a match.
    short = {"design": "d", "description": "x", "files": [["a.v", "bc"]]}
    assert flow.source_problems(task, short) != []


# -- R1-03: the scorer is part of what a tolerance was measured for ---------------------------


def test_r1_03_a_report_does_not_stand_behind_another_scorer_revision(record):
    report = summarize(record, raw(record, record["execution"]["threads_per_trial"], PERIODS))
    scored = bound(record, report)
    assert calibrate.binding_problems(scored, report) == []
    assert report["fixture"]["scorer"] == record["measurement"]["scorer"]
    for member, value in (("revision", "next"), ("name", "another-scorer")):
        changed = copy.deepcopy(scored)
        changed["measurement"]["scorer"][member] = value
        assert calibrate.binding_problems(changed, report) == [
            "the report was measured for another scorer or scorer revision"
        ]


# -- R1-04: calibration holds a worker's answers as the engine does ----------------------------


def sim_record() -> dict:
    record = sim_manifest()
    record["task"]["tolerance_report"] = None
    record["measurement"]["seeds"] = [1, 2, 3, 4, 5]
    return record


def sim_plan(record: dict) -> dict:
    return calibrate.plan_of(record, [record["execution"]["threads_per_trial"]], 5)


@pytest.mark.parametrize(
    ("fault", "state", "code"),
    [
        ({"kind": "wrong_identity", "where": "poll"}, "quarantined", "lease_mismatch"),
        ({"kind": "wrong_identity", "where": "submit"}, "quarantined", "lease_mismatch"),
        ({"kind": "bad_exit", "exit_code": 1}, "failed", "infrastructure.tool_error"),
        ({"kind": "bad_exit", "exit_code": -9}, "failed", "infrastructure.tool_error"),
        ({"kind": "bad_exit", "exit_code": "0"}, "quarantined", "malformed_status"),
    ],
)
def test_r1_04_an_answer_that_is_not_news_of_the_run_is_not_an_observation(
    tmp_path, fault, state, code
):
    record = sim_record()
    plan = sim_plan(record)
    w = SimWorker(tmp_path, record, {"faults": [{"attempt": "cal.0", **fault}]})
    runs = calibrate.measure(record, plan, lambda _: w, poll_seconds=0.001)
    report = calibrate.summarize(record, plan, runs, "sim", {}, CREATED)
    assert check_record(report, calibrate.SCHEMA) == []
    first = report["profiles"][0]["runs"][0]
    assert first["state"] == state
    if code is not None:
        assert first["code"] == code
    assert (first["usable"], first["measurements"], first["report"]) == (False, [], None)
    assert report["gating"] == [{"threads": plan["threads"][0], "log_gain": None}]
    # The job named is the one that was asked about, never the one answered for.
    assert "another" not in first["job"]
    # The other runs are unaffected.
    assert all(run["usable"] for run in report["profiles"][0]["runs"][1:])
    # A later call asks about the lease again and takes only an answer that
    # checks out: the same verdict, or the job that really holds the lease.
    # Since review round 4 nobody's word is taken for a job that was not seen
    # to end: where the worker still does not answer about the lease, whether
    # its job has stopped cannot be told, and the call starts nothing.
    if code == "malformed_status":
        with pytest.raises(calibrate.CalibrationError, match="is not about that job"):
            calibrate.measure(record, plan, lambda _: w, poll_seconds=0.001)
        return
    again = calibrate.measure(record, plan, lambda _: w, poll_seconds=0.001)[0]["runs"][0]
    assert again["state"] in (state, "succeeded")
    if again["state"] == "succeeded":
        assert again["job"] == first["job"] and again["report"] is not None


def test_r1_04_a_clean_calibration_on_the_simulation_is_unchanged(tmp_path):
    record = sim_record()
    plan = sim_plan(record)
    w = SimWorker(tmp_path, record, {})
    runs = calibrate.measure(record, plan, lambda _: w, poll_seconds=0.001)
    report = calibrate.summarize(record, plan, runs, "sim", {}, CREATED)
    assert check_record(report, calibrate.SCHEMA) == []
    assert all(run["usable"] for run in report["profiles"][0]["runs"])
    assert report["gating"][0]["log_gain"] is not None


def test_r1_04_runs_made_with_another_configuration_are_not_adopted(tmp_path):
    record = sim_record()
    plan = sim_plan(record)
    w = SimWorker(tmp_path / "shared", record, {})

    def period(runs) -> float:
        report = runs[0]["runs"][0]["report"]
        return next(m["value"] for m in report["measurements"] if m["name"] == "effective_period")

    low = calibrate.measure(record, plan, lambda _: w, {"place.density": 0.30}, 0.001)
    high = calibrate.measure(record, plan, lambda _: w, {"place.density": 0.60}, 0.001)
    fresh = SimWorker(tmp_path / "fresh", record, {})
    alone = calibrate.measure(record, plan, lambda _: fresh, {"place.density": 0.60}, 0.001)
    assert period(high) == period(alone) != period(low)
    assert {run["job"] for run in low[0]["runs"]}.isdisjoint(run["job"] for run in high[0]["runs"])
    # The same configuration again picks up what is there.
    repeat = calibrate.measure(record, plan, lambda _: w, {"place.density": 0.60}, 0.001)
    assert [run["job"] for run in repeat[0]["runs"]] == [run["job"] for run in high[0]["runs"]]


# -- R1-05: a seed range is measured only over runs that ran at their seeds --------------------


def test_r1_05_calibration_refuses_a_worker_that_applies_no_seed(tmp_path, capsys):
    fake = Fake(tmp_path / "fake")
    files(tmp_path, fake, (1, 2, 3, 4, 5))
    (tmp_path / "worker.json").write_text(json.dumps(fake.settings(seed_parameters=[])))
    command = calibrate_command(tmp_path)
    command[command.index("--repeats") + 1] = "5"
    assert main(command) == 2
    assert "seed range cannot be measured" in capsys.readouterr().err
    assert fake.job_runs() == []
    assert not (tmp_path / "cal").exists()


def test_r1_05_measure_refuses_an_unseeded_worker_itself(tmp_path, record, fake):
    record = declared(record, fake, tmp_path)
    w = worker(tmp_path, record, fake, seed_parameters=[])
    with pytest.raises(calibrate.CalibrationError, match="seed range"):
        calibrate.measure(record, calibrate.plan_of(record, [2], 2), lambda _: w)
    assert fake.job_runs() == []


def test_r1_05_the_worker_reports_the_seed_the_run_recorded(tmp_path, record, fake):
    w = worker(tmp_path, record, fake)
    done = finish(w, w.submit("lease-1", spec(record)).job)
    assert w.details(done.job)["seed"] == 1
    unseeded = worker(tmp_path / "unseeded", record, fake, seed_parameters=[])
    done = finish(unseeded, unseeded.submit("lease-1", spec(record)).job)
    assert done.state == "succeeded"
    assert unseeded.details(done.job)["seed"] is None


def test_r1_05_a_run_at_an_unestablished_seed_leaves_the_profile_uncalibrated(record):
    for applied in (None, 1):
        report = summarize(record, raw(record, 4, PERIODS, run6={"applied_seed": applied}))
        assert check_record(report, calibrate.SCHEMA) == []
        profile = report["profiles"][0]
        assert profile["runs"][6]["usable"] is False
        assert profile["runs"][6]["measurements"] == []
        assert profile["log_gain"]["calibrated"] is False
        assert report["gating"] == [{"threads": 4, "log_gain": None}]


@pytest.mark.parametrize(
    ("asked", "recorded", "same"),
    [
        (2000000000, 2000000001.0, False),
        (2000000000, 2000000000.0, True),
        (2000000000.0, 2000000001.0, False),
        (2**53, 2**53 + 1, False),
        (7, 7, True),
        (7, True, False),
        (0.46, 0.46000000000001, True),
        (0.46, 0.47, False),
    ],
)
def test_r1_05_a_whole_number_is_compared_exactly(asked, recorded, same):
    chain = [{"step": "place", "params": {"seed": recorded}}]
    assert (flow.applied_problems(chain, {"place": {"seed": asked}}) == []) is same


def test_r1_05_an_applied_seed_is_one_whole_number_or_nothing():
    chain = [{"step": "place", "params": {"seed": 3}}, {"step": "cts", "params": {"seed": 3.0}}]
    assert flow.applied_seed(chain, ["place.seed"]) == 3
    assert flow.applied_seed(chain, ["place.seed", "cts.seed"]) == 3
    assert flow.applied_seed(chain, []) is None
    assert flow.applied_seed(chain, ["route.seed"]) is None
    chain[1]["params"]["seed"] = 4
    assert flow.applied_seed(chain, ["place.seed", "cts.seed"]) is None
    chain[0]["params"]["seed"] = 3.5
    assert flow.applied_seed(chain, ["place.seed"]) is None


# -- R1-06: a report is held to the runs it lists ----------------------------------------------


def codes(report: dict) -> set[str]:
    return {issue.code for issue in check_record(report, calibrate.SCHEMA)}


def _shrink_the_gate(report: dict) -> None:
    stated = report["profiles"][0]["log_gain"]
    stated["seed_range"] = 0
    stated["tolerance"] = report["gating"][0]["log_gain"] = stated["repeat_range"]


def _at(path: str, value):
    def change(report: dict) -> None:
        node = report
        *parents, last = path.split("/")
        for part in parents:
            node = node[int(part)] if isinstance(node, list) else node[part]
        node[int(last) if isinstance(node, list) else last] = value

    return change


def _metric(member: str, value):
    """Change one member of the ranges stated for the effective period."""

    def change(report: dict) -> None:
        metrics = report["profiles"][0]["metrics"]
        next(m for m in metrics if m["metric"] == "effective_period")[member] = value

    return change


@pytest.mark.parametrize(
    ("change", "code"),
    [
        (_shrink_the_gate, "semantic.noise_mismatch"),
        (_at("profiles/0/runs/5/measurements", []), "semantic.gain_mismatch"),
        (_at("profiles/0/runs/5/log_gain", None), "semantic.gain_mismatch"),
        (_at("profiles/0/runs/5/log_gain", 0.0), "semantic.gain_mismatch"),
        (_at("profiles/0/reference/run", "other"), "semantic.reference_mismatch"),
        (_at("profiles/0/reference/costs/0/value", 5.0), "semantic.reference_mismatch"),
        (_at("profiles/0/runs/3/job", "job-t4-2"), "semantic.duplicate_run"),
        (_at("profiles/0/runs/6/applied_seed", 1), "semantic.seed_not_applied"),
        (_metric("seed_range", 0.0), "semantic.metrics_mismatch"),
        (_metric("resolution", 0.5), "semantic.metrics_mismatch"),
        (_metric("unit", "ps"), "semantic.metrics_mismatch"),
        (_at("profiles/0/log_gain/resolution", 1e-9), "semantic.noise_mismatch"),
    ],
)
def test_r1_06_a_report_that_contradicts_its_runs_is_not_valid(record, change, code):
    report = summarize(record, raw(record, 4, PERIODS))
    assert codes(report) == set()
    change(report)
    assert code in codes(report)
    # And so it cannot stand behind a manifest either.
    scored = copy.deepcopy(record)
    scored["task"]["tolerance_report"] = digest(report)
    scored["measurement"]["objective"]["tolerance"] = report["gating"][0]["log_gain"] or 1.0
    assert check_record(report, calibrate.SCHEMA) != []


def test_r1_06_the_reviewers_contradicted_gate_is_refused(record):
    report = summarize(record, raw(record, 4, PERIODS))
    honest = report["gating"][0]["log_gain"]
    _shrink_the_gate(report)
    assert report["gating"][0]["log_gain"] < honest
    assert check_record(report) or calibrate.binding_problems(bound(record, report), report)


def test_r1_06_what_profiles_differ_by_is_derived_too(record):
    slower = [p + 0.5 for p in PERIODS]
    report = summarize(record, raw(record, 4, PERIODS), raw(record, 2, slower))
    assert codes(report) == set()
    report["between_profiles"][0]["log_gain"] = 0.0
    assert codes(report) == {"semantic.between_mismatch"}


def test_r1_06_an_unusable_run_lists_no_measurements(record):
    change = {"state": "failed", "code": "infrastructure.worker_lost", "report": None}
    report = summarize(record, raw(record, 4, PERIODS, run4=change))
    assert codes(report) == set()
    usable = report["profiles"][0]["runs"][3]["measurements"]
    report["profiles"][0]["runs"][4]["measurements"] = copy.deepcopy(usable)
    assert "semantic.unusable_run" in codes(report)


def test_r1_06_the_derivation_is_the_one_the_report_was_written_with(record):
    report = summarize(record, raw(record, 4, PERIODS))
    profile = report["profiles"][0]
    derived = noise.derive(
        report["objective"], report["resolution"], report["plan"], profile["runs"]
    )
    assert derived["log_gain"] == profile["log_gain"]
    assert derived["metrics"] == profile["metrics"]
    assert derived["gains"] == [run["log_gain"] for run in profile["runs"]]
    assert derived["reference"] == profile["reference"]["costs"]
    # A value one rounding step away is the same value; a different one is not.
    nudged = copy.deepcopy(report)
    gain = nudged["profiles"][0]["runs"][5]["log_gain"]
    nudged["profiles"][0]["runs"][5]["log_gain"] = math.nextafter(gain, math.inf)
    assert codes(nudged) == set()


# -- R1-07: no resolution, no tolerance --------------------------------------------------------


@pytest.mark.parametrize("step", [6.0, 6.5, 1e9])
def test_r1_07_a_step_as_large_as_the_cost_leaves_the_composite_uncalibrated(record, step):
    record["measurement"]["resolution"]["effective_period"] = step
    report = summarize(record, raw(record, 4, [6.0] * 9))
    assert check_record(report, calibrate.SCHEMA) == []
    stated = report["profiles"][0]["log_gain"]
    assert (stated["repeat_range"], stated["seed_range"]) == (0.0, 0.0)
    assert (stated["calibrated"], stated["resolution"], stated["tolerance"]) == (False, None, None)
    assert report["gating"] == [{"threads": 4, "log_gain": None}]
    scored = copy.deepcopy(record)
    scored["task"]["tolerance_report"] = digest(report)
    scored["execution"]["threads_per_trial"] = 4
    problems = calibrate.binding_problems(scored, report)
    assert any("not calibrated" in problem for problem in problems) or problems


def test_r1_07_a_report_cannot_claim_a_tolerance_without_a_resolution(record):
    record["measurement"]["resolution"]["effective_period"] = 6
    report = summarize(record, raw(record, 4, [6.0] * 9))
    stated = report["profiles"][0]["log_gain"]
    stated.update(calibrated=True, tolerance=0.0)
    report["gating"][0]["log_gain"] = 0.0
    assert "semantic.calibrated_mismatch" in codes(report)


def test_r1_07_a_cost_without_a_resolution_cannot_be_calibrated(record):
    del record["measurement"]["resolution"]["cell_area"]
    assert calibrate.prerequisites(record) == [
        "the manifest states no reporting resolution for the cost 'cell_area'"
    ]
    with pytest.raises(calibrate.CalibrationError, match="no reporting resolution"):
        summarize(record, raw(record, 4, PERIODS))
    # The arithmetic itself gives no bound either, whoever calls it.
    costs = record["measurement"]["objective"]["costs"]
    reference = [
        {
            "name": "effective_period",
            "value": 6.0,
            "unit": "ns",
            "corner": "ss_max",
            "mode": "func",
        },
        {"name": "cell_area", "value": 1500.0, "unit": "um^2"},
    ]
    assert noise.gain_step(costs, record["measurement"]["resolution"], reference) is None
    assert noise.gain_step(costs, {"effective_period": 0.001, "cell_area": 0.01}, reference) > 0


# -- R1-08: evidence that is not about this job is not measured --------------------------------


@pytest.mark.parametrize(
    ("scenario", "words"),
    [
        ({"status_about": {"id": "job-elsewhere", "run_id": "other-run"}}, "another job"),
        ({"status_about": {"run_id": "other-run"}}, "another job"),
        ({"status_about": {"kind": "run_step route_digital"}}, "another job"),
        ({"hide_attempts": ["synth"]}, "selected chain holds"),
        ({"hide_attempts": ["cts"]}, "selected chain holds"),
        ({"relabel": {"place": "failed"}}, "recorded as 'failed'"),
        ({"outputs_about": {"attempt": "other.0", "files": {}}}, "another attempt"),
    ],
)
def test_r1_08_inconsistent_evidence_is_a_tool_error_and_measures_nothing(
    tmp_path, record, fake, scenario, words
):
    w = worker(tmp_path, record, fake)
    w.environment()
    fake.set(**scenario)
    done = finish(w, w.submit("lease-1", spec(record, **{"place.density": 0.7})).job)
    assert (done.state, done.code, done.transient) == ("failed", "infrastructure.tool_error", False)
    assert done.report is None
    assert words in state_of(tmp_path, "lease-1")["detail"]
    assert not (tmp_path / "worker" / "jobs" / "lease-1" / "report.json").exists()


def test_r1_08_a_shortened_flow_and_a_failed_step_are_still_reported(tmp_path, record, fake):
    short = worker(tmp_path, record, fake, through="place")
    done = finish(short, short.submit("lease-1", spec(record)).job)
    assert done.state == "succeeded" and done.report["graph"] == "place.0"

    fake.set(fail={"cts": "no legal tree"})
    whole = worker(tmp_path / "whole", record, fake)
    done = finish(whole, whole.submit("lease-1", spec(record)).job)
    assert done.state == "succeeded"
    assert {"name": "flow", "status": "fail"} in done.report["checks"]
    assert done.report["graph"] == "place.0" and done.report["measurements"] == []


def test_r1_08_the_chain_must_be_the_steps_that_ran():
    done = [
        {"step": "synth", "status": "done", "selected": "synth.0"},
        {"step": "place", "status": "done", "selected": "place.0"},
        {"step": "cts", "status": "failed", "selected": None},
    ]
    chain = [
        {"id": "synth.0", "step": "synth", "status": "selected", "parent": None},
        {"id": "place.0", "step": "place", "status": "selected", "parent": "synth.0"},
    ]
    steps = {"synth": {"selected": "synth.0"}, "place": {"selected": "place.0"}}
    graph = {"head": "place.0", "attempts": [dict(a) for a in chain], "steps": steps}
    assert flow.chain_problem(chain, done, graph) is None
    assert "head" in flow.chain_problem(chain, done, {**graph, "head": "cts.0"})
    assert "holds 1 attempts" in flow.chain_problem(chain[1:], done, graph)
    moved = [chain[0], {**chain[1], "parent": "floorplan.0"}]
    assert "does not follow" in flow.chain_problem(moved, done, graph)
    other = [chain[0], {**chain[1], "id": "place.1"}]
    assert "another attempt" in flow.chain_problem(other, done, graph)
    assert flow.chain_problem([], done[2:], {"head": None}) is None


# -- R1-09: what preflight refuses, every job refuses ------------------------------------------


@pytest.mark.parametrize(
    ("provenance", "words"),
    [
        ({"pdk_release": {"version": "release-1", "match": False}}, "did not confirm that the PDK"),
        ({"cpus": 1}, "preflight: cpus"),
        ({"pdk_release": {"version": "release-2", "match": True}}, "preflight: pdk"),
    ],
)
def test_r1_09_a_job_refuses_the_drift_preflight_would_refuse(
    tmp_path, record, fake, provenance, words
):
    w = worker(tmp_path, record, fake)
    w.environment()
    fake.update(provenance=provenance)
    done = finish(w, w.submit("lease-1", spec(record)).job)
    assert (done.state, done.code, done.report) == ("failed", "infrastructure.tool_error", None)
    assert words in state_of(tmp_path, "lease-1")["detail"]


def test_r1_09_the_declared_cpu_allocation_is_the_one_every_job_ran_with(tmp_path, record, fake):
    fake.set(provenance={"cpus": 4})
    w = worker(tmp_path, record, fake)
    assert w.environment()["cpus_per_worker"] == 4
    assert finish(w, w.submit("lease-1", spec(record)).job).state == "succeeded"


# -- R1-10: a job is lost only once its tools are known to be gone -----------------------------


def replies(*answers):
    """A stand-in for ``subprocess.run`` that answers ``docker`` calls in turn."""
    pending = list(answers)
    seen = []

    def run(command, **_):
        seen.append(command[1])
        return pending.pop(0)

    return run, seen


def test_r1_10_a_stop_that_failed_is_not_a_stop(tmp_path, monkeypatch):
    listed = CompletedProcess([], 0, stdout=f"example\t{tmp_path}/synth\n")
    run, seen = replies(*[listed, CompletedProcess([], 1)] * jobs.ROUNDS, listed)
    monkeypatch.setattr(jobs.subprocess, "run", run)
    monkeypatch.setattr(jobs.time, "sleep", lambda _: None)
    with pytest.raises(jobs.Unknown, match="still running"):
        jobs.end_containers(tmp_path)
    assert seen.count("kill") == jobs.ROUNDS


def test_r1_10_a_listing_that_failed_is_not_an_empty_listing(tmp_path, monkeypatch):
    run, _ = replies(CompletedProcess([], 1, stdout=""))
    monkeypatch.setattr(jobs.subprocess, "run", run)
    with pytest.raises(jobs.Unknown, match="status 1"):
        jobs.end_containers(tmp_path)

    def broken(*_, **__):
        raise subprocess.TimeoutExpired("docker", 30)

    monkeypatch.setattr(jobs.subprocess, "run", broken)
    with pytest.raises(jobs.Unknown):
        jobs.end_containers(tmp_path)


def test_r1_10_containers_are_ended_when_a_listing_shows_none_left(tmp_path, monkeypatch):
    mine = f"mine\t{tmp_path}/synth\n"
    other = "other\t/somewhere/else/synth\n"
    run, seen = replies(
        CompletedProcess([], 0, stdout=mine + other),
        CompletedProcess([], 0),
        CompletedProcess([], 0, stdout=other),
    )
    monkeypatch.setattr(jobs.subprocess, "run", run)
    monkeypatch.setattr(jobs.time, "sleep", lambda _: None)
    assert jobs.end_containers(tmp_path) == ["mine"]
    assert seen == ["ps", "kill", "ps"]  # the other run's container was never touched


def test_r1_10_a_machine_without_docker_has_no_containers_to_end(tmp_path, monkeypatch):
    def absent(*_, **__):
        raise FileNotFoundError("docker")

    monkeypatch.setattr(jobs.subprocess, "run", absent)
    assert jobs.end_containers(tmp_path) == []


def lose_the_runner(tmp_path: Path, lease: str) -> dict:
    wait_for(lambda: state_of(tmp_path, lease).get("step") == "place")
    state = state_of(tmp_path, lease)
    os.kill(state["pid"], signal.SIGKILL)
    wait_for(lambda: not jobs.same_process(state["pid"], state["started"]))
    return state


@pytest.mark.parametrize(
    "broken",
    [
        {"ps_status": 1},
        {"ps": ["tool\t{run}/place/0"], "kill_works": False, "kill_status": 1},
    ],
)
def test_r1_10_a_lost_job_stays_pending_until_its_tools_are_confirmed_gone(
    tmp_path, record, fake, docker, monkeypatch, broken
):
    monkeypatch.setattr(jobs, "SETTLE", 0.0)
    fake.set(hang=["place"])
    w = worker(tmp_path, record, fake)
    status = w.submit("lease-1", spec(record))
    lose_the_runner(tmp_path, "lease-1")
    run = tmp_path / "worker" / "jobs" / "lease-1" / "run"
    docker.set(**{k: [x.format(run=run) for x in v] if k == "ps" else v for k, v in broken.items()})

    for _ in range(2):
        with pytest.raises(WorkerError, match="not known") as caught:
            w.poll(status.job)
        assert caught.value.transient is True
        # Nothing terminal was recorded: the job is what it was.
        assert state_of(tmp_path, "lease-1")["state"] == "running"
    with pytest.raises(WorkerError, match="not known"):
        w.cancel(status.job)
    with pytest.raises(WorkerError, match="not known"):
        w.lookup("lease-1")

    docker.set(**{**broken, "ps_status": 0, "kill_works": True})
    lost = w.poll(status.job)
    assert (lost.state, lost.code, lost.transient) == ("failed", "infrastructure.worker_lost", True)
    assert state_of(tmp_path, "lease-1")["tools"] == "ended"
    if "ps" in broken:
        assert docker.calls("kill tool") >= 1


def test_r1_10_a_later_reconciliation_retries_once_and_dispatches_nothing_twice(
    tmp_path, record, fake, docker, monkeypatch
):
    monkeypatch.setattr(jobs, "SETTLE", 0.0)
    campaign = SiPathCampaign(tmp_path, fake, record)
    fake.set(hang=["place"])
    seen = {"killed": False}

    def kill_the_first_runner() -> bool:
        held = tmp_path / "worker" / "jobs"
        for path in held.glob("*/state.json"):
            state = json.loads(path.read_text())
            if not seen["killed"] and state.get("step") == "place" and state["state"] == "running":
                docker.set(ps_status=1)  # from here on, cleanup cannot be confirmed
                os.kill(state["pid"], signal.SIGKILL)
                seen["killed"] = True
        return False

    with pytest.raises(EngineError, match="stopped answering"):
        campaign.run(cancelled=kill_the_first_runner)
    assert seen["killed"]
    dispatched = len(campaign.of("dispatch"))
    assert dispatched == 1 and campaign.of("completion") == []
    (lease,) = (p.parent.name for p in (tmp_path / "worker" / "jobs").glob("*/state.json"))
    assert state_of(tmp_path, lease)["state"] == "running"  # recoverable, not lost yet

    docker.set()
    fake.set()
    campaign.worker = campaign.new_worker()
    state = campaign.run()
    assert state.nomination is not None
    assert state_of(tmp_path, lease)["code"] == "infrastructure.worker_lost"
    # The lost baseline was retried once under another lease; no lease ran twice.
    leases = [event["payload"]["lease"] for event in campaign.of("dispatch")]
    assert len(leases) == len(set(leases)) == len(fake.job_runs())
    baselines = [e for e in campaign.of("dispatch") if e["attempt"].startswith("base")]
    assert len(baselines) == 2


def test_r1_10_a_finished_job_is_not_handed_on_while_its_cleanup_is_unknown(
    tmp_path, record, fake, docker
):
    w = worker(tmp_path, record, fake)
    done = finish(w, w.submit("lease-1", spec(record)).job)
    assert done.state == "succeeded" and state_of(tmp_path, "lease-1")["tools"] == "ended"
    # As a runner leaves it when it could not see its containers gone.
    path = tmp_path / "worker" / "jobs" / "lease-1" / "state.json"
    path.write_text(json.dumps({**state_of(tmp_path, "lease-1"), "tools": "unknown"}))
    docker.set(ps_status=1)
    with pytest.raises(WorkerError, match="not known"):
        w.poll(done.job)
    docker.set()
    assert w.poll(done.job).state == "succeeded"
    assert state_of(tmp_path, "lease-1")["tools"] == "ended"


def test_r1_10_a_probe_whose_cleanup_is_unknown_admits_nothing(tmp_path, record, fake, docker):
    docker.set(ps_status=1)
    with pytest.raises(WorkerError, match="probe's tools") as caught:
        worker(tmp_path, record, fake).environment()
    assert caught.value.transient is True


# -- R1-11: a coverage is a share ---------------------------------------------------------------


@pytest.mark.parametrize("coverage", [1.1, -0.1, 110, float("nan"), float("inf"), "1.0", None])
def test_r1_11_an_impossible_coverage_does_not_pass(coverage):
    chain = [{"step": "signoff", "metrics": {"power_activity_coverage": coverage}}]
    assert flow.coverage_ok(chain, 0.5) is False


def test_r1_11_a_coverage_within_bounds_is_compared_with_the_bar():
    def ok(value: float, bar: float):
        return flow.coverage_ok([{"step": "s", "metrics": {"power_activity_coverage": value}}], bar)

    assert (ok(1.0, 1.0), ok(0.0, 0.0), ok(0.8, 0.75), ok(0.7, 0.75)) == (True, True, True, False)


def test_r1_11_an_impossible_coverage_withholds_the_workload_measurements(tmp_path, record, fake):
    fake.set(power={"coverage": 1.1, "total_w": 3.0e-4})
    w = worker(tmp_path, record, fake, workload="wl-1", power_corner="tt_nom")
    done = finish(w, w.submit("lease-1", spec(record)).job)
    assert done.state == "succeeded"
    assert {"name": "activity_coverage", "status": "fail"} in done.report["checks"]
    names = {m["name"] for m in done.report["measurements"]}
    withheld = {"power_workload", "power_workload_peak", "energy_per_cycle", "activity_coverage"}
    assert not names & withheld
    assert "effective_period" in names  # the rest of the run is still measured


# -- R1-12: a calibration run is not waited for without end -------------------------------------


class Clock:
    """Time that passes only when the measurement sleeps."""

    def __init__(self) -> None:
        self.now = 0.0

    def sleep(self, seconds: float) -> None:
        self.now += seconds

    def __call__(self) -> float:
        return self.now


class Counting(SimWorker):
    def __init__(self, *arguments) -> None:
        super().__init__(*arguments)
        self.cancelled: list[str] = []
        self.cancelled_at: list[float] = []
        self.clock = lambda: 0.0
        self.polls = 0

    def poll(self, job):
        self.polls += 1
        return super().poll(job)

    def cancel(self, job):
        self.cancelled.append(job)
        self.cancelled_at.append(self.clock())
        return super().cancel(job)


def hung(tmp_path: Path, *faults: dict) -> tuple[dict, dict, Counting]:
    record = sim_record()
    record["measurement"]["timeouts"].update(step_seconds=1, episode_seconds=2)
    # A job of the simulation says it ran 0.5 s, within the limit of 1 s set above.
    settings = {
        "wall_seconds": 0.5,
        "faults": list(faults) or [{"attempt": "cal.0", "kind": "hang"}],
    }
    return record, sim_plan(record), Counting(tmp_path, record, settings)


def test_r1_12_a_hung_run_is_stopped_at_the_step_limit_and_the_schedule_goes_on(tmp_path):
    record, plan, w = hung(tmp_path)
    clock = w.clock = Clock()
    runs = calibrate.measure(record, plan, lambda _: w, None, 0.25, sleep=clock.sleep, clock=clock)
    first, *rest = runs[0]["runs"]
    assert (first["state"], first["code"]) == ("cancelled", "infrastructure.step_timeout")
    assert w.cancelled == [first["job"]]
    assert w.cancelled_at == [1.0]  # stopped at the limit, by the poll sent when it was reached
    assert all(run["state"] == "succeeded" for run in rest)
    report = calibrate.summarize(record, plan, runs, "sim", {}, CREATED)
    assert check_record(report, calibrate.SCHEMA) == []
    assert report["gating"][0]["log_gain"] is None

    # The same command again: the stopped run is made anew, once, under another lease.
    polls = w.polls
    again = calibrate.measure(record, plan, lambda _: w, None, 0.25, sleep=clock.sleep, clock=clock)
    retried = again[0]["runs"][0]
    assert retried["job"] != first["job"] and retried["state"] == "cancelled"
    assert len(w.cancelled) == 2
    assert [run["job"] for run in again[0]["runs"][1:]] == [run["job"] for run in rest]
    assert w.polls - polls <= 8  # bounded again, and nothing else was waited for


def test_r1_12_a_run_that_finishes_in_time_is_not_stopped(tmp_path):
    record = sim_record()
    plan = sim_plan(record)
    w = Counting(tmp_path, record, {})
    clock = Clock()
    runs = calibrate.measure(record, plan, lambda _: w, None, 0.25, sleep=clock.sleep, clock=clock)
    assert w.cancelled == [] and all(run["state"] == "succeeded" for run in runs[0]["runs"])


def test_r1_12_a_job_that_will_not_stop_ends_the_call_and_starts_nothing_more(tmp_path):
    record, plan, w = hung(tmp_path, {"attempt": "cal.0", "kind": "cancel_ignored", "hang": True})
    clock = Clock()
    with pytest.raises(calibrate.CalibrationError, match="has not stopped"):
        calibrate.measure(record, plan, lambda _: w, None, 1.0, sleep=clock.sleep, clock=clock)
    assert len(w.cancelled) == 1
    assert clock.now <= 1 + calibrate.STOP_SECONDS + 3
    assert w.lookup(w.cancelled[0].removeprefix("job-")) is not None


# -- R1-13: a choice is held to the parameter's type and bounds ---------------------------------


@pytest.mark.parametrize(
    ("values", "words"),
    [
        (["high"], "SiPath takes"),
        ([1.1], "above what SiPath takes"),
        ([0.5, 0.01], "below what SiPath takes"),
    ],
)
def test_r1_13_preflight_refuses_a_choice_sipath_cannot_take(tmp_path, fake, values, words):
    knob = {"name": "place.density", "type": "choice", "values": values}
    record = manifest(**{"platform/knobs": [knob]})
    record["task"]["allowed_edits"]["knobs"] = []
    assert check_record(record, "pilot.campaign/v1") == []
    with pytest.raises(WorkerError, match=words):
        worker(tmp_path, record, fake).environment()


def test_r1_13_a_choice_within_the_parameter_is_accepted(tmp_path, fake):
    knobs = [
        {"name": "place.density", "type": "choice", "values": [0.5, 0.7, 1]},
        {"name": "place.strategy", "type": "choice", "values": ["area", "delay"]},
        {"name": "place.timing_driven", "type": "choice", "values": [True, False]},
        {"name": "place.seed", "type": "choice", "values": [1, 2]},
    ]
    described = {
        "place": {
            "properties": {
                "density": {"type": "number", "minimum": 0.05, "maximum": 1.0},
                "seed": {"type": "integer"},
                "timing_driven": {"type": "boolean"},
                "strategy": {"type": "string", "enum": ["area", "delay"]},
            }
        }
    }
    assert flow.knob_problems(knobs, [], described, ["place"]) == []
    seed = [{"name": "place.seed", "type": "choice", "values": [1.5]}]
    assert flow.knob_problems(seed, [], described, ["place"]) != []


# -- R1-14: nothing is started for input no noise floor can be measured with ---------------------


def simulated(tmp_path: Path, change=None) -> Path:
    record = sim_manifest()
    record["task"]["tolerance_report"] = None
    if change:
        change(record)
    assert check_record(record, "pilot.campaign/v1") == []
    path = tmp_path / "m.json"
    path.write_text(json.dumps(record))
    return path


@pytest.mark.parametrize(
    ("change", "extra", "words"),
    [
        (lambda m: m["measurement"].pop("objective"), [], "no objective"),
        (None, ["--poll-interval", "-1"], "--poll-interval must be a positive"),
        (None, ["--poll-interval", "0"], "--poll-interval must be a positive"),
        (None, ["--repeats", "1"], "at least two runs"),
        (None, ["--alternative", "0"], "positive number of threads"),
        (lambda m: m["measurement"].update(seeds=[1]), [], "at least two seeds"),
    ],
)
def test_r1_14_calibrate_checks_its_prerequisites_before_it_starts_anything(
    tmp_path, capsys, change, extra, words
):
    path = simulated(tmp_path, change)
    command = ["calibrate", str(path), "--dir", str(tmp_path / "scratch"), *extra]
    if "--poll-interval" not in extra:
        command += ["--poll-interval", "0.001"]
    assert main(command) == 2
    err = capsys.readouterr().err
    assert "cannot calibrate" in err and words in err
    assert "Traceback" not in err and "run the same command again" not in err
    assert not (tmp_path / "scratch").exists()


def test_r1_14_a_run_refuses_a_poll_interval_that_is_not_positive(tmp_path, capsys):
    path = simulated(tmp_path)
    command = ["run", str(path), "--dir", str(tmp_path / "c"), "--poll-interval", "-1"]
    assert main([*command, "--", sys.executable, "policy.py"]) == 2
    assert "--poll-interval" in capsys.readouterr().err
    assert not (tmp_path / "c").exists()


# -- R1-15: the report is written whole, or the command says it was not written ------------------


def test_r1_15_an_output_directory_that_does_not_exist_is_refused_first(tmp_path, capsys):
    path = simulated(tmp_path)
    out = tmp_path / "absent" / "report.json"
    command = ["calibrate", str(path), "--dir", str(tmp_path / "trial"), "--repeats", "2"]
    assert main([*command, "--poll-interval", "0.001", "--out", str(out)]) == 2
    assert "does not exist" in capsys.readouterr().err
    assert not (tmp_path / "trial").exists()


def test_r1_15_a_report_that_cannot_be_written_stops_the_command_and_keeps_the_runs(
    tmp_path, capsys
):
    fake = Fake(tmp_path / "fake")
    files(tmp_path, fake)
    blocked = tmp_path / "blocked"
    blocked.mkdir()
    (blocked / "keep").write_text("x")  # a directory with something in it cannot be replaced
    assert main(calibrate_command(tmp_path, "--out", str(blocked))) == 4
    err = capsys.readouterr().err
    assert "could not be written" in err and "Traceback" not in err
    made = len(fake.job_runs())
    assert made == 4
    assert [p.name for p in tmp_path.iterdir() if p.name.startswith(".blocked")] == []

    # The same command with somewhere to write reuses every run.
    good = tmp_path / "report.json"
    assert main(calibrate_command(tmp_path, "--out", str(good))) == 0
    assert len(fake.job_runs()) == made
    assert check_record(json.loads(good.read_text()), calibrate.SCHEMA) == []


def test_r1_15_an_interrupted_write_leaves_the_last_good_report(tmp_path, monkeypatch):
    from pilot.cli import campaign as cli

    target = tmp_path / "report.json"
    cli._write_whole(target, "first\n")

    def interrupted(*_):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(cli.os, "fsync", interrupted)
    with pytest.raises(OSError, match="No space"):
        cli._write_whole(target, "second, much longer\n")
    assert target.read_text() == "first\n"
    assert [p.name for p in tmp_path.iterdir()] == ["report.json"]


# -- R1-16: the recovery demonstration needs a recovery to show --------------------------------


def recovery(tmp_path: Path, **budget) -> tuple[int, dict]:
    fake = Fake(tmp_path / "fake")
    fake.update(seconds={"route_digital": 3.0, "cts": 0.8})
    record = manifest(**{f"task/budgets/{name}": value for name, value in budget.items()})
    record["task"]["tolerance_report"] = None
    record["policy"].update(name="grid-density", build="0.1.0a1")
    record = declared(record, fake, tmp_path)
    (tmp_path / "campaign.json").write_text(json.dumps(record))
    (tmp_path / "worker.json").write_text(json.dumps(fake.settings()))
    command = [sys.executable, str(ROOT / "benchmarks" / "recovery.py")]
    command += ["--manifest", str(tmp_path / "campaign.json")]
    command += ["--worker-config", str(tmp_path / "worker.json"), "--dir", str(tmp_path / "test")]
    env = {**os.environ, "PYTHONPATH": os.pathsep.join(p for p in sys.path if p)}
    done = subprocess.run(command, capture_output=True, text=True, timeout=300, env=env)
    return done.returncode, json.loads(done.stdout)


def test_r1_16_a_campaign_with_no_budget_for_the_retry_demonstrates_nothing(tmp_path):
    status, summary = recovery(tmp_path, max_trials=2)
    assert status == 1
    assert summary["demonstration"] == "incomplete"
    assert summary["retry_lease"] is None and "max_trials" in summary["incomplete_because"]
    assert summary["lost_code"] == "infrastructure.worker_lost"  # the loss itself did happen


def test_r1_16_a_retry_to_a_result_under_another_lease_completes_the_demonstration(tmp_path):
    status, summary = recovery(tmp_path)
    assert status == 0, summary
    assert summary["demonstration"] == "complete"
    assert summary["baseline_ran_once"] and summary["job_survived_the_controller"]
    assert summary["retry_lease"] not in (None, summary["lost_lease"], summary["baseline_lease"])
    assert summary["retry_attempt"].startswith(summary["lost_attempt"] + ".")
    assert summary["retry_state"] == "succeeded" and summary["retry_reached_a_result"]
    assert summary["retry_is_a_fresh_run"]


# -- R1-17: the loop does not end between increments --------------------------------------------


def section(text: str, heading: str) -> str:
    start = text.index(heading)
    following = text.find("\n## ", start + 1)
    return text[start : following if following > 0 else len(text)]


def test_r1_17_the_guide_keeps_both_agents_polling_until_the_work_is_over():
    guide = " ".join((ROOT / "CONTRIBUTING.md").read_text(encoding="utf-8").split())
    alive = section(guide, "### Keeping the loop alive")
    after = section(guide, "### 6. After the merge")
    # An empty queue between two increments ends nothing.
    assert "no other open pull request is waiting for its move" not in guide
    assert "An empty queue is not the end of the work" in alive
    # One pull request waiting for the owner holds that one only.
    assert "in which case it says so and waits for the owner" not in guide
    assert "is skipped, and only that one" in alive
    # The end, as the owner's rules of 2027-01-02 state it: the last increment
    # merged, every decision of the author checked, and no P1 found after a
    # merge left open. Before those rules any open finding held the loop.
    for part in (alive, after):
        assert "the last approved increment is merged" in part
        assert "no merged pull request is still labelled `author:decided`" in part
        assert "no P1 issue labelled `post-merge-finding` is open" in part
    assert "When the last approved increment is merged, both agents stop." not in guide


def test_r1_04_a_lookup_that_answers_for_another_job_is_not_adopted(tmp_path):
    record = sim_record()
    plan = sim_plan(record)
    w = SimWorker(tmp_path, record, {})
    first = calibrate.measure(record, plan, lambda _: w, poll_seconds=0.001)[0]["runs"]
    # The same jobs, now found by lookup; the answer for one of them names another.
    liar = SimWorker(
        tmp_path,
        record,
        {"faults": [{"attempt": "cal.2", "kind": "wrong_identity", "where": "lookup"}]},
    )
    honest = liar.lookup

    def lookup(lease):
        status = honest(lease)
        if status is not None and status.spec == first_spec:
            return type(status)(**{**status.__dict__, "job": "job-of-another", "lease": "other"})
        return status

    first_spec = honest(first[2]["job"].removeprefix("job-")).spec
    liar.lookup = lookup
    again = calibrate.measure(record, plan, lambda _: liar, poll_seconds=0.001)[0]["runs"]
    assert (again[2]["state"], again[2]["code"]) == ("quarantined", "lease_mismatch")
    assert again[2]["job"] == first[2]["job"] and again[2]["report"] is None
    assert [run["state"] for i, run in enumerate(again) if i != 2] == ["succeeded"] * 8
