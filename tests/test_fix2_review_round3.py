# SPDX-License-Identifier: Apache-2.0
"""Regressions for the third review of pull request 41.

``test_r3_01``: a job file that is not evidence of the job that was started
does not decide how that job ended. Which of two repeated values a reader
keeps must not spend a retry.

``test_r3_02``: a record is the same record however a file spells it, and so
is the report that is made from it, byte for byte.

Both sections start from the reproduction in the review. Nothing that this
change adds is imported by name, so that the file is collected on the
reviewed commit as well and its cases fail there, one by one.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from conftest import ROOT
from pilot.canonical import digest
from pilot.controller.store import CampaignStore
from pilot.workers import sim as simulated
from pilot.workers.base import JobSpec, WorkerError
from pilot.workers.sim import SimWorker
from support.harness import manifest
from test_post_merge_findings import (
    dispatched,
    ended,
    in_flight_at,
    in_flight_on_disk,
    knob_of,
    main,
    on_disk,
)

DOCS = ROOT / "docs"
TOOL_FAILURE = ("failed", "infrastructure.tool_error", False)


def guide() -> str:
    return " ".join((DOCS / "engine.md").read_text(encoding="utf-8").split())


def saved_job(root, attempt: str = "base.0") -> tuple[Path, dict]:
    for path in (root / "worker").glob("*.json"):
        job = json.loads(path.read_text(encoding="utf-8"))
        if job["record"]["attempt"] == attempt:
            return path, job
    raise AssertionError(f"no job of {attempt}")


def as_failed(job: dict, transient: bool) -> dict:
    """The job as the worker saves one that a ``fail`` fault ended, as in the review."""
    job.update(
        polls=5,
        state="failed",
        code="infrastructure.tool_error",
        exit_code=1,
        fault={"kind": "fail", "attempt": job["record"]["attempt"], "transient": transient},
    )
    job.pop("transient", None)
    return job


def appended(job: dict, *values: str) -> str:
    """The job as text, with ``transient`` stated once for every value, in that order."""
    stated = "".join(f', "transient": {value}' for value in values)
    return json.dumps(job)[:-1] + stated + "}"


def restated(text: str, member: str, first: str, second: str) -> str:
    """``text`` with the one ``member`` of the job stated twice: ``first``, then ``second``."""
    stated = [at for at in range(len(text)) if text.startswith(f'"{member}": ', at)]
    assert stated, member
    start = stated[-1]  # the job's own: a fault states "transient" as well, and earlier
    end = start + len(f'"{member}": ')
    depth, quoted, at = 0, False, end
    while at < len(text):
        char = text[at]
        if quoted:
            at += 1 if char == "\\" else 0
            quoted = char != '"'
        elif char == '"':
            quoted = True
        elif char in "{[":
            depth += 1
        elif char in "}]" and depth:
            depth -= 1
        elif char in ",}" and not depth:
            break
        at += 1
    return f'{text[:start]}"{member}": {first}, "{member}": {second}{text[at:]}'


def resumed(root, path: Path, text: str) -> dict:
    """Write the job, resume twice. What the ledger holds, which the second resume left alone."""
    path.write_text(text, encoding="utf-8")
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
    return first


def outcome(events, attempt: str = "base.0") -> tuple:
    (completion,) = ended(events, attempt)
    return completion["status"], completion.get("code"), completion.get("transient")


def one_tool_failure(events, attempt: str = "base.0") -> None:
    (completion,) = ended(events, attempt)
    assert outcome(events, attempt) == TOOL_FAILURE
    assert "report" not in completion
    assert f"{attempt}.r1" not in dispatched(events), "and no retry was spent on it"
    assert dispatched(events).count(attempt) == 1


# == r3-01 == a file that is not evidence of the job does not decide how it ended ============


@pytest.mark.parametrize(
    ("flags", "events", "jobs"),
    [
        (("false",), 8, ["base.0"]),
        (("true",), 27, ["base.0", "base.0.r1", "var.1", "var.2"]),
        (("false", "true"), 8, ["base.0"]),
        (("true", "false"), 8, ["base.0"]),
    ],
    ids=["false", "true", "false, true", "true, false"],
)
def test_r3_01_the_reproduction_of_the_finding(tmp_path, capsys, flags, events, jobs):
    """A failed baseline with ``transient`` stated once, and twice in either order."""
    root = in_flight_on_disk(tmp_path)
    path, job = saved_job(root)
    text = appended(as_failed(job, flags == ("true",)), *flags)
    ledger = resumed(root, path, text)["events"]
    assert "Traceback" not in capsys.readouterr().err
    assert (len(ledger), dispatched(ledger)) == (events, jobs)
    if len(flags) == 2:
        one_tool_failure(ledger)
    else:
        assert outcome(ledger) == ("failed", "infrastructure.tool_error", flags == ("true",))


def in_both_orders(tmp_path, member: str, one: str, other: str, transient: bool = True):
    """The ledgers of two campaigns whose job states ``member`` twice, one way and the other."""
    ledgers = []
    for number, (first, second) in enumerate(((one, other), (other, one))):
        root = in_flight_on_disk(tmp_path / str(number))
        path, job = saved_job(root)
        if member == "record":  # the record itself, twice over and alike
            first = second = json.dumps(job["record"])
        text = json.dumps({**as_failed(job, transient), "transient": transient})
        ledgers.append(resumed(root, path, restated(text, member, first, second))["events"])
    return ledgers


REPEATED = [
    ("transient", "true", "false"),
    ("state", '"running"', '"failed"'),
    ("state", '"failed"', '"cancelled"'),
    ("state", '"failed"', '"failed"'),
    ("state", '"succeeded"', '"failed"'),
    ("code", '"infrastructure.tool_error"', '"infrastructure.timeout"'),
    ("code", '"infrastructure.tool_error"', '"infrastructure.tool_error"'),
    ("exit_code", "1", "0"),
    ("exit_code", "1", "null"),
    ("polls", "5", "6"),
    ("polls", "5", "5"),
    ("fault", '{"kind": "fail", "attempt": "base.0", "transient": true}', "null"),
    (
        "fault",
        '{"kind": "fail", "attempt": "base.0", "transient": true}',
        '{"kind": "fail", "attempt": "base.0", "transient": false}',
    ),
    ("record", "", ""),  # the record itself, twice over and alike
    ("seed", "1", "1"),  # a member of the record
    ("kind", '"fail"', '"fail"'),  # and one of the fault
]


@pytest.mark.parametrize(
    ("member", "one", "other"), REPEATED, ids=[f"{m}: {a}, {b}"[:40] for m, a, b in REPEATED]
)
def test_r3_01_the_order_of_a_repeated_member_never_changes_the_outcome(
    tmp_path, member, one, other
):
    """Saved as a transient failure. Whatever is stated twice: one tool failure, no retry."""
    first, second = in_both_orders(tmp_path, member, one, other)
    for ledger in (first, second):
        one_tool_failure(ledger)
        assert len(ledger) == 8 and ledger[-1]["kind"] == "nomination"
    assert [(e["kind"], e.get("attempt")) for e in first] == [
        (e["kind"], e.get("attempt")) for e in second
    ]


def seed_of_another(job):
    job["record"]["seed"] = 22


def config_of_another(job):
    job["record"]["config"] = {"place.density": 0.6}


def fault_of_another(job):
    job["fault"]["attempt"] = "var.2"


def count_below_zero(job):
    job["cancel_errors"] = -1


def count_of_no_fault(job):
    job["read_errors"] = 0


def stopping_unasked(job):
    job["stopping"] = 1


def polls_below_zero(job):
    job["polls"] = -1


def polls_as_text(job):
    job["polls"] = "5"


def asked_to_stop_in_words(job):
    job["cancel_requested"] = "yes"


NOT_THE_JOB_S_OWN = [
    seed_of_another,
    config_of_another,
    fault_of_another,
    count_below_zero,
    count_of_no_fault,
    stopping_unasked,
    polls_below_zero,
    polls_as_text,
    asked_to_stop_in_words,
]


@pytest.mark.parametrize("state", ["failed", "cancelled"])
@pytest.mark.parametrize("change", NOT_THE_JOB_S_OWN, ids=lambda change: change.__name__)
def test_r3_01_no_other_file_that_is_not_the_job_s_own_decides_how_it_ended(
    tmp_path, change, state
):
    """Every other reason the worker has not to act on a job, saved as ended and transient.

    The exception for a job that already ended is the same one, so it was
    open to all of them: a record of another job, a fault of another
    attempt and counts the job cannot have reached each spent the retry.
    """
    root = in_flight_on_disk(tmp_path)
    path, job = saved_job(root)
    job = {**as_failed(job, True), "transient": True, "state": state}
    change(job)
    ledger = resumed(root, path, json.dumps(job))["events"]
    one_tool_failure(ledger)
    assert len(ledger) == 8


def test_r3_01_the_ordinary_failure_and_the_transient_one_are_as_they_were(tmp_path):
    """The controls: a file that is the job's own says how the job ended, and is believed."""
    for number, (transient, events) in enumerate(((False, 8), (True, 27))):
        root = in_flight_on_disk(tmp_path / str(number))
        path, job = saved_job(root)
        text = json.dumps({**as_failed(job, transient), "transient": transient})
        ledger = resumed(root, path, text)["events"]
        assert outcome(ledger) == ("failed", "infrastructure.tool_error", transient)
        assert len(ledger) == events
        assert ("base.0.r1" in dispatched(ledger)) is transient, "one retry, when it was earned"
        if transient:
            assert outcome(ledger, "base.0.r1")[0] == "succeeded"


LEGACY = [
    # What a "fail" fault stated beside its members, which this version refuses. An older
    # version read the members it knew and ended the job as they say (review round 4: the
    # outcome a file states is the one its fault gives, so "transient" is stated there).
    {"nonsense": 1},
    {"hang": 0},  # not true or false, and not set either
    {"check": "sta.setup"},  # a member of another kind
    {"times": None},
]


@pytest.mark.parametrize("more", LEGACY, ids=lambda more: str(sorted(more)))
@pytest.mark.parametrize("transient", [True, False])
def test_r3_01_an_unambiguous_failure_of_an_older_version_stays_as_it_was_saved(
    tmp_path, more, transient
):
    """Its fault is one this version refuses, and the file is the job's own in all else."""
    root = in_flight_on_disk(tmp_path)
    path, job = saved_job(root)
    job = {**as_failed(job, transient), "transient": transient}
    job["fault"] = {**job["fault"], **more}
    assert simulated._fault_problem(job["fault"]) is not None
    assert not SimWorker._usable(job)
    ledger = resumed(root, path, json.dumps(job))["events"]
    assert outcome(ledger) == ("failed", "infrastructure.tool_error", transient)
    assert ("base.0.r1" in dispatched(ledger)) is transient


@pytest.mark.parametrize("more", LEGACY[:2], ids=["a member more", "a member mistyped"])
def test_r3_01_and_that_failure_too_once_its_file_states_a_member_twice(tmp_path, more):
    """The exception is for a file that is otherwise the job's own. This one is not."""
    root = in_flight_on_disk(tmp_path)
    path, job = saved_job(root)
    job = as_failed(job, True)
    job["fault"] = {**job["fault"], **more}
    ledger = resumed(root, path, appended(job, "false", "true"))["events"]
    one_tool_failure(ledger)


def test_r3_01_a_later_attempt_is_not_retried_either_and_the_campaign_goes_on(tmp_path):
    ledgers = []
    for number, flags in enumerate((("false", "true"), ("true", "false"))):
        root = in_flight_at(tmp_path / str(number), "var.1")
        path, job = saved_job(root, "var.1")
        ledger = resumed(root, path, appended(as_failed(job, False), *flags))["events"]
        one_tool_failure(ledger, "var.1")
        later = dispatched(ledger)[2:]
        assert later and {outcome(ledger, attempt)[0] for attempt in later} == {"succeeded"}
        ledgers.append([(event["kind"], event.get("attempt")) for event in ledger])
    assert ledgers[0] == ledgers[1]


def a_saved_failure(tmp_path, transient: bool = True):
    worker = SimWorker(tmp_path / "worker", manifest(), {"duration_polls": 1})
    spec = JobSpec("demo-01", "sha256:" + "ab" * 32, "var.1", "variant", "base.0", {}, 1)
    status = worker.submit("lease-1", spec)
    (path,) = (tmp_path / "worker").glob("*.json")
    job = as_failed(json.loads(path.read_text(encoding="utf-8")), transient)
    return worker, spec, status, path, {**job, "transient": transient}


def answers(tmp_path, spec, status) -> list:
    """Every call that answers for the job, twice by one worker and again by a new one."""
    given = []
    for _worker in range(2):
        worker = SimWorker(tmp_path / "worker", manifest(), {"duration_polls": 1})
        given += [
            worker.lookup("lease-1"),
            worker.submit("lease-1", spec),
            worker.poll(status.job),
            worker.cancel(status.job),
            worker.poll(status.job),
            worker.lookup("lease-1"),
        ]
        with pytest.raises(WorkerError):
            worker.read("var.1", "var.1/sta/setup")
        assert worker.submissions == []
    return given


DIRECT = [
    ("transient", "true", "false"),
    ("transient", "false", "true"),
    ("state", '"running"', '"failed"'),
    ("state", '"failed"', '"running"'),
    ("state", '"cancelled"', '"failed"'),
    ("code", '"infrastructure.tool_error"', '"infrastructure.timeout"'),
    ("exit_code", "1", "0"),
    ("polls", "5", "6"),
    ("fault", '{"kind": "fail", "attempt": "var.1", "transient": true}', "null"),
]


@pytest.mark.parametrize(
    ("member", "first", "second"), DIRECT, ids=[f"{m}: {a}, {b}"[:40] for m, a, b in DIRECT]
)
def test_r3_01_every_call_of_the_worker_gives_the_one_answer(tmp_path, member, first, second):
    _worker, spec, status, path, job = a_saved_failure(tmp_path)
    path.write_text(restated(json.dumps(job), member, first, second), encoding="utf-8")
    found = path.read_bytes()
    given = answers(tmp_path, spec, status)
    assert all(answer == given[0] for answer in given)
    answer = given[0]
    assert (answer.job, answer.lease, answer.spec) == (status.job, "lease-1", spec.digest())
    assert (answer.state, answer.code, answer.transient) == TOOL_FAILURE
    assert answer.exit_code is None and answer.report is None
    assert path.read_bytes() == found


@pytest.mark.parametrize("state", ["failed", "cancelled"])
@pytest.mark.parametrize("change", NOT_THE_JOB_S_OWN, ids=lambda change: change.__name__)
def test_r3_01_and_the_same_answer_for_every_other_reason(tmp_path, change, state):
    _worker, spec, status, path, job = a_saved_failure(tmp_path)
    job["state"] = state
    change(job)
    path.write_text(json.dumps(job), encoding="utf-8")
    found = path.read_bytes()
    given = answers(tmp_path, spec, status)
    assert all(answer == given[0] for answer in given)
    assert (given[0].state, given[0].code, given[0].transient) == TOOL_FAILURE
    assert given[0].exit_code is None and given[0].report is None
    assert path.read_bytes() == found


@pytest.mark.parametrize("transient", [True, False])
def test_r3_01_a_failure_that_is_the_job_s_own_is_answered_as_saved(tmp_path, transient):
    """The direct controls: the ordinary failure, the transient one and the older version's."""
    _worker, spec, status, path, job = a_saved_failure(tmp_path, transient)
    older = {**job, "fault": {**job["fault"], "nonsense": 1}}
    for saved in (job, older):
        path.write_text(json.dumps(saved), encoding="utf-8")
        given = answers(tmp_path, spec, status)
        assert all(answer == given[0] for answer in given)
        assert (given[0].state, given[0].code, given[0].transient, given[0].exit_code) == (
            "failed",
            "infrastructure.tool_error",
            transient,
            1,
        )
    # Cancelled while it ran: a job that was stopped states no outcome (review round 4).
    stopped = {name: value for name, value in older.items() if name not in simulated.OUTCOME}
    stopped.update(polls=0, state="cancelled", cancel_requested=True)
    path.write_text(json.dumps(stopped), encoding="utf-8")
    given = answers(tmp_path, spec, status)
    assert all(answer == given[0] for answer in given)
    assert (given[0].state, given[0].code, given[0].transient, given[0].exit_code) == (
        "cancelled",
        None,
        False,
        None,
    )


def test_r3_01_the_rule_is_one_function_of_the_saved_job(tmp_path):
    _worker, _spec, _status, _path, job = a_saved_failure(tmp_path)
    older = {**job, "fault": {**job["fault"], "nonsense": 1}}
    assert simulated._saved_problem(job) is None
    assert simulated._saved_problem(older) is not None and simulated._ended_as_saved(older)
    for state in ("running", "succeeded"):
        assert not simulated._ended_as_saved({**older, "state": state})
    for change in NOT_THE_JOB_S_OWN:
        changed = json.loads(json.dumps(older))
        change(changed)
        assert not simulated._ended_as_saved(changed), change.__name__
    twice = simulated._job_of(appended({**older, "transient": True}, "false"))
    assert twice is not None and not simulated._ended_as_saved(twice)


def test_r3_01_the_engine_document_states_the_rule():
    text = guide()
    for phrase in (
        "No other file decides how its job ended",
        "which of two values a reader keeps",
        "never spends a retry",
    ):
        assert phrase in text, phrase


# == r3-02 == the same record gives the same report, however a file spells it =================

SEED_1 = ["1", "1.0e0", "1.00", "1.0", "1E0", "10e-1", "0.1e1", "1"]
"""One number. The first and the last are how the worker writes it."""

ANOTHER_SEED = ["2", "1.5", "1.0000000001", "-1", "0", "11", "true", '"1"', "null", "[1]"]


def a_finished_job(tmp_path, record: dict | None = None, **config):
    worker = SimWorker(tmp_path / "worker", record or manifest())
    spec = JobSpec("demo-01", "sha256:" + "ab" * 32, "base.0", "baseline", None, config, 1)
    first = worker.poll(worker.submit("lease-1", spec).job)
    assert first.state == "succeeded" and first.report["run"] == "run-1"
    (path,) = (tmp_path / "worker").glob("*.json")
    return spec, first, path, record or manifest()


def respelt(path: Path, raw: str, stated: str, spelling: str) -> None:
    assert raw.count(stated) == 1, stated
    member = stated.rsplit(": ", 1)[0]
    path.write_text(raw.replace(stated, f"{member}: {spelling}"), encoding="utf-8")


def test_r3_02_the_reproduction_of_the_finding(tmp_path):
    """One lease, one seed in several spellings: one run, one report, one digest."""
    spec, first, path, record = a_finished_job(tmp_path)
    raw = path.read_text(encoding="utf-8")
    for spelling in ("1", "1.0e0", "1.00", "1"):
        respelt(path, raw, '"seed": 1', spelling)
        result = SimWorker(tmp_path / "worker", record).lookup("lease-1")
        assert first.spec == result.spec == spec.digest()
        assert result.report["run"] == "run-1", spelling
        assert result.report == first.report and digest(result.report) == digest(first.report)


@pytest.mark.parametrize("spelling", SEED_1)
def test_r3_02_every_reader_of_every_spelling_of_the_seed_gives_the_same_report(tmp_path, spelling):
    """A worker that saw the job start and a new one; every call that answers with a report."""
    spec, first, path, record = a_finished_job(tmp_path)
    raw = path.read_text(encoding="utf-8")
    text = first.report
    read = SimWorker(tmp_path / "worker", record).read("base.0", "base.0/sta/setup")
    respelt(path, raw, '"seed": 1', spelling)
    found = path.read_bytes()
    for worker in (SimWorker(tmp_path / "worker", record), SimWorker(tmp_path / "worker", record)):
        for result in (
            worker.lookup("lease-1"),
            worker.poll(first.job),
            worker.submit("lease-1", spec),
            worker.cancel(first.job),
        ):
            assert result.state == "succeeded" and result.spec == spec.digest()
            assert result.report == text
            assert json.dumps(result.report, sort_keys=True) == json.dumps(text, sort_keys=True)
            assert digest(result.report) == digest(text)
            assert type(result.report["run"]) is str and result.report["run"] == "run-1"
        assert worker.read("base.0", "base.0/sta/setup") == read
    assert path.read_bytes() == found, "a job that ended is not rewritten for being read"


@pytest.mark.parametrize("spelling", ANOTHER_SEED)
def test_r3_02_another_value_of_the_seed_is_still_another_record(tmp_path, spelling):
    spec, first, path, record = a_finished_job(tmp_path)
    respelt(path, path.read_text(encoding="utf-8"), '"seed": 1', spelling)
    found = path.read_bytes()
    for worker in (SimWorker(tmp_path / "worker", record), SimWorker(tmp_path / "worker", record)):
        result = worker.lookup("lease-1")
        assert (result.state, result.code, result.transient) == TOOL_FAILURE
        assert result.report is None and result.spec == spec.digest()
        assert worker.poll(first.job) == result
    assert path.read_bytes() == found


@pytest.mark.parametrize("spelling", SEED_1)
def test_r3_02_a_seed_respelt_while_the_job_runs_ends_in_the_same_report(tmp_path, spelling):
    """Saved as running: the job goes on, is rewritten by the worker, and reports alike."""
    settings = {"duration_polls": 2}
    reference = SimWorker(tmp_path / "reference", manifest(), settings)
    worker = SimWorker(tmp_path / "worker", manifest(), settings)
    spec = JobSpec("demo-01", "sha256:" + "ab" * 32, "base.0", "baseline", None, {}, 1)
    expected = [reference.submit("lease-1", spec)]
    status = worker.submit("lease-1", spec)
    (path,) = (tmp_path / "worker").glob("*.json")
    respelt(path, path.read_text(encoding="utf-8"), '"seed": 1', spelling)
    given = [SimWorker(tmp_path / "worker", manifest(), settings).lookup("lease-1")]
    for _poll in range(3):
        expected.append(reference.poll(status.job))
        given.append(SimWorker(tmp_path / "worker", manifest(), settings).poll(status.job))
    assert given == expected and given[-1].state == "succeeded"
    assert digest(given[-1].report) == digest(expected[-1].report)


CONFIGS = [
    # (the platform's first knob, the value dispatched, how the file states it, its spellings)
    ((0.3, 0.9, "number"), 0.6, "0.6", ["0.6", "6e-1", "0.60", "6.0E-1", "0.06e1", "60e-2"]),
    ((0.0, 4.0, "number"), 2.0, "2.0", ["2.0", "2", "2e0", "0.2e1", "2.000", "20E-1"]),
    ((0, 10, "integer"), 3, "3", ["3", "3.0", "3e0", "0.3e1", "30e-1"]),
    ((-4, 4, "integer"), -2, "-2", ["-2", "-2.0", "-2e0", "-0.2e1"]),
    ((-1.0, 1.0, "number"), 0.0, "0.0", ["0.0", "0", "0e0", "0.000", "-0.0", "-0"]),
]


@pytest.mark.parametrize(
    ("knob", "value", "stated", "spellings"), CONFIGS, ids=[str(case[1]) for case in CONFIGS]
)
def test_r3_02_a_knob_s_value_in_any_spelling_gives_the_same_report(
    tmp_path, knob, value, stated, spellings
):
    """The other numbers of a record that reach a report: the configuration."""
    spec, first, path, record = a_finished_job(tmp_path, knob_of(*knob), **{"place.density": value})
    raw = path.read_text(encoding="utf-8")
    for spelling in spellings:
        respelt(path, raw, f'"place.density": {stated}', spelling)
        assert digest(json.loads(path.read_text(encoding="utf-8"))["record"]) == spec.digest()
        for _worker in range(2):
            result = SimWorker(tmp_path / "worker", record).lookup("lease-1")
            assert result.state == "succeeded" and result.report == first.report, spelling
            assert json.dumps(result.report) == json.dumps(first.report), spelling
            assert digest(result.report) == digest(first.report), spelling


def test_r3_02_a_seed_given_as_a_whole_double_is_the_seed_from_the_first_answer(tmp_path):
    """Before anything is saved, too: the report of a job never depends on where it was read."""
    worker = SimWorker(tmp_path / "worker", manifest(), {"duration_polls": 0})
    whole = JobSpec("demo-01", "sha256:" + "ab" * 32, "base.0", "baseline", None, {}, 1)
    double = JobSpec("demo-01", "sha256:" + "ab" * 32, "base.0", "baseline", None, {}, 1.0)
    assert whole.digest() == double.digest()
    first = worker.poll(worker.submit("lease-1", double).job)
    again = SimWorker(tmp_path / "worker", manifest(), {"duration_polls": 0}).lookup("lease-1")
    reference = SimWorker(tmp_path / "reference", manifest(), {"duration_polls": 0})
    expected = reference.poll(reference.submit("lease-1", whole).job)
    assert first.report["run"] == again.report["run"] == "run-1"
    assert digest(first.report) == digest(again.report) == digest(expected.report)


def test_r3_02_an_attempt_and_a_knob_s_name_have_one_value_however_they_are_escaped(tmp_path):
    """Text is compared as text, so an escape cannot make a second spelling of a report."""
    _spec, first, path, record = a_finished_job(tmp_path, **{"place.density": 0.6})
    raw = path.read_text(encoding="utf-8")
    escaped = raw.replace('"attempt": "base.0"', '"attempt": "base\\u002e0"').replace(
        '"place.density": 0.6', '"place\\u002edensity": 0.6'
    )
    assert escaped != raw and json.loads(escaped) == json.loads(raw)
    path.write_text(escaped, encoding="utf-8")
    result = SimWorker(tmp_path / "worker", record).lookup("lease-1")
    assert result.report == first.report and digest(result.report) == digest(first.report)
    assert result.report["graph"] == "g-base.0"


RECORDED = (
    "config",
    "eligible",
    "exit_code",
    "failed_checks",
    "finding",
    "improved",
    "job",
    "lease",
    "promoted",
    "purpose",
    "reason",
    "report",
    "seed",
    "spec",
    "status",
)
"""The members of an event that do not depend on when a campaign ran."""


def finished_campaign(tmp_path, spelling: str | None) -> tuple[list, dict, str, list[dict]]:
    """Resume a campaign that died with its baseline in flight.

    What its ledger recorded, the report of the baseline and the digest it
    is kept under, and every graded result. A result is stamped with when
    the job started and finished, so it is returned without the two times,
    and the ledger with the members of ``RECORDED`` only: the others are
    digests of what holds such a time.
    """
    root = in_flight_on_disk(tmp_path)
    path, _job = saved_job(root)
    if spelling is not None:
        respelt(path, path.read_text(encoding="utf-8"), '"seed": 1', spelling)
    assert main(["resume", str(root)]) == 0
    first = on_disk(root)
    assert main(["resume", str(root)]) == 0
    assert on_disk(root) == first
    store = CampaignStore.open(root)
    try:
        events = store.events()
        (completion,) = ended(events, "base.0")
        report = store.get_record(completion["report"])
        results = [
            {
                member: value
                for member, value in store.get_record(event["payload"]["result"]).items()
                if member not in ("started", "finished")
            }
            for event in events
            if "result" in event["payload"]
        ]
        assert store.verify() is None
    finally:
        store.close()
    recorded = [
        (
            event["kind"],
            event.get("attempt"),
            {member: value for member, value in event["payload"].items() if member in RECORDED},
        )
        for event in events
    ]
    return recorded, report, completion["report"], results


@pytest.mark.parametrize("spelling", SEED_1[1:-1])
def test_r3_02_through_an_interrupted_resume_the_evidence_is_the_same(tmp_path, spelling):
    """Not only 24 events either way: the same report under the same digest, and all after it."""
    recorded, report, name, results = finished_campaign(tmp_path / "control", None)
    respelt_recorded, respelt_report, respelt_name, respelt_results = finished_campaign(
        tmp_path / "respelt", spelling
    )
    assert len(recorded) == len(respelt_recorded) == 24
    assert report["run"] == respelt_report["run"] == "run-1"
    assert respelt_report == report and respelt_name == name
    assert digest(respelt_report) == digest(report)
    assert respelt_recorded == recorded, "the ledgers agree, event for event"
    assert results and respelt_results == results, "and so does every graded result"


def test_r3_02_the_canonical_record_is_what_a_report_is_made_from():
    record = {"attempt": "base.0", "config": {"place.density": 2.0, "x": 6e-1}, "seed": 1.0}
    canonical = simulated._canonical(record)
    assert canonical == {"attempt": "base.0", "config": {"place.density": 2, "x": 0.6}, "seed": 1}
    assert type(canonical["seed"]) is int and type(canonical["config"]["place.density"]) is int
    assert digest(canonical) == digest(record)


def test_r3_02_the_engine_document_states_the_rule():
    text = guide()
    for phrase in (
        "the canonical form of the record",
        "byte for byte, however the file spells",
        "`run-1`",
    ):
        assert phrase in text, phrase
