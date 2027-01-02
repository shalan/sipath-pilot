# SPDX-License-Identifier: Apache-2.0
"""``pilot verify``: an evidence bundle checked offline (plan section 18).

The section's exit test is here case by case: one changed event, one changed
artifact byte, truncation, reordered events, a chain rewritten against the
retained head, an unresolved reference, and a correctly declared private
omission, which verifies. Each failure must name what is wrong.

A bundle is exported once for the module and copied for each test, which then
does to its copy what a holder of the bundle could do.
"""

from __future__ import annotations

import copy
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from conftest import ROOT
from pilot.bundle import INDEX, LEDGER, MANIFEST
from pilot.bundle.export import export
from pilot.bundle.verify import FAILED, OK, UNCHECKED, verify
from pilot.canonical import canonical_bytes, digest, strict_loads
from pilot.cli.main import EXIT_INVALID, EXIT_OK, EXIT_USAGE, main
from pilot.contracts.evidence import inventory_digest, seal
from pilot.controller.state import replay
from support.graded import grade_campaign, simulated_artifacts
from support.harness import GRID, Campaign, manifest, scripted, variant
from support.sipath import Fake
from support.sipath import manifest as sipath_manifest
from test_sipath_worker import SiPathCampaign

STOP = {"kind": "stop", "reason": "done"}
AT = "2027-01-04T12:30:00Z"


class Exported:
    """A bundle with the records kept outside it."""

    def __init__(self, bundle: Path, review: Path, redaction: Path | None = None) -> None:
        self.bundle, self.review, self.redaction = bundle, review, redaction

    def copy(self, folder: Path) -> Exported:
        shutil.copytree(self.bundle, folder / "bundle")
        return Exported(folder / "bundle", self.review, self.redaction)

    def check(self, anchored: bool = True):
        redaction = self.redaction.read_bytes() if anchored and self.redaction else None
        return verify(self.bundle, self.review.read_bytes() if anchored else None, redaction)

    @property
    def index(self) -> dict:
        return strict_loads((self.bundle / INDEX).read_bytes())

    def reindex(self, change) -> dict:
        """Change the index and give it the inventory of what it now says."""
        index = self.index
        change(index)
        index["inventory"] = inventory_digest(index)
        (self.bundle / INDEX).write_bytes(canonical_bytes(index))
        return index

    @property
    def events(self) -> list[dict]:
        return [strict_loads(line) for line in (self.bundle / LEDGER).read_bytes().splitlines()]

    def write_events(self, events: list[dict]) -> None:
        (self.bundle / LEDGER).write_bytes(b"".join(canonical_bytes(e) + b"\n" for e in events))

    def entry(self, role: str) -> dict:
        """The first included object of a role."""
        return next(e for e in self.index["artifacts"] if e["role"] == role and "path" in e)

    def citing(self, member: str, name: str) -> dict:
        """The first event that cites an object in a member of its payload."""
        return next(e for e in self.events if e["payload"].get(member) == name)


def rechained(events: list[dict], start: int) -> list[dict]:
    """The events with every one from ``start`` on sealed again onto the one before it."""
    out = events[:start]
    for event in events[start:]:
        out.append(seal({**event, "prev": out[-1]["digest"]}))
    return out


@pytest.fixture(scope="module")
def simulated(tmp_path_factory):
    """Bundles of a graded campaign on the simulated worker: full, restricted and a later one."""
    tmp = tmp_path_factory.mktemp("simulated")
    run = Campaign(tmp, manifest(), scripted(tmp / "s", [variant(0.6), variant(0.5), STOP]))
    run.run()
    store = run.store()
    try:
        grade_campaign(store)
        full = export(store, tmp / "full", run.worker.artifact, at=AT)
        kept = export(store, tmp / "restricted", run.worker.artifact, withhold=["reply"], at=AT)
        grade_campaign(store, "final", at="2027-01-04T13:00:00Z")
        later = export(store, tmp / "later", run.worker.artifact, at="2027-01-04T13:30:00Z")
    finally:
        store.close()
    return {
        "full": Exported(full.out, full.review),
        "restricted": Exported(kept.out, kept.review, kept.redaction),
        "later": Exported(later.out, later.review),
    }


@pytest.fixture(scope="module")
def physical(tmp_path_factory):
    """Bundles of a campaign on the SiPath worker, whose artifacts are files."""
    tmp = tmp_path_factory.mktemp("physical")
    run = SiPathCampaign(tmp, Fake(tmp / "fake"), sipath_manifest(), points=2)
    run.run()
    store = run.store()
    try:
        worker = run.new_worker()
        grade_campaign(store, artifact=worker.artifact)
        full = export(store, tmp / "full", worker.artifact, at=AT)
        kept = export(store, tmp / "restricted", worker.artifact, withhold=["netlist"], at=AT)
    finally:
        store.close()
    return {
        "full": Exported(full.out, full.review),
        "restricted": Exported(kept.out, kept.review, kept.redaction),
    }


@pytest.fixture
def bundle(simulated, tmp_path):
    return simulated["full"].copy(tmp_path)


def failed(report, part: str, where: str, words: str):
    """The named part failed at ``where`` for a reason that holds ``words``."""
    result = getattr(report, part)
    assert result.status == FAILED, report.as_dict()
    assert result.where == where, result
    assert words in result.detail, result
    assert not report.verified


# -- a bundle as it was exported ------------------------------------------------------


def test_an_exported_bundle_verifies_against_its_review_record(simulated, physical):
    report = simulated["full"].check()
    assert report.verified and report.anchored and report.campaign == "demo-01"
    assert (report.integrity.status, report.anchor.status, report.evidence.status) == (OK, OK, OK)
    assert "23 events" in report.integrity.detail
    # The simulated worker keeps no file: its artifacts are declared, and that is said.
    assert report.withheld == 3 and not report.full_audit
    assert "3 objects are declared as withheld" in report.evidence.detail

    report = physical["full"].check()
    assert report.verified and report.anchored
    assert report.withheld == 0 and report.full_audit
    assert report.evidence.detail == "every reference resolves"


def test_without_a_review_record_only_consistency_is_shown(simulated):
    report = simulated["full"].check(anchored=False)
    assert report.verified and not report.anchored and not report.full_audit
    assert report.anchor.status == UNCHECKED
    assert "only shown consistent with itself" in report.anchor.detail


def test_a_later_bundle_carries_the_earlier_export_and_verifies(simulated):
    report = simulated["later"].check()
    assert report.verified and report.anchored
    kinds = [event["kind"] for event in simulated["later"].events]
    assert kinds.count("export") == 2 and kinds.count("final_grade") == 2


# -- the exit test of section 18 ------------------------------------------------------


def test_one_changed_event_is_named(bundle):
    events = bundle.events
    events[7]["payload"]["correction"] = 1
    bundle.write_events(events)
    report = bundle.check()
    failed(report, "integrity", "ledger.ndjson line 8 (event 7)", "changed after it was sealed")
    assert report.evidence.status == UNCHECKED
    # The index was not touched, so the anchor still matches: the three are separate.
    assert report.anchor.status == OK


def test_one_changed_artifact_byte_is_named(physical, tmp_path):
    bundle = physical["full"].copy(tmp_path)
    entry = bundle.entry("netlist")
    path = bundle.bundle / entry["path"]
    content = bytearray(path.read_bytes())
    content[len(content) // 2] ^= 0x01
    path.write_bytes(bytes(content))
    failed(bundle.check(), "integrity", entry["path"], "bytes do not have the digest")


def test_one_changed_byte_of_a_record_is_named(bundle):
    entry = bundle.entry("job_report")
    path = bundle.bundle / entry["path"]
    path.write_bytes(path.read_bytes().replace(b'"pass"', b'"fail"', 1))
    failed(bundle.check(), "integrity", entry["path"], "bytes do not have the digest")


def test_a_ledger_cut_short_is_named(bundle):
    events = bundle.events
    bundle.write_events(events[:-2])
    failed(
        bundle.check(),
        "integrity",
        "ledger.ndjson",
        "holds 21 events where the index states 23: it was cut short",
    )


def test_a_ledger_cut_in_the_middle_of_an_event_is_named(bundle):
    path = bundle.bundle / LEDGER
    content = path.read_bytes()
    path.write_bytes(content[: len(content) - 40])
    failed(bundle.check(), "integrity", "ledger.ndjson line 23", "is not a JSON record")


def test_a_file_cut_short_is_named(physical, tmp_path):
    bundle = physical["full"].copy(tmp_path)
    entry = bundle.entry("netlist")
    path = bundle.bundle / entry["path"]
    path.write_bytes(path.read_bytes()[:-1])
    words = f"is {entry['bytes'] - 1} bytes long where the index states {entry['bytes']}"
    failed(bundle.check(), "integrity", entry["path"], words)


def test_a_bundle_cut_short_and_indexed_again_fails_against_the_retained_head(bundle):
    # Drop the final grade and say so consistently: the candidate was never graded.
    events = bundle.events[:-1]
    bundle.write_events(events)

    def shorter(index):
        index["ledger"].update(
            last_sequence=len(events) - 1, count=len(events), head=events[-1]["digest"]
        )
        index["candidate"]["lineage"] = index["candidate"]["lineage"][:-1]

    bundle.reindex(shorter)
    report = bundle.check()
    # Alone it is caught only because its verdict is no longer cited.
    failed(report, "integrity", "bundle.json /verdicts/0", "no final grade")
    failed(report, "anchor", "review record /ledger/last_sequence", "ends at another event")


def test_reordered_events_are_named(bundle):
    events = bundle.events
    events[9], events[10] = events[10], events[9]
    bundle.write_events(events)
    failed(bundle.check(), "integrity", "ledger.ndjson line 10 (event 10)", "is out of order")


def test_a_rewritten_chain_verifies_alone_and_fails_against_the_retained_head(bundle):
    # Rewrite history from the first proposal on: the event is changed, and it
    # and every later one are sealed again so that the chain holds.
    events = bundle.events
    start = next(e["sequence"] for e in events if e["kind"] == "proposal")
    events[start] = {**events[start], "event": "ev-rewritten"}
    events = rechained(events, start)
    bundle.write_events(events)
    assert events[-1]["digest"] != bundle.index["ledger"]["head"]

    # With the index left alone, the head it states is not the chain's.
    failed(bundle.check(False), "integrity", "bundle.json /ledger/head", "last event carried")

    # With the index rewritten to match, the bundle is consistent with itself.
    bundle.reindex(lambda index: index["ledger"].update(head=events[-1]["digest"]))
    alone = bundle.check(anchored=False)
    assert alone.verified and alone.integrity.status == OK and not alone.anchored

    # Only the head retained outside the bundle shows it.
    report = bundle.check()
    assert report.integrity.status == OK and report.evidence.status == OK
    failed(report, "anchor", "review record /ledger/head", "rewritten or cut after the export")


def test_an_unresolved_reference_of_an_event_is_named(bundle):
    entry = bundle.entry("observation")
    event = bundle.citing("observation", entry["digest"])
    (bundle.bundle / entry["path"]).unlink()
    bundle.reindex(lambda index: index["artifacts"].remove(entry))
    report = bundle.check(anchored=False)
    assert report.integrity.status == OK
    where = f"ledger.ndjson line {event['sequence'] + 1} (event {event['sequence']})"
    failed(report, "evidence", f"{where} /payload/observation", "does not list")


# Early look at 5fb77d3, point E5: any record that names artifacts passed for
# the report of a completion.
def test_a_result_in_the_place_of_a_job_report_is_named(bundle):
    events = bundle.events
    state = replay(events)
    apart = (state.baseline, state.nomination["attempt"])
    # The completion of an attempt whose costs no final grade states.
    event = next(
        e
        for e in events
        if e["kind"] == "completion" and "report" in e["payload"] and e["attempt"] not in apart
    )
    result = bundle.entry("result")
    assert strict_loads((bundle.bundle / result["path"]).read_bytes())["schema"] == (
        "pilot.result/v1"
    )
    start = event["sequence"]
    events[start] = {**event, "payload": {**event["payload"], "report": result["digest"]}}
    events = rechained(events, start)
    bundle.write_events(events)
    bundle.reindex(lambda index: index["ledger"].update(head=events[-1]["digest"]))

    report = bundle.check(anchored=False)
    assert report.integrity.status == OK
    where = f"ledger.ndjson line {start + 1} (event {start}) /payload/report"
    failed(report, "evidence", where, f"cites {result['path']}, which is not a job report")
    # The record kept outside the bundle shows the rewrite as well.
    failed(bundle.check(), "anchor", "review record /ledger/head", "rewritten or cut")


@pytest.mark.parametrize("member", ["observation", "execution"])
def test_a_record_of_another_kind_than_its_member_cites_is_named(bundle, member):
    events = bundle.events
    event = next(e for e in events if isinstance(e["payload"].get(member), str))
    other = bundle.entry("result")
    start = event["sequence"]
    events[start] = {**event, "payload": {**event["payload"], member: other["digest"]}}
    events = rechained(events, start)
    bundle.write_events(events)
    bundle.reindex(lambda index: index["ledger"].update(head=events[-1]["digest"]))
    report = bundle.check(anchored=False)
    where = f"ledger.ndjson line {start + 1} (event {start}) /payload/{member}"
    failed(report, "evidence", where, f"cites {other['path']}, which is not a")


def test_an_unresolved_reference_of_a_report_is_named(physical, tmp_path):
    bundle = physical["full"].copy(tmp_path)
    entry = bundle.entry("netlist")
    (bundle.bundle / entry["path"]).unlink()
    bundle.reindex(lambda index: index["artifacts"].remove(entry))
    report = bundle.check(anchored=False)
    assert report.integrity.status == OK and report.evidence.status == FAILED
    cited_by = report.evidence.where.split(" ")[0]
    record = strict_loads((bundle.bundle / cited_by).read_bytes())
    position = int(report.evidence.where.rsplit("/", 1)[1])
    assert record["artifacts"][position]["digest"] == entry["digest"]
    assert report.evidence.where == f"{cited_by} /artifacts/{position}"
    assert "names an object the bundle does not list" in report.evidence.detail


def test_an_unresolved_reference_of_a_verdict_is_named(tmp_path):
    run = Campaign(tmp_path, manifest(), scripted(tmp_path / "s", [variant(0.6), STOP]))
    run.run()
    store = run.store()
    try:
        log = store.put_bytes(b"a log the grader kept\n")
        grade_campaign(store, evidence=(log,))
        done = export(store, tmp_path / "bundle", run.worker.artifact, at=AT)
    finally:
        store.close()
    bundle = Exported(done.out, done.review)
    assert bundle.check().verified
    entry = bundle.entry("evidence")
    (bundle.bundle / entry["path"]).unlink()
    bundle.reindex(lambda index: index["artifacts"].remove(entry))
    report = bundle.check(anchored=False)
    assert report.integrity.status == OK
    path = bundle.index["verdicts"][0]["path"]
    failed(report, "evidence", f"{path} /checks/0/evidence/1", "does not list")


def test_a_verdict_the_bundle_does_not_carry_is_named(simulated, tmp_path):
    bundle = simulated["later"].copy(tmp_path)
    dropped = bundle.index["verdicts"][1]
    event = bundle.citing("verdict", dropped["digest"])
    (bundle.bundle / dropped["path"]).unlink()
    bundle.reindex(lambda index: index["verdicts"].remove(dropped))
    report = bundle.check(anchored=False)
    assert report.integrity.status == OK
    where = f"ledger.ndjson line {event['sequence'] + 1} (event {event['sequence']})"
    failed(report, "evidence", f"{where} /payload/verdict", "does not carry")


def test_a_listed_file_that_is_not_there_is_named(bundle):
    entry = bundle.entry("proposal")
    (bundle.bundle / entry["path"]).unlink()
    failed(bundle.check(), "integrity", entry["path"], "is not a file of the bundle")


def test_a_correctly_declared_private_omission_verifies(physical, simulated):
    for exported in (physical["restricted"], simulated["restricted"]):
        report = exported.check()
        assert report.verified and report.anchored, report.as_dict()
        assert report.withheld and not report.full_audit
        assert "declared as withheld and unverified: not a full offline audit" in (
            report.evidence.detail
        )
        assert "redaction record is the one cited" in report.anchor.detail
    private = [e for e in physical["restricted"].index["artifacts"] if "withheld" in e]
    assert private and all(e["withheld"] == {"reason": "private"} for e in private)
    assert {e["role"] for e in private} == {"netlist"}
    assert "1 object is declared as withheld" in physical["restricted"].check().evidence.detail
    # The bytes are not in the bundle, and the bundle on its own is consistent.
    kept = {path.name for path in physical["restricted"].bundle.rglob("*")}
    assert not any(e["digest"][7:] in kept for e in private)
    assert physical["restricted"].check(anchored=False).verified


def test_a_restricted_bundle_needs_its_redaction_record(physical, simulated):
    restricted = physical["restricted"]
    report = verify(restricted.bundle, restricted.review.read_bytes())
    failed(report, "anchor", "review record /redaction", "give its redaction record")
    assert report.integrity.status == OK and report.evidence.status == OK

    other = simulated["restricted"].redaction.read_bytes()
    report = verify(restricted.bundle, restricted.review.read_bytes(), other)
    failed(report, "anchor", "redaction record", "not the redaction record the review record cites")

    # A full bundle has none, so one that is offered is not its record.
    full = physical["full"]
    report = verify(full.bundle, full.review.read_bytes(), restricted.redaction.read_bytes())
    failed(report, "anchor", "redaction record", "not the redaction record the review record cites")


def test_an_omission_that_is_not_declared_is_named(physical, tmp_path):
    full = physical["full"]
    bundle = physical["restricted"].copy(tmp_path)
    withheld = next(e for e in bundle.index["artifacts"] if "withheld" in e)
    source = next(e for e in full.index["artifacts"] if e["digest"] == withheld["digest"])
    # The private file is put back beside an index that says it was kept back.
    shutil.copy(full.bundle / source["path"], bundle.bundle / source["path"])
    failed(bundle.check(), "integrity", source["path"], "not listed in the index")


# -- other things a holder could do ---------------------------------------------------


def test_an_index_changed_without_its_inventory_is_named(bundle):
    index = bundle.index
    index["created"] = "2027-02-01T00:00:00Z"
    (bundle.bundle / INDEX).write_bytes(canonical_bytes(index))
    failed(bundle.check(), "integrity", "bundle.json /inventory", "inventory_mismatch")


def test_an_index_changed_with_its_inventory_fails_against_the_record(bundle):
    bundle.reindex(lambda index: index.update(created="2027-02-01T00:00:00Z"))
    report = bundle.check()
    assert report.integrity.status == OK
    failed(report, "anchor", "review record /inventory", "not the one that was exported")


def test_a_changed_manifest_is_named(bundle):
    path = bundle.bundle / MANIFEST
    record = strict_loads(path.read_bytes())
    record["task"]["budgets"]["max_turns"] += 1
    path.write_bytes(canonical_bytes(record))
    failed(bundle.check(), "integrity", "manifest.json", "its digest differs")


def test_a_changed_verdict_is_named(bundle):
    listed = bundle.index["verdicts"][0]
    path = bundle.bundle / listed["path"]
    record = strict_loads(path.read_bytes())
    record["eligible"] = not record["eligible"]
    path.write_bytes(canonical_bytes(record))
    failed(bundle.check(), "integrity", listed["path"], "its digest differs")


def test_a_verdict_exchanged_with_its_index_entry_is_named(bundle):
    listed = bundle.index["verdicts"][0]
    path = bundle.bundle / listed["path"]
    record = strict_loads(path.read_bytes())
    record["evaluator"]["revision"] = "1"
    path.write_bytes(canonical_bytes(record))

    def exchange(index):
        index["verdicts"][0]["digest"] = digest(record)

    bundle.reindex(exchange)
    failed(bundle.check(False), "integrity", "bundle.json /verdicts/0", "no final grade")


def test_a_grade_that_differs_from_its_verdict_is_named(bundle):
    events = bundle.events
    graded = next(e["sequence"] for e in events if e["kind"] == "final_grade")
    events[graded] = {**events[graded], "payload": {**events[graded]["payload"], "level": "L1"}}
    events = rechained(events, graded)
    bundle.write_events(events)
    bundle.reindex(lambda index: index["ledger"].update(head=events[-1]["digest"]))
    where = f"ledger.ndjson line {graded + 1} (event {graded}) /payload/level"
    failed(bundle.check(False), "integrity", where, "differs from the verdict")


def regraded(bundle, change) -> int:
    """Change the costs the first final grade states and seal the chain again."""
    events = bundle.events
    graded = next(e["sequence"] for e in events if e["kind"] == "final_grade")
    payload = copy.deepcopy(events[graded]["payload"])
    change(payload["costs"])
    events[graded] = {**events[graded], "payload": payload}
    events = rechained(events, graded)
    bundle.write_events(events)
    bundle.reindex(lambda index: index["ledger"].update(head=events[-1]["digest"]))
    return graded


def test_a_cost_the_carried_reports_do_not_give_is_named(bundle):
    def better(costs):
        assert len(costs) > 1
        costs[1]["candidate"] = costs[1]["candidate"] / 2

    graded = regraded(bundle, better)
    where = f"ledger.ndjson line {graded + 1} (event {graded}) /payload/costs/1"
    failed(bundle.check(False), "integrity", where, "is not what the carried reports")


def test_a_grade_may_leave_a_cost_out(bundle):
    regraded(bundle, lambda costs: costs.pop(0))
    assert bundle.check(False).integrity.status == OK


def reverdicted(bundle, change, costs=None) -> tuple[int, str]:
    """Change the first verdict and make everything that names it name the changed one.

    The verdict is written under its new digest, the index lists it, the final
    grade cites it, the chain is sealed again and the inventory taken anew:
    what is left to find is what the changed verdict says.
    """
    listed = bundle.index["verdicts"][0]
    record = strict_loads((bundle.bundle / listed["path"]).read_bytes())
    change(record)
    name = digest(record)
    path = f"verdicts/{name.removeprefix('sha256:')}.json"
    (bundle.bundle / listed["path"]).unlink()
    (bundle.bundle / path).write_bytes(canonical_bytes(record))
    events = bundle.events
    graded = next(e["sequence"] for e in events if e["payload"].get("verdict") == listed["digest"])
    payload = copy.deepcopy(events[graded]["payload"])
    payload["verdict"] = name
    if costs is not None:
        costs(payload["costs"])
    events[graded] = {**events[graded], "payload": payload}
    events = rechained(events, graded)
    bundle.write_events(events)

    def update(index):
        index["verdicts"][0] = {**index["verdicts"][0], "digest": name, "path": path}
        index["ledger"]["head"] = events[-1]["digest"]

    bundle.reindex(update)
    return graded, path


@pytest.fixture
def eligible(tmp_path):
    """The bundle of an L0 grade that made its candidate eligible, both reports carried."""
    run = Campaign(tmp_path, manifest(), scripted(tmp_path / "s", [variant(0.6), STOP]))
    run.run()
    store = run.store()
    try:
        grade_campaign(store, artifact=simulated_artifacts(store))
        done = export(store, tmp_path / "bundle", run.worker.artifact, at=AT)
    finally:
        store.close()
    bundle = Exported(done.out, done.review)
    assert bundle.check().verified
    return bundle


def asked_higher(record):
    """An optional check is said to have been asked at L1; nothing reached above L0."""
    (check,) = [c for c in record["checks"] if not c["required"]]
    assert (check["requested"], check["achieved"]) == ("L0", "L0")
    check["requested"] = "L1"
    assert (record["level"], record["eligible"]) == ("L0", True)


# Second early look at 0568f96, point E10: a request above L0 on one check switched the
# comparison of every cost off.
def test_a_request_above_l0_is_no_evidence_that_the_costs_were_measured_again(eligible):
    def halved(costs):
        costs[0]["candidate"] = costs[0]["candidate"] / 2

    # The changed cost alone is found as the cost of an L0 grade.
    graded = regraded(eligible, halved)
    where = f"ledger.ndjson line {graded + 1} (event {graded}) /payload/costs/0"
    failed(eligible.check(False), "integrity", where, "is not what the carried reports")
    # With the request raised as well it is still not taken for a measurement of a rerun.
    graded, _ = reverdicted(eligible, asked_higher)
    report = eligible.check(False)
    failed(report, "integrity", where, "cites no report of a rerun")
    # The record kept outside the bundle shows the rewrite too.
    assert eligible.check().anchor.status == FAILED


def test_costs_of_a_grade_asked_above_l0_need_a_rerun_the_verdict_cites(eligible):
    # The costs are the stored reports' own. What the verdict says of them is not: asked
    # above L0, with no check that reached above it on a report of a rerun.
    graded, _ = reverdicted(eligible, asked_higher)
    where = f"ledger.ndjson line {graded + 1} (event {graded}) /payload/costs/0"
    failed(eligible.check(False), "integrity", where, "cites no report of a rerun")


# Second early look at 0568f96, point E11: a verdict was held to its candidate by the
# attempt alone.
def other_run(record):
    record["candidate"]["run"] = record["candidate"]["run"] + "-other"


def other_graph(record):
    record["candidate"]["graph"] = record["candidate"]["graph"] + "-other"


def other_artifact(record):
    record["candidate"]["artifacts"][0]["bytes"] += 1


def one_artifact_more(record):
    first = record["candidate"]["artifacts"][0]
    record["candidate"]["artifacts"].append({**first, "role": "def"})


def one_artifact_less(record):
    assert len(record["candidate"]["artifacts"]) > 1
    record["candidate"]["artifacts"].pop()


@pytest.mark.parametrize(
    ("change", "member", "words"),
    [
        (other_run, "/candidate/run", "is not the run the carried job report"),
        (other_graph, "/candidate/graph", "is not the graph the carried job report"),
        (other_artifact, "/candidate/artifacts/0", "is not the artifact the carried job report"),
        (one_artifact_more, "/candidate/artifacts/1", "is not the artifact the carried job"),
    ],
    ids=["run", "graph", "artifact", "one-more-artifact"],
)
def test_a_verdict_that_names_another_object_than_the_candidates_report_is_named(
    eligible, change, member, words
):
    _, path = reverdicted(eligible, change)
    report = eligible.check(False)
    failed(report, "integrity", f"{path} {member}", words)
    assert eligible.check().anchor.status == FAILED


def test_a_verdict_of_files_that_are_kept_is_held_to_the_candidates_report_too(physical, tmp_path):
    bundle = physical["full"].copy(tmp_path)
    _, path = reverdicted(bundle, one_artifact_less)
    where = f"{path} /candidate/artifacts"
    failed(bundle.check(False), "integrity", where, "where the carried job report")


def test_a_verdict_is_not_held_to_a_report_the_bundle_withholds(tmp_path):
    run = Campaign(tmp_path, manifest(), scripted(tmp_path / "s", [variant(0.6), STOP]))
    run.run()
    store = run.store()
    try:
        grade_campaign(store)
        kept = export(store, tmp_path / "bundle", run.worker.artifact, withhold=["job_report"])
    finally:
        store.close()
    bundle = Exported(kept.out, kept.review, kept.redaction)
    reverdicted(bundle, other_run)
    # Nothing the bundle carries says otherwise; the record kept outside it does.
    assert bundle.check(False).integrity.status == OK
    assert bundle.check().anchor.status == FAILED


def test_costs_are_not_compared_where_a_report_is_withheld(tmp_path):
    run = Campaign(tmp_path, manifest(), scripted(tmp_path / "s", [variant(0.6), STOP]))
    run.run()
    store = run.store()
    try:
        grade_campaign(store)
        kept = export(store, tmp_path / "bundle", run.worker.artifact, withhold=["job_report"])
    finally:
        store.close()
    bundle = Exported(kept.out, kept.review, kept.redaction)
    assert bundle.check().verified
    regraded(bundle, lambda costs: costs[0].update(candidate=costs[0]["candidate"] / 2))
    # Nothing the bundle carries says otherwise: the withheld reports are unverified.
    assert bundle.check(False).integrity.status == OK


def test_a_history_no_controller_writes_is_named(bundle):
    # The nomination is moved before the job it nominates and the chain sealed again.
    events = bundle.events
    moved = next(e["sequence"] for e in events if e["kind"] == "nomination")
    events = [*events[:8], events[moved], *events[8:moved], *events[moved + 1 :]]
    events = [{**event, "sequence": n} for n, event in enumerate(events)]
    events = rechained(events, 8)
    bundle.write_events(events)
    bundle.reindex(lambda index: index["ledger"].update(head=events[-1]["digest"]))
    report = bundle.check(False)
    assert report.integrity.status == FAILED
    assert report.integrity.where.startswith("ledger.ndjson line ")
    assert "is not what a controller writes here" in report.integrity.detail


def test_another_candidate_than_the_nominated_one_is_named(bundle):
    bundle.reindex(lambda index: index["candidate"].update(attempt="var.2"))
    failed(bundle.check(False), "integrity", "bundle.json /candidate/attempt", "ledger nominates")
    other = bundle.check(False)
    assert other.anchor.status == UNCHECKED


def test_another_lineage_than_the_candidates_is_named(bundle):
    bundle.reindex(lambda index: index["candidate"]["lineage"].pop(0))
    failed(bundle.check(False), "integrity", "bundle.json /candidate/lineage", "lineage")


def test_a_file_the_index_does_not_list_is_named(bundle):
    (bundle.bundle / "objects" / "note.txt").write_text("added later")
    failed(bundle.check(), "integrity", "objects/note.txt", "not listed in the index")


def test_a_path_that_leaves_the_bundle_is_named(bundle, tmp_path):
    entry = bundle.entry("proposal")
    path = bundle.bundle / entry["path"]
    outside = tmp_path / "outside"
    outside.write_bytes(path.read_bytes())
    path.unlink()
    path.symlink_to(outside)
    failed(bundle.check(), "integrity", entry["path"], "leads outside the bundle")


# Point E6: a link that leads to itself raised out of the check.
@pytest.mark.parametrize("path", [MANIFEST, LEDGER, "an object", "a verdict"])
def test_a_link_that_leads_to_itself_is_named(bundle, path, capsys):
    if path == "an object":
        path = bundle.entry("proposal")["path"]
    elif path == "a verdict":
        path = bundle.index["verdicts"][0]["path"]
    (bundle.bundle / path).unlink()
    (bundle.bundle / path).symlink_to(bundle.bundle / path)
    # Which words say it depends on the interpreter: from 3.13 a link loop resolves
    # without an error and the path is named as not a file of the bundle instead.
    failed(bundle.check(), "integrity", path, "")

    argv = ["verify", str(bundle.bundle), "--review", str(bundle.review), "--format", "json"]
    assert main(argv) == EXIT_INVALID
    report = json.loads(capsys.readouterr().out)
    assert report["verified"] is False and report["integrity"]["where"] == path


def test_an_index_that_is_a_link_to_itself_is_no_bundle(bundle, capsys):
    (bundle.bundle / INDEX).unlink()
    (bundle.bundle / INDEX).symlink_to(bundle.bundle / INDEX)
    failed(bundle.check(), "integrity", INDEX, "is missing")
    assert main(["verify", str(bundle.bundle), "--format", "json"]) == EXIT_INVALID
    assert json.loads(capsys.readouterr().out)["verified"] is False


def test_a_bundle_of_another_contract_revision_is_named(bundle):
    def older(index):
        index["contracts"] = {"revision": 6, "digest": "sha256:" + "6" * 64}

    bundle.reindex(older)
    failed(bundle.check(False), "integrity", "bundle.json /contracts", "another contract revision")


def test_a_segment_is_not_verified_by_this_version(bundle):
    bundle.reindex(lambda index: index["ledger"].update(interval="segment"))
    failed(bundle.check(False), "integrity", "bundle.json /ledger/interval", "full interval only")


def test_a_directory_without_an_index_is_named(tmp_path):
    (tmp_path / "bundle").mkdir()
    report = verify(tmp_path / "bundle", b"{}")
    failed(report, "integrity", "bundle.json", "is missing")
    assert report.anchor.status == UNCHECKED and report.evidence.status == UNCHECKED
    assert report.campaign is None and report.withheld is None


@pytest.mark.parametrize(
    ("record", "where", "words"),
    [
        (b"{", "review record", "is not a JSON record"),
        (b"[]", "review record", "is not a JSON object"),
        (b'{"schema":"pilot.review-record/v1"}', "review record /", "required"),
    ],
)
def test_a_review_record_that_cannot_be_used_is_named(bundle, record, where, words):
    report = verify(bundle.bundle, record)
    failed(report, "anchor", where, words)
    assert report.integrity.status == OK and report.evidence.status == OK


def test_a_review_record_of_another_bundle_is_named(simulated):
    report = verify(simulated["full"].bundle, simulated["later"].review.read_bytes())
    failed(report, "anchor", "review record /ledger/last_sequence", "ends at another event")


# -- the command ---------------------------------------------------------------------


def test_the_command_reports_the_three_results(simulated, capsys):
    full = simulated["full"]
    assert main(["verify", str(full.bundle), "--review", str(full.review)]) == EXIT_OK
    lines = capsys.readouterr().out.splitlines()
    assert lines[0].startswith("bundle") and "demo-01" in lines[0]
    assert [line.split()[0] for line in lines[1:4]] == ["integrity", "anchor", "evidence"]
    assert all(line.split()[1] == "ok" for line in lines[1:4])
    assert lines[4] == "verified; 3 objects are withheld, so this is not a full offline audit"

    assert main(["verify", str(full.bundle)]) == EXIT_OK
    lines = capsys.readouterr().out.splitlines()
    assert lines[2].startswith("anchor     not checked")
    assert lines[4].startswith("consistent with itself; not anchored")

    kept = simulated["restricted"]
    argv = ["verify", str(kept.bundle), "--review", str(kept.review)]
    assert main([*argv, "--redaction", str(kept.redaction)]) == EXIT_OK
    capsys.readouterr()
    assert main(argv) == EXIT_INVALID
    out = capsys.readouterr().out
    assert "anchor     FAILED" in out and out.splitlines()[-1] == "not verified"


def test_the_command_names_the_fault_and_fails(bundle, capsys):
    events = bundle.events
    events[7]["payload"]["correction"] = 1
    bundle.write_events(events)
    argv = ["verify", str(bundle.bundle), "--review", str(bundle.review)]
    assert main(argv) == EXIT_INVALID
    out = capsys.readouterr().out
    assert "integrity  FAILED       ledger.ndjson line 8 (event 7): was changed" in out
    assert "evidence   not checked" in out and out.splitlines()[-1] == "not verified"

    assert main([*argv, "--format", "json"]) == EXIT_INVALID
    report = json.loads(capsys.readouterr().out)
    assert report["verified"] is False and report["integrity"]["status"] == "failed"
    assert report["integrity"]["where"] == "ledger.ndjson line 8 (event 7)"
    assert report["anchor"]["status"] == "ok" and report["evidence"]["status"] == "not checked"


def test_the_command_refuses_what_it_cannot_read(simulated, tmp_path, capsys):
    full = simulated["full"]
    assert main(["verify", str(tmp_path / "none")]) == EXIT_USAGE
    assert "not a directory" in capsys.readouterr().err
    assert main(["verify", str(full.bundle), "--review", str(tmp_path / "none")]) == EXIT_USAGE
    assert "cannot read" in capsys.readouterr().err
    argv = ["verify", str(full.bundle), "--redaction", str(simulated["restricted"].redaction)]
    assert main(argv) == EXIT_USAGE
    assert "--review" in capsys.readouterr().err
    # A directory that is no bundle is an invalid bundle, not a usage error.
    (tmp_path / "empty").mkdir()
    assert main(["verify", str(tmp_path / "empty")]) == EXIT_INVALID
    assert "bundle.json: is missing" in capsys.readouterr().out


def test_a_bundle_is_verified_in_a_fresh_process_with_nothing_but_the_bundle(tmp_path):
    """The round trip: run, grade, export, then verify elsewhere without the campaign."""
    from pilot.controller.store import CampaignStore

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
    staged = tmp_path / "staged"
    assert main(["export", "--dir", str(root), "--out", str(staged)]) == EXIT_OK

    # Another place: only the bundle and, apart from it, the review record.
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    shutil.move(staged, elsewhere / "bundle")
    record = tmp_path / "record.json"
    shutil.move(tmp_path / "staged.review.json", record)
    shutil.rmtree(root)
    path.unlink()
    assert sorted(p.name for p in elsewhere.iterdir()) == ["bundle"]

    env = {**os.environ, "PYTHONPATH": str(ROOT / "src")}
    command = [sys.executable, "-m", "pilot.cli.main", "verify", "bundle", "--review", str(record)]
    done = subprocess.run(command, cwd=elsewhere, env=env, capture_output=True, text=True)
    assert done.returncode == EXIT_OK, done.stdout + done.stderr
    lines = done.stdout.splitlines()
    assert [line.split()[:2] for line in lines[1:4]] == [
        ["integrity", "ok"],
        ["anchor", "ok"],
        ["evidence", "ok"],
    ]
    assert lines[4].startswith("verified; ")
    # Verifying wrote nothing.
    assert sorted(p.name for p in elsewhere.iterdir()) == ["bundle"]

    ledger = elsewhere / "bundle" / LEDGER
    ledger.write_bytes(ledger.read_bytes().replace(b'"improved":true', b'"improved":false', 1))
    done = subprocess.run(command, cwd=elsewhere, env=env, capture_output=True, text=True)
    assert done.returncode == EXIT_INVALID
    assert "integrity  FAILED       ledger.ndjson line" in done.stdout
    assert "was changed after it was sealed" in done.stdout
