# SPDX-License-Identifier: Apache-2.0
"""The independent final grade at level L0 (plan sections 4 A2 and 5), and ``pilot grade``.

The grader reads the ledger for which attempt was nominated and which report
each attempt ended with, and recomputes the rest from the stored reports. The
simulated worker writes no artifact, so where a test needs a candidate whose
artifacts are at hand, it hands the grader the bytes the simulation would have
written, or runs the campaign on the SiPath worker against the stand-in server.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from conftest import ROOT
from pilot.bundle import INDEX
from pilot.bundle.export import export, review_path
from pilot.bundle.verify import OK, verify
from pilot.canonical import digest_bytes, strict_loads
from pilot.cli.main import EXIT_INVALID, EXIT_OK, EXIT_USAGE, main
from pilot.contracts import check_record, qualify_verdict
from pilot.controller.state import replay
from pilot.controller.store import CampaignStore
from pilot.evaluation.grader import EVALUATOR, GradeError, grade, recomputed, scopes
from support.graded import simulated_artifacts
from support.harness import GRID, Campaign, manifest, scripted, variant
from support.sipath import Fake
from support.sipath import manifest as sipath_manifest
from test_sipath_worker import SiPathCampaign

STOP = {"kind": "stop", "reason": "done"}
AT = "2027-01-04T12:00:00Z"
LATER = "2027-01-04T12:05:00Z"
CONDITIONS = ("corner", "mode", "workload")


def finished(tmp_path: Path, record=None, sim=None) -> Campaign:
    """A campaign on the simulated worker, run to its nomination: the variant at 0.6."""
    record = manifest() if record is None else record
    run = Campaign(tmp_path, record, scripted(tmp_path / "s", [variant(0.6), STOP]), sim=sim)
    run.run()
    return run


@pytest.fixture
def run(tmp_path):
    return finished(tmp_path)


@pytest.fixture
def store(run):
    store = run.store()
    yield store
    store.close()


def reports(store: CampaignStore) -> tuple[str, dict, dict]:
    """The digest of the nominated attempt's report, that report and the baseline's."""
    state = replay(store.events())
    nominated = state.attempts[state.nomination["attempt"]]
    baseline = state.attempts[state.baseline]
    return nominated.report, store.get_record(nominated.report), store.get_record(baseline.report)


def measured(report: dict, wanted: dict) -> float:
    """The value a report states for a cost of the objective, which is in its unit here."""
    (found,) = [
        m
        for m in report["measurements"]
        if m["name"] == wanted["metric"] and all(m.get(c) == wanted.get(c) for c in CONDITIONS)
    ]
    assert found["unit"] == wanted["unit"]
    return found["value"]


def objects(run: Campaign) -> dict[str, str]:
    """Every file of the campaign directory but the ledger, with the digest of its bytes."""
    folder = run.root / "campaign"
    return {
        str(path.relative_to(folder)): digest_bytes(path.read_bytes())
        for path in sorted(folder.rglob("*"))
        if path.is_file() and not path.name.startswith("ledger.sqlite")
    }


def lose(store: CampaignStore, name: str) -> Path:
    return store._object_path(name)


# -- a candidate whose artifacts are at hand ------------------------------------------


@pytest.fixture(scope="module")
def physical(tmp_path_factory):
    """A campaign on the SiPath worker against the stand-in server, run to its nomination."""
    tmp = tmp_path_factory.mktemp("physical")
    run = SiPathCampaign(tmp, Fake(tmp / "fake"), sipath_manifest(), points=2)
    assert run.run().nomination["attempt"] is not None
    return run


def test_a_nomination_is_graded_from_its_stored_reports(physical, tmp_path):
    store = physical.store()
    try:
        before = store.count
        name, report, baseline = reports(store)
        worker = physical.new_worker()
        done = grade(store, worker.artifact, "development", at=AT)
        assert done.appended and done.sequence == before and done.unusable == ()
        state = replay(store.events())
        nominated = state.nomination["attempt"]

        verdict = store.get_record(done.payload["verdict"])
        assert check_record(verdict, "pilot.verdict/v1") == []
        assert qualify_verdict(verdict, store.manifest) == []
        assert verdict["candidate"] == {
            "run": report["run"],
            "graph": report["graph"],
            "attempt": nominated,
            "artifacts": report["artifacts"],
        }
        assert verdict["evaluator"] == EVALUATOR and verdict["graded"] == AT
        assert verdict["scope"] == "development"
        assert verdict["manifest"] == store.manifest_digest
        assert [check["name"] for check in verdict["checks"]] == [
            check["name"] for check in store.manifest["task"]["checks"]
        ]
        for check in verdict["checks"]:
            assert (check["status"], check["requested"], check["achieved"]) == ("pass", "L0", "L0")
            assert check["evidence"] == [name]
        # Recorded as what it is: L0, which screens and does not rank.
        assert verdict["level"] == "L0" and verdict["eligible"] is True
        assert verdict["score"] is None and verdict["exclusions"] == []

        event = store.events()[-1]
        assert event["kind"] == "final_grade" and event["attempt"] == nominated
        assert event["at"] == AT and event["payload"] == done.payload
        assert {m: done.payload[m] for m in ("scope", "level", "eligible")} == {
            "scope": "development",
            "level": "L0",
            "eligible": True,
        }
        objective = store.manifest["measurement"]["objective"]
        assert done.payload["costs"] == [
            {
                **wanted,
                "baseline": measured(baseline, wanted),
                "candidate": measured(report, wanted),
            }
            for wanted in objective["costs"]
        ]
        assert state.final_grades == {"development": done.payload}

        # The graded campaign exports, and its bundle verifies as a full offline audit.
        bundle = export(store, tmp_path / "bundle", worker.artifact, at=LATER)
        assert bundle.withheld == 0
        checked = verify(bundle.out, bundle.review.read_bytes())
        assert checked.verified and checked.anchored and not checked.withheld, checked
    finally:
        store.close()


@pytest.mark.parametrize(
    ("damage", "said"),
    [
        (lambda path: path.unlink(), "the worker holds no such file"),
        (
            lambda path: path.write_bytes(path.read_bytes() + b"\n"),
            "the worker's file is not that object",
        ),
    ],
    ids=["gone", "changed"],
)
def test_an_artifact_that_is_not_at_hand_leaves_every_check_missing(tmp_path, damage, said):
    run = SiPathCampaign(tmp_path, Fake(tmp_path / "fake"), sipath_manifest(), points=2)
    run.run()
    store = run.store()
    try:
        _, report, _ = reports(store)
        lost = report["artifacts"][0]
        hexa = lost["digest"].removeprefix("sha256:")
        damage(tmp_path / "worker" / "artifacts" / "sha256" / hexa[:2] / hexa)

        done = grade(store, run.new_worker().artifact, "development", at=AT)
        assert done.unusable == (f"{lost['role']} {lost['digest']}: {said}",)
        verdict = store.get_record(done.payload["verdict"])
        assert qualify_verdict(verdict, store.manifest) == []
        assert {check["status"] for check in verdict["checks"]} == {"missing"}
        assert all(check["achieved"] is None for check in verdict["checks"])
        assert verdict["level"] is None and verdict["eligible"] is False
        assert (done.payload["level"], done.payload["eligible"]) == (None, False)
        # The reports were read all the same: the costs are what they state.
        assert len(done.payload["costs"]) == len(
            store.manifest["measurement"]["objective"]["costs"]
        )
    finally:
        store.close()


# -- what a report states, and nothing more -------------------------------------------


def test_a_simulated_candidate_is_graded_and_is_never_eligible(run, store):
    _, report, _ = reports(store)
    done = grade(store, run.worker.artifact, "development", at=AT)
    (netlist,) = report["artifacts"]
    assert done.unusable == (f"netlist {netlist['digest']}: the worker holds no such file",)
    verdict = store.get_record(done.payload["verdict"])
    assert qualify_verdict(verdict, store.manifest) == []
    assert [check["status"] for check in verdict["checks"]] == ["missing"] * len(verdict["checks"])
    assert verdict["level"] is None and verdict["eligible"] is False and verdict["score"] is None
    assert done.payload["costs"] and replay(store.events()).final_grades["development"]


def test_with_its_artifacts_at_hand_a_candidate_passes_what_its_report_states(run, store):
    done = grade(store, simulated_artifacts(store), "development", at=AT)
    verdict = store.get_record(done.payload["verdict"])
    assert done.unusable == () and qualify_verdict(verdict, store.manifest) == []
    assert {check["status"] for check in verdict["checks"]} == {"pass"}
    assert verdict["level"] == "L0" and verdict["eligible"] is True


def test_a_nominated_baseline_is_graded_against_itself(tmp_path):
    run = Campaign(tmp_path, manifest(), scripted(tmp_path / "s", [STOP]))
    run.run()
    store = run.store()
    try:
        state = replay(store.events())
        assert state.nomination["attempt"] == state.baseline and not state.nomination["improved"]
        done = grade(store, simulated_artifacts(store), "development", at=AT)
        assert done.attempt == state.baseline and done.payload["eligible"] is True
        assert done.payload["costs"]
        assert all(cost["baseline"] == cost["candidate"] for cost in done.payload["costs"])
    finally:
        store.close()


def test_a_check_is_decided_over_every_statement_of_it(tmp_path):
    optional = ("drc", "lvs", "antenna")
    record = manifest()
    names = [check["name"] for check in record["task"]["checks"]]
    assert set(optional) < set(names)
    record["task"]["checks"] = [
        {"name": name, "required": name not in optional, "min_level": "L1"} for name in names
    ]
    stated = [
        {"name": name, "status": "pass", "corner": corner}
        for name in names
        if name not in optional
        for corner in ("slow", "fast")
    ]
    stated += [
        # Failed in one corner: failed. Undecided in one: inconclusive. "lvs" is not stated.
        {"name": "drc", "status": "pass", "corner": "slow"},
        {"name": "drc", "status": "inconclusive", "corner": "fast"},
        {"name": "antenna", "status": "inconclusive", "corner": "slow"},
        {"name": "antenna", "status": "fail", "corner": "fast"},
    ]
    patch = {"attempt": "var.1", "kind": "patch_report", "patch": {"checks": stated}}
    run = finished(tmp_path, record, sim={"optimum": {"place.density": 0.6}, "faults": [patch]})
    store = run.store()
    try:
        assert replay(store.events()).nomination["attempt"] == "var.1"
        done = grade(store, simulated_artifacts(store), "development", at=AT)
        verdict = store.get_record(done.payload["verdict"])
        assert qualify_verdict(verdict, store.manifest) == []
        got = {check["name"]: (check["status"], check["achieved"]) for check in verdict["checks"]}
        assert got.pop("drc") == ("inconclusive", "L0")
        assert got.pop("antenna") == ("fail", "L0")
        assert got.pop("lvs") == ("missing", None)
        assert set(got.values()) == {("pass", "L0")}
        # The level and the eligibility follow the required checks alone.
        assert verdict["level"] == "L0" and verdict["eligible"] is True
    finally:
        store.close()


def test_a_cost_is_stated_only_if_both_reports_measure_it(store):
    _, report, baseline = reports(store)
    objective = store.manifest["measurement"]["objective"]
    first, *rest = objective["costs"]
    assert rest
    assert recomputed(objective, baseline, report) == [
        {**wanted, "baseline": measured(baseline, wanted), "candidate": measured(report, wanted)}
        for wanted in objective["costs"]
    ]
    # Without a measurement of the first cost in either report, it is left out, not guessed.
    short = {
        **baseline,
        "measurements": [m for m in baseline["measurements"] if m["name"] != first["metric"]],
    }
    assert [c["metric"] for c in recomputed(objective, short, report)] == [
        c["metric"] for c in rest
    ]
    assert [c["metric"] for c in recomputed(objective, report, short)] == [
        c["metric"] for c in rest
    ]
    # A value in a unit that is not one of the cost's is no measurement of it.
    other = {
        **baseline,
        "measurements": [
            {**m, "unit": "W"} if m["name"] == first["metric"] else m
            for m in baseline["measurements"]
        ],
    }
    assert recomputed(objective, other, report) == recomputed(objective, short, report)


# -- the scopes -----------------------------------------------------------------------


def test_in_the_final_scope_an_l0_grade_makes_nothing_eligible_where_the_task_asks_l1(run, store):
    assert scopes(store) == ["development", "final"]
    source = simulated_artifacts(store)
    first = grade(store, source, "development", at=AT)
    final = grade(store, source, "final", at=LATER)
    verdict = store.get_record(final.payload["verdict"])
    assert qualify_verdict(verdict, store.manifest) == []
    assert {check["status"] for check in verdict["checks"]} == {"pass"}
    assert (verdict["scope"], verdict["level"], verdict["eligible"]) == ("final", "L0", False)
    assert (
        first.payload["eligible"] is True and first.payload["verdict"] != final.payload["verdict"]
    )
    assert replay(store.events()).final_grades == {
        "development": first.payload,
        "final": final.payload,
    }


def test_in_the_final_scope_an_l0_grade_is_enough_where_the_task_asks_no_more(tmp_path):
    record = manifest()
    for check in record["task"]["checks"]:
        check["min_level"] = "L0"
    run = finished(tmp_path, record)
    store = run.store()
    try:
        done = grade(store, simulated_artifacts(store), "final", at=AT)
        verdict = store.get_record(done.payload["verdict"])
        assert qualify_verdict(verdict, store.manifest) == []
        assert (verdict["level"], verdict["eligible"]) == ("L0", True)
    finally:
        store.close()


def test_a_scope_the_campaign_does_not_permit_is_refused(tmp_path):
    run = finished(tmp_path, manifest(**{"measurement/verification_scope": ["development"]}))
    store = run.store()
    try:
        count, before = store.count, objects(run)
        with pytest.raises(GradeError, match="does not permit the grading scope 'final'") as no:
            grade(store, run.worker.artifact, "final")
        assert no.value.usage and store.count == count and objects(run) == before
    finally:
        store.close()


# -- when there is nothing to grade ---------------------------------------------------


def test_a_campaign_is_not_graded_before_its_nomination(tmp_path):
    run = Campaign(tmp_path, manifest(), scripted(tmp_path / "s", [STOP]))
    store = run.store()
    try:
        count, before = store.count, objects(run)
        with pytest.raises(GradeError, match="no nomination yet") as refused:
            grade(store, run.worker.artifact, "development")
        assert refused.value.usage and store.count == count and objects(run) == before
    finally:
        store.close()


def test_a_campaign_that_nominated_nothing_is_not_graded(tmp_path):
    fault = {"attempt": "base.0", "kind": "check_fail", "check": "drc"}
    run = finished(tmp_path, sim={"optimum": {"place.density": 0.6}, "faults": [fault]})
    store = run.store()
    try:
        assert replay(store.events()).nomination["attempt"] is None
        count, before = store.count, objects(run)
        with pytest.raises(GradeError, match="nominated no candidate") as refused:
            grade(store, run.worker.artifact, "development")
        assert refused.value.usage and store.count == count and objects(run) == before
    finally:
        store.close()


# -- a stored report that is gone or changed ------------------------------------------


@pytest.mark.parametrize("which", ["nominated", "baseline"])
@pytest.mark.parametrize(
    ("damage", "said"),
    [
        (lambda path: path.unlink(), "is not in the store"),
        (lambda path: path.write_bytes(path.read_bytes().replace(b"pass", b"fail", 1)), "changed"),
    ],
    ids=["gone", "changed"],
)
def test_a_stored_report_that_is_gone_or_changed_is_named_and_nothing_is_graded(
    run, store, which, damage, said
):
    state = replay(store.events())
    attempt = state.nomination["attempt"] if which == "nominated" else state.baseline
    name = state.attempts[attempt].report
    damage(lose(store, name))
    count, before = store.count, objects(run)
    with pytest.raises(
        GradeError, match=f"the report of attempt {attempt}, {name}, .*{said}"
    ) as no:
        grade(store, simulated_artifacts(store), "development")
    assert not no.value.usage
    assert store.count == count and objects(run) == before


# -- once, and resumable --------------------------------------------------------------


def test_a_second_grade_changes_nothing(run, store):
    first = grade(store, simulated_artifacts(store), "development", at=AT)
    count, before = store.count, objects(run)
    again = grade(store, run.worker.artifact, "development", at=LATER)
    assert not again.appended and again.unusable == ()
    assert (again.payload, again.sequence, again.attempt) == (
        first.payload,
        first.sequence,
        first.attempt,
    )
    assert store.count == count and objects(run) == before


def test_a_grade_is_refused_when_another_command_wrote_to_the_ledger_meanwhile(run):
    first, second = run.store(), run.store()
    try:
        source = simulated_artifacts(first)
        grade(first, source, "development", at=AT)
        count = first.count
        with pytest.raises(GradeError, match="extended by another writer; run the") as refused:
            grade(second, source, "final", at=LATER)
        assert not refused.value.usage
        assert len(first.events()) == count and list(replay(first.events()).final_grades) == [
            "development"
        ]
    finally:
        first.close()
        second.close()


def test_a_grade_interrupted_before_its_event_is_finished_by_the_same_call(
    run, store, monkeypatch, tmp_path
):
    source = simulated_artifacts(store)
    count, before = store.count, objects(run)

    def killed(*args, **kwargs):
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(CampaignStore, "append", killed)
        with pytest.raises(KeyboardInterrupt):
            grade(store, source, "development", at=AT)
    # The verdict was written; the ledger says nothing of it.
    assert store.count == count and replay(store.events()).final_grades == {}
    (left,) = set(objects(run)) - set(before)

    done = grade(store, source, "development", at=LATER)
    assert done.appended and store.count == count + 1
    verdict = store.get_record(done.payload["verdict"])
    assert qualify_verdict(verdict, store.manifest) == [] and verdict["graded"] == LATER
    # The verdict of the interrupted call stays in the store and nothing cites it.
    assert (run.root / "campaign" / left).is_file()
    bundle = export(store, tmp_path / "bundle", source, at=LATER)
    assert [entry["digest"] for entry in bundle.index["verdicts"]] == [done.payload["verdict"]]
    assert verify(bundle.out, bundle.review.read_bytes()).verified


# -- the command ----------------------------------------------------------------------


def started(tmp_path: Path, points: int = 3) -> Path:
    path = tmp_path / "manifest.json"
    path.write_text(json.dumps(manifest()), encoding="utf-8")
    root = tmp_path / "campaign"
    argv = ["run", str(path), "--dir", str(root), "--poll-interval", "0.01"]
    policy = [sys.executable, str(GRID), "--name", "grid", "--points", str(points)]
    assert main([*argv, "--", *policy]) == EXIT_OK
    return root


def test_the_command_grades_every_scope_once(tmp_path, capsys):
    root = started(tmp_path)
    capsys.readouterr()
    assert main(["grade", str(root)]) == EXIT_OK
    text = capsys.readouterr().out
    store = CampaignStore.open(root)
    try:
        grades = replay(store.events()).final_grades
        count = store.count
    finally:
        store.close()
    assert list(grades) == ["development", "final"]
    for scope, payload in grades.items():
        assert f"graded demo-01 in the {scope} scope" in text and payload["verdict"] in text
    assert "no level, not eligible" in text and "the worker holds no such file" in text
    assert "cost " in text and "already recorded" not in text

    assert main(["grade", str(root)]) == EXIT_OK
    again = capsys.readouterr().out
    assert again.count("already recorded; nothing was written") == 2
    # A grade found recorded is printed as it was when it was made.
    assert [line for line in again.splitlines() if line.startswith("cost")] == [
        line for line in text.splitlines() if line.startswith("cost")
    ]
    assert main(["grade", str(root), "--scope", "final"]) == EXIT_OK
    assert capsys.readouterr().out.count("already recorded") == 1
    store = CampaignStore.open(root)
    try:
        assert store.count == count
    finally:
        store.close()


def test_the_command_finishes_a_grade_that_was_interrupted(tmp_path, capsys, monkeypatch):
    root = started(tmp_path, points=2)
    real = CampaignStore.append

    def killed(self, kind, *args, **kwargs):
        if kind == "final_grade" and args[1]["scope"] == "final":
            raise KeyboardInterrupt
        return real(self, kind, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(CampaignStore, "append", killed)
        with pytest.raises(KeyboardInterrupt):
            main(["grade", str(root)])
    capsys.readouterr()
    assert main(["grade", str(root)]) == EXIT_OK
    text = capsys.readouterr().out
    assert text.count("already recorded") == 1 and text.count("graded demo-01") == 2
    store = CampaignStore.open(root)
    try:
        assert list(replay(store.events()).final_grades) == ["development", "final"]
    finally:
        store.close()


def test_the_command_refuses_what_it_cannot_grade(tmp_path, capsys):
    assert main(["grade", str(tmp_path / "none")]) == EXIT_INVALID
    assert "none" in capsys.readouterr().err

    root = started(tmp_path, points=2)
    capsys.readouterr()
    assert main(["grade", str(root), "--scope", "development"]) == EXIT_OK
    capsys.readouterr()
    store = CampaignStore.open(root)
    try:
        state = replay(store.events())
        name = state.attempts[state.nomination["attempt"]].report
        lose(store, name).unlink()
    finally:
        store.close()
    assert main(["grade", str(root), "--scope", "final"]) == EXIT_INVALID
    assert f"{name}, is not in the store; nothing was graded" in capsys.readouterr().err

    (root / "run.json").unlink()
    assert main(["grade", str(root)]) == EXIT_USAGE
    assert "run.json" in capsys.readouterr().err


def test_the_command_does_not_grade_an_unfinished_campaign(tmp_path, capsys):
    root = started(tmp_path, points=2)
    store = CampaignStore.open(root)
    try:
        record, binding = store.manifest, (root / "run.json").read_text(encoding="utf-8")
    finally:
        store.close()
    # The same campaign as it is before its first job: frozen, bound to its worker, no more.
    early = tmp_path / "early"
    run = Campaign(early, record, scripted(early / "s", [STOP]))
    (run.root / "campaign" / "run.json").write_text(binding, encoding="utf-8")
    capsys.readouterr()
    assert main(["grade", str(run.root / "campaign")]) == EXIT_USAGE
    assert "no nomination yet" in capsys.readouterr().err


def pilot(*argv: str) -> subprocess.CompletedProcess:
    """The command in a process of its own."""
    env = {**os.environ, "PYTHONPATH": str(ROOT / "src")}
    return subprocess.run(
        [sys.executable, "-m", "pilot", *argv],
        capture_output=True,
        text=True,
        check=False,
        timeout=300,
        env=env,
    )


def test_run_grade_qualify_export_and_verify_each_in_a_process_of_its_own(tmp_path):
    path = tmp_path / "manifest.json"
    path.write_text(json.dumps(manifest()), encoding="utf-8")
    root, out = tmp_path / "campaign", tmp_path / "bundle"
    policy = [sys.executable, str(GRID), "--name", "grid", "--points", "3"]
    ran = pilot("run", str(path), "--dir", str(root), "--poll-interval", "0.01", "--", *policy)
    assert ran.returncode == EXIT_OK, ran.stderr

    graded = pilot("grade", str(root))
    assert graded.returncode == EXIT_OK, graded.stderr
    assert "graded demo-01 in the development scope" in graded.stdout
    exported = pilot("export", "--dir", str(root), "--out", str(out))
    assert exported.returncode == EXIT_OK, exported.stderr

    index = strict_loads((out / INDEX).read_bytes())
    assert len(index["verdicts"]) == 2
    for entry in index["verdicts"]:
        assert f"verdict    {entry['digest']}" in graded.stdout
        qualified = pilot(
            "qualify", str(out / entry["path"]), "--campaign", str(out / "manifest.json")
        )
        assert qualified.returncode == EXIT_OK, qualified.stdout + qualified.stderr

    checked = pilot("verify", str(out), "--review", str(review_path(out)), "--format", "json")
    assert checked.returncode == EXIT_OK, checked.stdout + checked.stderr
    report = json.loads(checked.stdout)
    assert {report[part]["status"] for part in ("integrity", "anchor", "evidence")} == {OK}
