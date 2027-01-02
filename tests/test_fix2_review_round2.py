# SPDX-License-Identifier: Apache-2.0
"""Regressions for the second review of pull request 41 and for issues 44, 45 and 46.

``test_r2_01`` to ``test_r2_03`` are the three findings of the review, on the
binding ``run`` writes and on the bound of the simulated costs. ``test_i44``,
``test_i45`` and ``test_i46`` are the post-merge findings on what ``resume``
and the simulated worker take from saved files: the record of a job, the
policy command, and the counts of a job. Each section starts from the
reproduction that was filed.

Everything here runs on the public simulated fixtures. Nothing that this
change adds is imported by name, so that the file is collected on the
reviewed commit as well and its cases fail there, one by one.
"""

from __future__ import annotations

import json
import math
import sys
from pathlib import Path

import pytest

from conftest import ROOT
from pilot.canonical import FormatError, digest, strict_loads
from pilot.cli import campaign as cli
from pilot.contracts import check_record
from pilot.controller.store import CampaignStore
from pilot.workers import base as worker_base
from pilot.workers import sim as simulated
from pilot.workers.base import JobSpec, WorkerError, identity_problem
from pilot.workers.sim import SimWorker
from support.harness import manifest
from test_post_merge_findings import (
    FIVE_POLLS,
    MARKER,
    POLICY,
    SIM_POLICY,
    a_job,
    dispatched,
    ended,
    goes_on_from,
    in_flight_at,
    in_flight_on_disk,
    job_file,
    knob_of,
    ledger_of,
    main,
    on_disk,
    refused_twice,
    run_of,
    save_raw,
    save_settings,
    sim_command,
    watched,
)
from test_recovery import GRID

DOCS = ROOT / "docs"
CEILING = 10**15
"""The largest simulated cost the engine guide promises."""


def guide() -> str:
    return " ".join((DOCS / "engine.md").read_text(encoding="utf-8").split())


def printed(capsys) -> str:
    out = capsys.readouterr()
    return out.err + out.out


# == r2-01 == the binding is checked as the file it will be, before a campaign exists ========


def nested(levels: int, inside=1):
    for _level in range(levels):
        inside = [inside]
    return inside


def deep(levels: int, inside=1) -> dict:
    """Settings with a fault no attempt uses, whose payload is ``levels`` lists deep."""
    patch = {"x": nested(levels, inside)}
    return {"faults": [{"kind": "patch_report", "attempt": "unused", "patch": patch}]}


@pytest.mark.parametrize(("levels", "usable"), [(58, True), (59, False), (60, False)])
def test_r2_01_the_reproduction_of_the_finding(tmp_path, capsys, levels, usable):
    """58, 59 and 60 nested lists: every settings file is one the strict reader takes."""
    settings = deep(levels)
    command, root = sim_command(tmp_path, settings)
    assert strict_loads((tmp_path / "sim.json").read_bytes()) == settings
    status = main(command)
    said = printed(capsys)
    assert "Traceback" not in said
    if usable:
        assert status == 0
        events = ledger_of(root)
        assert events[-1]["kind"] == "nomination"
        for _again in range(2):
            assert main(["resume", str(root)]) == 0, "what run accepted, resume reads"
            assert ledger_of(root) == events
        return
    assert status == 2 and not root.exists(), "refused before the campaign directory exists"
    assert "cannot start the campaign" in said and "run.json" in said
    assert "format.not_json: nesting is too deep" in said and "Nothing was created" in said


@pytest.mark.parametrize("levels", range(52, 64))
def test_r2_01_run_accepts_exactly_the_settings_resume_can_read_back(tmp_path, levels):
    """Around the limit, level by level: accepted means readable, by the same reader."""
    settings = deep(levels)
    try:
        alone = strict_loads(json.dumps(settings)) == settings
    except FormatError:
        alone = False
    binding = {
        "policy": SIM_POLICY,
        "worker": {"kind": "sim", "config": settings},
        "poll_interval": 0.01,
    }
    text, problem = cli._as_saved(binding)
    try:
        readable = strict_loads(text) == binding
    except FormatError:
        readable = False
    assert (problem is None) is readable
    assert readable is (levels <= 58) and alone is (levels <= 60), "two levels apart"
    if problem is None:
        (tmp_path / "run.json").write_text(text, encoding="utf-8")
        assert cli._saved(tmp_path) == (binding, None)


@pytest.mark.parametrize("levels", [1, 57, 58])
def test_r2_01_an_accepted_binding_resumes_after_an_interrupted_dispatch(tmp_path, levels):
    """The controller died with the first job in flight. The binding is the one run writes."""
    root = in_flight_on_disk(tmp_path)
    binding = json.loads((root / "run.json").read_text(encoding="utf-8"))
    binding["worker"]["config"] = {**FIVE_POLLS, **deep(levels)}
    text, problem = cli._as_saved(binding)
    assert problem is None
    (root / "run.json").write_text(text, encoding="utf-8")
    before = on_disk(root)
    assert len(before["events"]) == 4
    events = goes_on_from(root, before)
    assert len(events) > 4 and events[-1]["kind"] == "nomination"


@pytest.mark.parametrize("levels", [59, 60])
def test_r2_01_a_binding_the_reviewed_commit_wrote_is_refused_and_changes_nothing(
    tmp_path, capsys, levels
):
    """Such a file can only be an older one now. It is refused as before, and repairable."""
    root = in_flight_on_disk(tmp_path)
    original = (root / "run.json").read_bytes()
    before = on_disk(root)
    save_settings(root, {**FIVE_POLLS, **deep(levels, MARKER)})
    error = refused_twice(root, capsys, "format.not_json: nesting is too deep")
    assert MARKER not in error
    (root / "run.json").write_bytes(original)
    goes_on_from(root, before)


def test_r2_01_the_refusal_repeats_nothing_of_the_settings(tmp_path, capsys):
    command, root = sim_command(tmp_path, deep(59, MARKER))
    assert main(command) == 2
    said = printed(capsys)
    assert MARKER not in said and "nesting is too deep" in said
    assert not root.exists()


def test_r2_01_the_whole_binding_is_checked_and_not_the_settings_alone(tmp_path, capsys):
    """A policy word that JSON text cannot carry is found by the same reading back."""
    command, root = sim_command(tmp_path, {})
    command.append(f"{MARKER}\udc80")  # what an argument that is not UTF-8 arrives as
    assert main(command) == 2
    said = printed(capsys)
    assert "cannot start the campaign" in said and "run.json" in said
    assert "format.not_utf8" in said and MARKER not in said and "Traceback" not in said
    assert not root.exists()


def test_r2_01_what_run_writes_is_the_text_it_checked(tmp_path):
    command, root = sim_command(tmp_path, deep(58))
    assert main(command) == 0
    written = (root / "run.json").read_text(encoding="utf-8")
    binding = strict_loads(written)
    assert cli._as_saved(binding) == (written, None)
    assert cli._saved(root) == (binding, None)


def test_r2_01_the_engine_document_states_the_check():
    text = guide()
    for phrase in (
        "checks the whole binding as the file it will be",
        "two levels down",
        "settings may be nested 62 levels deep and no more",
        "What `run` accepted, `resume` can read",
    ):
        assert phrase in text, phrase


# == r2-02 == settings left out are held to the platform as an empty object is ================


def long_period() -> dict:
    """The fixture of the finding: a legal clock whose period is the largest number."""
    record = manifest()
    record["task"]["constraints"]["clocks"][0]["period_ns"] = 2**53 - 1
    assert check_record(record) == []
    return record


def test_r2_02_the_reproduction_of_the_finding(tmp_path):
    record = long_period()
    assert simulated.settings_problem({}, record) is not None
    assert simulated.settings_problem(None, record) == simulated.settings_problem({}, record)
    with pytest.raises(worker_base.SettingsError):
        SimWorker(tmp_path / "worker", record)
    assert not (tmp_path / "worker").exists()


LEFT_OUT = [
    ("the default", lambda root, record: SimWorker(root, record)),
    ("None", lambda root, record: SimWorker(root, record, None)),
    ("the keyword", lambda root, record: SimWorker(root, record, config=None)),
    ("an empty object", lambda root, record: SimWorker(root, record, {})),
]


@pytest.mark.parametrize(("_how", "make"), LEFT_OUT, ids=[how for how, _ in LEFT_OUT])
def test_r2_02_every_way_of_giving_no_settings_is_held_to_the_platform(tmp_path, _how, make):
    """Out of the domain: refused, with nothing created, and for the same reason."""
    record = long_period()
    with pytest.raises(worker_base.SettingsError) as refusal:
        make(tmp_path / "worker", record)
    assert str(refusal.value) == simulated.settings_problem({}, record)
    assert "the simulated costs could exceed 1000000000000000" in str(refusal.value)
    assert "first clock" in str(refusal.value)
    assert not (tmp_path / "worker").exists()


@pytest.mark.parametrize(("_how", "make"), LEFT_OUT, ids=[how for how, _ in LEFT_OUT])
def test_r2_02_and_on_a_platform_inside_the_domain_all_of_them_are_the_defaults(
    tmp_path, _how, make
):
    record = manifest()
    worker = make(tmp_path / "worker", record)
    assert worker.config == {}
    reference = SimWorker(tmp_path / "reference", record, {})
    assert worker._measure({}, 1) == reference._measure({}, 1)
    assert worker._measure({"place.density": 0.9}, 2) == reference._measure(
        {"place.density": 0.9}, 2
    )


def test_r2_02_no_settings_and_no_platform_is_still_nothing_to_refuse():
    assert simulated.settings_problem(None) is None
    assert simulated.settings_problem({}) is None
    assert simulated.settings_problem(None, manifest()) is None


def test_r2_02_run_without_a_settings_file_is_refused_on_that_platform(tmp_path, capsys):
    command, root = run_of(tmp_path, long_period(), {})
    at = command.index("--worker-config")
    del command[at : at + 2]
    assert main(command) == 2
    said = printed(capsys)
    assert "the worker's settings cannot be used" in said and "first clock" in said
    assert not root.exists()


def test_r2_02_an_explicit_null_in_a_binding_stays_refused(tmp_path, capsys):
    """``None`` is "no settings" to a caller of the constructor. ``null`` in a file is not."""
    root = in_flight_on_disk(tmp_path)
    save_raw(root, "null")
    refused_twice(root, capsys, '"worker" in run.json must be an object')


def test_r2_02_the_engine_document_says_so():
    assert "Settings that are left out are the empty object" in guide()


# == r2-03 == the bound is taken on the optimum the costs are computed with ==================


def adjacent(low: float, period=None) -> tuple[dict, float]:
    """A campaign whose first knob ranges over two neighbouring doubles."""
    high = math.nextafter(low, math.inf)
    record = knob_of(low, high)
    if period is not None:
        record["task"]["constraints"]["clocks"][0]["period_ns"] = period
    assert check_record(record) == []
    return record, high


def test_r2_03_the_reproduction_of_the_finding(tmp_path):
    record, _high = adjacent(0.5)
    with pytest.raises(worker_base.SettingsError):
        SimWorker(tmp_path / "narrow", record, {"noise": 9e11})
    record, _high = adjacent(0.5, 8 * 10**14)
    with pytest.raises(worker_base.SettingsError):
        SimWorker(tmp_path / "adjacent", record, {})  # no noise at all
    assert not list(tmp_path.iterdir())


def test_r2_03_the_middle_of_two_neighbours_is_one_of_them_and_the_bound_knows():
    """The default optimum is the double the costs use, a whole span from the other end."""
    record, high = adjacent(0.5)
    knob = record["platform"]["knobs"][0]
    best, span = simulated._bowl(knob, {})
    assert best in (0.5, high) and best == (0.5 + high) / 2
    assert span == high - 0.5
    assert max(abs(end - best) / span for end in (0.5, high)) == 1.0
    given, _span = simulated._bowl(knob, {"place.density": 0.25})
    assert given == 0.25


WHOLE = "integer"
SUBNORMAL = 5e-324
SMALLEST_NORMAL = 2.2250738585072014e-308

NEIGHBOURS = [
    # (type, low, high, period, settings, usable). With a default optimum at one end, the
    # other end is one span away: area 1300 (1 + noise), period 1.68 times the clock.
    ("number", 0.5, None, 10.0, {}, True),
    ("number", 0.5, None, 10.0, {"noise": 7.6e11}, True),
    ("number", 0.5, None, 10.0, {"noise": 7.8e11}, False),
    ("number", 0.5, None, 5.9e14, {}, True),
    ("number", 0.5, None, 6.0e14, {}, False),
    ("number", 0.5, None, 8 * 10**14, {}, False),
    ("number", 0.5, None, 4.0e14, {"noise": 0.4}, True),
    ("number", 0.5, None, 4.0e14, {"noise": 1.3}, False),
    ("number", 1.0, None, 5.9e14, {}, True),
    ("number", 1.0, None, 6.0e14, {}, False),
    ("number", -1.0, None, 5.9e14, {"defaults": {"place.density": -1.0}}, True),
    ("number", 4503599627370496.0, None, 6.0e14, {}, False),
    # Neighbouring subnormal doubles, and the two on either side of the smallest normal one.
    ("number", 0.0, None, 5.9e14, {}, True),
    ("number", 0.0, None, 6.0e14, {}, False),
    ("number", 0.0, None, 10.0, {"noise": 7.8e11}, False),
    ("number", SUBNORMAL, None, 5.9e14, {}, True),
    ("number", SUBNORMAL, None, 6.0e14, {}, False),
    ("number", -SUBNORMAL, None, 6.0e14, {}, False),
    ("number", SMALLEST_NORMAL, None, 5.9e14, {}, True),
    ("number", SMALLEST_NORMAL, None, 6.0e14, {}, False),
    ("number", math.nextafter(SMALLEST_NORMAL, 0.0), None, 6.0e14, {}, False),
    # Whole numbers beyond 2**52, whose middle is no double either.
    (WHOLE, 2**53 - 2, 2**53 - 1, 5.9e14, {}, True),
    (WHOLE, 2**53 - 2, 2**53 - 1, 6.0e14, {}, False),
    (WHOLE, 2**52 + 1, 2**52 + 2, 6.0e14, {}, False),
    (WHOLE, -(2**53 - 1), -(2**53 - 2), 10.0, {"noise": 7.8e11}, False),
    # An optimum that is given is a double already: nothing is rounded, and the far end
    # of a range of neighbours is one span from it as well.
    ("number", 0.5, None, 5.9e14, {"optimum": {"place.density": 0.5}}, True),
    ("number", 0.5, None, 6.0e14, {"optimum": {"place.density": 0.5}}, False),
    # Wide ranges, where the middle is exact or as good as: a quarter at either end.
    ("number", 0.3, 0.9, 8.0e14, {}, True),
    ("number", 0.3, 0.9, 8.2e14, {}, False),
    (WHOLE, 0, 10, 8.0e14, {}, True),
    (WHOLE, 0, 10, 8.2e14, {}, False),
]


@pytest.mark.parametrize(
    ("kind", "low", "high", "period", "settings", "usable"), NEIGHBOURS, ids=lambda v: str(v)[:24]
)
def test_r2_03_what_is_accepted_stays_under_the_documented_ceiling(
    tmp_path, kind, low, high, period, settings, usable
):
    """Both ends of the range and the default, in the arithmetic the worker really does."""
    high = math.nextafter(low, math.inf) if high is None else high
    record = knob_of(low, high, kind)
    record["task"]["constraints"]["clocks"][0]["period_ns"] = period
    assert check_record(record) == []
    problem = simulated.settings_problem(settings, record)
    assert (problem is None) is usable, problem
    if not usable:
        assert "1000000000000000" in problem
        with pytest.raises(worker_base.SettingsError):
            SimWorker(tmp_path / "worker", record, settings)
        return
    worker = SimWorker(tmp_path / "worker", record, settings)
    for config in ({"place.density": low}, {"place.density": high}, {}):
        for seed in range(1, 9):
            for metric in worker._measure(config, seed):
                value = metric["value"]
                assert math.isfinite(value) and abs(value) <= CEILING, (config, metric)
                assert abs(value) <= 2**53 - 1, "and so under what a record holds"


def test_r2_03_the_ceiling_is_reached_and_not_passed_without_noise(tmp_path):
    """Right at the bound the largest cost is the ceiling itself, in six digits."""
    record, high = adjacent(0.5, 595238095237000)  # 1.68 times this is just under 10**15
    worker = SimWorker(tmp_path / "worker", record, {})
    best, _span = simulated._bowl(record["platform"]["knobs"][0], {})
    far = high if best == 0.5 else 0.5
    largest = max(abs(metric["value"]) for metric in worker._measure({"place.density": far}, 1))
    assert 9.0e14 < largest <= CEILING
    record, _high = adjacent(0.5, 595238095239000)  # and this, just over
    assert simulated.settings_problem({}, record) is not None


def test_r2_03_the_engine_document_states_which_optimum_is_meant():
    text = guide()
    for phrase in (
        "the double the worker computes with",
        "The middle of two neighbouring doubles is one of the two",
        "also with no noise at all",
    ):
        assert phrase in text, phrase


# == i44 == a report is made only from the record the job was dispatched with =================


def saved_job(root, attempt: str = "base.0") -> tuple[Path, dict]:
    for path in (root / "worker").glob("*.json"):
        job = json.loads(path.read_text(encoding="utf-8"))
        if job["record"]["attempt"] == attempt:
            return path, job
    raise AssertionError(f"no job of {attempt}")


def seed_22(job):
    job["record"]["seed"] = 22


def another_config(job):
    job["record"]["config"] = {"place.density": 0.6}


def another_attempt(job):
    job["record"]["attempt"] = "var.2"


def another_attempt_s_fault(job):
    job["fault"] = {"kind": "check_fail", "check": "sta.setup", "attempt": "var.2"}


def seed_twice(text: str) -> str:
    assert '"seed": 1' in text
    return text.replace('"seed": 1', '"seed": 1, "seed": 22')


def tampered(path: Path, change=None, rewrite=None) -> tuple[dict, bytes]:
    """Change a saved job as the reproduction does. What it holds now, and its bytes."""
    job = json.loads(path.read_text(encoding="utf-8"))
    if change is not None:
        change(job)
    text = json.dumps(job)
    if rewrite is not None:
        text = rewrite(text)
    path.write_text(text, encoding="utf-8")
    return job, path.read_bytes()


OF_THE_ISSUE = [
    ("seed", seed_22, None),
    ("config", another_config, None),
    ("attempt", another_attempt, None),
    ("duplicate", None, seed_twice),
    ("other_fault", another_attempt_s_fault, None),
]


def one_failed_outcome(root, attempt: str, job: dict, found: bytes, path: Path) -> list[dict]:
    """Three resumes: one tool failure for the attempt, under its job, and then nothing more."""
    before = on_disk(root)
    assert main(["resume", str(root)]) == 0
    first = on_disk(root)
    events = first["events"]
    assert events[: len(before["events"])] == before["events"]
    (completion,) = ended(events, attempt)
    assert completion == {
        "code": "infrastructure.tool_error",
        "job": job["job"],
        "result": completion["result"],
        "status": "failed",
        "transient": False,
    }, "no report, so no measurement of another job was taken for this one"
    assert dispatched(events).count(attempt) == 1, "and no second job for the attempt"
    assert len(dispatched(events)) == len(set(dispatched(events))) == len(first["jobs"])
    assert path.read_bytes() == found, "the file is the evidence and is kept as it was found"
    for _again in range(2):
        assert main(["resume", str(root)]) == 0
        assert on_disk(root) == first, "stable after the one recorded outcome"
    store = CampaignStore.open(root)
    try:
        assert store.verify() is None
    finally:
        store.close()
    return events


def test_i44_the_control_of_the_reproduction(tmp_path):
    """The job as it was saved: run-1, its own graph, area 1075, and 24 events."""
    root = in_flight_on_disk(tmp_path)
    _path, job = saved_job(root)
    assert digest(job["record"]) == job["spec"]
    assert main(["resume", str(root)]) == 0
    store = CampaignStore.open(root)
    try:
        events = store.events()
        (completion,) = ended(events, "base.0")
        report = store.get_record(completion["report"])
    finally:
        store.close()
    assert completion["status"] == "succeeded" and len(events) == 24
    assert (report["run"], report["graph"]) == ("run-1", "g-base.0")
    assert report["measurements"][2]["value"] == 1075
    assert report["checks"][0]["status"] == "pass"


@pytest.mark.parametrize(
    ("_case", "change", "rewrite"), OF_THE_ISSUE, ids=[case[0] for case in OF_THE_ISSUE]
)
def test_i44_the_reproduction_of_the_issue(tmp_path, capsys, _case, change, rewrite):
    root = in_flight_on_disk(tmp_path)
    path, _original = saved_job(root)
    job, found = tampered(path, change, rewrite)
    events = one_failed_outcome(root, "base.0", job, found, path)
    assert "Traceback" not in printed(capsys)
    assert [event["kind"] for event in events[4:]] == [
        "preflight",
        "reconciliation",
        "completion",
        "nomination",
    ]
    assert not [event for event in events if event["kind"] == "baseline"]
    assert events[-1]["payload"] == {"improved": False, "reason": "infrastructure"}


def member(name: str, value):
    def change(job):
        job["record"][name] = value

    return change


def without_member(name: str):
    def change(job):
        del job["record"][name]

    return change


def twice(member_text: str, again: str):
    def rewrite(text: str) -> str:
        assert text.count(member_text) == 1, member_text
        return text.replace(member_text, f"{member_text}, {again}")

    return rewrite


NOT_THE_DISPATCHED_RECORD = [
    ("campaign", member("campaign", "demo-02"), None),
    ("manifest", member("manifest", "sha256:" + "0" * 64), None),
    ("purpose", member("purpose", "replicate"), None),
    ("parent", member("parent", "var.9"), None),
    ("seed as text", member("seed", "1"), None),
    ("seed as a double", member("seed", 1.5), None),
    ("a member more", member("note", "x"), None),
    ("a member less", without_member("parent"), None),
    ("a configuration that is no number", member("config", {"place.density": "0.6"}), None),
    # A member stated twice, wherever: the file says two things, and neither is taken.
    ("attempt twice", None, twice('"attempt": "base.0"', '"attempt": "base.0"')),
    ("config twice", None, twice('"config": {}', '"config": {"place.density": 0.6}')),
    ("polls twice", None, twice('"polls": 0', '"polls": 0')),
    ("state twice", None, twice('"state": "running"', '"state": "succeeded"')),
    ("fault twice", None, twice('"fault": null', '"fault": null')),
]


@pytest.mark.parametrize(
    ("_case", "change", "rewrite"),
    NOT_THE_DISPATCHED_RECORD,
    ids=[case[0] for case in NOT_THE_DISPATCHED_RECORD],
)
def test_i44_any_record_but_the_dispatched_one_is_one_tool_failure(
    tmp_path, _case, change, rewrite
):
    root = in_flight_on_disk(tmp_path)
    path, _original = saved_job(root)
    job, found = tampered(path, change, rewrite)
    one_failed_outcome(root, "base.0", job, found, path)


def reordered(job):
    job["record"] = dict(reversed(list(job["record"].items())))


def respelt(text: str) -> str:
    assert '"seed": 1' in text
    return text.replace('"seed": 1', '"seed":    1.0e0')


@pytest.mark.parametrize(
    ("change", "rewrite"), [(None, None), (reordered, None), (None, respelt)], ids=str
)
def test_i44_the_same_record_written_another_way_is_the_same_record(tmp_path, change, rewrite):
    """The digest is of the canonical form, so order and spelling of a number do not matter.

    And the report is the same one, under the same digest, as that of the
    job whose file was left alone: success and the number of events alone
    do not show that the evidence is the same.
    """
    reports = []
    for number, (changed, rewritten) in enumerate(((None, None), (change, rewrite))):
        root = in_flight_on_disk(tmp_path / str(number))
        path, _original = saved_job(root)
        tampered(path, changed, rewritten)
        before = on_disk(root)
        events = goes_on_from(root, before)
        (completion,) = ended(events, "base.0")
        assert completion["status"] == "succeeded" and len(events) == 24
        store = CampaignStore.open(root)
        try:
            reports.append((completion["report"], store.get_record(completion["report"])))
        finally:
            store.close()
    assert reports[0] == reports[1] and reports[1][1]["run"] == "run-1"
    assert digest(reports[1][1]) == digest(reports[0][1])


@pytest.mark.parametrize("name", ["job", "lease", "spec"])
def test_i44_an_identity_stated_twice_names_no_job(tmp_path, capsys, name):
    """Then there is nothing to answer under: the controller stops, as for an unreadable file."""
    root = in_flight_on_disk(tmp_path)
    path, job = saved_job(root)
    text = json.dumps(job)
    stated = f'"{name}": {json.dumps(job[name])}'
    assert text.count(stated) == 1
    path.write_text(text.replace(stated, f"{stated}, {stated}"), encoding="utf-8")
    before = on_disk(root)
    for _again in range(2):
        assert main(["resume", str(root)]) == 4
        assert "the worker cannot say what it holds for base.0" in printed(capsys)
    now = on_disk(root)
    assert now["jobs"] == before["jobs"] and dispatched(now["events"]) == ["base.0"]


def test_i44_another_specification_is_the_controller_s_to_refuse_as_before(tmp_path):
    """The record untouched and the specification changed: quarantined, never graded."""
    root = in_flight_on_disk(tmp_path)
    path, _original = saved_job(root)

    def respecified(job):
        job["spec"] = "sha256:" + "1" * 64

    _job, found = tampered(path, respecified)
    assert main(["resume", str(root)]) == 0
    first = on_disk(root)
    events = first["events"]
    (completion,) = ended(events, "base.0")
    assert completion["status"] == "quarantined" and "report" not in completion
    assert dispatched(events) == ["base.0"] and path.read_bytes() == found
    assert main(["resume", str(root)]) == 0
    assert on_disk(root) == first


@pytest.mark.parametrize(
    ("_case", "change", "rewrite"), OF_THE_ISSUE, ids=[case[0] for case in OF_THE_ISSUE]
)
def test_i44_a_later_attempt_is_recorded_once_and_the_campaign_goes_on(
    tmp_path, _case, change, rewrite
):
    root = in_flight_at(tmp_path, "var.1")
    path, original = saved_job(root, "var.1")

    def of_var_1(job):
        if change is another_attempt_s_fault:
            job["fault"] = {"kind": "check_fail", "check": "sta.setup", "attempt": "var.2"}
        elif change is another_config:
            job["record"]["config"] = {"place.density": 0.31}
        elif change is not None:
            change(job)

    job, found = tampered(path, of_var_1, rewrite)
    assert job["job"] == original["job"]
    events = one_failed_outcome(root, "var.1", job, found, path)
    assert dispatched(events)[:2] == ["base.0", "var.1"] and len(dispatched(events)) > 2
    later = [ended(events, attempt)[0]["status"] for attempt in dispatched(events)[2:]]
    assert later and set(later) == {"succeeded"}


@pytest.mark.parametrize("state", ["running", "succeeded"])
@pytest.mark.parametrize(
    ("_case", "change", "rewrite"),
    OF_THE_ISSUE + NOT_THE_DISPATCHED_RECORD[:9],
    ids=[case[0] for case in OF_THE_ISSUE + NOT_THE_DISPATCHED_RECORD[:9]],
)
def test_i44_no_call_of_the_worker_makes_a_report_from_such_a_record(
    tmp_path, _case, change, rewrite, state
):
    """Direct calls, twice over and by a second worker: one answer, and the bytes kept."""
    worker = SimWorker(tmp_path / "worker", manifest(), {"duration_polls": 1})
    spec, status = a_job(worker)
    if state == "succeeded":
        assert worker.poll(status.job).report is not None
    path = job_file(worker)

    def of_var_1(job):
        if change is another_attempt_s_fault:
            job["fault"] = {"kind": "check_fail", "check": "sta.setup", "attempt": "var.2"}
        elif change is another_attempt:
            job["record"]["attempt"] = "var.2"
        elif change is not None:
            change(job)

    _job, found = tampered(path, of_var_1, rewrite)
    answers = []
    for again in (worker, SimWorker(tmp_path / "worker", manifest(), {"duration_polls": 1})):
        answers += [
            again.lookup("lease-1"),
            again.submit("lease-1", spec),
            again.poll(status.job),
            again.poll(status.job),
            again.cancel(status.job),
            again.lookup("lease-1"),
        ]
        for attempt in ("var.1", "var.2"):
            with pytest.raises(WorkerError) as unread:
                again.read(attempt, f"{attempt}/sta/setup")
            assert unread.value.transient is False
    assert all(answer == answers[0] for answer in answers)
    answer = answers[0]
    assert (answer.job, answer.lease, answer.spec) == (status.job, "lease-1", spec.digest())
    assert (answer.state, answer.code, answer.transient, answer.report, answer.exit_code) == (
        "failed",
        "infrastructure.tool_error",
        False,
        None,
        None,
    )
    assert path.read_bytes() == found
    assert again.submissions == []


def test_i44_an_unchanged_job_is_answered_for_as_ever(tmp_path):
    worker = SimWorker(tmp_path / "worker", manifest(), {"duration_polls": 1})
    spec, status = a_job(worker)
    saved = json.loads(job_file(worker).read_text(encoding="utf-8"))
    assert digest(saved["record"]) == saved["spec"] == spec.digest()
    assert worker.lookup("lease-1").state == "running"
    done = SimWorker(tmp_path / "worker", manifest(), {"duration_polls": 1}).poll(status.job)
    assert done.state == "succeeded" and done.report["graph"] == "g-var.1"
    assert worker.read("var.1", "var.1/sta/setup")


def corrupting(tmp_path) -> SimWorker:
    settings = {"duration_polls": 1, "faults": [{"kind": "corrupt", "attempt": "var.1"}]}
    return SimWorker(tmp_path / "worker", manifest(), settings)


def test_i44_the_deliberate_corrupt_fault_still_holds_another_specification(tmp_path):
    """The worker's own doing: it acts as it did, and no controller takes it for its job."""
    worker = corrupting(tmp_path)
    spec, status = a_job(worker)
    another = simulated.digest_bytes(b"another specification")
    assert status.spec == another != spec.digest() and status.state == "running"
    assert identity_problem(status, "lease-1", spec.digest(), None) is not None
    saved = json.loads(job_file(worker).read_text(encoding="utf-8"))
    assert saved["spec"] == another and digest(saved["record"]) == spec.digest()
    assert SimWorker._usable(saved)
    done = corrupting(tmp_path).poll(status.job)
    assert done.state == "succeeded" and done.spec == another and done.report is not None
    with pytest.raises(worker_base.LeaseConflict):
        worker.submit("lease-1", spec)


def test_i44_the_exception_is_for_that_fault_and_that_specification_only(tmp_path):
    worker = corrupting(tmp_path)
    _spec, status = a_job(worker)
    path = job_file(worker)
    saved = json.loads(path.read_text(encoding="utf-8"))
    another = saved["spec"]
    for change in (
        {"fault": None},  # the other specification, and no fault that would explain it
        {"fault": {"kind": "hang", "attempt": "var.1"}},
        {"fault": {"kind": "corrupt", "attempt": "var.2"}},  # another attempt's
        {"spec": "sha256:" + "2" * 64},  # a third specification
    ):
        path.write_text(json.dumps({**saved, **change}), encoding="utf-8")
        found = path.read_bytes()
        answer = worker.poll(status.job)
        assert (answer.state, answer.code, answer.report) == (
            "failed",
            "infrastructure.tool_error",
            None,
        ), change
        assert answer.spec == change.get("spec", another) and path.read_bytes() == found


def test_i44_the_controller_s_outcome_of_the_corrupt_fault_is_unchanged(tmp_path):
    settings = {"faults": [{"kind": "corrupt", "attempt": "var.1"}]}
    command, root = sim_command(tmp_path, settings)
    assert main(command) == 0
    events = ledger_of(root)
    (completion,) = ended(events, "var.1")
    assert completion["status"] == "quarantined" and completion["transient"] is False
    assert "var.1" not in dispatched(events), "it was never adopted as dispatched"
    assert events[-1]["kind"] == "nomination"
    assert main(["resume", str(root)]) == 0
    assert ledger_of(root) == events


def test_i44_a_fault_for_an_attempt_yet_to_come_is_still_a_setting(tmp_path):
    """The settings name faults by attempt. Only a saved job is held to its own."""
    fault = {"kind": "check_fail", "attempt": "var.2", "check": "sta.setup"}
    command, root = sim_command(tmp_path, {"faults": [fault]})
    assert main(command) == 0
    held = {
        job["record"]["attempt"]: job["fault"]
        for job in (
            json.loads(path.read_text(encoding="utf-8"))
            for path in (root / "worker").glob("*.json")
        )
    }
    assert held["base.0"] is None and held["var.1"] is None and held["var.2"] == fault
    events = ledger_of(root)
    assert {ended(events, attempt)[0]["status"] for attempt in dispatched(events)} == {"succeeded"}
    graded = [
        event["payload"]
        for event in events
        if event["kind"] == "visible_grade" and event.get("attempt") == "var.2"
    ]
    assert graded and "sta.setup" in json.dumps(graded[0])


def test_i44_the_rule_is_one_function_of_the_saved_job(tmp_path):
    worker = SimWorker(tmp_path / "worker", manifest(), {})
    a_job(worker)
    saved = json.loads(job_file(worker).read_text(encoding="utf-8"))
    assert simulated._saved_problem(saved) is None
    for change, said in (
        ({"record": {**saved["record"], "seed": 22}}, '"record" is not the record'),
        ({"spec": "sha256:" + "3" * 64}, '"record" is not the record'),
        ({"fault": {"kind": "hang", "attempt": "var.2"}}, '"fault" is the fault of another'),
    ):
        problem = simulated._saved_problem({**saved, **change})
        assert problem is not None and said in problem and "22" not in problem


def test_i44_the_engine_document_states_the_rule():
    text = guide()
    for phrase in (
        "[#44](https://github.com/shalan/sipath-pilot/issues/44)",
        "the record is the one the job was started with",
        "its digest is the saved specification",
        "A file that states a member twice says two things",
        "the fault is the fault of that attempt",
        "A `corrupt` fault is the one exception",
    ):
        assert phrase in text, phrase


# == i45 == a saved policy command that cannot be started is refused before any work =========


def with_policy(root, change) -> bytes:
    """Change the saved policy command. The bytes of the file as it was."""
    original = (root / "run.json").read_bytes()
    binding = json.loads(original)
    change(binding["policy"])
    (root / "run.json").write_text(json.dumps(binding), encoding="utf-8")
    return original


def a_nul_in_a_later_word(policy):
    policy.append(f"{MARKER}\0b")


def no_program(policy):
    policy[0] = ""


UNSTARTABLE = [
    ("nul", a_nul_in_a_later_word, "one of its words holds a NUL character"),
    ("empty", no_program, "its first word, the program, is empty"),
    ("a NUL in the program", lambda policy: policy.insert(0, f"\0{MARKER}"), "NUL character"),
    (
        "a NUL in the middle",
        lambda policy: policy.insert(2, f"{MARKER}\0"),
        "NUL character",
    ),
    ("nothing but a NUL", lambda policy: policy.append("\0"), "NUL character"),
    (
        "no program, and arguments",
        lambda policy: policy.__setitem__(slice(0, 1), ["", MARKER]),
        "the program, is empty",
    ),
    (
        "no program and a NUL",
        lambda policy: policy.__setitem__(slice(None), ["", f"{MARKER}\0"]),
        "the program, is empty",
    ),
]


@pytest.mark.parametrize(
    ("_case", "change", "reason"), UNSTARTABLE, ids=[case[0] for case in UNSTARTABLE]
)
def test_i45_the_reproduction_of_the_issue(tmp_path, capsys, monkeypatch, _case, change, reason):
    """Two refusals that touch nothing, the repair, and two resumes that agree."""
    root = in_flight_on_disk(tmp_path)
    original = with_policy(root, change)
    before = on_disk(root)
    with monkeypatch.context() as patched:
        stores = watched(patched)
        for _again in range(2):
            assert main(["resume", str(root)]) == 2
            said = printed(capsys)
            assert '"policy" in run.json must be the policy command' in said and reason in said
            assert MARKER not in said and "Traceback" not in said
            assert "Nothing was started or changed" in said
        assert stores == ([], []), "refused before the ledger was opened"
    assert on_disk(root) == before, "the ledger, the worker's files and the policy's state"
    (root / "run.json").write_bytes(original)
    events = goes_on_from(root, before)  # one resume that finishes, one that adds nothing
    assert len(events) == 24


def test_i45_a_later_argument_may_be_empty(tmp_path):
    """Only the program must be named. An empty argument reaches the policy as one."""
    wrapper = tmp_path / "wrapper.py"
    wrapper.write_text(
        "import runpy, sys\n"
        "assert sys.argv[1] == '', sys.argv\n"
        "sys.argv = sys.argv[2:]\n"
        "runpy.run_path(sys.argv[0], run_name='__main__')\n",
        encoding="utf-8",
    )
    root = in_flight_on_disk(tmp_path)
    with_policy(
        root,
        lambda policy: policy.__setitem__(
            slice(None), [sys.executable, str(wrapper), "", *POLICY[1:]]
        ),
    )
    before = on_disk(root)
    events = goes_on_from(root, before)
    assert len(events) == 24


def test_i45_a_program_that_is_not_there_is_another_matter(tmp_path, capsys):
    """Told by starting it, and reported as that: not a refusal of the binding."""
    root = in_flight_on_disk(tmp_path)
    with_policy(root, lambda policy: policy.__setitem__(0, str(tmp_path / "no-such-program")))
    before = on_disk(root)
    assert main(["resume", str(root)]) == 3
    said = printed(capsys)
    assert "policy handshake" in said and '"policy" in run.json' not in said
    assert "Traceback" not in said
    added = on_disk(root)["events"][len(before["events"]) :]
    assert [event["kind"] for event in added] == ["preflight"], "the refusal is recorded, as ever"


def test_i45_the_words_alone_decide(tmp_path):
    for policy in (["x"], ["x", ""], ["x", "", ""], ["x", " "], [" "], ["x", "a b", "--flag="]):
        assert cli._policy_problem(policy) is None, policy
    for policy, reason in (
        ([""], "is empty"),
        (["", "x"], "is empty"),
        (["x", "\0"], "NUL"),
        (["\0"], "NUL"),
        (["x", f"a{MARKER}\0b"], "NUL"),
        ([], "a list of words"),
        ("x", "a list of words"),
        (["x", 1], "a list of words"),
        (None, "a list of words"),
    ):
        problem = cli._policy_problem(policy)
        assert problem is not None and reason in problem and MARKER not in problem, policy


def run_with_policy(tmp_path, words: list[str]) -> tuple[list[str], Path]:
    command, root = sim_command(tmp_path, {})
    return [*command[: command.index("--") + 1], *words], root


@pytest.mark.parametrize(
    ("words", "reason"),
    [
        (["", "x"], "the program, is empty"),
        ([""], "the program, is empty"),
        ([sys.executable, str(GRID), f"{MARKER}\0b"], "NUL character"),
        ([f"\0{MARKER}"], "NUL character"),
    ],
    ids=["no program", "only an empty word", "a NUL in an argument", "a NUL in the program"],
)
def test_i45_run_refuses_the_same_before_a_directory_exists(tmp_path, capsys, words, reason):
    command, root = run_with_policy(tmp_path, words)
    assert main(command) == 2
    said = printed(capsys)
    assert "what follows '--' must be the policy command" in said and reason in said
    assert MARKER not in said and "Traceback" not in said
    assert not root.exists()


def test_i45_run_keeps_an_empty_argument_empty(tmp_path):
    """It was made the path of the working directory, which exists. It is an argument."""
    wrapper = tmp_path / "wrapper.py"
    wrapper.write_text(
        "import runpy, sys\n"
        "assert sys.argv[1] == '', sys.argv\n"
        "sys.argv = sys.argv[2:]\n"
        "runpy.run_path(sys.argv[0], run_name='__main__')\n",
        encoding="utf-8",
    )
    command, root = run_with_policy(tmp_path, [sys.executable, str(wrapper), "", *SIM_POLICY[1:]])
    assert main(command) == 0
    saved = json.loads((root / "run.json").read_text(encoding="utf-8"))["policy"]
    assert saved[:3] == [sys.executable, str(wrapper), ""]
    events = ledger_of(root)
    assert events[-1]["kind"] == "nomination"
    assert main(["resume", str(root)]) == 0
    assert ledger_of(root) == events


def test_i45_the_conformance_command_refuses_them_too(capsys):
    assert main(["conformance", "--", "", "x"]) == 2
    assert main(["conformance", "--", sys.executable, f"{MARKER}\0"]) == 2
    said = printed(capsys)
    assert "what follows '--' must be the policy command" in said and MARKER not in said


def test_i45_the_engine_document_states_the_rule():
    text = guide()
    for phrase in (
        "[#45](https://github.com/shalan/sipath-pilot/issues/45)",
        "its first word names the program and is not empty",
        "no word holds a NUL character",
        "A later word may be empty",
    ):
        assert phrase in text, phrase


# == i46 == the counts of a saved job are held to what they mean ==============================


def limited(kind: str, **members) -> dict:
    return {"duration_polls": 1, "faults": [{"kind": kind, "attempt": "var.1", **members}]}


def counted(tmp_path, settings: dict, ended_well: bool = False):
    worker = SimWorker(tmp_path / "worker", manifest(), settings)
    spec = JobSpec("demo-01", "sha256:" + "ab" * 32, "var.1", "variant", "base.0", {}, 1)
    status = worker.submit("lease-1", spec)
    if ended_well:
        assert worker.poll(status.job).state == "succeeded"
    return worker, spec, status


def set_members(path: Path, **members) -> bytes:
    job = {**json.loads(path.read_text(encoding="utf-8")), **members}
    path.write_text(json.dumps(job), encoding="utf-8")
    return path.read_bytes()


def answered_as_unusable(tmp_path, worker, spec, status, settings, found: bytes) -> None:
    """No call acts on the job, raises for its fault or rewrites it, now or in a new worker."""
    path = job_file(worker)
    for again in (worker, SimWorker(tmp_path / "worker", manifest(), settings)):
        answers = [
            again.lookup("lease-1"),
            again.cancel(status.job),
            again.poll(status.job),
            again.submit("lease-1", spec),
            again.cancel(status.job),
            again.lookup("lease-1"),
        ]
        assert all(answer == answers[0] for answer in answers)
        assert (answers[0].state, answers[0].code, answers[0].transient, answers[0].report) == (
            "failed",
            "infrastructure.tool_error",
            False,
            None,
        )
        assert (answers[0].job, answers[0].lease) == (status.job, "lease-1")
        for _twice in range(2):
            with pytest.raises(WorkerError) as unread:
                again.read("var.1", "var.1/sta/setup")
            assert "no report" in str(unread.value) and unread.value.transient is False
        assert path.read_bytes() == found, "not rewritten"


@pytest.mark.parametrize("key", ["cancel_errors", "read_errors", "stopping"])
def test_i46_the_reproduction_of_the_issue(tmp_path, key):
    """One count set to -1 in a fresh job, under a fault that is to happen no times."""
    settings = limited("read_error" if key == "read_errors" else "cancel_error", times=0)
    worker, spec, status = counted(tmp_path, settings, ended_well=key == "read_errors")
    found = set_members(job_file(worker), **{key: -1})
    answered_as_unusable(tmp_path, worker, spec, status, settings, found)


NOT_A_COUNT_IT_CAN_HAVE_REACHED = [
    # (fault, whether the job ended well, the members saved with it)
    (("cancel_error", {"times": 0}), False, {"cancel_errors": -1}),
    (("cancel_error", {"times": 2}), False, {"cancel_errors": -5}),
    (("cancel_error", {"times": 2}), False, {"cancel_errors": 3}),  # more than ever happen
    (("cancel_error", {}), False, {"cancel_errors": 2}),  # once, when it does not say
    (("cancel_error", {"times": 2}), False, {"cancel_errors": "1"}),
    (("cancel_error", {"times": 2}), False, {"cancel_errors": 1.0}),
    (("cancel_error", {"times": 2}), False, {"cancel_errors": True}),
    (("cancel_error", {"times": -1}), False, {"cancel_errors": -1}),
    (("cancel_error", {"times": -1}), False, {"cancel_errors": 2**53}),
    (("cancel_error", {"times": 2}), False, {"read_errors": 0}),  # another fault's count
    (("read_error", {"times": 0}), True, {"read_errors": -1}),
    (("read_error", {"times": 1}), True, {"read_errors": 2}),
    (("read_error", {}), True, {"read_errors": -2}),
    (("read_error", {"times": 1}), True, {"cancel_errors": 1}),
    (("hang", {}), False, {"cancel_errors": 0}),  # no fault that counts
    (("hang", {}), False, {"read_errors": 1}),
    (("hang", {}), False, {"stopping": 1, "cancel_requested": True}),
    # ``stopping``: only a slow cancellation that was asked for, and only on its way down.
    (("cancel_slow", {"polls": 2}), False, {"stopping": -1}),
    (("cancel_slow", {"polls": 2}), False, {"stopping": 2}),  # nobody asked it to stop
    (("cancel_slow", {"polls": 2}), False, {"stopping": -1, "cancel_requested": True}),
    (("cancel_slow", {"polls": 2}), False, {"stopping": 0, "cancel_requested": True}),
    (("cancel_slow", {"polls": 2}), False, {"stopping": 3, "cancel_requested": True}),
    (("cancel_slow", {"polls": 2}), False, {"stopping": 1.0, "cancel_requested": True}),
    (("cancel_slow", {"polls": 2}), False, {"stopping": "1", "cancel_requested": True}),
    (("cancel_slow", {"polls": 0}), False, {"stopping": -1, "cancel_requested": True}),
    (("cancel_slow", {"polls": 0}), False, {"stopping": 1, "cancel_requested": True}),
    (("cancel_slow", {}), False, {"stopping": 3, "cancel_requested": True}),
    (("cancel_slow", {"polls": 2}), False, {"stopping": 1, "cancel_requested": "yes"}),
    (("cancel_slow", {"polls": 2}), False, {"stopping": 1, "cancel_requested": 1}),
    (("cancel_slow", {"polls": 2}), False, {"cancel_requested": False}),
    (("cancel_ignored", {}), False, {"cancel_requested": "yes"}),
    (("cancel_ignored", {}), False, {"stopping": 1, "cancel_requested": True}),
    # Ended well, and a count of a cancellation under way: the two cannot both be.
    (("cancel_slow", {"polls": 2}), True, {"stopping": 1, "cancel_requested": True}),
]


@pytest.mark.parametrize(
    ("fault", "ended_well", "members"), NOT_A_COUNT_IT_CAN_HAVE_REACHED, ids=lambda v: str(v)[:44]
)
def test_i46_a_count_the_job_cannot_have_reached_is_not_acted_on(
    tmp_path, fault, ended_well, members
):
    settings = limited(fault[0], **fault[1])
    worker, spec, status = counted(tmp_path, settings, ended_well)
    found = set_members(job_file(worker), **members)
    answered_as_unusable(tmp_path, worker, spec, status, settings, found)


def test_i46_no_fault_at_all_counts_nothing(tmp_path):
    settings = {"duration_polls": 1}
    for number, members in enumerate(
        ({"stopping": -1}, {"cancel_errors": -1}, {"read_errors": 0}, {"cancel_requested": 1})
    ):
        worker, spec, status = counted(tmp_path / str(number), settings)
        found = set_members(job_file(worker), **members)
        answered_as_unusable(tmp_path / str(number), worker, spec, status, settings, found)


@pytest.mark.parametrize(("times", "failures"), [(0, 0), (1, 1), (3, 3), (None, 1)])
def test_i46_a_limited_cancel_fault_happens_as_often_as_it_says(tmp_path, times, failures):
    """Zero and positive limits, a new worker for every call: the count is kept and used."""
    settings = limited("cancel_error", **({} if times is None else {"times": times}))
    _worker, _spec, status = counted(tmp_path, settings)

    def fresh() -> SimWorker:
        return SimWorker(tmp_path / "worker", manifest(), settings)

    for seen in range(1, failures + 1):
        with pytest.raises(WorkerError) as lost:
            fresh().cancel(status.job)
        assert lost.value.transient is True
        saved = json.loads(job_file(fresh()).read_text(encoding="utf-8"))
        assert saved["cancel_errors"] == seen and SimWorker._usable(saved)
        assert fresh().lookup("lease-1").state == "running"
    assert fresh().cancel(status.job).state == "cancelled"
    assert fresh().cancel(status.job).state == "cancelled"
    assert fresh().lookup("lease-1").state == "cancelled"


def test_i46_a_count_of_zero_written_out_is_a_count(tmp_path):
    settings = limited("cancel_error", times=0)
    worker, _spec, status = counted(tmp_path, settings)
    set_members(job_file(worker), cancel_errors=0)
    assert worker.lookup("lease-1").state == "running"
    assert worker.cancel(status.job).state == "cancelled"


def test_i46_times_of_minus_one_is_still_always(tmp_path):
    """The documented setting for a fault without a limit: the count only grows."""
    for kind in ("cancel_error", "read_error"):
        settings = limited(kind, times=-1)
        assert simulated.settings_problem(settings, manifest()) is None
        worker, _spec, status = counted(tmp_path / kind, settings, ended_well=kind == "read_error")
        for seen in range(1, 6):
            again = SimWorker(tmp_path / kind / "worker", manifest(), settings)
            with pytest.raises(WorkerError) as failed:
                if kind == "cancel_error":
                    again.cancel(status.job)
                else:
                    again.read("var.1", "var.1/sta/setup")
            assert "no report" not in str(failed.value), "the fault itself, every time"
            saved = json.loads(job_file(worker).read_text(encoding="utf-8"))
            assert saved[f"{kind}s"] == seen and SimWorker._usable(saved)


@pytest.mark.parametrize("times", [0, 1, 2])
def test_i46_a_limited_read_fault_happens_as_often_as_it_says(tmp_path, times):
    settings = limited("read_error", times=times)
    worker, _spec, _status = counted(tmp_path, settings, ended_well=True)
    for seen in range(1, times + 1):
        again = SimWorker(tmp_path / "worker", manifest(), settings)
        with pytest.raises(WorkerError, match="cannot read"):
            again.read("var.1", "var.1/sta/setup")
        assert json.loads(job_file(worker).read_text(encoding="utf-8"))["read_errors"] == seen
    for _twice in range(2):
        again = SimWorker(tmp_path / "worker", manifest(), settings)
        assert again.read("var.1", "var.1/sta/setup")
    assert again.lookup("lease-1").state == "succeeded"


@pytest.mark.parametrize("polls", [0, 1, 2, 5])
def test_i46_a_slow_cancellation_counts_down_to_its_end_and_is_read_back(tmp_path, polls):
    """Every state it passes through is one a new worker accepts, also the last.

    With no polls to wait, the job is left running with nothing to count and
    is cancelled by the next poll, which takes the count to -1. That file is
    the one a zero-poll slow cancellation legitimately ends in.
    """
    settings = limited("cancel_slow", polls=polls, hang=True)
    worker, _spec, status = counted(tmp_path, settings)

    def fresh() -> SimWorker:
        return SimWorker(tmp_path / "worker", manifest(), settings)

    def saved() -> dict:
        return json.loads(job_file(worker).read_text(encoding="utf-8"))

    assert fresh().cancel(status.job).state == "running"
    assert saved()["stopping"] == polls and saved()["cancel_requested"] is True
    for left in range(polls - 1, 0, -1):
        assert fresh().poll(status.job).state == "running"
        assert saved()["stopping"] == left and SimWorker._usable(saved())
    assert fresh().poll(status.job).state == "cancelled"
    last = saved()
    assert last["stopping"] == (0 if polls else -1) and last["state"] == "cancelled"
    assert SimWorker._usable(last)
    found = job_file(worker).read_bytes()
    for _again in range(2):
        again = fresh()
        answers = [again.lookup("lease-1"), again.poll(status.job), again.cancel(status.job)]
        assert [answer.state for answer in answers] == ["cancelled"] * 3
        assert answers[0].code is None, "cancelled as asked, and not a tool failure"
    assert job_file(worker).read_bytes() == found


@pytest.mark.parametrize(
    "members",
    [{"stopping": -1}, {"cancel_errors": -1}, {"read_errors": -1}, {"cancel_requested": "yes"}],
    ids=str,
)
def test_i46_the_controller_records_such_a_job_once(tmp_path, capsys, members):
    """In a campaign: one tool failure, no cancellation, and a ledger that stays as it is."""
    root = in_flight_on_disk(tmp_path)
    path, job = saved_job(root)
    found = set_members(path, **members)
    events = one_failed_outcome(root, "base.0", job, found, path)
    assert "Traceback" not in printed(capsys)
    assert not [event for event in events if event["kind"] == "cancellation"]
    assert events[-1]["payload"] == {"improved": False, "reason": "infrastructure"}


def test_i46_the_rule_names_the_count_and_repeats_nothing(tmp_path):
    worker, _spec, _status = counted(tmp_path, limited("cancel_error", times=0))
    saved = json.loads(job_file(worker).read_text(encoding="utf-8"))
    assert simulated._saved_problem(saved) is None
    for members, said in (
        ({"cancel_errors": -1}, '"cancel_errors" is not a count this job can have reached'),
        ({"read_errors": 7}, '"read_errors" is not a count this job can have reached'),
        ({"stopping": -1}, '"stopping" is not a count this job can have reached'),
        ({"cancel_requested": "yes"}, '"cancel_requested" must be true where it is stated'),
    ):
        assert simulated._saved_problem({**saved, **members}) == said


def test_i46_the_engine_document_states_the_rule():
    text = guide()
    for phrase in (
        "[#46](https://github.com/shalan/sipath-pilot/issues/46)",
        "never below zero and never past the fault's `times`",
        "`times` of -1 still means always",
        "ends at -1",
    ):
        assert phrase in text, phrase
