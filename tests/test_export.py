# SPDX-License-Identifier: Apache-2.0
"""``pilot export``: the offline evidence bundle of a graded campaign (plan section 18).

The campaigns here are graded through the test support: by the grader, or,
where a verdict has to cite evidence of its own, by a stand-in that writes the
verdict and the final grade. Everything else is the exporter's.
"""

from __future__ import annotations

import hashlib
import json
import shutil
import sys
import threading
from pathlib import Path

import pytest

from pilot.bundle import INDEX, LEDGER, MANIFEST, lineage
from pilot.bundle import export as exporting
from pilot.bundle.export import ExportError, export, redaction_path, review_path
from pilot.bundle.verify import verify
from pilot.canonical import digest, digest_bytes, strict_loads
from pilot.cli.campaign import EXIT_STOPPED
from pilot.cli.main import EXIT_INVALID, EXIT_OK, EXIT_USAGE, main
from pilot.contracts import check_record
from pilot.contracts.evidence import (
    anchor_mismatch,
    bundle_gaps,
    redaction_mismatch,
    verify_chain,
)
from pilot.controller.hold import Busy, held
from pilot.controller.state import replay
from pilot.controller.store import CampaignStore
from pilot.evaluation.grader import grade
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


def staged(folder: Path, name: str = "bundle") -> list[Path]:
    """The staging directories beside a bundle's place."""
    return [path for path in folder.iterdir() if path.name.startswith(f".{name}.staging-")]


def cut_off(staging: Path, files, index) -> None:
    """An export that dies while it writes: some of the bundle, and no index."""
    (staging / "objects").mkdir()
    (staging / "objects" / "stale").write_text("left by an interrupted export")
    (staging / MANIFEST).write_text("{")
    raise KeyboardInterrupt


def test_an_export_killed_while_writing_starts_the_bundle_again(run, store, tmp_path, monkeypatch):
    out = tmp_path / "bundle"
    count = store.count
    with monkeypatch.context() as patch:
        patch.setattr(exporting, "_fill", cut_off)
        patch.setattr(
            exporting, "_discard", lambda staging: None
        )  # a killed process clears nothing
        with pytest.raises(KeyboardInterrupt):
            export(store, out, run.worker.artifact, at=AT)
    (left,) = staged(tmp_path)
    assert (left / "objects" / "stale").is_file() and not out.exists() and store.count == count

    done = export(store, out, run.worker.artifact, at=AT)
    assert done.appended and not left.exists() and staged(tmp_path) == []
    assert "objects/stale" not in tree(out)
    assert digest(read(out / MANIFEST)) == store.manifest_digest
    assert verify(out, done.review.read_bytes()).anchored


def test_an_export_that_fails_while_writing_leaves_no_scratch(run, store, tmp_path, monkeypatch):
    out = tmp_path / "bundle"

    def full(staging, files, index):
        (staging / MANIFEST).write_text("{")
        raise OSError(28, "No space left on device")

    count = store.count
    with monkeypatch.context() as patch:
        patch.setattr(exporting, "_fill", full)
        with pytest.raises(ExportError, match="cannot write the bundle: No space left"):
            export(store, out, run.worker.artifact, at=AT)
    assert [path.name for path in tmp_path.iterdir() if "bundle" in path.name] == []
    assert store.count == count


# Early look at 5fb77d3, point E1: the scratch of an export was the sibling
# OUT.partial, whatever it held, and the redaction record was written over
# whatever was at OUT.redaction.json.
@pytest.mark.parametrize("beside", ["bundle.partial", ".bundle.staging-0a1b2c3d"])
def test_a_bundle_beside_the_place_is_never_taken_for_scratch(run, store, tmp_path, beside):
    first = export(store, tmp_path / beside, run.worker.artifact, at=AT)
    held_before, review = tree(first.out), first.review.read_bytes()
    assert verify(first.out, review).anchored

    second = export(store, tmp_path / "bundle", run.worker.artifact, at=AT)
    assert tree(first.out) == held_before and tree(second.out) == held_before
    assert verify(first.out, review).anchored


def test_a_directory_of_a_staging_name_that_is_not_marked_is_left_alone(run, store, tmp_path):
    mine = tmp_path / ".bundle.staging-mine"
    mine.mkdir()
    (mine / "notes.txt").write_text("mine")
    other = tmp_path / ".bundle.staging-other"
    other.mkdir()
    # Marked by an export of another campaign directory to the same place.
    (other / exporting.MARK).write_bytes(
        exporting._mark(store, tmp_path / "bundle").replace(b"campaign", b"elsewhere")
    )
    export(store, tmp_path / "bundle", run.worker.artifact, at=AT)
    assert (mine / "notes.txt").read_text() == "mine" and (other / exporting.MARK).is_file()


def test_a_redaction_record_of_something_else_is_not_written_over(run, store, tmp_path):
    out = tmp_path / "restricted"
    redaction_path(out).write_text("mine")
    count = store.count
    with pytest.raises(ExportError, match="not the redaction record of this bundle") as refused:
        export(store, out, run.worker.artifact, withhold=["reply"], at=AT)
    assert refused.value.usage and redaction_path(out).read_text() == "mine"
    assert store.count == count and not out.exists() and not review_path(out).exists()

    # Its own record there is the export done before, and is finished as such.
    redaction_path(out).unlink()
    first = export(store, out, run.worker.artifact, withhold=["reply"], at=AT)
    again = export(store, out, run.worker.artifact, withhold=["reply"], at=AT)
    assert not again.appended and again.redaction == first.redaction


def test_a_record_is_written_by_way_of_a_name_nothing_else_has(run, store, tmp_path):
    out = tmp_path / "bundle"
    mine = tmp_path / "bundle.review.json.new"
    mine.write_text("mine")
    done = export(store, out, run.worker.artifact, at=AT)
    assert mine.read_text() == "mine"
    assert sorted(path.name for path in tmp_path.iterdir() if path.name.startswith(".")) == []
    assert anchor_mismatch(done.index, read(done.review)) == []


# Point E2: the review record could be written over the index it anchors, or
# over the redaction record, and a bundle with no name of its own raised.
@pytest.mark.parametrize("place", ["the index", "a file in it", "the bundle", "a link into it"])
def test_the_review_record_is_kept_outside_the_bundle(run, store, tmp_path, place):
    out = tmp_path / "bundle"
    review = {
        "the index": out / INDEX,
        "a file in it": out / "kept" / "anchor.json",
        "the bundle": out,
        "a link into it": tmp_path / "anchor.json",
    }[place]
    if place == "a link into it":
        review.symlink_to(out / INDEX)
    count = store.count
    with pytest.raises(ExportError, match="is kept outside it") as refused:
        export(store, out, run.worker.artifact, review=review, at=AT)
    assert refused.value.usage and store.count == count and not out.exists()

    done = export(store, out, run.worker.artifact, at=AT)
    assert verify(out, done.review.read_bytes()).anchored


def test_the_review_record_is_not_the_redaction_record(run, store, tmp_path):
    out = tmp_path / "restricted"
    count = store.count
    with pytest.raises(ExportError, match="the review record is another file") as refused:
        export(
            store,
            out,
            run.worker.artifact,
            withhold=["reply"],
            review=redaction_path(out),
            at=AT,
        )
    assert refused.value.usage and store.count == count
    assert not out.exists() and not redaction_path(out).exists()


@pytest.mark.parametrize("where", ["in it", "the directory itself"])
def test_a_bundle_is_written_outside_the_campaign(run, store, tmp_path, where):
    out = store.root / "bundle" if where == "in it" else store.root
    before, count = tree(store.root), store.count
    with pytest.raises(ExportError, match="a bundle is written outside it") as refused:
        export(store, out, run.worker.artifact, at=AT)
    assert refused.value.usage and store.count == count
    assert {k: v for k, v in tree(store.root).items() if "ledger" not in k} == {
        k: v for k, v in before.items() if "ledger" not in k
    }


# Point E3: a place that held the index of this bundle was taken for the
# bundle, whatever had become of its files.
def cut(out: Path) -> None:
    content = (out / LEDGER).read_bytes()
    (out / LEDGER).write_bytes(content[:-40])


def changed(out: Path) -> None:
    path = next(p for p in sorted((out / "objects").rglob("*")) if p.is_file())
    content = bytearray(path.read_bytes())
    content[0] ^= 1
    path.write_bytes(bytes(content))


def lost(out: Path) -> None:
    next(p for p in sorted((out / "objects").rglob("*")) if p.is_file()).unlink()


def added(out: Path) -> None:
    (out / "objects" / "note.txt").write_text("added later")


def linked(out: Path) -> None:
    (out / MANIFEST).rename(out.parent / "manifest.elsewhere")
    (out / MANIFEST).symlink_to(out.parent / "manifest.elsewhere")


@pytest.mark.parametrize("damage", [cut, changed, lost, added, linked])
def test_a_damaged_bundle_in_place_is_not_finished_as_this_one(run, store, tmp_path, damage):
    first = export(store, tmp_path / "first", run.worker.artifact, at=AT)
    out = tmp_path / "copy"
    shutil.copytree(first.out, out)
    damage(out)
    before, count = tree(out), store.count
    links = sorted(p.name for p in out.rglob("*") if p.is_symlink())
    with pytest.raises(ExportError, match="nothing was changed") as refused:
        export(store, out, run.worker.artifact, at=AT)
    assert refused.value.usage and "holds the index of this bundle" in str(refused.value)
    assert tree(out) == before and store.count == count and not review_path(out).exists()
    assert sorted(p.name for p in out.rglob("*") if p.is_symlink()) == links

    # A whole copy is this bundle, and is given its review record.
    whole = tmp_path / "whole"
    shutil.copytree(first.out, whole)
    done = export(store, whole, run.worker.artifact, at=AT)
    assert not done.appended and verify(whole, done.review.read_bytes()).anchored


# Point E4: of two exports of one campaign the second won, and the first
# failed on a directory that was no longer its own.
def test_a_second_command_is_refused_while_an_export_is_at_work(run, tmp_path, monkeypatch):
    out = tmp_path / "bundle"
    entered, release = threading.Event(), threading.Event()
    write = exporting._write
    outcome = {}

    def paused(*args, **kwargs):
        entered.set()
        assert release.wait(30)
        return write(*args, **kwargs)

    def first():
        mine = run.store()
        try:
            outcome["done"] = export(mine, out, run.worker.artifact, at=AT)
        except BaseException as exc:  # reported by the assertions below
            outcome["failed"] = exc
        finally:
            mine.close()

    monkeypatch.setattr(exporting, "_write", paused)
    thread = threading.Thread(target=first)
    thread.start()
    store = run.store()
    try:
        assert entered.wait(30)
        count = store.count
        with pytest.raises(Busy, match="another grade or export is at work"):
            export(store, out, run.worker.artifact, at=AT)
        with pytest.raises(Busy):
            export(store, tmp_path / "elsewhere", run.worker.artifact, at=AT)
        with pytest.raises(Busy):
            grade(store, run.worker.artifact, "final")
        # The second command read nothing and wrote nothing, here or beside the bundle.
        assert store.count == count and not out.exists() and not review_path(out).exists()
        assert not (tmp_path / "elsewhere").exists() and len(staged(tmp_path)) == 0
    finally:
        release.set()
        thread.join(30)
        store.close()
    assert "failed" not in outcome, outcome
    done = outcome["done"]
    assert done.appended and verify(out, done.review.read_bytes()).anchored
    store = run.store()
    try:
        assert [e["kind"] for e in store.events()].count("export") == 1
        # With the first one ended, the same command is the export done before.
        assert not export(store, out, run.worker.artifact, at=AT).appended
    finally:
        store.close()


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


def test_the_command_refuses_a_place_it_would_write_over(tmp_path, capsys, monkeypatch):
    root = started(tmp_path)
    store = CampaignStore.open(root)
    count = store.count
    store.close()
    capsys.readouterr()
    out = tmp_path / "bundle"
    argv = ["export", "--dir", str(root), "--out", str(out)]

    assert main([*argv, "--review", str(out / INDEX)]) == EXIT_USAGE
    assert "kept outside it" in capsys.readouterr().err and not out.exists()
    restricted = ["export", "--dir", str(root), "--out", str(tmp_path / "r"), "--withhold", "reply"]
    assert main([*restricted, "--review", str(tmp_path / "r.redaction.json")]) == EXIT_USAGE
    assert "another file" in capsys.readouterr().err and not (tmp_path / "r").exists()

    # A bundle with no name of its own: the current directory, by a dot.
    (tmp_path / "empty").mkdir()
    monkeypatch.chdir(tmp_path / "empty")
    for given in (".", "..", "./"):
        assert main(["export", "--dir", str(root), "--out", given]) == EXIT_USAGE
        assert "name the bundle directory" in capsys.readouterr().err
    assert list((tmp_path / "empty").iterdir()) == []

    assert main([*argv, "--review", str(tmp_path / "empty")]) == EXIT_USAGE
    assert "not the review record" in capsys.readouterr().err

    store = CampaignStore.open(root)
    assert store.count == count
    store.close()


def test_the_command_is_refused_while_another_holds_the_campaign(tmp_path, capsys):
    root = started(tmp_path)
    store = CampaignStore.open(root)
    count = store.count
    store.close()
    capsys.readouterr()
    out = tmp_path / "bundle"
    with held(root):
        assert main(["export", "--dir", str(root), "--out", str(out)]) == EXIT_STOPPED
        err = capsys.readouterr().err
        assert "another grade or export is at work" in err and "run the same command again" in err
        assert main(["grade", str(root), "--scope", "final"]) == EXIT_STOPPED
        assert "another grade or export is at work" in capsys.readouterr().err
    store = CampaignStore.open(root)
    assert store.count == count and not out.exists()
    store.close()
    assert main(["export", "--dir", str(root), "--out", str(out)]) == EXIT_OK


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


# Second early look at 0568f96, point E7: an export appends an event, and a ledger is
# extended under the contract revision it was frozen under and no other.
def test_a_ledger_of_another_contract_revision_is_not_exported(run, store, tmp_path, monkeypatch):
    from pilot.contracts import registry

    out = tmp_path / "bundle"
    count = store.count
    ours = registry.contract_identity()
    other = {"revision": ours["revision"] + 1, "digest": "sha256:" + "0" * 64}
    monkeypatch.setattr(registry, "contract_identity", lambda: other)
    with pytest.raises(ExportError, match="written under contract revision") as refused:
        export(store, out, run.worker.artifact, at=AT)
    assert not refused.value.usage and "Nothing was written" in str(refused.value)
    # Neither the campaign nor the destination was touched.
    assert store.count == count and not out.exists() and not review_path(out).exists()
    assert staged(tmp_path) == []
    monkeypatch.undo()
    assert export(store, out, run.worker.artifact, at=AT).out == out
