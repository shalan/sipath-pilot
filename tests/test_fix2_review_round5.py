# SPDX-License-Identifier: Apache-2.0
"""Regression tests for the fifth review of PR 41.

R5-01  ``read`` made a file name from the lease of every file in the
       worker's directory before it looked whose file it was. A file that
       named a lease with an unpaired surrogate has no such name, so one
       stray file made every read of a report raise ``UnicodeEncodeError``,
       and a campaign whose policy reads a report could not be resumed.
R5-02  The comparison of a saved outcome with the one its fault gives
       followed a value with the interpreter's own stack. A failure code
       nested a few hundred levels deep raised ``RecursionError`` from every
       call of the worker and from every resume.

Both were for files no worker writes, and both broke the one thing the
worker promises of such a file: that no call raises for what it finds saved.
The last part holds that against a fixed list of hostile files, at every
call, through two workers and through an interrupted resume.
"""

from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

from conftest import ROOT
from pilot.controller.store import CampaignStore
from pilot.workers import sim as simulated
from pilot.workers.base import JobStatus, LeaseConflict, WorkerError
from pilot.workers.sim import SimWorker
from support.harness import manifest
from test_engine_review_findings import READ, STOP, campaign, interrupted, sim
from test_fix2_review_round4 import (
    ATTEMPT,
    JOB,
    SPEC,
    TOOL_FAILURE,
    one_tool_failure,
    resumed,
    saved_job,
    started,
)
from test_post_merge_findings import dispatched, ended, in_flight_on_disk, main, on_disk

DOCS = ROOT / "docs"
TARGET = f"{ATTEMPT}/sta/setup"
NO_REPORT = f"no report {TARGET} for {ATTEMPT}"
UNREAD = "the job saved for this lease cannot be read"
REPORT = f"simulated report {TARGET} for {ATTEMPT}\n"


def guide() -> str:
    return " ".join((DOCS / "engine.md").read_text(encoding="utf-8").split())


def objects(depth: int) -> str:
    """JSON text of ``1`` inside ``depth`` objects. ``json.dumps`` gives up on deep ones."""
    return '{"x":' * depth + "1" + "}" * depth


def beside(path: Path) -> list[str]:
    """What the worker's directory holds apart from the file at ``path``."""
    return sorted(other.name for other in path.parent.iterdir() if other != path)


def calls_of(worker: SimWorker) -> tuple:
    return (
        lambda: worker.lookup("lease-1"),
        lambda: worker.submit("lease-1", SPEC),
        lambda: worker.poll(JOB),
        lambda: worker.cancel(JOB),
        lambda: worker.read(ATTEMPT, TARGET),
        lambda: worker.poll(JOB),
        lambda: worker.lookup("lease-1"),
    )


SUBMITS, READS = 1, 4
"""Where ``submit`` and ``read`` stand among ``calls_of``."""


def asked(tmp_path, settings: dict) -> list:
    """What every call of the worker gives, from one new worker and then from another.

    An answer, or the ``WorkerError`` a call raised. Nothing else a call
    raises is caught here, so it fails the test that asked.
    """
    given: list = []
    for _worker in range(2):
        worker = SimWorker(tmp_path / "worker", manifest(), settings)
        for call in calls_of(worker):
            try:
                given.append(call())
            except WorkerError as error:
                given.append(error)
        assert worker.submissions == [], "no job is started in place of the one that is saved"
    return given


def the_defined_answer(given: list) -> str:
    """Hold ``given`` to the two answers there are for a file that is not the job's own.

    Either the file names the job and is not usable evidence of it: then
    every call answers with the one tool failure. Or it names no job: then
    the worker says that it cannot read what is saved for the lease. No
    report is read in either case, and no message repeats what the file
    holds. Which of the two it was.

    One call has an answer of its own, as it always had: ``submit`` under a
    lease whose file states another specification is a conflict, which
    names the lease that was asked for.
    """
    size = len(given) // 2
    reads = [answer for place, answer in enumerate(given) if place % size == READS]
    others = [answer for place, answer in enumerate(given) if place % size != READS]
    conflicts = [answer for answer in others if isinstance(answer, LeaseConflict)]
    if conflicts:
        assert conflicts == given[SUBMITS::size], "from submit, and from both workers"
        assert {str(conflict) for conflict in conflicts} == {"lease lease-1 holds a different job"}
        others = [answer for answer in others if answer not in conflicts]
    for read in reads:
        assert isinstance(read, WorkerError), read
        assert (str(read), read.transient) == (NO_REPORT, False)
    if any(isinstance(answer, WorkerError) for answer in others):
        for answer in others:
            assert isinstance(answer, WorkerError), answer
            assert (str(answer), answer.transient) == (UNREAD, False)
        return "unread"
    for answer in others:
        assert isinstance(answer, JobStatus), answer
        assert (answer.state, answer.code, answer.transient, answer.exit_code) == TOOL_FAILURE
        assert answer.report is None and (answer.job, answer.lease) == (JOB, "lease-1")
        assert answer == others[0], "the same answer at every call and from both workers"
    return "failed"


def execution_of(root, events, attempt: str = "base.0") -> dict:
    """What the result of an attempt records of how its job ran."""
    (completion,) = ended(events, attempt)
    store = CampaignStore.open(root)
    try:
        return store.get_record(completion["result"])["execution"]
    finally:
        store.close()


# == R5-01 == a file that names no lease of the worker's ======================

STRAY = {
    "lease": "\ud800",
    "job": "job-\ud800",
    "spec": "unused",
    "record": {"attempt": "var.9", "config": {}, "seed": 1},
}
"""The file of the review: a lease that cannot be written as UTF-8, under another attempt."""

AS_THE_JOB_ASKED_FOR = {
    **STRAY,
    "record": {**STRAY["record"], "attempt": ATTEMPT},
    "polls": 1,
    "state": "succeeded",
    "fault": None,
    "exit_code": 0,
}

NAMED = {**STRAY, "lease": "lease-9", "job": "job-lease-9"}

STRAYS = {
    "the file of the review": STRAY,
    "a low surrogate": {**STRAY, "lease": "\udc00", "job": "job-\udc00"},
    "a surrogate inside a lease": {**STRAY, "lease": "lease-\ud800-1", "job": "job-lease-\ud800-1"},
    "ended well under the attempt that is asked for": AS_THE_JOB_ASKED_FOR,
}

OTHER_STRAYS = {
    "a NUL as the lease": {**STRAY, "lease": "\x00", "job": "job-\x00"},
    "a lease of 2 MB": {**STRAY, "lease": "l" * 2**21, "job": "job-" + "l" * 2**21},
    "a surrogate in the specification": {**NAMED, "spec": "\ud800"},
    "a surrogate in the attempt": {**NAMED, "record": {**STRAY["record"], "attempt": "\ud800"}},
    "not a job at all": [],
}
"""Strays that were passed over before as well: the controls."""


def test_r5_01_the_reproduction_of_the_finding(tmp_path, capsys):
    """Interrupted after the baseline, with a read to come, and one unrelated file beside the job.

    The review resumed three times and renamed the file before the third:
    the first two raised ``UnicodeEncodeError`` and the third went through.
    """
    run = interrupted(tmp_path, "baseline", 0, "after", steps=[READ, STOP])
    stray = run.root / "worker" / "0.json"
    stray.write_text(json.dumps(STRAY), encoding="utf-8")
    found = stray.read_bytes()
    ledgers = []
    for recovery in range(3):
        if recovery == 2:
            stray = stray.rename(stray.with_name("ignored.txt"))
        run.worker = run.new_worker()
        run.run()
        assert run.kinds()[-1] == "nomination", f"recovery {recovery}"
        assert stray.read_bytes() == found, "the file is left as it was found"
        ledgers.append(run.events())
    assert ledgers[0] == ledgers[1] == ledgers[2], "with the file or without: the same campaign"
    (read,) = [event["payload"] for event in run.of("completion") if "content" in event["payload"]]
    assert read["status"] == "succeeded", "the report of the baseline was read"
    told = json.dumps(ledgers[0]) + "".join(capsys.readouterr())
    for value in ("var.9", "unused", "ud800"):
        assert value not in told, "nothing of the file is repeated"


@pytest.mark.parametrize("name", [*STRAYS, *OTHER_STRAYS])
def test_r5_01_a_stray_file_does_not_stop_the_read_of_another_job_s_report(tmp_path, name):
    settings, path, job = started(tmp_path, calls="p")
    assert job["state"] == "succeeded"
    stray = path.with_name("0.json")  # sorts before every name the worker gives: read first
    stray.write_text(json.dumps({**STRAYS, **OTHER_STRAYS}[name]), encoding="utf-8")
    found = (path.read_bytes(), stray.read_bytes())
    for _worker in range(2):
        worker = SimWorker(tmp_path / "worker", manifest(), settings)
        for _again in range(2):
            assert worker.read(ATTEMPT, TARGET) == REPORT
            with pytest.raises(WorkerError) as none:
                worker.read("var.9", "var.9/sta/setup")
            assert (str(none.value), none.value.transient) == (
                "no report var.9/sta/setup for var.9",
                False,
            ), "the message is made of what was asked for, not of what a file holds"
        assert worker.lookup("lease-1").state == "succeeded"
    assert (path.read_bytes(), stray.read_bytes()) == found
    assert beside(path) == ["0.json"]


@pytest.mark.parametrize("name", STRAYS)
def test_r5_01_a_stray_file_is_no_job_s_report_either(tmp_path, name):
    """Alone in the directory, and for one of them under the attempt that is asked for."""
    worker = SimWorker(tmp_path / "worker", manifest(), {})
    stray = tmp_path / "worker" / "0.json"
    stray.write_text(json.dumps(STRAYS[name]), encoding="utf-8")
    found = stray.read_bytes()
    for attempt in (ATTEMPT, "var.9"):
        with pytest.raises(WorkerError) as none:
            worker.read(attempt, f"{attempt}/sta/setup")
        assert str(none.value) == f"no report {attempt}/sta/setup for {attempt}"
    assert stray.read_bytes() == found and beside(stray) == []


def test_r5_01_a_lease_no_file_name_can_be_made_from_names_no_job(tmp_path):
    """The rule, where it is applied: before any file name is made from the lease."""
    settings, path, job = started(tmp_path)
    worker = SimWorker(tmp_path / "worker", manifest(), settings)
    assert simulated._job_of(path.read_text(encoding="utf-8")) is not None
    for lease in ("\ud800", "\udc00", "lease-\udfff", "\ud83d", "lease-1\udc80"):
        text = json.dumps({**job, "lease": lease, "job": f"job-{lease}"})
        assert simulated._job_of(text) is None, ascii(lease)
        with pytest.raises(UnicodeEncodeError):
            worker._path(lease)  # why: there is no name for it
    # What a name can be made from is a lease like any other, as before.
    for lease in ("\x00", "lease \U0001f600", "l" * 100_000, " "):
        text = json.dumps({**job, "lease": lease, "job": f"job-{lease}"})
        kept = simulated._job_of(text)
        assert kept is not None and kept["lease"] == lease, ascii(lease[:8])
        assert worker._path(lease).parent == tmp_path / "worker"
    paired = json.dumps(job).replace("lease-1", "lease-\\ud83d\\ude00")
    assert simulated._job_of(paired)["lease"] == "lease-\U0001f600", "a pair is one character"
    # Nothing else of the identity is held to this: the controller refuses such a specification.
    assert simulated._job_of(json.dumps({**job, "spec": "\ud800"})) is not None


def test_r5_01_the_file_of_the_lease_that_is_asked_about_is_still_not_guessed_at(tmp_path):
    """Kept: the worker does not invent an answer for a lease whose file names another."""
    settings, path, job = started(tmp_path, calls="p")
    path.write_text(json.dumps({**job, "lease": "\ud800", "job": "job-\ud800"}), encoding="utf-8")
    found = path.read_bytes()
    assert the_defined_answer(asked(tmp_path, settings)) == "unread"
    assert path.read_bytes() == found and beside(path) == []


def test_r5_01_such_a_file_under_the_lease_in_flight_stops_the_controller(tmp_path, capsys):
    root = in_flight_on_disk(tmp_path)
    path, job = saved_job(root)
    text = json.dumps({**job, "lease": "\ud800", "job": "job-\ud800"}).encode()
    assert resumed_twice(root, path, text, capsys) == "unread"


def test_r5_01_a_report_is_still_read_only_from_the_file_the_worker_keeps_the_job_in(tmp_path):
    """Kept: the job's own file under another name is not the job's file."""
    settings, path, _job = started(tmp_path, calls="p")
    copy_of_it = path.with_name("0.json")
    path.rename(copy_of_it)
    worker = SimWorker(tmp_path / "worker", manifest(), settings)
    with pytest.raises(WorkerError, match="no report"):
        worker.read(ATTEMPT, TARGET)
    copy_of_it.rename(path)
    assert worker.read(ATTEMPT, TARGET) == REPORT


def test_r5_01_the_engine_document_states_the_rule():
    text = guide()
    assert "or names a lease that is not text a file name can be made from" in text
    assert "it cannot stop the read of another job's report" in text


# == R5-02 == a saved outcome is compared without the interpreter's stack =====


def failed_with(job: dict, code: str) -> str:
    """The file of a job that failed under a ``fail`` fault, with ``code`` as the code of both."""
    saved = {
        **job,
        "state": "failed",
        "polls": 5,
        "code": "@code@",
        "transient": False,
        "exit_code": 1,
        "fault": {"kind": "fail", "attempt": job["record"]["attempt"], "code": "@code@"},
    }
    return json.dumps(saved).replace('"@code@"', code)


AS_SAVED = {"status": "failed", "exit_code": 1}
NOT_EVIDENCE = {"status": "failed", "exit_code": None}


@pytest.mark.parametrize(
    ("depth", "execution"),
    [(4, AS_SAVED), (60, AS_SAVED), (64, AS_SAVED), (65, NOT_EVIDENCE), (650, NOT_EVIDENCE)],
)
def test_r5_02_the_reproduction_of_the_finding(tmp_path, capsys, depth, execution):
    """A failure code nested ``depth`` objects deep, the same in the fault and in the outcome.

    At 4 and at 60 the review found the job answered as saved, and it is.
    At 650 both resumes raised ``RecursionError``. A file nested deeper than
    any the worker writes is not followed: it is the one tool failure, with
    no exit status, on both resumes and with the file as it was found.
    """
    root = in_flight_on_disk(tmp_path)
    path, job = saved_job(root)
    events = resumed(root, path, failed_with(job, objects(depth)))
    one_tool_failure(events)  # one completion, no retry, 8 events, twice
    assert execution_of(root, events) == execution


@pytest.mark.parametrize("depth", [1, 4, 60, 64])
def test_r5_02_a_nested_code_the_fault_gives_is_passed_on_as_before(tmp_path, depth):
    settings, path, job = started(tmp_path, {"kind": "fail"}, calls="p")
    text = failed_with(job, objects(depth))
    path.write_text(text, encoding="utf-8")
    code = json.loads(objects(depth))
    given = asked(tmp_path, settings)
    for place, answer in enumerate(given):
        if place % (len(given) // 2) == READS:
            assert str(answer) == NO_REPORT
        else:
            assert (answer.state, answer.transient, answer.exit_code) == ("failed", False, 1)
            assert answer.code == code and answer.report is None
    assert path.read_text(encoding="utf-8") == text and beside(path) == []


@pytest.mark.parametrize("depth", [65, 66, 300, 650])
def test_r5_02_a_deeper_one_is_one_tool_failure_at_every_call(tmp_path, depth):
    """Direct access, through two workers. No report, no exit status, no rewrite."""
    settings, path, job = started(tmp_path, {"kind": "fail"}, calls="p")
    text = failed_with(job, objects(depth))
    path.write_text(text, encoding="utf-8")
    assert the_defined_answer(asked(tmp_path, settings)) == "failed"
    assert path.read_text(encoding="utf-8") == text and beside(path) == []


def nest(depth: int, leaf, member: str | None = "x"):
    value = leaf
    for _level in range(depth):
        value = [value] if member is None else {member: value}
    return value


SAME = [
    (1, 1.0, True),
    (0, -0.0, True),
    (True, 1, False),
    (0, False, False),
    (None, None, True),
    (None, 0, False),
    ("1", 1, False),
    ("a", "a", True),
    (float("nan"), float("nan"), True),
    (float("inf"), float("inf"), True),
    (10**400, 10**400, True),
    (10**400, 10**400 + 1, False),
    ({"a": [1, {"b": 2.0}]}, {"a": [1.0, {"b": 2}]}, True),
    ({"a": 1, "b": 2}, {"b": 2, "a": 1}, True),
    ({"a": 1}, {"a": 1, "b": None}, False),
    ({"a": 1}, {"b": 1}, False),
    ({"a": [1, 2, {"c": "x"}]}, {"a": [1, 2, {"c": "y"}]}, False),
    ([1, 2], [2, 1], False),
    ([1], [1, 2], False),
    ([], {}, False),
    ([], [], True),
    ({}, {}, True),
    ([[True]], [[1]], False),
    ({"a": []}, {"a": None}, False),
]


@pytest.mark.parametrize(("one", "other", "same"), SAME, ids=lambda value: ascii(value)[:24])
def test_r5_02_the_comparison_says_what_it_said(one, other, same):
    assert simulated._same(one, other) is same
    assert simulated._same(other, one) is same


@pytest.mark.parametrize("member", ["x", None], ids=["objects", "lists"])
def test_r5_02_the_comparison_follows_a_value_of_any_depth(member):
    """A hundred thousand levels, which no interpreter calls through."""
    deep = 100_000
    results = [
        simulated._same(nest(deep, 1, member), nest(deep, 1.0, member)),
        simulated._same(nest(deep, 1, member), nest(deep, True, member)),
        simulated._same(nest(deep, 1, member), nest(deep - 1, 1, member)),
        simulated._too_deep(nest(deep, 1, member)),
    ]
    assert results == [True, False, False, True]


def test_r5_02_the_depth_is_counted_as_the_strict_reader_counts_it():
    """66 levels: the 64 of a value the controller can record, the file and the fault."""
    assert simulated.DEEPEST == simulated.MAX_DEPTH + 2 == 66
    for member in ("x", None):
        assert not simulated._too_deep(nest(66, 1, member))
        assert simulated._too_deep(nest(67, 1, member))
        assert not simulated._too_deep(nest(67, None, member)), "as check_value: null is no level"
    assert not simulated._too_deep({"a": nest(65, "leaf"), "b": [nest(64, 2.5, None)]})


def test_r5_02_what_is_nested_deeper_is_not_followed_wherever_it_stands(tmp_path):
    """Also in a member the worker does not know, which it would have to write back.

    Such a member made ``poll`` raise ``RecursionError`` while it saved the
    job, with the temporary file left behind.
    """
    settings, path, job = started(tmp_path, duration=3)
    text = json.dumps({**job, "unknown": "@"}).replace('"@"', objects(65))
    path.write_text(text, encoding="utf-8")
    worker = SimWorker(tmp_path / "worker", manifest(), settings)
    assert worker.poll(JOB).state == "running", "66 levels in all: a file like any other"
    kept = json.loads(path.read_text(encoding="utf-8"))
    assert kept["polls"] == 1 and kept["unknown"] == json.loads(objects(65))
    for depth in (66, 300, 650):
        text = json.dumps({**job, "unknown": "@"}).replace('"@"', objects(depth))
        path.write_text(text, encoding="utf-8")
        assert the_defined_answer(asked(tmp_path, settings)) == "failed", depth
        assert path.read_text(encoding="utf-8") == text and beside(path) == []


@pytest.mark.parametrize(("depth", "status"), [(63, "succeeded"), (64, "failed")])
def test_r5_02_nothing_the_controller_can_record_comes_from_a_deeper_file(tmp_path, depth, status):
    """The deepest report a result can hold, from settings given in process.

    A ``patch`` puts its members into the report. With a member nested 63
    deep the report uses all 64 levels, and its job file all 66: the worker
    answers for it as it was saved. One level more and the file is past the
    bound, and no controller could record the report whatever the worker
    answered, so the bound on a file takes nothing that was ever recorded.

    Since revision 6 of the contracts the controller holds a report to
    ``pilot.job-report/v1``, which has no member a patch could add. It
    records neither of the two reports, so where the bound lies is read
    from the worker's own answer.
    """
    fault = {"attempt": "base.0", "kind": "patch_report", "patch": {"extra": nest(depth, 1)}}
    run = campaign(tmp_path, [STOP], sim(fault))
    run.run()
    (completion,) = [
        event["payload"] for event in run.of("completion") if "job" in event["payload"]
    ]
    assert completion["status"] == "failed"
    assert completion["code"] == "infrastructure.tool_error"
    (job,) = run.jobs()
    answer = run.new_worker().lookup(job["lease"])
    assert answer.state == status
    if status == "succeeded":
        assert answer.report["extra"] == nest(depth, 1)


def test_r5_02_the_engine_document_states_the_rule():
    text = guide()
    assert "the file is nested no deeper than 66 levels" in text
    assert "A deeper file is not followed, in any member, known to the worker or not" in text


# == The contract == no call raises for what it finds saved ===================

NESTING = 2000
WRITTEN_AS = {
    "@objects@": objects(NESTING),
    "@lists@": "[" * NESTING + "]" * NESTING,
    "@huge@": "1" + "0" * 400,
    "@vast@": "1" + "0" * 5000,
    "@1e400@": "1e400",
}
"""JSON text that ``json.dumps`` does not write, by the mark that stands for it in a job."""

HOSTILE = {
    "an unpaired surrogate": "\ud800",
    "objects nested 2000 deep": "@objects@",
    "lists nested 2000 deep": "@lists@",
    "a whole number of 401 digits": "@huge@",
    "a whole number of 5001 digits": "@vast@",
    "1e400": "@1e400@",
    "a text of 2 MB": "x" * 2**21,
}
"""The fixed list: what is put in the place of every member of a job file, one at a time."""

ANYWHERE = ("objects nested 2000 deep", "lists nested 2000 deep", "a whole number of 5001 digits")
"""What no member holds: nesting past the bound, and a number no reader parses."""

PASSED_ON = (("fault", "patch"), ("fault", "metric"), ("fault", "value"), ("fault", "unit"))
"""What the worker passes on to the controller without reading it."""

NO_JOB = "no job at all"

BASES = {
    "running": (None, 3, "p"),
    "ended well": (None, 1, "p"),
    "failed": ({"kind": "fail", "code": "infrastructure.tool_error"}, 1, "p"),
    "cancelled": (None, 3, "c"),
    "being cancelled": ({"kind": "cancel_slow", "polls": 2}, 5, "pc"),
    "with a patched report": ({"kind": "patch_report", "patch": {"promoted": False}}, 1, "p"),
    "with a measurement": (
        {"kind": "measure", "metric": "cell_area", "value": 1.0, "unit": "um^2"},
        1,
        "p",
    ),
    "with a read that failed": ({"kind": "read_error", "times": 2}, 1, "pr"),
}
"""The job files the hostile values are put into: the fault, the duration and the calls made."""


def as_text(job) -> bytes:
    text = json.dumps(job)
    for mark, written in WRITTEN_AS.items():
        text = text.replace(f'"{mark}"', written)
    return text.encode("utf-8")


def members(value, path: tuple = ()):
    """The path of every member of a job, at every level."""
    if isinstance(value, dict):
        for name, inner in value.items():
            yield (*path, name)
            yield from members(inner, (*path, name))


def put(job: dict, path: tuple, value) -> dict:
    changed = copy.deepcopy(job)
    inner = changed
    for name in path[:-1]:
        inner = inner[name]
    inner[path[-1]] = value
    return changed


def hostile_files(job: dict, kind: str) -> dict[str, bytes]:
    """Every file of the list for one kind of hostile value, by what was changed in it."""
    if kind == NO_JOB:
        return {
            "an empty object": b"{}",
            "a list": b"[]",
            "a list that holds the job": as_text([job]),
            "a text of 2 MB": as_text(HOSTILE["a text of 2 MB"]),
            "lists nested 2000 deep": WRITTEN_AS["@lists@"].encode(),
            "objects nested 2000 deep": WRITTEN_AS["@objects@"].encode(),
            "a whole number of 5001 digits": WRITTEN_AS["@vast@"].encode(),
            "1e400": b"1e400",
            "null": b"null",
            "nothing": b"",
            "half a file": as_text(job)[:40],
            "not UTF-8": b"\xff\xfe" + as_text(job),
        }
    value = HOSTILE[kind]
    files = {
        ".".join(path): as_text(put(job, path, value))
        for path in members(job)
        if kind in ANYWHERE or path[:2] not in PASSED_ON
    }
    if kind in ANYWHERE:
        files["a member the worker does not know"] = as_text({**job, "unknown": value})
    if kind == "an unpaired surrogate":
        files["the lease and its job"] = as_text({**job, "lease": value, "job": f"job-{value}"})
    return files


def resumed_twice(root, path: Path, text: bytes, capsys) -> str:
    """Save ``text`` as the job in flight and resume twice. Which of the answers it was.

    Neither resume may raise. Either the job is recorded as the one tool
    failure and the second resume adds nothing, or the worker cannot say
    what it holds and each resume stops with status 4 and adds its
    preflight. The file is as it was found, and nothing is written beside it.

    The third answer is the controller's own and is as it was: a job under
    a specification it did not ask for is quarantined, once.
    """
    path.write_bytes(text)
    before = on_disk(root)
    status = main(["resume", str(root)])
    first = on_disk(root)
    assert main(["resume", str(root)]) == status, "the second resume ends as the first did"
    second = on_disk(root)
    told = capsys.readouterr()
    assert path.read_bytes() == text, "the file is kept as it was found"
    assert beside(path) == [], "nothing is written beside it"
    assert len(told.out) + len(told.err) < 4000, "no message repeats what the file holds"
    assert dispatched(second["events"]) == ["base.0"], "no retry and no second job"
    if status == 0:
        assert second == first, "a second resume adds nothing"
        assert execution_of(root, first["events"])["exit_code"] is None
        (completion,) = ended(first["events"], "base.0")
        if completion["status"] == "quarantined":
            assert [event["kind"] for event in first["events"]][-2:] == ["completion", "nomination"]
            return "quarantined"
        one_tool_failure(first["events"])
        return "failed"
    assert status == 4
    assert "the worker cannot say what it holds for base.0" in told.err
    added = [event["kind"] for event in second["events"][len(before["events"]) :]]
    assert added == ["preflight", "preflight"], "one preflight for each resume, and nothing else"
    return "unread"


@pytest.mark.parametrize("kind", [*HOSTILE, NO_JOB])
@pytest.mark.parametrize("base", BASES)
def test_r5_no_call_raises_for_a_hostile_file(tmp_path, base, kind):
    """Lookup, submit, poll, cancel and read, through two workers, for every file of the list.

    No call raises anything but the worker's own error, every call gives
    the tool failure or says that the lease cannot be read, and the file is
    byte for byte what was found.
    """
    fault, duration, calls = BASES[base]
    settings, path, job = started(tmp_path, fault, duration, calls)
    files = hostile_files(job, kind)
    assert len(files) >= 8
    for changed, text in files.items():
        path.write_bytes(text)
        answer = the_defined_answer(asked(tmp_path, settings))
        assert kind != NO_JOB or answer == "unread", changed
        assert path.read_bytes() == text, changed
        assert beside(path) == [], changed


@pytest.mark.parametrize("kind", [*HOSTILE, NO_JOB])
def test_r5_no_interrupted_resume_raises_for_a_hostile_file(tmp_path, capsys, kind):
    """The same list in the place of the job in flight, and two resumes of ``pilot``."""
    _path, job = saved_job(in_flight_on_disk(tmp_path / "reference"))
    files = hostile_files(job, kind)
    # The members of the record and of a fault are in the list of the test above, under every
    # kind of job.
    files = {name: text for name, text in files.items() if "." not in name}
    assert len(files) >= 7
    for number, changed in enumerate(files):
        root = in_flight_on_disk(tmp_path / str(number))
        path, job = saved_job(root)
        answer = resumed_twice(root, path, hostile_files(job, kind)[changed], capsys)
        assert kind != NO_JOB or answer == "unread", changed
        # A specification that is text and not the one asked for is the controller's to refuse.
        assert answer in (("quarantined", "unread") if changed == "spec" else ("failed", "unread"))


@pytest.mark.parametrize(
    "kind", [kind for kind in HOSTILE if kind not in ANYWHERE], ids=lambda kind: kind
)
def test_r5_what_the_worker_does_not_read_is_passed_on_as_before(tmp_path, kind):
    """The other side of the list: nothing was added to what a file may hold.

    A member the worker does not know is read as the file without it, and
    the unit of a measurement is the controller's to judge. Neither is held
    to anything here, whatever it is, short of the bound on nesting.
    """
    settings, path, job = started(tmp_path / "running", duration=3)
    path.write_bytes(as_text({**job, "unknown": HOSTILE[kind]}))
    worker = SimWorker(path.parent, manifest(), settings)
    assert worker.poll(JOB).state == "running"
    kept = json.loads(path.read_text(encoding="utf-8"))
    assert kept["polls"] == 1 and "unknown" in kept and beside(path) == []
    fault = {"kind": "measure", "metric": "cell_area", "value": 1.0, "unit": "um^2"}
    settings, path, job = started(tmp_path / "measured", fault, calls="p")
    text = as_text(put(job, ("fault", "unit"), HOSTILE[kind]))
    path.write_bytes(text)
    status = SimWorker(path.parent, manifest(), settings).lookup("lease-1")
    assert status.state == "succeeded" and status.report is not None
    assert path.read_bytes() == text


def test_r5_what_cannot_be_judged_is_not_usable_evidence(tmp_path, monkeypatch):
    """The one guard, by itself: a rule that fails to apply has not found the file sound.

    Each of these is raised from inside the judging of a good file. The
    job is the tool failure while that lasts, its file is not touched, and
    the worker's own error is not among what the guard takes.
    """
    settings, path, job = started(tmp_path, calls="p")
    found = path.read_bytes()
    kept = simulated._count_problem
    for error in (
        RecursionError("too deep"),
        UnicodeEncodeError("utf-8", "\ud800", 0, 1, "surrogates not allowed"),
        OverflowError("too large"),
        ValueError("no value"),
        TypeError("no type"),
        KeyError("no member"),
        ZeroDivisionError("no quotient"),
        IndexError("no place"),
    ):

        def failing(*_given, error=error):
            raise error

        monkeypatch.setattr(simulated, "_count_problem", failing)
        assert simulated._judged(simulated._saved_problem, job) == "the file cannot be judged"
        assert not simulated._ended_as_saved({**job, "state": "failed"})
        assert the_defined_answer(asked(tmp_path, settings)) == "failed", type(error).__name__
        assert path.read_bytes() == found and beside(path) == []
    monkeypatch.setattr(simulated, "_count_problem", kept)
    worker = SimWorker(tmp_path / "worker", manifest(), settings)
    assert worker.lookup("lease-1").state == "succeeded" and worker.read(ATTEMPT, TARGET) == REPORT

    def unreachable(*_given):
        raise WorkerError("the worker's own", transient=True)

    monkeypatch.setattr(simulated, "_count_problem", unreachable)
    with pytest.raises(WorkerError, match="the worker's own"):
        worker.lookup("lease-1")
    assert not issubclass(WorkerError, simulated.UNJUDGEABLE)


def test_r5_the_engine_document_states_the_contract():
    text = guide()
    assert "**No call raises for what it finds saved.**" in text
    assert "the file is not usable evidence, and the job is the one tool failure above" in text
