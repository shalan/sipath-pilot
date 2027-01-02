# SPDX-License-Identifier: Apache-2.0
"""Regression tests for the findings of the fourth review of PR A3 (R4-01 to R4-06).

Each section starts from the reviewer's reproduction and then pins down the
rule that closes the finding. No EDA tool is needed.
"""

from __future__ import annotations

import copy
import json
import os
import subprocess
import sys
import textwrap
from dataclasses import replace
from pathlib import Path

import pytest

from conftest import ROOT
from pilot import canonical
from pilot.canonical import digest
from pilot.cli import campaign as cli
from pilot.cli.main import main
from pilot.contracts import check_record
from pilot.evaluation import calibrate
from pilot.workers.sim import SimWorker
from support.sipath import Fake, manifest
from test_a3_review_findings import Clock, Counting, calibrated, events
from test_a3_review_round3 import Racing, measured, short_step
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

MARK = "SYNTHETIC_SENTINEL"
SLOW = {"duration_polls": 2, "wall_seconds": 0.5}
"""A job that is still running when a late wake takes its first poll to the limit."""


@pytest.fixture
def fake(tmp_path):
    return Fake(tmp_path / "fake")


@pytest.fixture
def record():
    out = manifest()
    out["measurement"]["seeds"] = [1, 2, 3, 4, 5]
    out["task"]["tolerance_report"] = None
    return out


def journal(folder: Path) -> dict:
    return json.loads((folder / calibrate.LEASES_FILE).read_text())


def states(folder: Path) -> list[str]:
    return [entry["state"] for entry in journal(folder).values()]


def late(m, p, w, progress=lambda line: None):
    """One call in which every wait ends a second late, as the reviewer's does."""
    c = Clock()
    return calibrate.measure(
        m, p, lambda _: w, poll_seconds=0.25, clock=c, sleep=lambda _: c.sleep(1), progress=progress
    )


def jobs_of(report: dict) -> set[str]:
    return {run["job"] for run in report["profiles"][0]["runs"]}


# -- R4-01: a job is a sample only if its end in time was recorded --------------------------


def only_the_exclusion_fails(monkeypatch) -> None:
    real = os.replace

    def refuse(source, target, **more):
        if Path(target).name == calibrate.LEASES_FILE and "excluded" in Path(source).read_text():
            raise OSError(28, "No space left on device")
        return real(source, target, **more)

    monkeypatch.setattr(os, "replace", refuse)


def test_r4_01_an_exclusion_that_could_not_be_written_makes_no_sample_later(tmp_path, monkeypatch):
    m, p = short_step()
    w = Racing(tmp_path, m, SLOW)
    with monkeypatch.context() as patched:
        only_the_exclusion_fails(patched)
        with pytest.raises(calibrate.CalibrationError, match="could not be recorded"):
            late(m, p, w)
    # What is on disk is the lease as it was before the job was started.
    assert states(tmp_path) == ["open"]
    overdue = w.lookup(w.submissions[0])
    assert overdue.state == "succeeded"  # it answered the stop with a success

    other = Racing(tmp_path, m, SLOW)
    report = measured(m, p, other, interval=0.25)
    assert overdue.job not in jobs_of(report)
    assert len(other.submissions) == 9  # every run anew, also the first
    assert journal(tmp_path)[overdue.lease]["state"] == "stopped"


def test_r4_01_a_progress_message_cannot_bypass_the_decision(tmp_path):
    m, p = short_step()
    w = Counting(tmp_path, m, {"duration_polls": 1000, "wall_seconds": 0.5})

    def log(line):
        if "passed the step limit" in line:
            raise BrokenPipeError()

    with pytest.raises(BrokenPipeError):
        late(m, p, w, progress=log)
    # Recorded and stopped before anything was said.
    assert states(tmp_path) == ["excluded"]
    assert len(w.cancelled) == 1
    overdue = w.lookup(w.submissions[0])

    other = Racing(tmp_path, m, SLOW)
    report = measured(m, p, other, interval=0.25)
    assert overdue.job not in jobs_of(report) and len(other.submissions) == 9


@pytest.mark.parametrize("nth", [1, 2, 3, 4, 5])
def test_r4_01_a_call_that_ends_at_any_message_leaves_no_unwatched_sample(tmp_path, nth):
    m, p = short_step()
    w = SimWorker(tmp_path, m, {"duration_polls": 1, "wall_seconds": 0.5})
    said = []

    def log(line):
        said.append(line)
        if len(said) == nth:
            raise BrokenPipeError()

    c = Clock()
    with pytest.raises(BrokenPipeError):
        calibrate.measure(
            m, p, lambda _: w, poll_seconds=0.25, sleep=c.sleep, clock=c, progress=log
        )
    kept = journal(tmp_path)
    before = {lease: entry["state"] for lease, entry in kept.items()}
    other = SimWorker(tmp_path, m, {"duration_polls": 1, "wall_seconds": 0.5})
    report = measured(m, p, other, interval=0.25)
    reused = {run["job"] for run in report["profiles"][0]["runs"]} & {
        f"job-{lease}" for lease in before
    }
    # Only what was recorded as ended in time is used again.
    assert reused == {f"job-{lease}" for lease, state in before.items() if state == "settled"}
    assert all(run["usable"] for run in report["profiles"][0]["runs"])


def test_r4_01_a_run_that_cannot_be_recorded_as_started_is_not_started(tmp_path, monkeypatch):
    m, p = short_step()
    w = SimWorker(tmp_path, m, {"duration_polls": 0, "wall_seconds": 0.5})

    def refuse(*_, **__):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(os, "replace", refuse)
    with pytest.raises(calibrate.CalibrationError, match="it was not started"):
        late(m, p, w)
    assert w.submissions == [] and not (tmp_path / calibrate.LEASES_FILE).exists()


def test_r4_01_an_end_in_time_that_could_not_be_recorded_is_not_used_later(tmp_path, monkeypatch):
    m, p = short_step()
    w = SimWorker(tmp_path, m, {"duration_polls": 0, "wall_seconds": 0.5})
    real = os.replace

    def refuse(source, target, **more):
        if Path(target).name == calibrate.LEASES_FILE and "settled" in Path(source).read_text():
            raise OSError(28, "No space left on device")
        return real(source, target, **more)

    with monkeypatch.context() as patched:
        patched.setattr(os, "replace", refuse)
        with pytest.raises(calibrate.CalibrationError, match="ended in time, but that could not"):
            measured(m, p, w, interval=0.25)
    assert states(tmp_path) == ["open"] and len(w.submissions) == 1
    first = w.lookup(w.submissions[0]).job
    other = SimWorker(tmp_path, m, {"duration_polls": 0, "wall_seconds": 0.5})
    report = measured(m, p, other, interval=0.25)
    assert first not in jobs_of(report) and len(other.submissions) == 9
    assert all(run["usable"] for run in report["profiles"][0]["runs"])


def test_r4_01_a_job_the_journal_does_not_know_is_never_a_sample(tmp_path):
    m, p = short_step()
    settings = {"duration_polls": 1, "wall_seconds": 0.5}
    first = measured(m, p, SimWorker(tmp_path, m, settings), interval=0.25)
    assert first["gating"][0]["log_gain"] is not None
    (tmp_path / calibrate.LEASES_FILE).unlink()  # who ended in time is no longer known
    other = Counting(tmp_path, m, settings)
    second = measured(m, p, other, interval=0.25)
    assert jobs_of(first).isdisjoint(jobs_of(second)) and len(other.submissions) == 9
    kept = journal(tmp_path)
    assert sorted(entry["state"] for entry in kept.values()) == ["settled"] * 9 + ["stopped"] * 9


def test_r4_01_confirmed_samples_are_used_again_after_the_report_could_not_be_written(
    tmp_path, fake, capsys, monkeypatch
):
    files(tmp_path, fake)
    with monkeypatch.context() as patched:

        def full(path, text):
            raise OSError(28, "No space left on device")

        patched.setattr(cli, "_write_whole", full)
        assert main(calibrate_command(tmp_path)) == 4
    made = fake.job_runs()
    assert len(made) == 4  # the whole schedule, every run ended in time
    (kept,) = (tmp_path / "cal").glob(f"*/{calibrate.LEASES_FILE}")
    assert states(kept.parent) == ["settled"] * 4
    capsys.readouterr()
    assert main(calibrate_command(tmp_path)) == 0
    assert fake.job_runs() == made  # not one was made again
    report = json.loads((tmp_path / "cal" / "calibration.json").read_text())
    assert all(run["usable"] for profile in report["profiles"] for run in profile["runs"])


PROCESS = """
import os, sys
from pathlib import Path
from pilot.evaluation import calibrate
from test_a3_review_round3 import Racing, Clock, short_step

fault, folder = sys.argv[1], sys.argv[2]
m, p = short_step()
w, c = Racing(folder, m, {"duration_polls": 2, "wall_seconds": 0.5}), Clock()
real = os.replace

def move(source, target, **more):
    if fault == "before" and Path(target).name == calibrate.LEASES_FILE:
        if "excluded" in Path(source).read_text():
            os._exit(7)
    done = real(source, target, **more)
    if fault == "after" and Path(target).name == calibrate.LEASES_FILE:
        if "excluded" in Path(target).read_text():
            os._exit(7)
    return done

def log(line):
    if fault == "message" and "passed the step limit" in line:
        os._exit(7)

os.replace = move
calibrate.measure(m, p, lambda _: w, poll_seconds=0.25, clock=c,
                  sleep=lambda _: c.sleep(1), progress=log)
"""


@pytest.mark.parametrize("fault", ["before", "after", "message"])
def test_r4_01_a_process_that_ends_around_the_exclusion_leaves_no_sample(tmp_path, fault):
    script = tmp_path / "process.py"
    script.write_text(textwrap.dedent(PROCESS))
    folder = tmp_path / "worker"
    path = os.pathsep.join([str(ROOT / "src"), str(ROOT / "tests")])
    ended = subprocess.run(
        [sys.executable, str(script), fault, str(folder)],
        env={**os.environ, "PYTHONPATH": path},
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert ended.returncode == 7, ended.stderr
    assert states(folder) == ["open" if fault == "before" else "excluded"]
    (lease,) = journal(folder)
    m, p = short_step()
    other = Racing(folder, m, SLOW)
    report = measured(m, p, other, interval=0.25)
    assert f"job-{lease}" not in jobs_of(report) and len(other.submissions) == 9


# -- R4-02: nothing is started before every unfinished job is seen to have stopped ----------


class Interrupted(Racing):
    """The process ends inside the stop request for its second job."""

    def cancel(self, job):
        if len(self.submissions) == 2:
            raise SystemExit()
        return super().cancel(job)


class Unstoppable(SimWorker):
    """One job neither stops nor ends. Submissions are recorded with its state at the time."""

    def __init__(self, *arguments, stuck: str) -> None:
        super().__init__(*arguments)
        self.stuck, self.beside = stuck, []

    def submit(self, lease, spec):
        self.beside.append(self.lookup(self.stuck).state)
        return super().submit(lease, spec)

    def cancel(self, job):
        if job == f"job-{self.stuck}":
            return self.lookup(self.stuck)
        return super().cancel(job)

    def poll(self, job):
        if job == f"job-{self.stuck}":
            return self.lookup(self.stuck)
        return super().poll(job)


def interrupted(tmp_path) -> tuple[dict, dict, str]:
    m, p = short_step()
    old = Interrupted(tmp_path, m, SLOW)
    with pytest.raises(SystemExit):
        measured(m, p, old)
    assert states(tmp_path) == ["excluded", "excluded"]
    return m, p, old.submissions[1]


def test_r4_02_no_run_is_made_while_an_earlier_job_may_still_run(tmp_path):
    m, p, second = interrupted(tmp_path)
    restarted = Unstoppable(tmp_path, m, SLOW, stuck=second)
    assert restarted.lookup(second).state == "running"
    with pytest.raises(calibrate.CalibrationError, match="has not stopped"):
        measured(m, p, restarted, interval=0.25)
    assert restarted.submissions == [] and restarted.beside == []
    # Asked again, the same: still nothing beside it.
    again = Unstoppable(tmp_path, m, SLOW, stuck=second)
    with pytest.raises(calibrate.CalibrationError, match="has not stopped"):
        measured(m, p, again, interval=0.25)
    assert again.submissions == []


def test_r4_02_once_the_stop_is_confirmed_the_calibration_goes_on(tmp_path):
    m, p, second = interrupted(tmp_path)
    w = Counting(tmp_path, m, {"duration_polls": 0, "wall_seconds": 0.5})
    report = measured(m, p, w, interval=0.25)
    assert w.cancelled == [f"job-{second}"]  # the one that still ran, before anything else
    assert len(w.submissions) == 9
    assert all(run["usable"] for run in report["profiles"][0]["runs"])
    kept = journal(tmp_path)
    assert sorted(entry["state"] for entry in kept.values()) == ["settled"] * 9 + ["stopped"] * 2


class Profile(SimWorker):
    """A simulated worker that came up with a given number of threads."""

    def __init__(self, root, manifest, settings, threads: int) -> None:
        super().__init__(root, manifest, settings)
        self.threads = threads

    def environment(self):
        return {**super().environment(), "threads_per_trial": self.threads}


def test_r4_02_an_unfinished_job_of_a_later_profile_holds_back_the_first(tmp_path):
    m, _ = short_step()
    threads = m["execution"]["threads_per_trial"]
    p = calibrate.plan_of(m, [threads, threads + 1], 5)
    made: dict[int, Profile] = {}

    def workers(count):
        hang = [{"attempt": "cal.0", "kind": "cancel_ignored"}] if count != threads else []
        settings = {"duration_polls": 10**6 if hang else 0, "wall_seconds": 0.5, "faults": hang}
        made[count] = Profile(tmp_path / str(count), m, settings, count)
        return made[count]

    c = Clock()
    with pytest.raises(calibrate.CalibrationError, match="has not stopped"):
        calibrate.measure(m, p, workers, poll_seconds=30, sleep=c.sleep, clock=c)
    assert len(made[threads].submissions) == 9 and len(made[threads + 1].submissions) == 1
    # The second profile's first job still runs. A new call starts nothing, in either profile.
    made.clear()
    c = Clock()
    with pytest.raises(calibrate.CalibrationError, match="has not stopped"):
        calibrate.measure(m, p, workers, poll_seconds=30, sleep=c.sleep, clock=c)
    assert [len(w.submissions) for w in made.values()] == [0, 0]


# -- R4-03: a code that is not one is not a missing code ------------------------------------


@pytest.mark.parametrize("value", ["invalid code", "", False, 0, 1, [], {"a": 1}, "a" * 300])
@pytest.mark.parametrize("state", ["succeeded", "failed"])
def test_r4_03_a_job_with_something_else_for_a_code_is_not_a_sample(tmp_path, value, state):
    class Coded(SimWorker):
        def poll(self, job):
            return replace(super().poll(job), code=value, state=state, transient=False)

    m, p = short_step()
    said: list[str] = []
    c = Clock()
    rows = calibrate.measure(
        m,
        p,
        lambda _: Coded(tmp_path, m, {"duration_polls": 1, "wall_seconds": 0.5}),
        poll_seconds=0.25,
        sleep=c.sleep,
        clock=c,
        progress=said.append,
    )
    report = calibrate.summarize(m, p, rows, "sim", {}, CREATED)
    assert check_record(report) == []
    for row in report["profiles"][0]["runs"]:
        assert (row["state"], row["code"]) == ("failed", "infrastructure.tool_error")
        assert (row["usable"], row["report"], row["measurements"]) == (False, None, [])
    assert report["gating"][0]["log_gain"] is None
    assert not any("invalid code" in line or "aaaa" in line for line in said)


def test_r4_03_the_controls_no_code_and_a_real_code(tmp_path):
    class Coded(SimWorker):
        value = None

        def poll(self, job):
            return replace(super().poll(job), code=self.value)

    m, p = short_step()
    clean = measured(m, p, Coded(tmp_path / "clean", m, {"duration_polls": 1, "wall_seconds": 0.5}))
    assert all(run["usable"] and "code" not in run for run in clean["profiles"][0]["runs"])
    assert clean["gating"][0]["log_gain"] is not None
    Coded.value = "infrastructure.step_timeout"
    timed = measured(m, p, Coded(tmp_path / "timed", m, {"duration_polls": 1, "wall_seconds": 0.5}))
    for row in timed["profiles"][0]["runs"]:
        assert (row["usable"], row["code"]) == (False, "infrastructure.step_timeout")
    assert timed["gating"][0]["log_gain"] is None


@pytest.mark.parametrize("value", ["", False, 0, "invalid code", 1, []])
def test_r4_03_the_summary_counts_no_run_that_states_anything_for_a_code(record, value):
    report = summarize(record, raw(record, 4, PERIODS, run2={"code": value}))
    assert check_record(report, calibrate.SCHEMA) == []
    row = report["profiles"][0]["runs"][2]
    assert (row["usable"], row["measurements"]) == (False, [])
    assert row["code"] == "infrastructure.tool_error"
    assert report["gating"][0]["log_gain"] is None


def test_r4_03_a_lost_run_with_something_else_for_a_code_is_not_repeated_aloud(tmp_path):
    class Lost(SimWorker):
        def poll(self, job):
            return replace(super().poll(job), state="failed", transient=True, code=MARK + " x")

    m, p = short_step()
    said: list[str] = []
    c = Clock()
    calibrate.measure(
        m,
        p,
        lambda _: Lost(tmp_path, m, {"duration_polls": 1, "wall_seconds": 0.5}),
        poll_seconds=0.25,
        sleep=c.sleep,
        clock=c,
        progress=said.append,
    )
    assert said and not any(MARK in line for line in said)


# -- R4-04: a setup is compared as JSON ------------------------------------------------------


@pytest.mark.parametrize("fixture", ["gcd8", "gcd8-power"])
@pytest.mark.parametrize(
    ("value", "binds"), [(True, False), (1, True), (1.0, True), (0.95, False), ("1.0", False)]
)
def test_r4_04_a_boolean_is_not_the_number_it_equals_in_python(fixture, value, binds, monkeypatch):
    folder = ROOT / "benchmarks" / "evidence" / fixture
    m = json.loads((folder / "campaign.json").read_text())
    r = json.loads((folder / "calibration.json").read_text())
    # The recorded reports are of revision 6: compare them under their own contracts.
    monkeypatch.setattr(calibrate, "contract_identity", lambda: r["contracts"])
    setup = copy.deepcopy(r["fixture"]["setup"])
    assert setup["settings"]["min_activity_coverage"] == 1.0
    r["fixture"]["setup"]["settings"]["min_activity_coverage"] = value
    m["task"]["tolerance_report"] = digest(r)
    assert not check_record(m)
    problems = calibrate.binding_problems(m, r, "sipath", setup)
    expected = "the report was measured with another worker setup; differing: "
    assert problems == ([] if binds else [expected + "settings.min_activity_coverage"])


@pytest.mark.parametrize(
    ("stated", "found", "names"),
    [
        ({"a": {"b": True}}, {"a": {"b": 1}}, ["a.b"]),
        ({"a": {"b": False}}, {"a": {"b": 0}}, ["a.b"]),
        ({"a": None}, {}, ["a"]),
        ({"a": None}, {"a": False}, ["a"]),
        ({"a": [1, True]}, {"a": [1, 1]}, ["a"]),
        ({"a": [1, 2]}, {"a": [1.0, 2.0]}, []),
        ({"a": {"b": 1, "c": "x"}}, {"a": {"b": 1.0, "c": "x"}}, []),
        ({"a": {MARK: 1}}, {"a": {MARK: True}}, [f"a.{MARK}"]),
        (True, 1, ["setup"]),
    ],
)
def test_r4_04_what_differs_is_named_by_its_path_and_compared_as_json(stated, found, names):
    assert canonical.same_json(stated, found) is (names == [])
    if names:
        assert calibrate._differing(stated, found) == names


def test_r4_04_profiles_that_differ_only_in_a_type_were_not_measured_alike(record):
    one = {**raw(record, 4, PERIODS), "setup": {"settings": {"bar": 1.0}, "inputs": {}}}
    two = {**raw(record, 2, PERIODS), "setup": {"settings": {"bar": True}, "inputs": {}}}
    plan = calibrate.plan_of(record, [4, 2], 5)
    with pytest.raises(calibrate.CalibrationError, match="not measured with the same setup"):
        calibrate.summarize(record, plan, [one, two], "sipath", {}, CREATED)
    two["setup"]["settings"]["bar"] = 1
    report = calibrate.summarize(record, plan, [one, two], "sipath", {}, CREATED)
    assert check_record(report, calibrate.SCHEMA) == []


def as_true(report: dict) -> dict:
    changed = copy.deepcopy(report)
    assert changed["fixture"]["setup"]["settings"]["min_activity_coverage"] == 1.0
    changed["fixture"]["setup"]["settings"]["min_activity_coverage"] = True
    return changed


def test_r4_04_run_refuses_a_report_whose_setup_states_true_for_one(tmp_path, fake, capsys):
    scored, report, _ = calibrated(tmp_path, fake, capsys)
    changed = as_true(report)
    (tmp_path / "changed.json").write_text(json.dumps(changed))
    (tmp_path / "scored.json").write_text(json.dumps(bound(scored, changed)))
    made = len(fake.job_runs())
    assert main(run_command(tmp_path, "--calibration", str(tmp_path / "changed.json"))) == 3
    assert "differing: settings.min_activity_coverage" in capsys.readouterr().err
    assert not (tmp_path / "campaign").exists() and len(fake.job_runs()) == made


def test_r4_04_resume_refuses_a_worker_whose_setup_states_true_for_one(
    tmp_path, fake, capsys, monkeypatch
):
    _, _, path = calibrated(tmp_path, fake, capsys)
    assert main(run_command(tmp_path, "--calibration", path)) == 0
    root = tmp_path / "campaign"
    recorded, made = events(root), len(fake.job_runs())
    stated = calibrate.setup_of

    def with_true(worker):
        setup = copy.deepcopy(stated(worker))
        setup["settings"]["min_activity_coverage"] = True
        return setup

    monkeypatch.setattr(calibrate, "setup_of", with_true)
    capsys.readouterr()
    assert main(["resume", str(root)]) == 3
    assert "differing: settings.min_activity_coverage" in capsys.readouterr().err
    assert (events(root), len(fake.job_runs())) == (recorded, made)


# -- R4-05: what no process can be started with is refused before anything exists -----------


def unstartable(fake: Fake, tmp_path: Path) -> dict[str, dict]:
    plain = tmp_path / "plain.txt"
    plain.write_text("not a program")
    base = fake.settings()
    return {
        "a NUL in a word": {"server": [*base["server"], f"{MARK}\0"]},
        "a NUL in the program": {"server": [f"{MARK}\0", *base["server"][1:]]},
        "an empty program": {"server": ["", *base["server"][1:]]},
        "a directory as the program": {"server": [str(tmp_path), *base["server"][1:]]},
        "a file that cannot be run": {"server": [str(plain), *base["server"][1:]]},
        "an = in a name": {"env": {**base["env"], f"{MARK}=KEY": "x"}},
        "an empty name": {"env": {**base["env"], "": "x"}},
        "a NUL in a name": {"env": {**base["env"], f"{MARK}\0": "x"}},
        "a NUL in a value": {"env": {**base["env"], "K": f"{MARK}\0"}},
        "a NUL in the design": {"design": f"{MARK}\0"},
    }


CASES = [
    "a NUL in a word",
    "a NUL in the program",
    "an empty program",
    "a directory as the program",
    "a file that cannot be run",
    "an = in a name",
    "an empty name",
    "a NUL in a name",
    "a NUL in a value",
    "a NUL in the design",
]


def test_r4_05_the_cases_are_the_ones_listed(tmp_path, fake):
    assert sorted(unstartable(fake, tmp_path)) == sorted(CASES)


@pytest.mark.parametrize("case", CASES)
def test_r4_05_the_worker_refuses_what_no_process_can_be_started_with(tmp_path, record, fake, case):
    settings = {**fake.settings(), **unstartable(fake, tmp_path)[case]}
    refusal = cli._worker_fault("sipath", record, settings)
    assert refusal is not None and refusal[1] == 2, case
    assert MARK not in refusal[0]
    assert fake.calls() == []  # no server was started to find out


@pytest.mark.parametrize("case", CASES)
@pytest.mark.parametrize("command", ["run", "calibrate"])
def test_r4_05_the_commands_refuse_it_and_create_nothing(tmp_path, fake, capsys, command, case):
    scored = files(tmp_path, fake)
    (tmp_path / "scored.json").write_text(json.dumps(scored))
    settings = {**fake.settings(), **unstartable(fake, tmp_path)[case]}
    (tmp_path / "worker.json").write_text(json.dumps(settings))
    asked = len(fake.calls())
    capsys.readouterr()
    argv = run_command(tmp_path) if command == "run" else calibrate_command(tmp_path)
    assert main(argv) == 2
    said = capsys.readouterr()
    assert MARK not in said.out + said.err and "Traceback" not in said.err
    assert not (tmp_path / "campaign").exists() and not (tmp_path / "cal").exists()
    assert len(fake.calls()) == asked


@pytest.mark.parametrize(
    "case", ["a NUL in a word", "an = in a name", "a directory as the program"]
)
def test_r4_05_resume_refuses_saved_settings_of_that_kind_and_changes_nothing(
    tmp_path, fake, capsys, case
):
    scored = files(tmp_path, fake)
    (tmp_path / "scored.json").write_text(json.dumps(scored))
    assert main(run_command(tmp_path)) == 0
    root = tmp_path / "campaign"
    good = (root / "run.json").read_text()
    saved = json.loads(good)
    saved["worker"]["config"].update(unstartable(fake, tmp_path)[case])
    (root / "run.json").write_text(json.dumps(saved))
    recorded, calls = events(root), len(fake.calls())
    capsys.readouterr()
    for _ in range(2):
        assert main(["resume", str(root)]) == 2
        said = capsys.readouterr()
        assert MARK not in said.out + said.err
        assert (events(root), len(fake.calls())) == (recorded, calls)
    (root / "run.json").write_text(good)
    assert main(["resume", str(root)]) == 0


def test_r4_05_a_server_that_starts_and_fails_is_a_failure_of_the_run(tmp_path, fake, capsys):
    scored = files(tmp_path, fake)
    (tmp_path / "scored.json").write_text(json.dumps(scored))
    good = fake.settings()
    failing = {**good, "server": [sys.executable, "-c", "raise SystemExit(3)"]}
    (tmp_path / "worker.json").write_text(json.dumps(failing))
    status = main(run_command(tmp_path))
    root = tmp_path / "campaign"
    assert status not in (0, 2) and root.exists()  # started, and it can be resumed
    saved = json.loads((root / "run.json").read_text())
    saved["worker"]["config"]["server"] = good["server"]
    (root / "run.json").write_text(json.dumps(saved))
    capsys.readouterr()
    assert main(["resume", str(root)]) == 0


# -- R4-06: the probe's refusals repeat no design or step name ------------------------------


@pytest.mark.parametrize("member", ["design", "through"])
def test_r4_06_the_probe_names_the_setting_and_not_what_it_holds(tmp_path, fake, capsys, member):
    scored = files(tmp_path, fake)
    (tmp_path / "scored.json").write_text(json.dumps(scored))
    good = fake.settings()
    (tmp_path / "worker.json").write_text(json.dumps({**good, member: MARK}))
    capsys.readouterr()

    def said_by(argv) -> tuple[int, str]:
        status = main(argv)
        said = capsys.readouterr()
        return status, said.out + said.err

    status, said = said_by(calibrate_command(tmp_path))
    assert status != 0 and MARK not in said and f"'{member}'" in said
    status, said = said_by(run_command(tmp_path))
    root = tmp_path / "campaign"
    assert status != 0 and MARK not in said and f"'{member}'" in said
    assert root.exists()  # told by the probe, so the campaign is there to be resumed
    recorded = events(root)
    status, said = said_by(["resume", str(root)])
    assert status != 0 and MARK not in said and f"'{member}'" in said
    # With the setting put right the same campaign runs to its end.
    saved = json.loads((root / "run.json").read_text())
    assert saved["worker"]["config"][member] == MARK
    saved["worker"]["config"][member] = good.get(member)
    if saved["worker"]["config"][member] is None:
        del saved["worker"]["config"][member]
    (root / "run.json").write_text(json.dumps(saved))
    status, said = said_by(["resume", str(root)])
    assert status == 0 and events(root) > recorded


def test_r4_06_a_setting_changed_after_the_start_is_not_repeated_on_resume(
    tmp_path, fake, capsys, monkeypatch
):
    scored = files(tmp_path, fake)
    (tmp_path / "scored.json").write_text(json.dumps(scored))
    with monkeypatch.context() as patched:
        # The controller ends right after the campaign is frozen.
        patched.setattr(cli, "_execute", lambda root, store, *_: (store.close(), 130)[1])
        assert main(run_command(tmp_path)) == 130
    root = tmp_path / "campaign"
    assert events(root) == 1
    good = (root / "run.json").read_text()
    for member in ("design", "through"):
        saved = json.loads(good)
        saved["worker"]["config"][member] = MARK
        (root / "run.json").write_text(json.dumps(saved))
        capsys.readouterr()
        assert main(["resume", str(root)]) != 0
        said = capsys.readouterr()
        assert MARK not in said.out + said.err and f"'{member}'" in said.err
    (root / "run.json").write_text(good)
    assert main(["resume", str(root)]) == 0


@pytest.mark.parametrize("told", [True, "1", 1.5, None, [1]])
def test_r4_04_a_run_whose_seed_was_told_as_something_else_is_not_a_sample(record, told):
    first = raw(record, 4, PERIODS)["runs"][0]
    assert first["seed"] == 1
    report = summarize(record, raw(record, 4, PERIODS, run0={"applied_seed": told}))
    assert check_record(report, calibrate.SCHEMA) == []
    row = report["profiles"][0]["runs"][0]
    assert (row["usable"], row["applied_seed"], row["measurements"]) == (False, None, [])
    assert report["gating"][0]["log_gain"] is None


def test_r4_04_a_seed_told_in_another_spelling_of_the_number_is_that_seed(record):
    report = summarize(record, raw(record, 4, PERIODS, run0={"applied_seed": 1.0}))
    assert check_record(report, calibrate.SCHEMA) == []
    row = report["profiles"][0]["runs"][0]
    assert (row["usable"], row["applied_seed"]) == (True, 1)


def test_r4_04_a_thread_count_told_as_true_is_not_recorded_as_one(record):
    report = summarize(record, raw(record, 4, PERIODS, run0={"threads": True}))
    assert report["profiles"][0]["runs"][0]["threads"] is None
