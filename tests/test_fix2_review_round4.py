# SPDX-License-Identifier: Apache-2.0
"""Regressions for the fourth review of pull request 41.

``test_r4_01``: a saved fault that is not an object names no attempt, so its
file is not the job's own and does not decide how the job ended.

``test_r4_02``: a slow cancellation that was asked for has its count, and
the count has not gone down by more polls than the job has taken.

``test_sweep``: the members of a job file are not independent. The worker
writes each of them at one step of a job's course, so a file is held to that
course as a whole. The section compares, fault by fault, every file the
worker can write with what it accepts, and names each gap that was closed.

The first two sections start from the reproductions in the review. Nothing
that this change adds is imported by name, so that the file is collected on
the reviewed commit as well and its cases fail there, one by one.
"""

from __future__ import annotations

import contextlib
import json
from pathlib import Path

import pytest

from conftest import ROOT
from pilot.controller.store import CampaignStore
from pilot.workers import sim as simulated
from pilot.workers.base import JobSpec, WorkerError
from pilot.workers.sim import SimWorker
from support.harness import manifest
from test_post_merge_findings import dispatched, ended, in_flight_on_disk, main, on_disk

DOCS = ROOT / "docs"
TOOL_FAILURE = ("failed", "infrastructure.tool_error", False, None)
"""State, code, transient mark and exit status of a job the worker cannot answer for."""

ATTEMPT = "var.1"
SPEC = JobSpec("demo-01", "sha256:" + "ab" * 32, ATTEMPT, "variant", "base.0", {}, 1)
JOB = "job-lease-1"


def guide() -> str:
    return " ".join((DOCS / "engine.md").read_text(encoding="utf-8").split())


def saved_job(root, attempt: str = "base.0") -> tuple[Path, dict]:
    for path in (root / "worker").glob("*.json"):
        job = json.loads(path.read_text(encoding="utf-8"))
        if job["record"]["attempt"] == attempt:
            return path, job
    raise AssertionError(f"no job of {attempt}")


def resumed(root, path: Path, job) -> list[dict]:
    """Save the job, resume twice. The ledger, which the second resume left alone."""
    path.write_text(job if isinstance(job, str) else json.dumps(job), encoding="utf-8")
    found = path.read_bytes()
    assert main(["resume", str(root)]) == 0
    first = on_disk(root)
    assert main(["resume", str(root)]) == 0
    assert on_disk(root) == first, "a second resume adds nothing"
    assert path.read_bytes() == found, "the file is kept as it was found"
    store = CampaignStore.open(root)
    try:
        assert store.verify() is None
    finally:
        store.close()
    return first["events"]


def one_tool_failure(events, attempt: str = "base.0") -> None:
    (completion,) = ended(events, attempt)
    assert (completion["status"], completion.get("code"), completion.get("transient")) == (
        "failed",
        "infrastructure.tool_error",
        False,
    )
    assert "report" not in completion
    assert dispatched(events) == [attempt], "no retry and no second job"
    assert len(events) == 8 and events[-1]["kind"] == "nomination"


def settings_of(fault: dict | None, duration: int = 1) -> dict:
    settings: dict = {"duration_polls": duration}
    if fault is not None:
        settings["faults"] = [{**fault, "attempt": ATTEMPT}]
    return settings


def started(tmp_path, fault: dict | None = None, duration: int = 1, calls: str = ""):
    """A job of a new worker after ``calls``: p for a poll, c for a cancel, r for a read."""
    settings = settings_of(fault, duration)
    worker = SimWorker(tmp_path / "worker", manifest(), settings)
    with contextlib.suppress(WorkerError):  # the reply to submit was lost: the job is there
        worker.submit("lease-1", SPEC)
    for call in calls:
        try:
            if call == "p":
                worker.poll(JOB)
            elif call == "c":
                worker.cancel(JOB)
            else:
                worker.read(ATTEMPT, f"{ATTEMPT}/sta/setup")
        except WorkerError:
            pass  # a fault that fails the call, which is what it is for
    (path,) = (tmp_path / "worker").glob("*.json")
    return settings, path, json.loads(path.read_text(encoding="utf-8"))


def answers(tmp_path, settings: dict) -> list:
    """Every call that answers for the job, by one new worker and then by another."""
    given = []
    for _worker in range(2):
        worker = SimWorker(tmp_path / "worker", manifest(), settings)
        given += [
            worker.lookup("lease-1"),
            worker.poll(JOB),
            worker.cancel(JOB),
            worker.submit("lease-1", SPEC),
            worker.poll(JOB),
            worker.lookup("lease-1"),
        ]
        assert worker.submissions == []
    return given


def refused(tmp_path, settings: dict, path: Path, job: dict) -> None:
    """Saved like this, the job is one tool failure to every call, and the file is kept."""
    path.write_text(json.dumps(job), encoding="utf-8")
    found = path.read_bytes()
    given = answers(tmp_path, settings)
    assert all(answer == given[0] for answer in given)
    answer = given[0]
    assert (answer.state, answer.code, answer.transient, answer.exit_code) == TOOL_FAILURE
    assert answer.report is None and (answer.job, answer.lease) == (JOB, "lease-1")
    for _worker in range(2):
        with pytest.raises(WorkerError, match="no report"):
            SimWorker(tmp_path / "worker", manifest(), settings).read(
                ATTEMPT, f"{ATTEMPT}/sta/setup"
            )
    assert path.read_bytes() == found, "not advanced, not stopped and not rewritten"


def without(job: dict, *names: str) -> dict:
    return {name: value for name, value in job.items() if name not in names}


# == r4-01 == a fault that is not an object names no attempt ==================================

NOT_A_FAULT_OF_THE_JOB = [
    # The rows of the finding, and more of each sort: no object, or an object without the
    # job's attempt. None of them can have been saved as the fault of this job.
    [],
    "bad",
    1,
    False,
    True,
    0,
    1.5,
    "",
    "base.0",
    ["base.0"],
    [{"kind": "fail", "attempt": "base.0", "transient": True}],
    {},
    {"kind": "fail"},
    {"kind": "fail", "transient": True},
    {"kind": "fail", "attempt": "var.2", "transient": True},
    {"kind": "fail", "attempt": ["base.0"], "transient": True},
    {"kind": "fail", "attempt": None, "transient": True},
]
CONTROLS_OF_THE_FINDING = NOT_A_FAULT_OF_THE_JOB[11:13]
"""``{}`` and ``{"kind": "fail"}``: refused before this review as well."""


def as_failed(job: dict, fault) -> dict:
    """The job as the review saves it: ended as a transient failure, under ``fault``."""
    return {
        **job,
        "polls": 5,
        "state": "failed",
        "code": "infrastructure.tool_error",
        "exit_code": 1,
        "transient": True,
        "fault": fault,
    }


@pytest.mark.parametrize("fault", NOT_A_FAULT_OF_THE_JOB, ids=lambda fault: repr(fault)[:44])
def test_r4_01_the_reproduction_of_the_finding(tmp_path, capsys, fault):
    """A failed baseline with a saved transient mark: one tool failure, and no retry."""
    root = in_flight_on_disk(tmp_path)
    path, job = saved_job(root)
    saved = as_failed(job, fault)
    assert simulated._saved_problem(saved) and not simulated._ended_as_saved(saved)
    one_tool_failure(resumed(root, path, saved))
    assert "Traceback" not in capsys.readouterr().err


@pytest.mark.parametrize("fault", NOT_A_FAULT_OF_THE_JOB, ids=lambda fault: repr(fault)[:44])
def test_r4_01_a_cancelled_file_with_such_a_fault_is_a_tool_failure_too(tmp_path, fault):
    root = in_flight_on_disk(tmp_path)
    path, job = saved_job(root)
    one_tool_failure(resumed(root, path, {**job, "state": "cancelled", "fault": fault}))
    root = in_flight_on_disk(tmp_path / "asked")
    path, job = saved_job(root)
    asked = {**job, "state": "cancelled", "cancel_requested": True, "fault": fault}
    one_tool_failure(resumed(root, path, asked))


@pytest.mark.parametrize("state", ["failed", "cancelled"])
@pytest.mark.parametrize("fault", NOT_A_FAULT_OF_THE_JOB, ids=lambda fault: repr(fault)[:44])
def test_r4_01_every_call_of_two_workers_gives_the_one_answer(tmp_path, fault, state):
    """The transient mark and the exit status of the file are not passed on by any call."""
    settings, path, job = started(tmp_path)  # the job of var.1: no fault here names it
    saved = as_failed(job, fault)
    if state == "cancelled":
        saved = {**without(saved, "code", "transient", "exit_code"), "state": "cancelled"}
        saved["cancel_requested"] = True
    refused(tmp_path, settings, path, saved)


def test_r4_01_a_fault_of_null_is_no_fault_and_is_told_from_the_rest(tmp_path):
    """Null is what the worker saves for a job without a fault. Nothing else means that."""
    settings, _path, job = started(tmp_path)
    assert job["fault"] is None and simulated._evidence_problem(job) is None
    for fault in (False, 0, "", [], {}):
        problem = simulated._evidence_problem({**job, "fault": fault})
        assert problem is not None, repr(fault)
        assert simulated._saved_problem({**job, "fault": fault}) is not None
    for fault in (False, 0, "", [], "bad", 1):
        assert simulated._evidence_problem({**job, "fault": fault}) == (
            '"fault" must be a fault or null'
        )
    done = SimWorker(tmp_path / "worker", manifest(), settings).poll(JOB)
    assert done.state == "succeeded" and done.report is not None, "the job without a fault runs"


def test_r4_01_the_transient_failure_that_is_the_job_s_own_keeps_its_retry(tmp_path):
    """The controls: the real transient failure, and an older version's with its attempt."""
    for number, more in enumerate(({}, {"old": True})):
        root = in_flight_on_disk(tmp_path / str(number))
        path, job = saved_job(root)
        fault = {"kind": "fail", "attempt": "base.0", "transient": True, **more}
        saved = as_failed(job, fault)
        assert bool(simulated._saved_problem(saved)) is bool(more)
        assert simulated._ended_as_saved(saved)
        events = resumed(root, path, saved)
        (completion,) = ended(events, "base.0")
        assert (completion["status"], completion["code"], completion["transient"]) == (
            "failed",
            "infrastructure.tool_error",
            True,
        )
        assert dispatched(events) == ["base.0", "base.0.r1", "var.1", "var.2"]
        assert len(events) == 27


def test_r4_01_an_older_version_s_failure_with_its_attempt_is_answered_as_saved(tmp_path):
    """Directly: the outcome the file states, exit status included, on every call."""
    settings, path, job = started(tmp_path)
    for transient in (True, False):
        fault = {"kind": "fail", "attempt": ATTEMPT, "transient": transient, "old": True}
        saved = {**as_failed(job, fault), "transient": transient}
        path.write_text(json.dumps(saved), encoding="utf-8")
        found = path.read_bytes()
        given = answers(tmp_path, settings)
        assert all(answer == given[0] for answer in given)
        assert (given[0].state, given[0].code, given[0].transient, given[0].exit_code) == (
            "failed",
            "infrastructure.tool_error",
            transient,
            1,
        )
        assert path.read_bytes() == found


def test_r4_01_the_engine_document_states_the_rule():
    text = guide()
    for phrase in (
        "null or an object",
        "Nothing that is not an object names an attempt",
    ):
        assert phrase in text, phrase


# == r4-02 == a slow cancellation that was asked for has its count ============================


def asked_to_stop(tmp_path, polls: int, before: int = 0):
    """A ``cancel_slow`` job that was asked to stop after ``before`` ordinary polls."""
    fault = {"kind": "cancel_slow", "polls": polls, "hang": True}
    settings, path, job = started(tmp_path, fault, calls="p" * before + "c")
    assert job["polls"] == before and job["cancel_requested"] is True
    assert job["stopping"] == polls and job["state"] == "running"
    return settings, path, job


@pytest.mark.parametrize(
    ("count", "change"), [(2, "keep"), (2, "drop"), (2, "early"), (0, "keep"), (0, "drop")]
)
def test_r4_02_the_reproduction_of_the_finding(tmp_path, count, change):
    """Asked to stop; then the count dropped, or lowered before any poll was taken."""
    settings = settings_of({"kind": "cancel_slow", "polls": count})
    worker = SimWorker(tmp_path / "worker", manifest(), settings)
    job = worker.submit("lease-1", SPEC).job
    assert worker.cancel(job).state == "running"
    (path,) = (tmp_path / "worker").glob("*.json")
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["polls"] == 0 and data["cancel_requested"] is True
    if change == "drop":
        del data["stopping"]
    if change == "early":
        data["stopping"] = 1
    if change != "keep":
        path.write_text(json.dumps(data), encoding="utf-8")
    raw = path.read_bytes()
    worker = SimWorker(tmp_path / "worker", manifest(), settings)
    first, last = worker.poll(job), worker.poll(job)
    assert last.report is None and first.report is None, "a job that was stopped reports nothing"
    if change == "keep":
        assert [first.state, last.state] == [("running" if count else "cancelled"), "cancelled"]
        assert last.code is None and path.read_bytes() != raw, "the worker went on with it"
        return
    assert first == last
    assert (first.state, first.code, first.transient, first.exit_code) == TOOL_FAILURE
    assert path.read_bytes() == raw, "the evidence is not rewritten"


@pytest.mark.parametrize("count", [0, 1, 2, 5])
def test_r4_02_asking_again_does_not_put_a_missing_count_back(tmp_path, count):
    """The request was saved without its count. No call restores one and goes on."""
    settings, path, job = asked_to_stop(tmp_path, count)
    refused(tmp_path, settings, path, without(job, "stopping"))


COUNTS = [
    # (the fault's polls, polls the job has taken, "stopping", the state, whether reachable)
    (2, 0, 2, "running", True),  # just asked
    (2, 1, 1, "running", True),
    (2, 2, 0, "cancelled", True),
    (2, 7, 2, "running", True),  # asked after seven ordinary polls
    (2, 8, 1, "running", True),
    (2, 9, 0, "cancelled", True),
    (2, 9, 2, "running", True),  # more polls than the count went down by: all before it
    (0, 0, 0, "running", True),  # nothing to wait for, and not polled yet
    (0, 1, -1, "cancelled", True),  # the zero-delay end
    (0, 4, -1, "cancelled", True),
    (0, 3, 0, "running", True),
    (5, 3, 2, "running", True),
    (5, 5, 0, "cancelled", True),
    (1, 1, 0, "cancelled", True),
    (2, 0, 1, "running", False),  # the "early" row: one poll down, none taken
    (2, 0, 0, "cancelled", False),
    (2, 1, 0, "cancelled", False),  # two polls down, one taken
    (0, 0, -1, "cancelled", False),  # the zero-delay end takes the poll that ends it
    (5, 2, 1, "running", False),
    (5, 4, 0, "cancelled", False),
    (1, 0, 0, "cancelled", False),
    (2, 1, 2, "cancelled", False),  # cancelled before the count ran out
    (2, 3, 0, "running", False),  # ran out, and not cancelled
    (0, 1, -1, "running", False),
    (0, 1, 0, "cancelled", False),
]


@pytest.mark.parametrize(
    ("count", "polls", "stopping", "state", "reachable"), COUNTS, ids=lambda value: str(value)
)
def test_r4_02_the_count_has_not_gone_down_by_more_polls_than_the_job_took(
    tmp_path, count, polls, stopping, state, reachable
):
    settings, path, job = asked_to_stop(tmp_path, count)
    saved = {**job, "polls": polls, "stopping": stopping, "state": state}
    assert (simulated._saved_problem(saved) is None) is reachable
    if not reachable:
        assert simulated._saved_problem(saved) == (
            '"stopping" is not a count this job can have reached'
        )
        refused(tmp_path, settings, path, saved)
        return
    path.write_text(json.dumps(saved), encoding="utf-8")
    now = SimWorker(tmp_path / "worker", manifest(), settings).lookup("lease-1")
    assert (now.state, now.code, now.report) == (state, None, None)


@pytest.mark.parametrize("count", [0, 1, 2, 5])
@pytest.mark.parametrize("before", [0, 1, 3])
def test_r4_02_every_step_of_a_slow_cancellation_is_read_back_by_a_new_worker(
    tmp_path, count, before
):
    """The controls: asked after earlier ordinary polls, asked again, and down to the end."""
    settings, path, job = asked_to_stop(tmp_path, count, before)

    def fresh() -> SimWorker:
        return SimWorker(tmp_path / "worker", manifest(), settings)

    def saved() -> dict:
        return json.loads(path.read_text(encoding="utf-8"))

    assert simulated._saved_problem(job) is None
    asked = path.read_bytes()
    for _again in range(2):  # a repeated request neither restarts the count nor is refused
        assert fresh().cancel(JOB).state == "running"
        assert json.loads(path.read_bytes()) == json.loads(asked)
    for left in range(count - 1, 0, -1):
        assert fresh().poll(JOB).state == "running"
        assert saved()["stopping"] == left and simulated._saved_problem(saved()) is None
        assert fresh().cancel(JOB).state == "running" and saved()["stopping"] == left
    assert fresh().poll(JOB).state == "cancelled"
    last = saved()
    assert last["stopping"] == (0 if count else -1), "-1 is how a zero-delay one ends"
    assert last["polls"] == before + max(count, 1) and simulated._saved_problem(last) is None
    end = path.read_bytes()
    for _again in range(2):
        given = [fresh().lookup("lease-1"), fresh().poll(JOB), fresh().cancel(JOB)]
        assert [(answer.state, answer.code, answer.report) for answer in given] == [
            ("cancelled", None, None)
        ] * 3
    assert path.read_bytes() == end


REQUESTS = [
    # (fault, calls before the file is changed, the change, why it cannot be)
    (None, "", {"cancel_requested": True}, "a request cancels such a job at once"),
    (None, "p", {"cancel_requested": True}, "it ended before anything was asked"),
    (None, "c", {"state": "running"}, "asked, and still running"),
    (None, "c", {"state": "succeeded", "polls": 1, "exit_code": 0}, "asked, and ended well"),
    ({"kind": "hang"}, "pp", {"cancel_requested": True}, "a request cancels it at once"),
    ({"kind": "cancel_ignored"}, "c", {"state": "cancelled"}, "the request is ignored"),
    ({"kind": "cancel_ignored"}, "cp", {"state": "succeeded", "exit_code": 0}, "it never ends"),
    ({"kind": "cancel_slow"}, "", {"cancel_requested": True}, "asked, and no count"),
    ({"kind": "cancel_slow"}, "", {"stopping": 2}, "a count, and not asked"),
    ({"kind": "cancel_slow"}, "p", {"stopping": 0}, "a count on a job that ended well"),
    ({"kind": "cancel_slow"}, "p", {"cancel_requested": True}, "asked after it ended well"),
    ({"kind": "cancel_slow", "polls": 0}, "c", {"state": "cancelled"}, "no poll ended it"),
    ({"kind": "cancel_error", "times": 2}, "c", {"cancel_requested": True}, "it was not reached"),
    (
        {"kind": "cancel_error", "times": 2},
        "c",
        {"cancel_requested": True, "state": "cancelled"},
        "one of two failures had happened",
    ),
    ({"kind": "cancel_error", "times": 2}, "ccc", {"cancel_errors": 1}, "cancelled too soon"),
    ({"kind": "cancel_error", "times": -1}, "cc", {"state": "cancelled"}, "never reached"),
    (
        {"kind": "cancel_error", "times": -1},
        "cc",
        {"state": "cancelled", "cancel_requested": True},
        "never reached, whatever it says",
    ),
]


@pytest.mark.parametrize(
    ("fault", "calls", "change", "_why"), REQUESTS, ids=[case[3] for case in REQUESTS]
)
def test_r4_02_a_request_to_stop_and_the_state_agree_under_every_fault(
    tmp_path, fault, calls, change, _why
):
    """The same relation for the other faults: what a request does is decided by the fault."""
    settings, path, job = started(tmp_path, fault, calls=calls)
    assert simulated._saved_problem(job) is None, "the file the worker wrote"
    refused(tmp_path, settings, path, {**job, **change})


def test_r4_02_a_request_without_its_count_is_one_failure_to_the_controller(tmp_path, capsys):
    """Through a resume: the baseline was asked to stop slowly and its file lost the count."""
    root = in_flight_on_disk(tmp_path)
    path, job = saved_job(root)
    fault = {"kind": "cancel_slow", "attempt": "base.0", "polls": 2}
    one_tool_failure(resumed(root, path, {**job, "fault": fault, "cancel_requested": True}))
    assert "Traceback" not in capsys.readouterr().err


def test_r4_02_the_engine_document_states_the_rule():
    text = guide()
    for phrase in (
        "A job that was asked has the count",
        "more polls than the job has taken",
        "ends at -1",
    ):
        assert phrase in text, phrase


# == sweep == a job file is held to the course of a job as a whole ============================

FAULTS = [
    None,
    {"kind": "fail"},
    {"kind": "fail", "transient": True},
    {"kind": "fail", "code": "x.y", "exit_code": 7},
    {"kind": "fail", "hang": True},
    {"kind": "hang"},
    {"kind": "check_fail", "check": "sta.setup"},
    {"kind": "no_promotion"},
    {"kind": "no_promotion", "exit_code": 9},
    {"kind": "submit_error"},
    {"kind": "forget"},
    {"kind": "corrupt"},
    {"kind": "bad_report"},
    {"kind": "bad_exit"},
    {"kind": "bad_exit", "exit_code": 3, "transient": True},
    {"kind": "unmetered", "times": ["cpu_seconds"]},
    {"kind": "cancel_error"},
    {"kind": "cancel_error", "times": 0},
    {"kind": "cancel_error", "times": 2},
    {"kind": "cancel_error", "times": -1},
    {"kind": "cancel_error", "times": 1, "hang": True},
    {"kind": "cancel_slow"},
    {"kind": "cancel_slow", "polls": 0},
    {"kind": "cancel_slow", "polls": 1},
    {"kind": "cancel_slow", "polls": 3, "hang": True},
    {"kind": "cancel_ignored"},
    {"kind": "cancel_ignored", "hang": True},
    {"kind": "wrong_identity"},
    {"kind": "patch_report", "patch": {"run": "z"}},
    {"kind": "measure", "metric": "cell_area", "value": 1, "unit": "um^2"},
    {"kind": "read_error"},
    {"kind": "read_error", "times": 0},
    {"kind": "read_error", "times": 2, "transient": True},
]
"""A fault of every kind, and of every member that changes what a job file holds."""

COUNTED = ("cancel_errors", "read_errors")


def as_one(job: dict) -> str:
    """A job file as one text. A count of nothing is the same as no count."""
    return json.dumps(
        {n: v for n, v in job.items() if not (n in COUNTED and v == 0)}, sort_keys=True
    )


def written(tmp_path, fault, durations=range(7), depth: int = 12) -> dict[str, dict]:
    """Every file the worker can leave for a job under ``fault``.

    All orders of up to ``depth`` polls, cancellations and reads, under
    every ``duration_polls`` of ``durations``, each call made on the file
    an earlier call left. The calls that do not write are left out.
    """
    files: dict[str, dict] = {}
    for duration in durations:
        settings = settings_of(fault, duration)
        root = tmp_path / f"d{duration}"
        worker = SimWorker(root, manifest(), settings)
        with contextlib.suppress(WorkerError):
            worker.submit("lease-1", SPEC)
        (path,) = root.glob("*.json")
        first = path.read_text(encoding="utf-8")
        seen, frontier = {first}, [first]
        for _call in range(depth):
            reached = []
            for text in frontier:
                for call in ("poll", "cancel", "read"):
                    path.write_text(text, encoding="utf-8")
                    try:
                        if call == "read":
                            worker.read(ATTEMPT, f"{ATTEMPT}/sta/setup")
                        else:
                            getattr(worker, call)(JOB)
                    except WorkerError:
                        pass
                    now = path.read_text(encoding="utf-8")
                    if now not in seen:
                        seen.add(now)
                        reached.append(now)
            frontier = reached
        for text in seen:
            files[as_one(json.loads(text))] = json.loads(text)
    return files


DOMAIN = {
    "state": ["running", "succeeded", "failed", "cancelled"],
    "polls": [0, 1, 2, 3],
    "code": [..., None, "infrastructure.tool_error", "x.y", "another"],
    "transient": [..., True, False, 1, "yes"],
    "exit_code": [..., None, 0, 1, 3, 7, 9, True],
    "cancel_requested": [..., True],
    "stopping": [..., -1, 0, 1, 2, 3],
    "cancel_errors": [..., 0, 1, 2],
    "read_errors": [..., 0, 1, 2],
}
"""The members the worker writes as a job goes on, and values for each. ``...`` is absent."""


def changed(job: dict):
    """The job with one of those members given another value, for every member and value."""
    for name, values in DOMAIN.items():
        for value in values:
            other = without(job, name) if value is ... else {**job, name: value}
            yield other


@pytest.mark.parametrize("fault", FAULTS, ids=lambda fault: json.dumps(fault)[:46])
def test_sweep_every_file_the_worker_writes_is_one_it_accepts(tmp_path, fault):
    """Nothing is refused that a worker can have left behind, at any step of any job."""
    files = written(tmp_path, fault, durations=range(4), depth=8)
    for job in files.values():
        assert simulated._saved_problem(job) is None, job


@pytest.mark.parametrize("fault", FAULTS, ids=lambda fault: json.dumps(fault)[:46])
def test_sweep_a_file_with_one_or_two_members_changed_is_the_job_s_own_or_is_refused(
    tmp_path, fault
):
    """The rule is exact: what is accepted is what the worker can have written.

    Every file the worker can write for the job, with any one and any two
    of the members it writes along the way set to another value, is either
    another file it can write for that job or a file it refuses. The bounds
    are chosen so that the comparison is complete: the files changed are
    those with at most three polls and counts up to two, and the ones
    compared with go well beyond that.
    """
    files = written(tmp_path, fault)
    checked, seen = 0, set()
    for job in files.values():
        if job["polls"] > 3 or any(job.get(name, 0) > 2 for name in COUNTED):
            continue
        for once in changed(job):
            for twice in (once, *changed(once)):
                text = as_one(twice)
                if text in seen:
                    continue
                seen.add(text)
                checked += 1
                if simulated._saved_problem(twice) is None:
                    assert text in files, twice
    assert checked > 500


@pytest.mark.parametrize(
    "fault", [fault for fault in FAULTS if fault], ids=lambda fault: json.dumps(fault)[:46]
)
def test_sweep_a_file_of_an_older_version_is_still_the_job_s_own(tmp_path, fault):
    """An older version took a fault with a member it did not know, and ran the job as now.

    Its files are the ones of this version with that member in the fault.
    None of them is refused as evidence, whatever the step, and those that
    ended failed or cancelled are answered as they were saved.
    """
    files = written(tmp_path, fault, durations=range(4), depth=8)
    ended_badly = 0
    for job in files.values():
        older = {**job, "fault": {**job["fault"], "old": True}}
        assert simulated._fault_problem(older["fault"]) is not None
        assert simulated._saved_problem(older) is not None
        assert simulated._evidence_problem(older) is None, older
        kept = job["state"] in ("failed", "cancelled")
        assert simulated._ended_as_saved(older) is kept
        ended_badly += kept
    # Three of these faults never let a job end badly: the worker forgot it, ignores every
    # request, or can never be reached with one.
    never = fault["kind"] in ("forget", "cancel_ignored") or (
        fault["kind"] == "cancel_error" and fault.get("times") == -1
    )
    assert bool(ended_badly) is not never


FOUND = [
    # (what, fault, calls before the change, the change). Each is a file the worker cannot
    # write and that was acted on before this review.
    ("ended well with no poll taken", None, "p", {"polls": 0}),
    ("failed with no poll taken", {"kind": "fail"}, "p", {"polls": 0}),
    ("failed, with no fault", None, "p", {"state": "failed", "code": "x", "transient": True}),
    (
        "failed, under a fault that does not fail",
        {"kind": "no_promotion"},
        "p",
        {
            "state": "failed",
            "code": "infrastructure.tool_error",
            "transient": True,
            "exit_code": 1,
        },
    ),
    ("ended well under a fault that fails", {"kind": "fail"}, "", {"state": "succeeded"}),
    (
        "ended well, under a fault that fails, with an exit status",
        {"kind": "fail"},
        "p",
        {"state": "succeeded", "exit_code": 0},
    ),
    ("ended, under hang", {"kind": "hang"}, "p", {"state": "succeeded", "exit_code": 0}),
    (
        "ended, with hang set",
        {"kind": "no_promotion", "hang": True},
        "p",
        {"state": "succeeded", "exit_code": 0},
    ),
    (
        "failed, with hang set",
        {"kind": "fail", "hang": True},
        "pp",
        {
            "state": "failed",
            "code": "infrastructure.tool_error",
            "transient": False,
            "exit_code": 1,
        },
    ),
    ("ended, though forgotten", {"kind": "forget"}, "p", {"state": "succeeded", "exit_code": 0}),
    ("cancelled, though forgotten", {"kind": "forget"}, "c", {"state": "cancelled"}),
    (
        "asked to stop, though forgotten",
        {"kind": "forget"},
        "c",
        {"state": "cancelled", "cancel_requested": True},
    ),
    ("a transient mark the fault does not give", {"kind": "fail"}, "p", {"transient": True}),
    (
        "no transient mark where the fault gives one",
        {"kind": "fail", "transient": True},
        "p",
        {"transient": False},
    ),
    (
        "a transient mark that is no mark",
        {"kind": "fail", "transient": True},
        "p",
        {"transient": 1},
    ),
    ("a failure code the fault does not give", {"kind": "fail"}, "p", {"code": "x.y"}),
    ("an exit status the fault does not give", {"kind": "fail"}, "p", {"exit_code": 0}),
    ("an exit status on a job that ended well", None, "p", {"exit_code": 1}),
    ("an exit status that is no number", None, "p", {"exit_code": False}),
    ("a failure code on a job that ended well", None, "p", {"code": "x.y"}),
    ("a transient mark on a job that ended well", None, "p", {"transient": True}),
    (
        "no transient mark under bad_exit",
        {"kind": "bad_exit", "transient": True},
        "p",
        {"transient": False},
    ),
    ("an outcome on a job that is running", None, "", {"exit_code": 0}),
    ("a transient mark on a job that is running", {"kind": "fail"}, "", {"transient": True}),
    ("an outcome on a job that was cancelled", None, "c", {"exit_code": 0}),
    (
        "a failure saved as cancelled",
        {"kind": "fail", "transient": True},
        "c",
        {"code": "infrastructure.tool_error", "transient": True, "exit_code": 1},
    ),
    ("cancelled, and never asked", None, "", {"state": "cancelled"}),
    ("cancelled, and never asked, after polls", {"kind": "hang"}, "ppp", {"state": "cancelled"}),
    (
        "a read that failed before there was a report",
        {"kind": "read_error"},
        "",
        {"read_errors": 1},
    ),
    (
        "a read that failed on a cancelled job",
        {"kind": "read_error"},
        "c",
        {"read_errors": 1},
    ),
]


@pytest.mark.parametrize(
    ("_what", "fault", "calls", "change"), FOUND, ids=[case[0] for case in FOUND]
)
def test_sweep_what_was_found_and_closed(tmp_path, _what, fault, calls, change):
    settings, path, job = started(tmp_path, fault, calls=calls)
    assert simulated._saved_problem(job) is None, "the file the worker wrote"
    refused(tmp_path, settings, path, {**job, **change})


@pytest.mark.parametrize("member", ["exit_code", "code", "transient"])
def test_sweep_an_outcome_that_is_left_out_is_not_made_up(tmp_path, member):
    settings, path, job = started(tmp_path, {"kind": "fail", "transient": True}, calls="p")
    assert job["state"] == "failed" and member in job
    refused(tmp_path, settings, path, without(job, member))
    settings, path, job = started(tmp_path / "well", None, calls="p")
    assert job["state"] == "succeeded" and "exit_code" in job
    refused(tmp_path / "well", settings, path, without(job, "exit_code"))


@pytest.mark.parametrize("more", [{}, {"old": True}], ids=["this version", "an older version"])
def test_sweep_a_transient_mark_its_fault_does_not_give_never_spends_a_retry(tmp_path, more):
    """Through a resume. The fault says how the job fails, and the file cannot say otherwise."""
    fault = {"kind": "fail", "attempt": "base.0", **more}
    for number, (stated, by_fault) in enumerate(((True, False), (False, True))):
        root = in_flight_on_disk(tmp_path / str(number))
        path, job = saved_job(root)
        saved = as_failed(job, {**fault, "transient": by_fault} if by_fault else fault)
        one_tool_failure(resumed(root, path, {**saved, "transient": stated}))


def test_sweep_the_row_of_the_fourth_review_that_no_version_wrote(tmp_path):
    """``{"kind": "fail", "attempt": ..., "old": true}`` saved with ``transient: true``.

    The review kept this row as its older-version control. An older version
    wrote ``transient`` from the fault, as this one does, so under that
    fault it wrote false. With false the file is the job's own and is
    answered as saved. With true it is not, and no retry is spent on it.
    The control with the mark in the fault is ``test_r4_01_the_transient_
    failure_that_is_the_job_s_own_keeps_its_retry``.
    """
    fault = {"kind": "fail", "attempt": "base.0", "old": True}
    for number, stated in enumerate((True, False)):
        root = in_flight_on_disk(tmp_path / str(number))
        path, job = saved_job(root)
        saved = {**as_failed(job, fault), "transient": stated}
        assert simulated._ended_as_saved(saved) is not stated
        events = resumed(root, path, saved)
        (completion,) = ended(events, "base.0")
        assert completion["transient"] is False and dispatched(events) == ["base.0"]
        assert len(events) == 8


def test_sweep_a_job_is_the_job_of_its_lease(tmp_path):
    """The worker names a job after its lease. A file that says otherwise names no job."""
    settings, path, job = started(tmp_path)
    for other in ("job-lease-2", "job-", "lease-1", "job-lease-1 "):
        path.write_text(json.dumps({**job, "job": other}), encoding="utf-8")
        found = path.read_bytes()
        assert simulated._job_of(path.read_text(encoding="utf-8")) is None
        worker = SimWorker(tmp_path / "worker", manifest(), settings)
        for call in (
            lambda worker=worker: worker.lookup("lease-1"),
            lambda worker=worker: worker.submit("lease-1", SPEC),
            lambda worker=worker: worker.poll(JOB),
            lambda worker=worker: worker.cancel(JOB),
        ):
            with pytest.raises(WorkerError, match="cannot be read") as unread:
                call()
            assert unread.value.transient is False
        assert path.read_bytes() == found and worker.submissions == []


def test_sweep_such_a_file_stops_the_controller_as_one_that_is_not_json_does(tmp_path, capsys):
    root = in_flight_on_disk(tmp_path)
    path, job = saved_job(root)
    path.write_text(json.dumps({**job, "job": "job-of-another-lease"}), encoding="utf-8")
    before = on_disk(root)
    for _again in range(2):
        assert main(["resume", str(root)]) == 4
        assert "the worker cannot say what it holds for base.0" in capsys.readouterr().err
    now = on_disk(root)
    assert now["jobs"] == before["jobs"] and dispatched(now["events"]) == ["base.0"]


def test_sweep_a_report_is_read_from_the_file_the_worker_keeps_the_job_in(tmp_path):
    """A second file of the same job, as it was at an earlier step, under another name.

    ``read`` looks through the worker's directory for the job of an
    attempt. It took the first file that held one, counted the failed read
    there and saved that over the job's own file, whose count went back.
    """
    fault = {"kind": "read_error", "times": 2}
    settings, path, job = started(tmp_path, fault, calls="p")
    earlier = path.read_bytes()
    assert job["state"] == "succeeded" and "read_errors" not in job

    def read() -> str:
        return SimWorker(tmp_path / "worker", manifest(), settings).read(
            ATTEMPT, f"{ATTEMPT}/sta/setup"
        )

    for _failure in range(2):
        with pytest.raises(WorkerError, match="cannot read"):
            read()
    own = path.read_bytes()
    assert json.loads(own)["read_errors"] == 2 and read()
    stray = path.with_name("0.json")  # sorts before every name the worker gives a file
    stray.write_bytes(earlier)
    for _again in range(3):
        assert read() == f"simulated report {ATTEMPT}/sta/setup for {ATTEMPT}\n"
        assert path.read_bytes() == own and stray.read_bytes() == earlier


CANNOT_OCCUR = [
    # A file the worker does not write, that is read as one it does write: no call answers
    # differently for it. These are kept as they are.
    (
        "a count of nothing, written out",
        {"kind": "cancel_error", "times": 2},
        "",
        {"cancel_errors": 0},
    ),
    ("a count of nothing, under read_error", {"kind": "read_error"}, "p", {"read_errors": 0}),
    ("a member the worker does not know", None, "p", {"note": "kept"}),
    ("another member the worker does not know", {"kind": "hang"}, "pp", {"stopped": True}),
]


@pytest.mark.parametrize(
    ("_what", "fault", "calls", "change"), CANNOT_OCCUR, ids=[case[0] for case in CANNOT_OCCUR]
)
def test_sweep_what_is_read_as_a_file_the_worker_writes(tmp_path, _what, fault, calls, change):
    """Checked, and left: the answers are those for the file without the member."""
    settings, path, job = started(tmp_path, fault, calls=calls)
    plain = [SimWorker(tmp_path / "worker", manifest(), settings).lookup("lease-1")]
    plain.append(SimWorker(tmp_path / "worker", manifest(), settings).submit("lease-1", SPEC))
    path.write_text(json.dumps({**job, **change}), encoding="utf-8")
    assert simulated._saved_problem({**job, **change}) is None
    worker = SimWorker(tmp_path / "worker", manifest(), settings)
    assert [worker.lookup("lease-1"), worker.submit("lease-1", SPEC)] == plain


def test_sweep_the_outcome_is_written_and_checked_by_one_function(tmp_path):
    """What ``_advance`` saves when a job ends is what a saved job is held to."""
    for number, fault in enumerate(FAULTS):
        _settings, _path, job = started(tmp_path / str(number), fault, calls="p")
        stated = {name: job[name] for name in simulated.OUTCOME if name in job}
        assert stated == simulated._ending(job["state"], job["fault"]), fault
    assert simulated._ending("running", None) == simulated._ending("cancelled", None) == {}
    assert simulated._ending("succeeded", None) == {"exit_code": 0}
    assert simulated._ending("failed", {"kind": "fail"}) == {
        "code": "infrastructure.tool_error",
        "transient": False,
        "exit_code": 1,
    }
    assert not simulated._same(True, 1) and not simulated._same(0, False)
    assert simulated._same(1, 1.0) and simulated._same({"a": [1, "x"]}, {"a": [1.0, "x"]})
    assert not simulated._same("1", 1) and not simulated._same(None, False)


def test_sweep_the_engine_document_states_the_whole_rule():
    text = guide()
    for phrase in (
        "held to the course of a job as a whole",
        "took at least one poll",
        "It failed if and only if its fault is `fail`",
        "the outcome its fault gives",
        "A job is cancelled only by a request",
        "is the job of its lease",
        "`duration_polls`",
    ):
        assert phrase in text, phrase
