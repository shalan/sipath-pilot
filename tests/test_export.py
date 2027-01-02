# SPDX-License-Identifier: Apache-2.0
"""``pilot export``: the offline evidence bundle of a graded campaign (plan section 18).

The campaigns here are graded through the test support: by the grader, or,
where a verdict has to cite evidence of its own, by a stand-in that writes the
verdict and the final grade. Everything else is the exporter's.
"""

from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

import pytest

from pilot.bundle import INDEX, LEDGER, MANIFEST, lineage
from pilot.bundle.export import ExportError, export, redaction_path, review_path
from pilot.canonical import digest, digest_bytes, strict_loads
from pilot.cli.main import EXIT_INVALID, EXIT_OK, EXIT_USAGE, main
from pilot.contracts import check_record
from pilot.contracts.evidence import (
    anchor_mismatch,
    bundle_gaps,
    redaction_mismatch,
    verify_chain,
)
from pilot.controller.state import replay
from pilot.controller.store import CampaignStore
from pilot.workers.sim import SimWorker
from support.graded import grade_campaign
from support.harness import GRID, Campaign, manifest, scripted, variant
from support.sipath import Fake
from support.sipath import manifest as sipath_manifest
from test_sipath_worker import SiPathCampaign

STOP = {"kind": "stop", "reason": "done"}
AT = "2027-01-04T12:30:00Z"


def graded(tmp_path: Path, steps=None) -> Campaign:
    """A finished campaign on the simulated worker, with the final grade of its nomination."""
    steps = [variant(0.6), variant(0.5), STOP] if steps is None else steps
    run = Campaign(tmp_path, manifest(), scripted(tmp_path / "s", steps))
    run.run()
    store = run.store()
    try:
        grade_campaign(store)
    finally:
        store.close()
    return run


@pytest.fixture
def run(tmp_path):
    return graded(tmp_path)


@pytest.fixture
def store(run):
    store = run.store()
    yield store
    store.close()


def read(path: Path):
    return strict_loads(path.read_bytes())


def tree(folder: Path) -> dict[str, str]:
    """Every file under a folder, by its path in it, with the digest of its bytes."""
    return {
        str(path.relative_to(folder)): digest_bytes(path.read_bytes())
        for path in sorted(folder.rglob("*"))
        if path.is_file()
    }


# -- what a bundle holds -------------------------------------------------------------


def test_a_bundle_carries_the_campaign_and_everything_its_ledger_cites(run, store, tmp_path):
    before = store.events()
    out = tmp_path / "bundle"
    done = export(store, out, run.worker.artifact, at=AT)
    index = read(out / INDEX)
    assert index == done.index and check_record(index, "pilot.bundle/v1") == []

    assert digest(read(out / MANIFEST)) == index["manifest"]["digest"] == store.manifest_digest
    carried = [strict_loads(line) for line in (out / LEDGER).read_bytes().splitlines()]
    assert carried == before and verify_chain(carried, first_sequence=0) is None
    assert index["ledger"] == {
        "path": LEDGER,
        "interval": "full",
        "first_sequence": 0,
        "last_sequence": len(before) - 1,
        "count": len(before),
        "start_prev": before[0]["prev"],
        "head": before[-1]["digest"],
    }
    # A bundle is a function of the campaign: it states the time of its last event.
    assert index["created"] == before[-1]["at"]
    assert index["contracts"] == before[0]["payload"]["contracts"]

    listed = {entry["digest"]: entry for entry in index["artifacts"]}
    assert len(listed) == len(index["artifacts"])
    for event in before:
        for member in ("execution", "report", "result", "observation", "proposal", "reply"):
            if member in event["payload"]:
                assert "path" in listed[event["payload"][member]]
    for entry in index["artifacts"]:
        if "path" in entry:
            content = (out / entry["path"]).read_bytes()
            assert digest_bytes(content) == entry["digest"] and len(content) == entry["bytes"]
    files = {INDEX, MANIFEST, LEDGER, *(e["path"] for e in index["artifacts"] if "path" in e)}
    files |= {entry["path"] for entry in index["verdicts"]}
    assert set(tree(out)) == files


def test_the_candidate_is_the_nomination_with_its_lineage(run, store, tmp_path):
    done = export(store, tmp_path / "bundle", run.worker.artifact, at=AT)
    events = store.events()
    nominated = replay(events).nomination["attempt"]
    assert done.index["candidate"]["attempt"] == nominated == "var.1"
    line = done.index["candidate"]["lineage"]
    assert line == lineage(events, nominated)
    kinds = [(events[n]["kind"], events[n].get("attempt")) for n in line]
    # The baseline it was proposed against, its own job, its nomination and its grade.
    assert ("baseline", "base.0") in kinds and ("visible_grade", "var.1") in kinds
    assert kinds[-2:] == [("nomination", "var.1"), ("final_grade", "var.1")]
    assert all(attempt in ("base.0", "var.1") for _, attempt in kinds)


def test_the_verdict_is_carried_and_everything_it_cites_is_listed(run, store, tmp_path):
    out = tmp_path / "bundle"
    done = export(store, out, run.worker.artifact, at=AT)
    (listed,) = done.index["verdicts"]
    verdict = read(out / listed["path"])
    assert digest(verdict) == listed["digest"]
    assert listed["digest"] == replay(store.events()).final_grades["development"]["verdict"]
    assert bundle_gaps(done.index, verdict) == []


def test_evidence_only_a_verdict_cites_is_carried(tmp_path):
    run = Campaign(tmp_path, manifest(), scripted(tmp_path / "s", [variant(0.6), STOP]))
    run.run()
    store = run.store()
    try:
        log = store.put_bytes(b"a log the grader kept\n")
        grade_campaign(store, evidence=(log,))
        out = tmp_path / "bundle"
        done = export(store, out, run.worker.artifact, at=AT)
        (entry,) = [e for e in done.index["artifacts"] if e["role"] == "evidence"]
        assert entry["digest"] == log
        assert (out / entry["path"]).read_bytes() == b"a log the grader kept\n"
        verdict = read(out / done.index["verdicts"][0]["path"])
        assert bundle_gaps(done.index, verdict) == []
    finally:
        store.close()


def test_evidence_the_campaign_does_not_hold_is_refused(tmp_path):
    run = Campaign(tmp_path, manifest(), scripted(tmp_path / "s", [variant(0.6), STOP]))
    run.run()
    store = run.store()
    try:
        missing = "sha256:" + "5" * 64
        grade_campaign(store, evidence=(missing,))
        count = store.count
        with pytest.raises(ExportError, match=f"evidence the campaign does not hold: {missing}"):
            export(store, tmp_path / "bundle", run.worker.artifact)
        assert store.count == count and not (tmp_path / "bundle").exists()
    finally:
        store.close()


def test_an_artifact_the_simulated_worker_names_is_declared_withheld(run, store, tmp_path):
    assert SimWorker.artifact(run.worker, "sha256:" + "0" * 64) is None
    done = export(store, tmp_path / "bundle", run.worker.artifact, at=AT)
    named = {
        artifact["digest"]: artifact
        for result in run.results()
        for artifact in result.get("artifacts", [])
    }
    assert named
    withheld = {e["digest"]: e for e in done.index["artifacts"] if "withheld" in e}
    assert set(withheld) == set(named) and done.withheld == len(named)
    for name, entry in withheld.items():
        assert entry == {**named[name], "withheld": {"reason": "other"}}


# -- the ledger and the review record ------------------------------------------------


def test_the_export_is_recorded_and_anchored(run, store, tmp_path):
    out = tmp_path / "bundle"
    done = export(store, out, run.worker.artifact, at=AT)
    events = store.events()
    assert done.appended and done.sequence == len(events) - 1
    last = events[-1]
    assert last["kind"] == "export" and last["at"] == AT
    assert last["payload"] == {
        "scope": "candidate",
        "inventory": done.index["inventory"],
        "ledger": {k: v for k, v in done.index["ledger"].items() if k not in ("path", "interval")},
        "restricted": False,
    }
    assert [entry["sequence"] for entry in replay(events).exports] == [done.sequence]

    assert done.review == review_path(out) and done.redaction is None
    review = read(done.review)
    assert check_record(review, "pilot.review-record/v1") == []
    assert anchor_mismatch(done.index, review) == [] and review["recorded"] == AT
    # The anchor is kept beside the bundle, never in it.
    assert out not in done.review.parents


def test_exporting_again_writes_the_same_bundle_and_records_nothing(run, store, tmp_path):
    out = tmp_path / "bundle"
    first = export(store, out, run.worker.artifact, at=AT)
    held, count, review = tree(out), store.count, first.review.read_bytes()
    again = export(store, out, run.worker.artifact, at="2027-01-05T00:00:00Z")
    assert not again.appended and again.sequence == first.sequence
    assert again.index == first.index
    assert (tree(out), store.count, first.review.read_bytes()) == (held, count, review)
    # Elsewhere it is the same bundle too, byte for byte, and still recorded once.
    other = export(store, tmp_path / "copy", run.worker.artifact)
    assert tree(tmp_path / "copy") == held and not other.appended and store.count == count


def test_an_export_interrupted_before_its_event_is_finished_by_the_same_command(
    run, store, tmp_path, monkeypatch
):
    out = tmp_path / "bundle"
    count = store.count

    def lost(*_, **__):
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(store, "append", lost)
        with pytest.raises(KeyboardInterrupt):
            export(store, out, run.worker.artifact, at=AT)
    assert (out / INDEX).is_file() and store.count == count
    assert not review_path(out).exists()
    held = tree(out)
    done = export(store, out, run.worker.artifact, at=AT)
    assert done.appended and store.count == count + 1 and tree(out) == held
    assert anchor_mismatch(done.index, read(done.review)) == []


def test_an_export_interrupted_while_writing_starts_the_bundle_again(run, store, tmp_path):
    out = tmp_path / "bundle"
    partial = tmp_path / "bundle.partial"
    (partial / "objects").mkdir(parents=True)
    (partial / "objects" / "stale").write_text("left by an interrupted export")
    (partial / MANIFEST).write_text("{")
    done = export(store, out, run.worker.artifact, at=AT)
    assert not partial.exists() and done.appended
    assert "objects/stale" not in tree(out)
    assert digest(read(out / MANIFEST)) == store.manifest_digest


def test_an_export_interrupted_before_its_review_record_writes_it(run, store, tmp_path):
    out = tmp_path / "bundle"
    first = export(store, out, run.worker.artifact, at=AT)
    first.review.unlink()
    again = export(store, out, run.worker.artifact, at=AT)
    assert not again.appended
    assert anchor_mismatch(again.index, read(again.review)) == []


def test_a_later_grade_is_exported_with_the_earlier_export_in_its_interval(run, store, tmp_path):
    first = export(store, tmp_path / "one", run.worker.artifact, at=AT)
    grade_campaign(store, "final", at="2027-01-04T13:00:00Z")
    second = export(store, tmp_path / "two", run.worker.artifact, at="2027-01-04T13:30:00Z")
    assert second.appended and second.index["inventory"] != first.index["inventory"]
    assert second.index["ledger"]["last_sequence"] == first.sequence + 1
    assert len(second.index["verdicts"]) == 2
    assert check_record(second.index, "pilot.bundle/v1") == []
    state = replay(store.events())
    assert [entry["inventory"] for entry in state.exports] == [
        first.index["inventory"],
        second.index["inventory"],
    ]
    # The first bundle is still what the ledger recorded for it.
    assert not export(store, tmp_path / "two", run.worker.artifact).appended


# -- what is refused -----------------------------------------------------------------


def test_a_campaign_without_a_final_grade_has_no_bundle(tmp_path):
    run = Campaign(tmp_path, manifest(), scripted(tmp_path / "s", [variant(0.6), STOP]))
    run.run()
    store = run.store()
    try:
        count = store.count
        with pytest.raises(ExportError, match="no final grade") as refused:
            export(store, tmp_path / "bundle", run.worker.artifact)
        assert refused.value.usage and store.count == count
        assert not (tmp_path / "bundle").exists()
    finally:
        store.close()


@pytest.mark.parametrize("held", ["another bundle", "other files", "an empty directory"])
def test_a_place_that_holds_something_else_is_not_written_over(run, store, tmp_path, held):
    out = tmp_path / "bundle"
    out.mkdir()
    if held == "another bundle":
        (out / INDEX).write_text(json.dumps({"inventory": "sha256:" + "1" * 64}))
    elif held == "other files":
        (out / "notes.txt").write_text("mine")
    count = store.count
    if held == "an empty directory":
        assert export(store, out, run.worker.artifact, at=AT).appended
        return
    before = tree(out)
    with pytest.raises(ExportError, match="does not hold this bundle") as refused:
        export(store, out, run.worker.artifact, at=AT)
    assert refused.value.usage and tree(out) == before and store.count == count


def test_the_review_record_of_another_bundle_is_not_written_over(run, store, tmp_path):
    kept = tmp_path / "anchor.json"
    first = export(store, tmp_path / "one", run.worker.artifact, review=kept, at=AT)
    assert first.review == kept and not review_path(tmp_path / "one").exists()
    grade_campaign(store, "final", at="2027-01-04T13:00:00Z")
    held, count = kept.read_bytes(), store.count
    with pytest.raises(ExportError, match="not the review record of this bundle") as refused:
        export(store, tmp_path / "two", run.worker.artifact, review=kept)
    assert refused.value.usage and kept.read_bytes() == held
    assert store.count == count and not (tmp_path / "two").exists()


def test_an_object_the_store_lost_is_named(run, store, tmp_path):
    event = next(e for e in store.events() if e["kind"] == "observation")
    name = event["payload"]["observation"].removeprefix("sha256:")
    (tmp_path / "campaign" / "objects" / "sha256" / name[:2] / name[2:]).unlink()
    count = store.count
    with pytest.raises(ExportError, match=f"event {event['sequence']} cites a observation"):
        export(store, tmp_path / "bundle", run.worker.artifact)
    assert store.count == count and not (tmp_path / "bundle").exists()


def test_bytes_that_are_not_the_artifact_are_refused(run, store, tmp_path):
    with pytest.raises(ExportError, match="is not that object"):
        export(store, tmp_path / "bundle", lambda name: b"something else")
    assert not (tmp_path / "bundle").exists()


# -- a restricted export -------------------------------------------------------------


def test_a_restricted_export_withholds_a_role_and_binds_itself_to_the_full_bundle(
    run, store, tmp_path
):
    full = export(store, tmp_path / "full", run.worker.artifact, at=AT)
    out = tmp_path / "restricted"
    done = export(store, out, run.worker.artifact, withhold=["reply"], at=AT)
    index = done.index
    assert check_record(index, "pilot.bundle/v1") == []
    replies = [entry for entry in full.index["artifacts"] if entry["role"] == "reply"]
    assert replies
    kept_back = {entry["digest"] for entry in replies}
    for entry in index["artifacts"]:
        if entry["digest"] in kept_back:
            assert entry["withheld"] == {"reason": "private"} and "path" not in entry
    assert not any(path.endswith(name[7:]) for path in tree(out) for name in kept_back)
    assert index["ledger"] == full.index["ledger"] and index["inventory"] != full.index["inventory"]

    assert done.redaction == redaction_path(out)
    redaction = read(done.redaction)
    assert check_record(redaction, "pilot.redaction/v1") == []
    assert redaction_mismatch(redaction, full.index, index) == []
    assert {entry["digest"] for entry in redaction["entries"]} == kept_back
    # The record is kept by the campaign as well, so a later bundle can carry it.
    assert store.get_record(digest(redaction)) == redaction

    last = store.events()[-1]
    assert last["payload"]["restricted"] is True
    assert last["payload"]["redaction"] == digest(redaction)
    assert last["payload"]["inventory"] == index["inventory"]
    review = read(done.review)
    assert check_record(review, "pilot.review-record/v1") == []
    assert anchor_mismatch(index, review) == [] and review["redaction"] == digest(redaction)

    count = store.count
    again = export(store, out, run.worker.artifact, withhold=["reply"])
    assert not again.appended and store.count == count
    # The full bundle of the same interval is still the one the record names.
    assert not export(store, tmp_path / "full", run.worker.artifact).appended


def test_a_bundle_after_a_restricted_export_carries_its_redaction_record(run, store, tmp_path):
    done = export(store, tmp_path / "r", run.worker.artifact, withhold=["reply"], at=AT)
    grade_campaign(store, "final", at="2027-01-04T13:00:00Z")
    later = export(store, tmp_path / "later", run.worker.artifact)
    cited = digest(read(done.redaction))
    (entry,) = [e for e in later.index["artifacts"] if e["role"] == "redaction"]
    assert entry["digest"] == cited and (tmp_path / "later" / entry["path"]).is_file()


def test_withholding_a_role_nothing_has_is_refused(run, store, tmp_path):
    count = store.count
    # The simulated worker's netlists are already withheld: there is no file to keep back.
    for role in ("gds", "netlist"):
        with pytest.raises(ExportError, match=f"nothing of the role {role}") as refused:
            export(store, tmp_path / "bundle", run.worker.artifact, withhold=[role])
        assert refused.value.usage
    assert store.count == count and not (tmp_path / "bundle").exists()


# -- a worker that keeps its artifacts ------------------------------------------------


def test_the_sipath_worker_hands_out_the_artifacts_it_kept(tmp_path):
    fake = Fake(tmp_path / "fake")
    record = sipath_manifest()
    run = SiPathCampaign(tmp_path, fake, record, points=2)
    assert run.run().nomination is not None
    store = run.store()
    try:
        worker = run.new_worker()
        grade_campaign(store, artifact=worker.artifact)
        named = [a for result in run.results() for a in result.get("artifacts", [])]
        assert named
        for artifact in named:
            content = worker.artifact(artifact["digest"])
            assert hashlib.sha256(content).hexdigest() == artifact["digest"][7:]
            assert len(content) == artifact["bytes"]
        assert worker.artifact("sha256:" + "0" * 64) is None
        assert worker.artifact("../../jobs") is None

        out = tmp_path / "bundle"
        done = export(store, out, worker.artifact, at=AT)
        assert done.withheld == 0 and check_record(done.index, "pilot.bundle/v1") == []
        listed = {entry["digest"]: entry for entry in done.index["artifacts"]}
        for artifact in named:
            entry = listed[artifact["digest"]]
            assert entry["role"] == artifact["role"] and entry["bytes"] == artifact["bytes"]
            assert digest_bytes((out / entry["path"]).read_bytes()) == artifact["digest"]

        # A private artifact is kept back by role, and the bundle says so.
        role = named[0]["role"]
        restricted = export(store, tmp_path / "r", worker.artifact, withhold=[role], at=AT)
        kept_back = {a["digest"] for a in named if a["role"] == role}
        assert restricted.withheld == len(kept_back)
        assert {e["digest"] for e in read(restricted.redaction)["entries"]} == kept_back
    finally:
        store.close()


# -- the command ---------------------------------------------------------------------


def started(tmp_path: Path) -> Path:
    """A campaign the command ran to its nomination, with its final grade."""
    path = tmp_path / "manifest.json"
    path.write_text(json.dumps(manifest()), encoding="utf-8")
    root = tmp_path / "campaign"
    argv = ["run", str(path), "--dir", str(root), "--poll-interval", "0.01"]
    assert main([*argv, "--", sys.executable, str(GRID), "--name", "grid", "--points", "3"]) == 0
    store = CampaignStore.open(root)
    try:
        grade_campaign(store)
    finally:
        store.close()
    return root


def test_the_command_exports_and_says_what_it_wrote(tmp_path, capsys):
    root = started(tmp_path)
    capsys.readouterr()
    out = tmp_path / "bundle"
    assert main(["export", "--dir", str(root), "--out", str(out)]) == EXIT_OK
    text = capsys.readouterr().out
    index = read(out / INDEX)
    assert f"exported demo-01 to {out}" in text and index["inventory"] in text
    assert "withheld" in text and str(review_path(out)) in text
    assert "already recorded" not in text
    assert main(["inspect", str(root)]) == EXIT_OK
    capsys.readouterr()

    assert main(["export", "--dir", str(root), "--out", str(out)]) == EXIT_OK
    assert "already recorded" in capsys.readouterr().out

    restricted = tmp_path / "restricted"
    argv = ["export", "--dir", str(root), "--out", str(restricted), "--withhold", "reply"]
    assert main(argv) == EXIT_OK
    assert str(redaction_path(restricted)) in capsys.readouterr().out
    kept = tmp_path / "kept" / "anchor.json"
    argv = ["export", "--dir", str(root), "--out", str(tmp_path / "b2"), "--review", str(kept)]
    assert main(argv) == EXIT_OK and anchor_mismatch(index, read(kept)) == []


def test_the_command_refuses_what_it_cannot_export(tmp_path, capsys):
    out = tmp_path / "bundle"
    assert main(["export", "--dir", str(tmp_path / "none"), "--out", str(out)]) == EXIT_INVALID
    assert "none" in capsys.readouterr().err

    path = tmp_path / "manifest.json"
    path.write_text(json.dumps(manifest()), encoding="utf-8")
    root = tmp_path / "campaign"
    argv = ["run", str(path), "--dir", str(root), "--poll-interval", "0.01"]
    assert main([*argv, "--", sys.executable, str(GRID), "--name", "grid", "--points", "2"]) == 0
    capsys.readouterr()
    assert main(["export", "--dir", str(root), "--out", str(out)]) == EXIT_USAGE
    assert "no final grade" in capsys.readouterr().err and not out.exists()

    (root / "run.json").unlink()
    assert main(["export", "--dir", str(root), "--out", str(out)]) == EXIT_USAGE
    assert "run.json" in capsys.readouterr().err
