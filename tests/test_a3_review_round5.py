# SPDX-License-Identifier: Apache-2.0
"""Regression tests for the fifth review of PR A3, one section per finding.

Each section starts from the reviewer's reproduction and then pins down the
rule that was missing. A test whose name says ``control`` passes on the
reviewed commit too, as do the cases of a parametrised test that the
reviewed commit already refused.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import textwrap
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from conftest import ROOT
from pilot.canonical import digest
from pilot.cli import campaign as cli
from pilot.cli.main import main
from pilot.evaluation import calibrate
from pilot.workers.base import JobSpec
from pilot.workers.sim import SimWorker
from test_a3_review_findings import Clock, Counting
from test_a3_review_round3 import Racing, measured, short_step
from test_a3_review_round4 import SLOW, Profile, Unstoppable, jobs_of, journal, late, states

QUICK = {"duration_polls": 1, "wall_seconds": 0.5}
SPEC = "sha256:" + "ab" * 32
OTHER = "sha256:" + "cd" * 32
LEASE = "cal-0123456789ab-t4-s1-r0"


def tree(folder: Path) -> dict[str, bytes]:
    """Every file under a directory with its bytes."""
    return {
        str(path.relative_to(folder)): path.read_bytes()
        for path in sorted(folder.rglob("*"))
        if path.is_file()
    }


def reserved(folder: Path):
    return calibrate.reserved(folder)  # looked up late: the reviewed commit has none


# -- R5-01: one calibration at a time works in a directory ------------------------------------

HOLDER = """
import os, sys, time
from pathlib import Path
from pilot.cli.main import main
from pilot.workers.sim import SimWorker

mode, marker, argv = sys.argv[1], Path(sys.argv[2]), sys.argv[3:]
real = SimWorker.submit

def submit(self, lease, spec):
    handle = real(self, lease, spec)
    print(handle.job, flush=True)
    if mode == "exit":
        os._exit(72)
    marker.write_text(handle.job)
    time.sleep(300)
    return handle

SimWorker.submit = submit
sys.exit(main(argv))
"""


def files(folder: Path) -> list[str]:
    """A manifest and settings in a directory, and the command that calibrates there."""
    m, _ = short_step()
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "m.json").write_text(json.dumps(m))
    (folder / "w.json").write_text(json.dumps(QUICK))
    return [
        "calibrate",
        str(folder / "m.json"),
        "--dir",
        str(folder / "cal"),
        "--worker",
        "sim",
        "--worker-config",
        str(folder / "w.json"),
        "--poll-interval",
        ".01",
    ]


def other_process(tmp_path: Path, mode: str, command: list[str]) -> subprocess.Popen:
    """The same command in a process of its own. It ends, or waits, right after its first job."""
    script = tmp_path / "holder.py"
    script.write_text(textwrap.dedent(HOLDER))
    path = os.pathsep.join([str(ROOT / "src"), str(ROOT / "tests")])
    return subprocess.Popen(
        [sys.executable, str(script), mode, str(tmp_path / "marker"), *command],
        env={**os.environ, "PYTHONPATH": path},
        cwd=ROOT,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


def report_of(folder: Path) -> dict:
    return json.loads((folder / "cal" / "calibration.json").read_text())


def first_job(folder: Path) -> str:
    return report_of(folder)["profiles"][0]["runs"][0]["job"]


def test_r5_01_a_command_started_while_another_is_at_work_is_refused(tmp_path, capsys, monkeypatch):
    """The reviewer's interleaving: a second process runs the same command
    after this one has found the first lease empty and before it starts the job."""
    command = files(tmp_path)
    second: dict = {}
    lookup = SimWorker.lookup
    seen: list[str] = []

    def pause(self, lease):
        answer = lookup(self, lease)
        if lease.endswith("-s1-r0"):
            seen.append(lease)
            if len(seen) == 2 and answer is None and not second:
                before = tree(tmp_path / "cal")
                ended = other_process(tmp_path, "exit", command)
                out, err = ended.communicate(timeout=60)
                second.update(code=ended.returncode, out=out, err=err)
                second["untouched"] = tree(tmp_path / "cal") == before
        return answer

    monkeypatch.setattr(SimWorker, "lookup", pause)
    assert main(command) == 0
    assert second["code"] == 4, second  # it stopped; it did not start a job and exit with 72
    assert "another calibration is at work" in second["err"]
    assert second["out"] == "" and second["untouched"]
    # Every run of the report is one this command started and watched.
    report = report_of(tmp_path)
    assert all(run["usable"] for run in report["profiles"][0]["runs"])
    (folder,) = (tmp_path / "cal").glob("threads-*")
    assert states(folder) == ["settled"] * 9
    assert report["gating"][0]["log_gain"] is not None
    # A later command makes nothing and reports the same runs.
    capsys.readouterr()
    monkeypatch.setattr(SimWorker, "lookup", lookup)
    jobs = jobs_of(report)
    assert main(command) == 0 and jobs_of(report_of(tmp_path)) == jobs


def test_r5_01_control_the_sequential_recovery_is_as_it_was(tmp_path, capsys):
    """The other order: the process that ends after its first job ran alone.
    Its job is excluded and the run is made anew. (Passes on the reviewed commit.)"""
    command = files(tmp_path)
    ended = other_process(tmp_path, "exit", command)
    out, _ = ended.communicate(timeout=60)
    assert ended.returncode == 72
    orphan = out.splitlines()[-1]
    assert main(command) == 0
    assert first_job(tmp_path) == orphan + "-a1"
    assert main(command) == 0 and first_job(tmp_path) == orphan + "-a1"


def test_r5_01_two_commands_at_once_and_a_command_after_one_that_died(tmp_path, capsys):
    command = files(tmp_path)
    elsewhere = files(tmp_path / "elsewhere")
    holder = other_process(tmp_path, "wait", command)
    marker = tmp_path / "marker"
    try:
        deadline = time.monotonic() + 60
        while not marker.exists() and time.monotonic() < deadline:
            assert holder.poll() is None, holder.stderr.read()
            time.sleep(0.05)
        held = marker.read_text()
        before = tree(tmp_path / "cal")
        # A second command on the directory stops, says why, and changes nothing there.
        assert main(command) == 4
        said = capsys.readouterr().err
        assert "another calibration is at work" in said and "again" in said
        assert tree(tmp_path / "cal") == before
        # Asked again, the same.
        assert main(command) == 4 and tree(tmp_path / "cal") == before
        # Another directory is not held by it.
        assert main(elsewhere) == 0
    finally:
        holder.send_signal(signal.SIGKILL)
        holder.wait(timeout=30)
    # The process died holding the directory. Nothing has to be cleared: the
    # next command goes on, and the dead one's job is not a sample.
    capsys.readouterr()
    assert main(command) == 0
    report = report_of(tmp_path)
    assert held not in jobs_of(report) and first_job(tmp_path) == held + "-a1"
    (folder,) = (tmp_path / "cal").glob("threads-*")
    assert journal(folder)[held.removeprefix("job-")]["state"] == "stopped"


def test_r5_01_the_directory_is_held_until_the_report_is_written(tmp_path, capsys, monkeypatch):
    command = files(tmp_path)
    write = cli._write_whole
    during: list[int] = []

    def writing(path, text):
        during.append(main(command))  # a second command, at the moment the report is written
        return write(path, text)

    monkeypatch.setattr(cli, "_write_whole", writing)
    assert main(command) == 0
    assert during == [4]


class Blocking(SimWorker):
    """The first job's submission waits until it is released."""

    def __init__(self, *arguments, started, release) -> None:
        super().__init__(*arguments)
        self.started, self.release = started, release

    def submit(self, lease, spec):
        handle = super().submit(lease, spec)
        if len(self.submissions) == 1:
            self.started.set()
            self.release.wait(60)
        return handle


class Recording(SimWorker):
    """Every call that reaches the worker."""

    def __init__(self, *arguments) -> None:
        super().__init__(*arguments)
        self.calls: list[str] = []

    def lookup(self, lease):
        self.calls.append("lookup")
        return super().lookup(lease)

    def submit(self, lease, spec):
        self.calls.append("submit")
        return super().submit(lease, spec)

    def poll(self, job):
        self.calls.append("poll")
        return super().poll(job)

    def cancel(self, job):
        self.calls.append("cancel")
        return super().cancel(job)


def test_r5_01_two_threads_of_one_process_exclude_each_other(tmp_path):
    m, p = short_step()
    started, release = threading.Event(), threading.Event()
    result: dict = {}

    def first():
        try:
            worker = Blocking(tmp_path, m, QUICK, started=started, release=release)
            result["report"] = measured(m, p, worker, interval=0.25)
        except BaseException as exc:
            result["error"] = exc

    thread = threading.Thread(target=first)
    thread.start()
    try:
        assert started.wait(60)
        before = tree(tmp_path)
        second = Recording(tmp_path, m, QUICK)
        with pytest.raises(calibrate.CalibrationError, match="another calibration is at work"):
            measured(m, p, second, interval=0.25)
        assert second.calls == [] and tree(tmp_path) == before
    finally:
        release.set()
        thread.join(120)
    assert "error" not in result, result
    assert all(run["usable"] for run in result["report"]["profiles"][0]["runs"])
    # Once the first has returned, the directory is free again.
    third = Recording(tmp_path, m, QUICK)
    assert jobs_of(measured(m, p, third, interval=0.25)) == jobs_of(result["report"])
    assert "submit" not in third.calls


def test_r5_01_a_call_inside_another_is_refused_and_an_excluded_job_stays_excluded(tmp_path):
    """The interleaving with ``Racing``: while one call stops an overdue job,
    a second call on the same directory gets nothing to work with."""
    m, p = short_step()
    inner: dict = {}

    class Interleaved(Racing):
        def cancel(self, job):
            if not inner:
                other = Recording(tmp_path, m, SLOW)
                try:
                    inner["report"] = measured(m, p, other, interval=0.25)
                except calibrate.CalibrationError as exc:
                    inner["refused"] = str(exc)
                inner["calls"] = list(other.calls)
            return super().cancel(job)

    w = Interleaved(tmp_path, m, SLOW)
    late(m, p, w)
    overdue = w.submissions[0]
    assert "another calibration is at work" in inner.get("refused", ""), inner
    assert inner["calls"] == []
    assert journal(tmp_path)[overdue]["state"] == "excluded"
    again = Racing(tmp_path, m, SLOW)
    assert f"job-{overdue}" not in jobs_of(measured(m, p, again, interval=0.25))


def test_r5_01_a_directory_is_reserved_once_and_freed_however_the_holder_ends(tmp_path):
    with reserved(tmp_path):
        assert os.listdir(tmp_path) == []  # no file is made for it
        busy = pytest.raises(calibrate.CalibrationError, match="another calibration is at work")
        with busy, reserved(tmp_path):
            pass
        with reserved(tmp_path / "beside"):  # a directory beside or below is another one
            pass
    with reserved(tmp_path):
        pass
    with pytest.raises(RuntimeError), reserved(tmp_path):
        raise RuntimeError("the holder failed")
    with reserved(tmp_path):
        pass


def test_r5_01_a_process_the_holder_started_does_not_keep_the_directory(tmp_path):
    with reserved(tmp_path):
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
    try:
        with reserved(tmp_path):  # the child lives on, and holds nothing
            assert child.poll() is None
    finally:
        child.kill()
        child.wait(30)


def test_r5_01_a_directory_that_cannot_be_reserved_starts_nothing(tmp_path):
    (tmp_path / "file").write_text("not a directory")
    m, p = short_step()
    refused = pytest.raises(calibrate.CalibrationError, match="cannot be reserved")
    with refused, reserved(tmp_path / "file" / "below"):
        pass
    w = Recording(tmp_path / "w", m, QUICK)
    w.root = tmp_path / "file" / "below"
    with pytest.raises(calibrate.CalibrationError, match="cannot be reserved"):
        measured(m, p, w)
    assert w.calls == []


def test_r5_01_profiles_in_one_directory_share_its_journal(tmp_path):
    m, _ = short_step()
    threads = m["execution"]["threads_per_trial"]
    p = calibrate.plan_of(m, [threads, threads + 1], 5)
    c = Clock()
    rows = calibrate.measure(
        m, p, lambda count: Profile(tmp_path, m, QUICK, count), poll_seconds=0.25, clock=c,
        sleep=c.sleep,
    )  # fmt: skip
    assert [len(row["runs"]) for row in rows] == [9, 9]
    assert states(tmp_path) == ["settled"] * 18  # neither profile's leases were written over


def entry(state: str, spec: str = SPEC) -> dict:
    return {"state": state, "spec": spec}


def leases_of(folder: Path, content: dict | None = None):
    if content is not None:
        (folder / calibrate.LEASES_FILE).write_text(json.dumps(content))
    return calibrate._Leases(SimpleNamespace(root=folder))


@pytest.mark.parametrize(
    ("held", "wanted"),
    [
        ("excluded", "settled"),
        ("excluded", "open"),
        ("stopped", "settled"),
        ("stopped", "open"),
        ("stopped", "excluded"),
        ("settled", "open"),
        ("settled", "settled"),
        ("open", "open"),
        ("open", "stopped"),
        ("settled", "stopped"),
        (None, "settled"),
        (None, "stopped"),
    ],
)
def test_r5_01_the_journal_takes_no_state_a_lease_cannot_reach(tmp_path, held, wanted):
    kept = leases_of(tmp_path, {LEASE: entry(held)} if held else {})
    before = tree(tmp_path)
    assert kept.mark(LEASE, wanted, SPEC) is not None
    assert kept.state(LEASE) == held and tree(tmp_path) == before


def test_r5_01_a_lease_is_settled_only_by_the_call_that_opened_it(tmp_path):
    first = leases_of(tmp_path)
    assert first.mark(LEASE, "open", SPEC) is None
    later = leases_of(tmp_path)  # another call finds it open
    assert later.mark(LEASE, "settled", SPEC) is not None
    assert states(tmp_path) == ["open"]
    assert first.mark(LEASE, "settled", OTHER) is not None  # nor for another specification
    assert first.mark(LEASE, "settled", SPEC) is None
    assert states(tmp_path) == ["settled"]


def test_r5_01_control_the_states_a_lease_goes_through(tmp_path):
    kept = leases_of(tmp_path)
    for state in ("open", "excluded", "excluded", "stopped", "stopped"):
        assert kept.mark(LEASE, state, SPEC) is None
    assert states(tmp_path) == ["stopped"]
    other = LEASE + "-a1"
    for state in ("open", "settled", "excluded", "stopped"):
        assert kept.mark(other, state, SPEC) is None
    assert states(tmp_path) == ["stopped", "stopped"]


class Meddled(SimWorker):
    """Something else rewrites the journal while the second job is being started."""

    def submit(self, lease, spec):
        if len(self.submissions) == 1:
            path = Path(self.root) / calibrate.LEASES_FILE
            kept = json.loads(path.read_text())
            kept[self.submissions[0]]["state"] = "excluded"
            path.write_text(json.dumps(kept))
        return super().submit(lease, spec)


def test_r5_01_a_journal_changed_under_a_call_ends_it(tmp_path):
    m, p = short_step()
    w = Meddled(tmp_path, m, QUICK)
    with pytest.raises(calibrate.CalibrationError, match="changed by something else"):
        measured(m, p, w, interval=0.25)
    assert len(w.submissions) == 2  # the one in flight, and nothing after it
    assert states(tmp_path) == ["excluded", "open"]  # as the other writer left it
    # A later call takes the file as it is: neither job is a sample.
    again = Counting(tmp_path, m, QUICK)
    report = measured(m, p, again, interval=0.25)
    assert len(again.submissions) == 9
    assert jobs_of(report).isdisjoint({f"job-{lease}" for lease in w.submissions})


class Planted(SimWorker):
    """A job appears under the first lease between the look that found it
    empty and the start: started by something that does not hold the directory."""

    def __init__(self, *arguments, spec: JobSpec) -> None:
        super().__init__(*arguments)
        self.spec, self.looks, self.planted = spec, 0, None

    def lookup(self, lease):
        answer = super().lookup(lease)
        if lease.endswith("-s1-r0"):
            self.looks += 1
            if self.looks == 2 and answer is None:
                self.planted = SimWorker.submit(self, lease, self.spec).job
                self.submissions.clear()
        return answer


def test_r5_01_a_job_this_call_did_not_start_is_not_timed_or_settled(tmp_path):
    m, p = short_step()
    spec = JobSpec(m["campaign"], digest(m), "cal.0", "baseline", None, {}, 1)
    w = Planted(tmp_path, m, QUICK, spec=spec)
    report = measured(m, p, w, interval=0.25)
    assert w.planted is not None and w.planted not in jobs_of(report)
    lease = w.planted.removeprefix("job-")
    assert journal(tmp_path)[lease]["state"] == "stopped"
    assert report["profiles"][0]["runs"][0]["job"] == w.planted + "-a1"
    assert len(w.submissions) == 9 and all(r["usable"] for r in report["profiles"][0]["runs"])


# -- R5-02: every lease a run may use is looked at before anything is started ----------------


class BeforeSubmit(Racing):
    def submit(self, lease, spec):
        raise SystemExit()


class DuringStop(Racing):
    def cancel(self, job):
        raise SystemExit()


def behind_a_gap(folder: Path) -> tuple[dict, dict, str]:
    """A call ends before its first submission, the next one inside the stop of
    its own first job. That job runs on under ``-a1``, behind an unused lease."""
    m, p = short_step()
    w: Racing = BeforeSubmit(folder, m, SLOW)
    with pytest.raises(SystemExit):
        measured(m, p, w)
    w = DuringStop(folder, m, SLOW)
    with pytest.raises(SystemExit):
        measured(m, p, w)
    lease = w.submissions[0]
    assert lease.endswith("-a1") and w.lookup(lease).state == "running"
    return m, p, lease


@pytest.mark.parametrize("keep", [True, False], ids=["journal", "no-journal"])
def test_r5_02_a_job_behind_a_gap_holds_everything_back(tmp_path, keep):
    m, p, lease = behind_a_gap(tmp_path)
    if not keep:
        (tmp_path / calibrate.LEASES_FILE).unlink()
    for _ in range(2):
        new = Unstoppable(tmp_path, m, SLOW, stuck=lease)
        with pytest.raises(calibrate.CalibrationError, match="has not stopped"):
            measured(m, p, new, interval=0.25)
        assert new.submissions == [] and new.beside == []
        assert new.lookup(lease).state == "running"


def test_r5_02_once_that_job_has_stopped_the_calibration_goes_on(tmp_path):
    m, p, lease = behind_a_gap(tmp_path)
    (tmp_path / calibrate.LEASES_FILE).unlink()
    w = Counting(tmp_path, m, {"duration_polls": 0, "wall_seconds": 0.5})
    report = measured(m, p, w, interval=0.25)
    assert w.cancelled == [f"job-{lease}"]  # asked to stop before anything was started
    assert len(w.submissions) == 9 and lease not in w.submissions
    assert f"job-{lease}" not in jobs_of(report)
    assert all(run["usable"] for run in report["profiles"][0]["runs"])
    assert journal(tmp_path)[lease]["state"] == "stopped"


@pytest.mark.parametrize("position", [1, 2, 5, 63])
def test_r5_02_a_job_anywhere_in_a_runs_leases_is_found(tmp_path, position):
    m, p = short_step()
    first = Racing(tmp_path, m, QUICK)
    measured(m, p, first, interval=0.25)
    (tmp_path / calibrate.LEASES_FILE).unlink()
    for path in tmp_path.glob("*.json"):
        path.unlink()  # the directory holds no job and no journal
    base = first.submissions[0]
    lease = f"{base}-a{position}"
    spec = JobSpec(m["campaign"], digest(m), "cal.0", "baseline", None, {}, 1)
    assert base.endswith("-s1-r0")
    SimWorker(tmp_path, m, SLOW).submit(lease, spec)  # a job nobody records, behind a gap
    stuck = Unstoppable(tmp_path, m, SLOW, stuck=lease)
    with pytest.raises(calibrate.CalibrationError, match="has not stopped"):
        measured(m, p, stuck, interval=0.25)
    assert stuck.submissions == []
    w = Counting(tmp_path, m, QUICK)
    report = measured(m, p, w, interval=0.25)
    assert w.cancelled == [f"job-{lease}"] and f"job-{lease}" not in jobs_of(report)
    assert len(w.submissions) == 9 and all(r["usable"] for r in report["profiles"][0]["runs"])


def test_r5_02_with_no_journal_a_job_of_a_later_profile_holds_back_the_first(tmp_path):
    """``test_r4_02_an_unfinished_job_of_a_later_profile_holds_back_the_first``
    with both journals removed before the restart."""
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
    for kept in tmp_path.glob(f"*/{calibrate.LEASES_FILE}"):
        kept.unlink()
    for _ in range(2):
        made.clear()
        c = Clock()
        with pytest.raises(calibrate.CalibrationError, match="has not stopped"):
            calibrate.measure(m, p, workers, poll_seconds=30, sleep=c.sleep, clock=c)
        assert [len(w.submissions) for w in made.values()] == [0, 0]


# -- R5-03: a settled lease is a sample of the specification it was recorded with ------------


def twice(folder: Path, change) -> tuple[dict, Racing, dict | None, str | None]:
    """One whole calibration, a change to its journal, and a second call."""
    m, p = short_step()
    w = Racing(folder, m, SLOW)
    first = measured(m, p, w, interval=0.25)
    path = folder / calibrate.LEASES_FILE
    entries = json.loads(path.read_text())
    change(entries, w.submissions)
    path.write_text(json.dumps(entries))
    new = Racing(folder, m, SLOW)
    try:
        return first, new, measured(m, p, new, interval=0.25), None
    except calibrate.CalibrationError as exc:
        return first, new, None, str(exc)


def first_of(report: dict) -> str:
    return report["profiles"][0]["runs"][0]["job"]


def test_r5_03_control_a_matching_journal_is_reused_without_a_job(tmp_path):
    first, new, again, _ = twice(tmp_path, lambda entries, made: None)
    assert new.submissions == [] and first_of(again) == first_of(first)
    assert again["gating"] == first["gating"]


def test_r5_03_control_a_lease_that_is_not_recorded_is_made_again(tmp_path):
    def missing(entries, made):
        del entries[made[0]]

    first, new, again, _ = twice(tmp_path, missing)
    assert len(new.submissions) == 1 and first_of(again) != first_of(first)


def test_r5_03_a_lease_settled_for_another_specification_is_not_a_sample(tmp_path):
    def different(entries, made):
        assert entries[made[0]]["spec"] != entries[made[1]]["spec"]
        entries[made[0]]["spec"] = entries[made[1]]["spec"]

    first, new, again, _ = twice(tmp_path, different)
    assert len(new.submissions) == 1 and first_of(again) == first_of(first) + "-a1"
    kept = journal(tmp_path)
    old = first_of(first).removeprefix("job-")
    assert kept[old]["state"] == "stopped" and kept[old + "-a1"]["state"] == "settled"
    assert all(run["usable"] for run in again["profiles"][0]["runs"])


def member(name: str, value):
    def change(entries, made):
        entries[made[0]][name] = value

    return change


def renamed(name):
    def change(entries, made):
        entries[name] = entries.pop(made[0])

    return change


MALFORMED = {
    "empty-spec": member("spec", ""),
    "spec-not-a-digest": member("spec", "sha256:xyz"),
    "spec-short": member("spec", "sha256:" + "ab" * 31),
    "spec-uppercase": member("spec", "sha256:" + "AB" * 32),
    "spec-another-algorithm": member("spec", "md5:" + "ab" * 32),
    "spec-number": member("spec", 1),
    "spec-null": member("spec", None),
    "state-unknown": member("state", "done"),
    "state-true": member("state", True),
    "state-list": member("state", ["settled"]),
    "member-more": member("job", "job-1"),
    "lease-not-one": renamed("lease-1"),
    "lease-empty": renamed(""),
    "lease-path": renamed("../cal-0123456789ab-t4-s1-r0"),
    "lease-spaces": renamed("cal-0123456789ab-t4-s1-r0 "),
    "lease-no-tag": renamed("cal-t4-s1-r0"),
    "lease-long": renamed("cal-0123456789ab-t4-s1-r0-a" + "1" * 200),
}


@pytest.mark.parametrize("case", sorted(MALFORMED))
def test_r5_03_a_journal_that_is_not_one_starts_nothing(tmp_path, case):
    _, new, again, refused = twice(tmp_path, MALFORMED[case])
    assert again is None and "cannot be read" in refused
    assert new.submissions == []
    # Nothing was changed by the refusal, and it is refused again.
    before = tree(tmp_path)
    m, p = short_step()
    other = Racing(tmp_path, m, SLOW)
    with pytest.raises(calibrate.CalibrationError, match="cannot be read"):
        measured(m, p, other, interval=0.25)
    assert other.submissions == [] and tree(tmp_path) == before


def test_r5_03_a_settled_lease_whose_job_is_gone_is_not_used_for_another(tmp_path):
    m, p = short_step()
    w = Racing(tmp_path, m, SLOW)
    first = measured(m, p, w, interval=0.25)
    lease = w.submissions[0]
    w._path(lease).unlink()  # the worker no longer holds the job the journal records
    new = Racing(tmp_path, m, SLOW)
    again = measured(m, p, new, interval=0.25)
    assert new.submissions == [lease + "-a1"]
    assert first_of(again) == first_of(first) + "-a1"
    assert journal(tmp_path)[lease]["state"] == "stopped"


def test_r5_03_control_a_job_of_another_specification_is_quarantined(tmp_path):
    """What the worker answers is held to the scheduled specification as before."""
    m, p = short_step()
    w = Racing(tmp_path, m, SLOW)
    measured(m, p, w, interval=0.25)
    lease = w.submissions[0]
    path = w._path(lease)
    job = json.loads(path.read_text())
    job["spec"] = OTHER
    path.write_text(json.dumps(job))
    new = Racing(tmp_path, m, SLOW)
    again = measured(m, p, new, interval=0.25)
    row = again["profiles"][0]["runs"][0]
    assert (row["state"], row["usable"]) == ("quarantined", False) and new.submissions == []


# -- R5-04: the description of ``measure`` says what it does ----------------------------------


def test_r5_04_the_description_states_the_rule_for_an_interrupted_run():
    told = " ".join(calibrate.measure.__doc__.split())
    assert "timed from the moment it was found" not in told
    assert "never adopted" in told
    assert "``STOP_SECONDS`` for every job that earlier calls left unfinished" in told
