# SPDX-License-Identifier: Apache-2.0
"""The noise-floor calibration: its arithmetic, its report and its binding to a manifest."""

from __future__ import annotations

import copy
import json
import math
import sys

import pytest

from pilot.canonical import digest
from pilot.cli.main import main
from pilot.contracts import check_record
from pilot.evaluation import calibrate
from support.sipath import Fake, declared, manifest

CREATED = "2027-01-04T08:00:00Z"


def report_of(
    index: int, period: float, area: float = 1500.0, passed: bool = True, threads: int = 4
) -> dict:
    checks = ("flow", "equivalence", "drc", "lvs", "antenna", "setup", "hold")
    return {
        "schema": "pilot.job-report/v1",
        "run": f"run-t{threads}-{index}",
        "graph": "signoff.0",
        "promoted": True,
        "checks": [{"name": c, "status": "pass" if passed else "fail"} for c in checks],
        "measurements": [
            {"name": "effective_period", "value": period, "unit": "ns", "corner": "ss_max",
             "mode": "func"},
            {"name": "cell_area", "value": area, "unit": "um^2"},
        ],
        "artifacts": [],
        "reports": [],
    }  # fmt: skip


def raw(record, threads: int, periods: list[float], **changes) -> dict:
    plan = calibrate.plan_of(record, [threads], 5)
    order = calibrate.schedule(plan["repeated_seed"], plan["other_seeds"], plan["repeats"])
    runs = []
    for index, (seed, repeat) in enumerate(order):
        run = {
            "index": index,
            "seed": seed,
            "applied_seed": seed,
            "repeat": repeat,
            "job": f"job-t{threads}-{index}",
            "state": "succeeded",
            "code": None,
            "run": f"run-t{threads}-{index}",
            "threads": threads,
            "wall_seconds": 1.0,
            "report": report_of(index, periods[index], threads=threads),
        }
        run.update(changes.get(f"run{index}", {}))
        runs.append(run)
    execution = {**record["execution"], "recorded": "effective", "threads_per_trial": threads}
    return {"threads": threads, "execution": execution, "runs": runs}


@pytest.fixture
def record():
    out = manifest()
    out["measurement"]["seeds"] = [1, 2, 3, 4, 5]
    out["task"]["tolerance_report"] = None
    return out


PERIODS = [6.0, 6.0, 6.003, 6.0, 5.997, 6.06, 5.94, 6.0, 6.03]


def summarize(record, *profiles):
    plan = calibrate.plan_of(record, [p["threads"] for p in profiles], 5)
    return calibrate.summarize(record, plan, profiles, "sim", {}, CREATED)


def test_the_schedule_runs_the_repeats_first():
    assert calibrate.schedule(1, [2, 3], 3) == [(1, 0), (1, 1), (1, 2), (2, 0), (3, 0)]


def test_ranges_are_taken_over_the_two_subsets(record):
    report = summarize(record, raw(record, 4, PERIODS))
    assert check_record(report, "pilot.calibration/v1") == []
    (profile,) = report["profiles"]
    period = next(m for m in profile["metrics"] if m["metric"] == "effective_period")
    # Repeats: the five runs at seed 1. Seeds: the first run of each of the five seeds.
    assert period["repeat_range"] == pytest.approx(6.003 - 5.997)
    assert period["seed_range"] == pytest.approx(6.06 - 5.94)
    assert period["tolerance"] == pytest.approx(0.12)
    assert period == {**period, "corner": "ss_max", "mode": "func", "unit": "ns"}
    area = next(m for m in profile["metrics"] if m["metric"] == "cell_area")
    # Deterministic repeats and seeds: the reporting resolution still applies.
    assert (area["repeat_range"], area["seed_range"]) == (0.0, 0.0)
    assert area["tolerance"] == record["measurement"]["resolution"]["cell_area"]


def test_every_run_is_measured_against_one_fixed_reference(record):
    report = summarize(record, raw(record, 4, PERIODS))
    (profile,) = report["profiles"]
    assert profile["reference"]["index"] == 0
    assert profile["reference"]["run"] == "run-t4-0"
    assert [c["value"] for c in profile["reference"]["costs"]] == [6.0, 1500.0]
    gains = [run["log_gain"] for run in profile["runs"]]
    # Two costs: the gain is the mean of the two log ratios, and the area never moves.
    assert gains == pytest.approx([math.log(6.0 / p) / 2 for p in PERIODS])
    assert gains[0] == 0.0  # only the reference has zero gain by construction
    noise = profile["log_gain"]
    assert noise["repeat_range"] == pytest.approx((math.log(6.003) - math.log(5.997)) / 2)
    assert noise["seed_range"] == pytest.approx((math.log(6.06) - math.log(5.94)) / 2)
    assert noise["tolerance"] == noise["seed_range"]
    assert report["gating"] == [{"threads": 4, "log_gain": noise["tolerance"]}]


def test_the_tolerance_is_never_below_the_reporting_resolution(record):
    report = summarize(record, raw(record, 4, [6.0] * 9))
    noise = report["profiles"][0]["log_gain"]
    assert (noise["repeat_range"], noise["seed_range"]) == (0.0, 0.0)
    resolution = record["measurement"]["resolution"]
    step = (
        -math.log1p(-resolution["effective_period"] / 6.0)
        - math.log1p(-resolution["cell_area"] / 1500.0)
    ) / 2
    assert noise["resolution"] == pytest.approx(step)
    assert noise["tolerance"] == noise["resolution"] > 0


def test_profiles_are_never_pooled(record):
    slower = [p + 0.5 for p in PERIODS]
    report = summarize(record, raw(record, 4, PERIODS), raw(record, 2, slower))
    second = report["profiles"][1]
    # Each profile has its own reference, so the half-nanosecond between them is not noise.
    assert second["log_gain"]["seed_range"] < 0.02
    assert second["runs"][0]["log_gain"] == 0.0
    assert report["between_profiles"] == [
        {"threads": 2, "against": 4, "log_gain": pytest.approx(math.log(6.0 / 6.5) / 2)}
    ]
    assert [entry["threads"] for entry in report["gating"]] == [4, 2]
    assert check_record(report, "pilot.calibration/v1") == []


@pytest.mark.parametrize(
    "change",
    [
        {"state": "failed", "code": "infrastructure.worker_lost", "report": None},
        {"report": report_of(7, 6.0, passed=False)},
        {"report": {**report_of(7, 6.0), "measurements": []}},
        {"report": {"schema": "pilot.job-report/v1"}},
    ],
)
def test_one_bad_run_leaves_the_profile_uncalibrated(record, change):
    report = summarize(record, raw(record, 4, PERIODS, run7=change))
    assert check_record(report, "pilot.calibration/v1") == []
    (profile,) = report["profiles"]
    noise = profile["log_gain"]
    assert noise["calibrated"] is False
    assert noise["tolerance"] is None
    assert noise["repeat_range"] is not None or noise["seed_range"] is None
    assert report["gating"] == [{"threads": 4, "log_gain": None}]
    assert profile["runs"][7]["log_gain"] is None
    assert len(profile["runs"]) == 9  # the bad run is kept, not dropped


def test_a_bad_reference_leaves_every_gain_unmeasured(record):
    change = {"state": "failed", "code": "infrastructure.tool_error", "report": None}
    report = summarize(record, raw(record, 4, PERIODS, run0=change))
    (profile,) = report["profiles"]
    assert profile["reference"] is None
    assert all(run["log_gain"] is None for run in profile["runs"])
    assert profile["runs"][0]["code"] == "infrastructure.tool_error"
    assert check_record(report, "pilot.calibration/v1") == []


def test_a_metric_reported_in_two_units_is_not_calibrated(record):
    other = report_of(3, 6.0)
    other["measurements"][1] = {"name": "cell_area", "value": 0.0015, "unit": "mm^2"}
    report = summarize(record, raw(record, 4, PERIODS, run3={"report": other}))
    area = next(m for m in report["profiles"][0]["metrics"] if m["metric"] == "cell_area")
    assert area["calibrated"] is False
    # The objective converts units, so the composite is still measured.
    assert report["profiles"][0]["log_gain"]["calibrated"] is True


# -- binding -------------------------------------------------------------------------


def bound(record, report) -> dict:
    out = copy.deepcopy(record)
    out["task"]["tolerance_report"] = digest(report)
    out["measurement"]["objective"]["tolerance"] = report["gating"][0]["log_gain"]
    return out


def test_a_report_stands_behind_the_manifest_it_measured(record):
    report = summarize(record, raw(record, record["execution"]["threads_per_trial"], PERIODS))
    assert calibrate.binding_problems(bound(record, report), report) == []


@pytest.mark.parametrize(
    ("path", "value", "words"),
    [
        ("task/tolerance_report", "sha256:" + "0" * 64, "another tolerance report"),
        ("task/source/top", "other", "another task"),
        ("platform/version", "2", "another platform"),
        ("measurement/resolution/cell_area", 1.0, "another reporting resolution"),
        ("measurement/objective/tolerance", 0.0, "below the measured"),
        ("execution/threads_per_trial", 3, "environment"),
        ("execution/images/0/digest", "sha256:" + "1" * 64, "environment"),
        ("measurement/seeds", [9, 8, 7], "other seeds"),
    ],
)
def test_a_report_does_not_stand_behind_another_manifest(record, path, value, words):
    report = summarize(record, raw(record, record["execution"]["threads_per_trial"], PERIODS))
    other = bound(record, report)
    node = other
    *parents, last = path.split("/")
    for part in parents:
        node = node[int(part)] if isinstance(node, list) else node[part]
    node[last] = value
    assert any(words in problem for problem in calibrate.binding_problems(other, report))


def test_a_report_binds_only_to_the_kind_of_worker_that_measured_it(record):
    """A simulated worker reports the environment it is told to, whatever it is."""
    report = summarize(record, raw(record, record["execution"]["threads_per_trial"], PERIODS))
    scored = bound(record, report)
    assert report["fixture"]["worker"] == "sim"
    assert calibrate.binding_problems(scored, report, "sim") == []
    assert calibrate.binding_problems(scored, report, "sipath") == [
        "the report was measured with worker 'sim', not 'sipath'"
    ]


def test_a_report_over_fewer_seeds_does_not_bind(record):
    threads = record["execution"]["threads_per_trial"]
    report = summarize(record, raw(record, threads, PERIODS))
    more = bound(record, report)
    more["measurement"]["seeds"] = [*record["measurement"]["seeds"], 99]
    assert calibrate.binding_problems(more, report) == [
        "the report was measured over other seeds than the manifest's"
    ]


def test_a_larger_tolerance_than_measured_is_allowed(record):
    report = summarize(record, raw(record, record["execution"]["threads_per_trial"], PERIODS))
    wider = bound(record, report)
    wider["measurement"]["objective"]["tolerance"] *= 2
    assert calibrate.binding_problems(wider, report) == []


def test_an_uncalibrated_profile_binds_nothing(record):
    change = {"state": "failed", "code": "infrastructure.worker_lost", "report": None}
    threads = record["execution"]["threads_per_trial"]
    report = summarize(record, raw(record, threads, PERIODS, run4=change))
    other = copy.deepcopy(record)
    other["task"]["tolerance_report"] = digest(report)
    assert "not calibrated" in " ".join(calibrate.binding_problems(other, report))


# -- the whole measurement, with the stand-in server ---------------------------------------


def files(tmp_path, fake, seeds=(1, 2, 3)):
    record = manifest()
    record["measurement"]["seeds"] = list(seeds)
    record["task"]["tolerance_report"] = None
    record = declared(record, fake, tmp_path)
    (tmp_path / "campaign.json").write_text(json.dumps(record))
    (tmp_path / "worker.json").write_text(json.dumps(fake.settings()))
    return record


def calibrate_command(tmp_path, *extra: str) -> list[str]:
    return [
        "calibrate",
        str(tmp_path / "campaign.json"),
        "--dir",
        str(tmp_path / "cal"),
        "--worker",
        "sipath",
        "--worker-config",
        str(tmp_path / "worker.json"),
        "--repeats",
        "2",
        "--poll-interval",
        "0.02",
        *extra,
    ]


def test_calibrate_measures_two_thread_profiles(tmp_path, capsys):
    fake = Fake(tmp_path / "fake")
    record = files(tmp_path, fake)
    assert main(calibrate_command(tmp_path, "--alternative", "1")) == 0
    report = json.loads((tmp_path / "cal" / "calibration.json").read_text())
    assert check_record(report, "pilot.calibration/v1") == []
    assert report["plan"] == {
        "threads": [2, 1],
        "repeats": 2,
        "repeated_seed": 1,
        "other_seeds": [2, 3],
    }
    for profile in report["profiles"]:
        assert [(run["seed"], run["repeat"]) for run in profile["runs"]] == [
            (1, 0),
            (1, 1),
            (2, 0),
            (3, 0),
        ]
        # The thread count is the one each run recorded, not the one that was asked for.
        assert {run["threads"] for run in profile["runs"]} == {profile["threads"]}
        assert profile["execution"]["threads_per_trial"] == profile["threads"]
        assert profile["log_gain"]["repeat_range"] == 0.0  # the stand-in is deterministic
        assert profile["log_gain"]["seed_range"] > 0.0  # and its seeds differ
    # Eight runs, each in its own fresh run directory.
    assert len(set(fake.job_runs())) == len(fake.job_runs()) == 8
    out = capsys.readouterr().out
    assert f"digest       {digest(report)}" in out
    assert "gating tolerance" in out

    # The report binds to the manifest it measured, at that manifest's thread count.
    scored = bound(record, report)
    assert calibrate.binding_problems(scored, report) == []


def test_calibrate_continues_where_it_stopped(tmp_path):
    fake = Fake(tmp_path / "fake")
    files(tmp_path, fake)
    assert main(calibrate_command(tmp_path)) == 0
    first = json.loads((tmp_path / "cal" / "calibration.json").read_text())
    runs = len(fake.job_runs())
    assert main(calibrate_command(tmp_path)) == 0
    second = json.loads((tmp_path / "cal" / "calibration.json").read_text())
    assert len(fake.job_runs()) == runs  # nothing ran a second time
    assert [p["runs"] for p in second["profiles"]] == [p["runs"] for p in first["profiles"]]


def test_changed_settings_do_not_adopt_the_runs_of_the_old_ones(tmp_path):
    fake = Fake(tmp_path / "fake")
    files(tmp_path, fake)
    assert main(calibrate_command(tmp_path)) == 0
    runs = len(fake.job_runs())
    # Another setting, same directory: the runs already there were made with
    # something else and must not end up in a report about this.
    changed = fake.settings(min_activity_coverage=0.5)
    (tmp_path / "worker.json").write_text(json.dumps(changed))
    assert main(calibrate_command(tmp_path)) == 0
    assert len(fake.job_runs()) == 2 * runs


def test_a_changed_environment_does_not_adopt_the_runs_of_the_old_one(tmp_path):
    fake = Fake(tmp_path / "fake")
    record = files(tmp_path, fake)
    assert main(calibrate_command(tmp_path)) == 0
    runs = len(fake.job_runs())
    # The tool image changed under the same settings, and the manifest follows it.
    fake.set(provenance={"id": "sha256:" + "5" * 64})
    record = declared(record, fake, tmp_path)
    (tmp_path / "campaign.json").write_text(json.dumps(record))
    assert main(calibrate_command(tmp_path)) == 0
    report = json.loads((tmp_path / "cal" / "calibration.json").read_text())
    assert report["profiles"][0]["execution"]["images"][0]["digest"] == "sha256:" + "5" * 64
    assert len(fake.job_runs()) == 2 * runs


def test_a_run_lost_to_the_infrastructure_is_made_again(tmp_path, capsys):
    fake = Fake(tmp_path / "fake")
    files(tmp_path, fake)
    fake.set(exit_at="place")  # the server dies under every job
    assert main(calibrate_command(tmp_path)) == 1
    report = json.loads((tmp_path / "cal" / "calibration.json").read_text())
    assert {run["code"] for run in report["profiles"][0]["runs"]} == {"infrastructure.worker_lost"}
    # Four scheduled runs, each made once and again twice.
    assert len(fake.job_runs()) == 4 * (1 + calibrate.RETRIES)
    assert "lost (infrastructure.worker_lost)" in capsys.readouterr().out

    # The outage is over. The same command completes the profile.
    fake.set()
    assert main(calibrate_command(tmp_path)) == 0
    report = json.loads((tmp_path / "cal" / "calibration.json").read_text())
    assert report["profiles"][0]["log_gain"]["calibrated"]
    assert len(fake.job_runs()) == 4 * (1 + calibrate.RETRIES) + 4


def test_a_failed_run_makes_the_command_fail_and_keeps_the_report(tmp_path, capsys):
    fake = Fake(tmp_path / "fake")
    files(tmp_path, fake)
    fake.set(checks={"drc": "failed"})
    assert main(calibrate_command(tmp_path)) == 1
    report = json.loads((tmp_path / "cal" / "calibration.json").read_text())
    assert report["gating"] == [{"threads": 2, "log_gain": None}]
    assert "uncalibrated" in capsys.readouterr().out


def test_calibrate_refuses_a_task_that_already_cites_a_report(tmp_path, capsys):
    fake = Fake(tmp_path / "fake")
    record = files(tmp_path, fake)
    record["task"]["tolerance_report"] = "sha256:" + "0" * 64
    (tmp_path / "campaign.json").write_text(json.dumps(record))
    assert main(calibrate_command(tmp_path)) == 2
    assert "no tolerance report yet" in capsys.readouterr().err


# -- pilot run --calibration ---------------------------------------------------------------


def run_command(tmp_path, *extra: str) -> list[str]:
    from support.harness import GRID

    policy = [sys.executable, str(GRID), "--points", "3", "--name", "grid", "--build", "0.1.0"]
    return [
        "run",
        str(tmp_path / "scored.json"),
        "--dir",
        str(tmp_path / "campaign"),
        "--worker",
        "sipath",
        "--worker-config",
        str(tmp_path / "worker.json"),
        "--poll-interval",
        "0.02",
        *extra,
        "--",
        *policy,
    ]


def test_a_real_worker_campaign_must_show_its_calibration(tmp_path, capsys):
    fake = Fake(tmp_path / "fake")
    record = files(tmp_path, fake)
    assert main(calibrate_command(tmp_path)) == 0
    report = json.loads((tmp_path / "cal" / "calibration.json").read_text())
    (tmp_path / "scored.json").write_text(json.dumps(bound(record, report)))
    capsys.readouterr()

    assert main(run_command(tmp_path)) == 3
    assert "--calibration" in capsys.readouterr().err
    assert not (tmp_path / "campaign").exists()

    # Another report, however valid, is not the one the task cites.
    other = copy.deepcopy(report)
    other["id"] = "another"
    (tmp_path / "other.json").write_text(json.dumps(other))
    assert main(run_command(tmp_path, "--calibration", str(tmp_path / "other.json"))) == 3
    assert "another tolerance report" in capsys.readouterr().err

    report_path = str(tmp_path / "cal" / "calibration.json")
    assert main(run_command(tmp_path, "--calibration", report_path)) == 0
    assert "nomination" in capsys.readouterr().out
    kept = json.loads((tmp_path / "campaign" / "calibration.json").read_text())
    assert digest(kept) == digest(report)

    # Resume checks the kept report again.
    (tmp_path / "campaign" / "calibration.json").write_text(json.dumps(other))
    assert main(["resume", str(tmp_path / "campaign")]) == 3


def test_a_report_measured_with_the_simulation_does_not_back_a_real_campaign(tmp_path, capsys):
    fake = Fake(tmp_path / "fake")
    record = files(tmp_path, fake, seeds=(1, 2, 3, 4, 5))
    # A valid, calibrated report in exactly the declared environment, that no tool produced.
    report = summarize(record, raw(record, record["execution"]["threads_per_trial"], PERIODS))
    assert report["fixture"]["worker"] == "sim" and report["gating"][0]["log_gain"] is not None
    (tmp_path / "simulated.json").write_text(json.dumps(report))
    (tmp_path / "scored.json").write_text(json.dumps(bound(record, report)))
    assert main(run_command(tmp_path, "--calibration", str(tmp_path / "simulated.json"))) == 3
    assert "measured with worker 'sim', not 'sipath'" in capsys.readouterr().err
    assert not (tmp_path / "campaign").exists()


@pytest.mark.parametrize(
    ("settings", "status", "words"),
    [
        ({"threads": 0}, 2, "settings cannot be used"),
        (5, 2, "not an object"),
        ({"no_such_setting": 1}, 2, "settings cannot be used"),
    ],
)
def test_unusable_settings_are_refused_before_a_campaign_exists(
    tmp_path, capsys, settings, status, words
):
    fake = Fake(tmp_path / "fake")
    record = files(tmp_path, fake)
    (tmp_path / "scored.json").write_text(json.dumps(record))
    changed = fake.settings(**settings) if isinstance(settings, dict) else settings
    (tmp_path / "worker.json").write_text(json.dumps(changed))
    assert main(run_command(tmp_path)) == status
    assert words in capsys.readouterr().err
    assert not (tmp_path / "campaign").exists()  # nothing to trip over on the next try


def test_a_limit_the_worker_cannot_enforce_is_refused_before_a_campaign_exists(tmp_path, capsys):
    fake = Fake(tmp_path / "fake")
    record = files(tmp_path, fake)
    record["task"]["budgets"]["max_cpu_seconds"] = 100
    (tmp_path / "scored.json").write_text(json.dumps(record))
    assert main(run_command(tmp_path)) == 3
    assert "reports no cpu_seconds" in capsys.readouterr().err
    assert not (tmp_path / "campaign").exists()


def test_an_uncalibrated_task_still_runs(tmp_path, capsys):
    fake = Fake(tmp_path / "fake")
    record = files(tmp_path, fake)
    (tmp_path / "scored.json").write_text(json.dumps(record))
    assert main(run_command(tmp_path)) == 0
    assert not (tmp_path / "campaign" / "calibration.json").exists()
