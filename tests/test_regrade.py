# SPDX-License-Identifier: Apache-2.0
"""The final grade at level L1: the checks of the nomination run again (plan section 5).

The campaigns run on the SiPath worker against the stand-in server, which can
reopen a recorded run, fork it and say which attempt each check belongs to,
as SiPath does. What the real tools do with that is in ``test_sipath_live``.
"""

from __future__ import annotations

import copy
import hashlib
import json
import math
import sys
from pathlib import Path

import pytest

from pilot.bundle.export import export
from pilot.bundle.verify import FAILED, OK, verify
from pilot.canonical import canonical_bytes, strict_loads
from pilot.cli.main import EXIT_INVALID, EXIT_OK, EXIT_USAGE, main
from pilot.contracts import check_record, qualify_verdict
from pilot.controller.grade import cost
from pilot.controller.state import replay
from pilot.controller.store import CampaignStore
from pilot.evaluation.grader import GradeError, grade, scored
from pilot.workers.base import Regrade, WorkerError
from pilot.workers.sipath import SiPathWorker
from pilot.workers.sipath.regrade import _evidence_problem
from support.harness import GRID, Campaign, grid
from support.harness import manifest as sim_manifest
from support.sipath import WORKLOAD, Fake, declared
from support.sipath import manifest as sipath_manifest
from test_verify import Exported, failed, rechained, reverdicted

AT = "2027-01-05T09:00:00Z"
LATER = "2027-01-05T09:10:00Z"
TOOL_CHECKS = ("drc", "lvs", "antenna", "setup", "hold")


class Run(Campaign):
    """A campaign on the SiPath worker against the stand-in server, with settings of its own."""

    def __init__(self, root: Path, fake: Fake, record=None, points: int = 3, **settings) -> None:
        self.fake, self.settings = fake, settings
        record = declared(record or sipath_manifest(), fake, root, **settings)
        super().__init__(root, record, grid(points), sim={})

    def new_worker(self) -> SiPathWorker:
        return SiPathWorker(self.root / "worker", self.record, self.fake.settings(**self.settings))

    def engine(self, store, **options):
        from pilot.controller.clock import SystemClock

        options.setdefault("clock", SystemClock())
        options.setdefault("poll_interval", 0.02)
        return super().engine(store, **options)


def nominated(tmp_path: Path, record=None, before=None, **settings) -> Run:
    """A campaign run to the nomination of a variant, which is not its baseline."""
    fake = Fake(tmp_path / "fake")
    if before is not None:
        before(fake)
    run = Run(tmp_path, fake, record, **settings)
    state = run.run()
    assert state.nomination["attempt"] not in (None, state.baseline)
    return run


@pytest.fixture
def run(tmp_path):
    return nominated(tmp_path)


@pytest.fixture
def store(run):
    store = run.store()
    yield store
    store.close()


def of(store: CampaignStore) -> tuple[str, str, dict, dict]:
    """The nominated attempt, the digest of its report, that report and the baseline's."""
    state = replay(store.events())
    attempt = state.nomination["attempt"]
    name = state.attempts[attempt].report
    baseline = store.get_record(state.attempts[state.baseline].report)
    return attempt, name, store.get_record(name), baseline


def job_directory(run: Run, attempt: str) -> Path:
    (found,) = [
        path.parent
        for path in (run.root / "worker" / "jobs").glob("*/job.json")
        if json.loads(path.read_text())["record"]["attempt"] == attempt
    ]
    return found


def tree(folder: Path) -> dict[str, str]:
    return {
        str(path.relative_to(folder)): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(folder.rglob("*"))
        if path.is_file()
    }


def left_behind(run: Run) -> list[str]:
    folder = run.root / "worker" / "regrades"
    return sorted(path.name for path in folder.iterdir()) if folder.exists() else []


def verdict_of(store: CampaignStore, done) -> dict:
    verdict = store.get_record(done.payload["verdict"])
    assert check_record(verdict, "pilot.verdict/v1") == []
    assert qualify_verdict(verdict, store.manifest) == []
    return verdict


# -- what an L1 grade is --------------------------------------------------------------------


def test_the_checks_are_run_again_and_recorded_at_the_level_they_reached(run, store):
    attempt, name, report, baseline = of(store)
    jobs = run.root / "worker" / "jobs"
    before, count, calls = tree(jobs), store.count, len(run.fake.calls())
    worker = run.new_worker()
    done = grade(store, worker.artifact, "development", at=AT, level="L1", regrader=worker)

    assert done.appended and done.asked == "L1" and done.note is None and done.unusable == ()
    verdict = verdict_of(store, done)
    assert [check["name"] for check in verdict["checks"]] == [
        check["name"] for check in store.manifest["task"]["checks"]
    ]
    for check in verdict["checks"]:
        assert (check["requested"], check["achieved"], check["status"]) == ("L1", "L1", "pass")
        # A check that was run again rests on the rerun, not on the report of the search.
        assert name not in check["evidence"] and len(check["evidence"]) >= 2
    engines = {check["name"]: check.get("engine") for check in verdict["checks"]}
    assert engines["drc"] == engines["lvs"] == "KLayout"
    assert engines["setup"] == engines["hold"] == "OpenSTA"
    assert engines["flow"] is None and engines["equivalence"] is None
    assert (verdict["level"], verdict["eligible"], verdict["score"]) == ("L1", True, None)
    assert done.payload["level"] == "L1" and done.payload["eligible"] is True

    # The first thing every check cites is the job report of the rerun.
    (rerun,) = {check["evidence"][0] for check in verdict["checks"]}
    again = store.get_record(rerun)
    assert check_record(again, "pilot.job-report/v1") == []
    assert {check["name"] for check in again["checks"]} >= set(TOOL_CHECKS) | {"flow"}
    # The layout and the netlist it names are the candidate's own objects.
    kept = {item["role"]: item["digest"] for item in report["artifacts"]}
    written = {item["role"]: item["digest"] for item in again["artifacts"]}
    assert written["def"] == kept["def"] and written["netlist"] == kept["netlist"]
    # The rest of the evidence is the rerun's own files, stored in the campaign.
    for check in verdict["checks"]:
        for cited in check["evidence"][1:]:
            assert store.has_object(cited)
    drc = next(check for check in verdict["checks"] if check["name"] == "drc")
    record = json.loads(store.get_bytes(drc["evidence"][1]))
    assert record["verification_scope"]["drc"]["engine"] == "KLayout"

    # The candidate's side of a cost is what the rerun measured; the baseline's is stored.
    objective = store.manifest["measurement"]["objective"]["costs"]
    assert done.payload["costs"] == [
        {**wanted, "baseline": cost(baseline, wanted), "candidate": cost(again, wanted)}
        for wanted in objective
    ]
    assert [cost(again, wanted) for wanted in objective] == [
        cost(report, wanted) for wanted in objective
    ]
    assert store.count == count + 1 and replay(store.events()).final_grades["development"]

    # How it was run: a new server process, a fork at extraction, the first step anew.
    new = run.fake.calls()[calls:]
    assert {call["pid"] for call in new}.isdisjoint({c["pid"] for c in run.fake.calls()[:calls]})
    assert len({call["pid"] for call in new}) == 1
    (fork,) = [call["arguments"] for call in new if call["tool"] == "fork_run"]
    assert fork["attempt"] == "extract.0" and "/worker/regrades/" in fork["workdir"]
    opened = [call["arguments"] for call in new if call["tool"] == "open_run"]
    assert [bool(arguments.get("resume")) for arguments in opened] == [False, True]
    assert opened[1]["workdir"] == str(job_directory(run, attempt) / "run")
    steps = [call["arguments"] for call in new if call["tool"] == "run_step"]
    assert [(s["step"], s.get("parent")) for s in steps] == [
        ("synth", None),
        ("signoff", "extract.0"),
    ]
    # Nothing of the regrade is left but what the store holds, and no job was touched.
    assert left_behind(run) == [] and tree(jobs) == before
    assert done.resources["steps"] and done.resources["wall_seconds"] > 0


def test_the_level_left_open_is_the_highest_the_worker_can_run_again_at(run, store):
    worker = run.new_worker()
    done = grade(store, worker.artifact, "development", at=AT, regrader=worker)
    assert done.asked == "L1" and done.note is None
    assert verdict_of(store, done)["level"] == "L1"


def test_without_a_worker_that_runs_checks_again_the_grade_is_l0(run, store):
    worker = run.new_worker()
    done = grade(store, worker.artifact, "development", at=AT)
    assert done.asked == "L0" and done.note == "the worker runs no check again"
    assert verdict_of(store, done)["level"] == "L0" and done.resources == {}


def test_l1_is_refused_of_a_worker_that_runs_nothing_again(run, store):
    count = store.count
    with pytest.raises(GradeError, match="runs no check again") as refused:
        grade(store, run.new_worker().artifact, "development", level="L1")
    assert refused.value.usage and store.count == count


def test_a_level_that_is_no_level_of_a_grade_is_refused(run, store):
    worker = run.new_worker()
    with pytest.raises(GradeError, match="no grade is made at L2") as refused:
        grade(store, worker.artifact, "development", level="L2", regrader=worker)
    assert refused.value.usage


def test_a_scope_is_graded_once_at_one_level(run, store):
    worker = run.new_worker()
    first = grade(store, worker.artifact, "development", at=AT, level="L0", regrader=worker)
    count, calls = store.count, len(run.fake.calls())
    with pytest.raises(GradeError, match="asked at L0; a scope is graded once") as refused:
        grade(store, worker.artifact, "development", at=LATER, level="L1", regrader=worker)
    assert refused.value.usage
    # Asked at the same level, or at none, the recorded grade is the answer.
    for level in ("L0", None):
        again = grade(store, worker.artifact, "development", at=LATER, level=level, regrader=worker)
        assert not again.appended and again.payload == first.payload and again.asked == "L0"
    assert store.count == count and len(run.fake.calls()) == calls


# -- what the rerun finds -------------------------------------------------------------------


def test_a_check_that_fails_when_run_again_fails_the_grade(run, store):
    run.fake.update(checks={"drc": "failed"})
    worker = run.new_worker()
    done = grade(store, worker.artifact, "development", at=AT, level="L1", regrader=worker)
    verdict = verdict_of(store, done)
    by_name = {check["name"]: check for check in verdict["checks"]}
    assert (by_name["drc"]["status"], by_name["drc"]["achieved"]) == ("fail", "L1")
    assert by_name["lvs"]["status"] == "pass"
    assert (verdict["level"], verdict["eligible"]) == ("L1", False)


def test_a_check_the_rerun_leaves_undecided_is_inconclusive(run, store):
    run.fake.update(checks={"lvs": "inconclusive"})
    worker = run.new_worker()
    done = grade(store, worker.artifact, "development", at=AT, level="L1", regrader=worker)
    by_name = {check["name"]: check for check in verdict_of(store, done)["checks"]}
    assert (by_name["lvs"]["status"], by_name["lvs"]["achieved"]) == ("inconclusive", "L1")
    assert done.payload["eligible"] is False


def test_a_check_the_rerun_does_not_decide_stays_at_l0_and_blocks(run, store):
    _, name, _, _ = of(store)
    # The rerun's signoff states no antenna check; the report of the search did.
    run.fake.update(checks={"antenna": None})
    worker = run.new_worker()
    done = grade(store, worker.artifact, "development", at=AT, level="L1", regrader=worker)
    verdict = verdict_of(store, done)
    by_name = {check["name"]: check for check in verdict["checks"]}
    antenna = by_name["antenna"]
    assert (antenna["requested"], antenna["achieved"], antenna["status"]) == ("L1", "L0", "pass")
    assert antenna["evidence"] == [name] and "engine" not in antenna
    assert by_name["drc"]["achieved"] == "L1"
    # The lowest level a required check reached, and below the level that was asked.
    assert (verdict["level"], verdict["eligible"], verdict["score"]) == ("L0", False, None)


def test_a_step_that_fails_when_run_again_fails_the_flow(run, store):
    run.fake.update(fail={"signoff": "the tool stopped"})
    worker = run.new_worker()
    done = grade(store, worker.artifact, "development", at=AT, level="L1", regrader=worker)
    verdict = verdict_of(store, done)
    by_name = {check["name"]: check for check in verdict["checks"]}
    assert (by_name["flow"]["status"], by_name["flow"]["achieved"]) == ("fail", "L1")
    # What signoff did not decide this time is not taken from the first time as a rerun.
    assert by_name["drc"]["achieved"] == "L0"
    assert by_name["equivalence"]["achieved"] == "L1"
    assert verdict["eligible"] is False and done.payload["costs"] == []
    assert left_behind(run) == []


@pytest.mark.parametrize(
    ("file", "words"),
    [
        ("d.def", ["the layout (DEF) the rerun wrote is not the 'def' artifact"]),
        (
            "d.v",
            [
                "the netlist the rerun wrote is not the 'netlist' artifact",
                "what the rerun of step 'synth' wrote is not what the attempt's run recorded",
            ],
        ),
    ],
)
def test_a_rerun_that_writes_other_objects_says_nothing_of_the_candidate(run, store, file, words):
    _, name, _, _ = of(store)
    run.fake.update(rewrite={file: "moved\n"})
    worker = run.new_worker()
    done = grade(store, worker.artifact, "development", at=AT, level="L1", regrader=worker)
    assert list(done.unusable) == [f"{word} of the attempt" for word in words[:1]] + [
        f"{word} for that step" for word in words[1:]
    ]
    verdict = verdict_of(store, done)
    for check in verdict["checks"]:
        assert (check["status"], check["achieved"], check["requested"]) == ("missing", None, "L1")
        assert check["evidence"][0] == name and len(check["evidence"]) == 2
    assert (verdict["level"], verdict["eligible"]) == (None, False)
    assert done.payload["costs"] == []


# -- what cannot be regraded ----------------------------------------------------------------


def refused_before_anything(run: Run, store: CampaignStore, words: str) -> str:
    """L1 is refused with ``words``; left open, the grade is made at L0 and says why."""
    worker = run.new_worker()
    count, calls, files = store.count, len(run.fake.calls()), tree(run.root / "campaign")
    with pytest.raises(GradeError, match="cannot be graded at L1") as refused:
        grade(store, worker.artifact, "development", level="L1", regrader=worker)
    assert refused.value.usage and words in str(refused.value)
    assert "Nothing was written" in str(refused.value)
    # No server was started, no directory made, no object stored, no event written.
    assert len(run.fake.calls()) == calls and left_behind(run) == []
    assert store.count == count and tree(run.root / "campaign") == files
    done = grade(store, worker.artifact, "development", at=AT, regrader=worker)
    assert done.asked == "L0" and words in done.note
    assert verdict_of(store, done)["level"] == "L0" and len(run.fake.calls()) == calls
    return str(refused.value)


def test_a_run_with_inputs_sipath_could_not_verify_is_graded_at_l0(tmp_path):
    decks = [f"/somewhere/private/pdk/tech/{name}" for name in ("a.drc", "b.drc", "c.lvs")]
    run = nominated(tmp_path, before=lambda fake: fake.set(unverified={"decks": decks}))
    store = run.store()
    try:
        said = refused_before_anything(run, store, "3 rule deck files (a.drc, b.drc, c.lvs)")
    finally:
        store.close()
    assert "not verified" in said and "/somewhere" not in said


def test_a_run_directory_that_is_not_as_the_report_left_it_is_not_regraded(run, store):
    attempt = of(store)[0]
    graph = job_directory(run, attempt) / "run" / "graph.json"
    graph.write_text(graph.read_text() + " ")
    refused_before_anything(run, store, "is not the 'graph' artifact the report names")


def test_an_attempt_the_worker_holds_no_run_of_is_not_regraded(run, store):
    attempt = of(store)[0]
    (job_directory(run, attempt) / "report.json").write_text("{}")
    refused_before_anything(run, store, "holds no run that made the report")


def failed_to_run(run: Run, store: CampaignStore, words: str) -> str:
    worker = run.new_worker()
    count = store.count
    with pytest.raises(GradeError, match="could not be run again, and nothing was") as failed:
        grade(store, worker.artifact, "development", level="L1", regrader=worker)
    assert not failed.value.usage and words in str(failed.value)
    assert store.count == count and left_behind(run) == []
    assert "development" not in replay(store.events()).final_grades
    return str(failed.value)


# E13: the attempt a step's job selected, the attempts the server lists, the graph SiPath
# wrote and the outputs it answers with are four statements of one rerun. A grade was
# decided from the first while a verdict cites the third.
@pytest.mark.parametrize(
    ("conflict", "words"),
    [
        (
            {"stored": {"status": {"signoff": "failed"}}},
            "step 'signoff': the stored graph records another status",
        ),
        (
            {"stored": {"metrics": {"signoff": {"cell_area_um2": 3500.0}}}},
            "step 'signoff': the stored graph records another metrics",
        ),
        (
            {"outputs_about": {"status": "failed"}},
            "get_outputs says the attempt the rerun ended in is 'failed'",
        ),
        (
            {"outputs_about": {"attempt": "other.0"}},
            "get_outputs answered about another attempt than the one the rerun ended in",
        ),
    ],
)
def test_a_rerun_whose_evidence_contradicts_itself_is_not_graded(tmp_path, conflict, words):
    run = powered(tmp_path)
    store = run.store()
    try:
        run.fake.update(**conflict)
        said = failed_to_run(run, store, "the rerun's evidence contradicts itself")
        assert words in said and "run the command again" in said
        # Nothing was decided, so the same command grades once the tool agrees with itself.
        run.fake.update(**{key: {} for key in conflict})
        worker = run.new_worker()
        done = grade(store, worker.artifact, "development", at=AT, level="L1", regrader=worker)
        verdict = verdict_of(store, done)
        assert verdict["level"] == "L1" and verdict["eligible"]
    finally:
        store.close()


def test_a_rerun_whose_evidence_agrees_is_graded_from_the_graph_it_cites(tmp_path):
    run = powered(tmp_path)
    store = run.store()
    try:
        # The stored graph and the outputs say again what the server lists: no conflict.
        run.fake.update(
            stored={"status": {"signoff": "selected"}}, outputs_about={"status": "selected"}
        )
        worker = run.new_worker()
        done = grade(store, worker.artifact, "development", at=AT, level="L1", regrader=worker)
        verdict = verdict_of(store, done)
        assert verdict["level"] == "L1" and verdict["eligible"]
        assert {check["status"] for check in verdict["checks"]} == {"pass"}
    finally:
        store.close()


# E15: `applied` reads the parameters of the whole chain, and the fork inherits most of it.
# The inherited steps are held to the candidate's own graph and to the fork's.
APPLIED_AT_L1 = {
    "task/checks": [
        *sipath_manifest()["task"]["checks"],
        {"name": "applied", "min_level": "L1", "required": True},
    ]
}


@pytest.mark.parametrize(
    ("conflict", "words"),
    [
        (
            {"stored": {"params": {"place": {"density": 0.45}}}},
            "step 'place': the stored graph records another params",
        ),
        (
            {"stored": {"status": {"extract": "failed"}}},
            "step 'extract': the stored graph records another status",
        ),
        (
            {"stored": {"unselected": ["cts"]}},
            "step 'cts': the stored graph does not name this attempt as selected",
        ),
        ({"relabel": {"place": "failed"}}, "step 'place': the fork lists its attempt as 'failed'"),
    ],
)
def test_a_fork_whose_inherited_chain_is_not_the_candidates_is_not_graded(
    tmp_path, conflict, words
):
    run = powered(tmp_path, **APPLIED_AT_L1)
    store = run.store()
    try:
        run.fake.update(**conflict)
        said = failed_to_run(run, store, "the rerun's evidence contradicts itself")
        assert words in said and "run the command again" in said
        run.fake.update(**{key: {} for key in conflict})
        worker = run.new_worker()
        done = grade(store, worker.artifact, "development", at=AT, level="L1", regrader=worker)
        verdict = verdict_of(store, done)
        by_name = {check["name"]: check for check in verdict["checks"]}
        assert (by_name["applied"]["status"], by_name["applied"]["achieved"]) == ("pass", "L1")
        assert verdict["level"] == "L1" and verdict["eligible"] and verdict["score"]
    finally:
        store.close()


# E16: a first step whose job selected an attempt the listing leaves out is not a failed step.
def test_a_listing_that_omits_the_selected_first_attempt_is_not_a_failed_flow(tmp_path, capsys):
    fake = Fake(tmp_path / "fake")
    root = started(tmp_path, fake)
    before = count_of(root)
    command = ["grade", str(root), "--level", "L1"]
    fake.update(hide_attempts=["synth"])
    capsys.readouterr()
    assert main(command) == EXIT_INVALID
    said = capsys.readouterr().err
    assert "the rerun's evidence contradicts itself" in said
    assert "step 'synth': the server's listing omits the attempt its job selected" in said
    assert count_of(root) == before, "no grade of any scope was recorded"
    # With the listing as it should be, the same command grades, and passes.
    fake.update(hide_attempts=[])
    assert main(command) == EXIT_OK
    assert "asked at L1, reached L1, eligible" in capsys.readouterr().out
    assert count_of(root) > before


def test_a_first_step_that_fails_when_run_again_is_still_a_failed_flow(run, store):
    run.fake.update(fail={"synth": "the tool stopped"})
    worker = run.new_worker()
    done = grade(store, worker.artifact, "development", at=AT, level="L1", regrader=worker)
    verdict = verdict_of(store, done)
    by_name = {check["name"]: check for check in verdict["checks"]}
    assert (by_name["flow"]["status"], by_name["flow"]["achieved"]) == ("fail", "L1")
    assert verdict["eligible"] is False and done.payload["costs"] == []


# A job that says it selected nothing, of a step the listing shows a selected attempt of.
def test_a_step_said_to_have_selected_nothing_while_one_stands_is_not_a_failed_flow(run, store):
    run.fake.update(status_about={"result": None})
    said = failed_to_run(run, store, "the rerun's evidence contradicts itself")
    assert "its job selected no attempt, and one is recorded as selected" in said
    run.fake.update(status_about={})
    worker = run.new_worker()
    done = grade(store, worker.artifact, "development", at=AT, level="L1", regrader=worker)
    assert verdict_of(store, done)["eligible"]


def chain_of(*steps: str) -> list[dict]:
    out, parent = [], None
    for step in steps:
        entry = {"id": f"{step}.0", "step": step, "status": "selected", "parent": parent}
        out.append({**entry, "params": {}, "metrics": {}})
        parent = entry["id"]
    return out


def graph_of(attempts: list[dict]) -> dict:
    selected = {a["step"]: {"selected": a["id"]} for a in attempts if a["status"] == "selected"}
    return {"attempts": attempts, "steps": selected}


def test_the_evidence_of_a_rerun_is_held_field_by_field():
    held = chain_of("synth", "place", "extract")
    ran = [("signoff", "signoff.0")]
    listed = chain_of("synth", "place", "extract", "signoff")
    outputs = {"attempt": "signoff.0", "status": "selected"}

    def problem(attempts, graph=None, stopped=None, ran=ran, outputs=outputs):
        return _evidence_problem(
            graph_of(held),
            ["synth", "place", "extract"],
            "extract.0",
            ("signoff",),
            ran,
            stopped,
            attempts,
            graph_of(attempts) if graph is None else graph,
            outputs,
        )

    assert problem(listed) is None
    # An attempt of a rerun step that no job selected: its checks would count as the rerun's.
    other = {**listed[-1], "id": "signoff.1", "status": "failed"}
    assert "lists an attempt of it that no job selected" in problem([*listed, other])
    # The step the rerun stopped at may have attempts, and none of them selected.
    failed = [*listed[:-1], {**listed[-1], "status": "failed"}]
    assert problem(failed, stopped="signoff", ran=[], outputs=None) is None
    stands = graph_of(listed)
    words = "its job selected no attempt, and one is recorded as selected"
    assert words in problem(failed, graph=stands, stopped="signoff", ran=[], outputs=None)
    # The inherited chain: another order, another start, another attempt at the fork.
    assert "does not list the steps before the rerun" in problem(listed[1:])
    moved = [{**listed[0], "parent": "elsewhere.0"}, *listed[1:]]
    assert "step 'synth': the fork's attempt does not follow" in problem(moved)
    renamed = [*listed[:2], {**listed[2], "id": "extract.1"}, {**listed[3], "parent": "extract.1"}]
    assert "does not end in the attempt the fork was taken at" in problem(renamed)
    # The candidate's own graph records another parameter for an inherited step.
    asked = [listed[0], {**listed[1], "params": {"density": 0.45}}, *listed[2:]]
    said = problem(asked)
    assert "step 'place': the stored graph records another params" in said
    assert "that of the attempt's own run" in said


def test_a_file_of_the_run_that_was_changed_is_named_and_nothing_is_recorded(run, store):
    attempt = of(store)[0]
    spef = job_directory(run, attempt) / "run" / "extract" / "0" / "d.spef"
    spef.write_text("other parasitics\n")
    said = failed_to_run(run, store, "SiPath refused fork_run")
    # The file is named where it lies in the run, and not by where the run lies.
    assert "<run>/extract/0/d.spef changed" in said and str(run.root) not in said


def test_a_rerun_in_another_environment_is_not_a_regrade(run, store):
    run.fake.update(provenance={"id": "sha256:" + "cd" * 32})
    failed_to_run(run, store, "the rerun is not comparable with the run it repeats")


def test_a_rerun_from_other_inputs_is_not_a_regrade(run, store):
    run.fake.update(edit={"rtl": " edited"})
    failed_to_run(run, store, "the rerun is not comparable with the run it repeats")


def test_a_server_that_cannot_fork_is_told(run, store):
    run.fake.update(omit_tools=["fork_run"])
    failed_to_run(run, store, "lacks the tools ['fork_run']")


def test_a_rerun_that_does_not_end_is_stopped_and_nothing_is_recorded(tmp_path):
    run = nominated(tmp_path)
    run.settings = {
        "timeouts": {"start": 20, "call": 20, "cancel": 0.5, "probe": 0.5, "handover": 20}
    }
    run.fake.update(hang=["signoff"])
    store = run.store()
    try:
        failed_to_run(run, store, "the rerun of step 'signoff' did not finish in time")
    finally:
        store.close()
    assert [call["tool"] for call in run.fake.calls()][-1] == "cancel_job"


def test_what_a_worker_hands_back_is_held_to_its_form(run, store):
    worker = run.new_worker()

    class Careless:
        def __init__(self, change) -> None:
            self.change = change

        def regrade_refusal(self, attempt, report, level):
            return None

        def regrade(self, attempt, report, level):
            good = worker.regrade(attempt, report, level)
            return self.change(good)

    def no_level(good: Regrade) -> Regrade:
        return Regrade(good.report, {}, good.engines, good.evidence, good.objects)

    def above(good: Regrade) -> Regrade:
        levels = {name: "L2" for name in good.levels}
        return Regrade(good.report, levels, good.engines, good.evidence, good.objects)

    def no_report(good: Regrade) -> Regrade:
        report = {**good.report, "checks": "none"}
        return Regrade(report, good.levels, good.engines, good.evidence, good.objects)

    count = store.count
    for change, words in (
        (no_level, "states no level"),
        (above, "or one above L1"),
        (no_report, "'checks' is not a list"),
    ):
        with pytest.raises(GradeError, match="nothing was recorded") as bad:
            grade(store, worker.artifact, "development", level="L1", regrader=Careless(change))
        assert words in str(bad.value) and store.count == count

    class Down:
        def regrade_refusal(self, attempt, report, level):
            raise WorkerError("the worker cannot be reached")

        regrade = None

    with pytest.raises(GradeError, match="cannot be reached") as refused:
        grade(store, worker.artifact, "development", level="L1", regrader=Down())
    assert refused.value.usage and store.count == count


# -- the score ------------------------------------------------------------------------------

THREE = [
    {"metric": "effective_period", "unit": "ns", "corner": "ss_max", "mode": "func"},
    {"metric": "cell_area", "unit": "um^2"},
    {
        "metric": "energy_per_cycle",
        "unit": "pJ",
        "corner": "tt_nom",
        "mode": "func",
        "workload": WORKLOAD,
    },
]


RANKED = {
    "measurement/objective": {"costs": THREE, "tolerance": 0.002},
    "measurement/resolution": {
        "effective_period": 0.001,
        "cell_area": 0.01,
        "energy_per_cycle": 0.001,
    },
}


def powered(tmp_path: Path, **changes) -> Run:
    record = sipath_manifest(**{**RANKED, **changes})
    return nominated(
        tmp_path,
        record,
        before=lambda fake: fake.set(power={"coverage": 1.0, "total_w": 3.0e-4}),
        workload=WORKLOAD,
        power_corner="tt_nom",
    )


def test_a_ranked_verdict_carries_the_score_of_its_three_costs(tmp_path):
    run = powered(tmp_path)
    store = run.store()
    try:
        assert store.manifest["task"]["tolerance_report"] is not None
        worker = run.new_worker()
        done = grade(store, worker.artifact, "development", at=AT, level="L1", regrader=worker)
        verdict = verdict_of(store, done)
        costs = done.payload["costs"]
    finally:
        store.close()
    assert (verdict["level"], verdict["eligible"]) == ("L1", True) and len(costs) == 3
    score = verdict["score"]
    by_unit = {entry["unit"]: entry for entry in costs}
    for term, unit in (("energy", "pJ"), ("performance", "ns"), ("area", "um^2")):
        stated = by_unit[unit]
        assert score[term] == {
            "baseline": stated["baseline"],
            "candidate": stated["candidate"],
            "unit": unit,
            "log_ratio": math.log(stated["baseline"]) - math.log(stated["candidate"]),
        }
    mean = sum(score[term]["log_ratio"] for term in ("energy", "performance", "area")) / 3
    assert score["log_gain"] == pytest.approx(mean, abs=1e-15)
    assert score["gain"] == pytest.approx(math.exp(mean), rel=1e-12)
    assert score["performance"]["log_ratio"] > 0  # the variant is the faster one


def test_no_score_is_written_without_a_tolerance_report(tmp_path):
    run = powered(tmp_path, **{"task/tolerance_report": None})
    store = run.store()
    try:
        worker = run.new_worker()
        done = grade(store, worker.artifact, "development", at=AT, level="L1", regrader=worker)
        verdict = verdict_of(store, done)
    finally:
        store.close()
    assert (verdict["level"], verdict["eligible"], verdict["score"]) == ("L1", True, None)
    assert len(done.payload["costs"]) == 3


def test_a_score_needs_one_cost_in_each_unit_and_no_other():
    record = sipath_manifest(**RANKED)
    costs = [{**wanted, "baseline": 2.0, "candidate": 1.0} for wanted in THREE]
    assert scored(record, costs)["gain"] == pytest.approx(2.0)
    assert scored(record, costs[:2]) is None
    twice = [costs[0], costs[1], {**costs[1], "metric": "die_area"}]
    assert scored(record, twice) is None
    two = sipath_manifest()
    assert scored(two, costs) is None  # the objective itself has two costs
    uncalibrated = copy.deepcopy(record)
    uncalibrated["task"]["tolerance_report"] = None
    assert scored(uncalibrated, costs) is None


def test_an_l0_grade_of_the_same_campaign_carries_no_score(tmp_path):
    run = powered(tmp_path)
    store = run.store()
    try:
        worker = run.new_worker()
        done = grade(store, worker.artifact, "development", at=AT, level="L0", regrader=worker)
        verdict = verdict_of(store, done)
    finally:
        store.close()
    assert (verdict["level"], verdict["eligible"], verdict["score"]) == ("L0", True, None)


# -- the bundle of an L1 grade ---------------------------------------------------------------


@pytest.fixture(scope="module")
def ranked(tmp_path_factory):
    """The bundle of a campaign whose nomination was graded at L1 and ranked."""
    tmp = tmp_path_factory.mktemp("ranked")
    run = powered(tmp)
    store = run.store()
    try:
        worker = run.new_worker()
        grade(store, worker.artifact, "development", at=AT, level="L1", regrader=worker)
        done = export(store, tmp / "bundle", worker.artifact, at=LATER)
    finally:
        store.close()
    return Exported(done.out, done.review)


def change_grade(bundle: Exported, change) -> int:
    events = bundle.events
    graded = next(e["sequence"] for e in events if e["kind"] == "final_grade")
    payload = copy.deepcopy(events[graded]["payload"])
    change(payload["costs"])
    events[graded] = {**events[graded], "payload": payload}
    events = rechained(events, graded)
    bundle.write_events(events)
    bundle.reindex(lambda index: index["ledger"].update(head=events[-1]["digest"]))
    return graded


def cited_verdict(bundle: Exported) -> dict:
    (entry,) = bundle.index["verdicts"]
    return strict_loads((bundle.bundle / entry["path"]).read_bytes())


def test_the_bundle_of_an_l1_grade_verifies_and_carries_the_rerun(ranked):
    report = ranked.check()
    assert report.verified, report.as_dict()
    # The report of the rerun, SiPath's signoff record of it and its two attempt graphs.
    cited = {name for check in cited_verdict(ranked)["checks"] for name in check["evidence"]}
    carried = {e["digest"]: e for e in ranked.index["artifacts"] if "path" in e}
    assert len(cited) == 4 and cited <= set(carried)
    assert {carried[name]["role"] for name in cited} >= {"evidence"}


def test_a_cost_the_rerun_does_not_give_is_named(ranked, tmp_path):
    bundle = ranked.copy(tmp_path)

    def better(costs):
        costs[1]["candidate"] = costs[1]["candidate"] / 2

    graded = change_grade(bundle, better)
    report = bundle.check(False)
    assert report.integrity.status == FAILED
    assert report.integrity.where == (
        f"ledger.ndjson line {graded + 1} (event {graded}) /payload/costs/1"
    )
    assert "a report of the rerun that the verdict cites" in report.integrity.detail


def test_a_baseline_cost_the_stored_report_does_not_give_is_named(ranked, tmp_path):
    bundle = ranked.copy(tmp_path)
    graded = change_grade(bundle, lambda costs: costs[0].update(baseline=costs[0]["baseline"] * 2))
    report = bundle.check(False)
    assert report.integrity.status == FAILED
    assert report.integrity.where.endswith(f"(event {graded}) /payload/costs/0")


def test_a_score_of_other_costs_than_the_grade_states_is_named(ranked, tmp_path):
    bundle = ranked.copy(tmp_path)
    # The grade leaves the area out; the verdict's score still has a term for it.
    change_grade(bundle, lambda costs: costs.pop(1))
    report = bundle.check(False)
    assert report.integrity.status == FAILED, report.as_dict()
    assert report.integrity.where.endswith("/score/area")
    assert "is not a cost the final grade states" in report.integrity.detail


def test_an_l1_grade_may_leave_a_cost_out_where_it_has_no_score(tmp_path):
    run = nominated(tmp_path)
    store = run.store()
    try:
        worker = run.new_worker()
        grade(store, worker.artifact, "development", at=AT, level="L1", regrader=worker)
        done = export(store, tmp_path / "bundle", worker.artifact, at=LATER)
    finally:
        store.close()
    bundle = Exported(done.out, done.review)
    assert bundle.check().verified
    change_grade(bundle, lambda costs: costs.pop(0))
    assert bundle.check(False).integrity.status == OK


def test_the_verdict_of_an_l1_grade_names_the_run_of_the_candidates_report(ranked, tmp_path):
    bundle = ranked.copy(tmp_path)

    def other(record):
        record["candidate"]["graph"] = record["candidate"]["graph"] + "-other"

    _, path = reverdicted(bundle, other)
    failed(bundle.check(False), "integrity", f"{path} /candidate/graph", "is not the graph")


def test_an_l1_verdict_whose_checks_cite_no_rerun_has_no_costs_of_one(ranked, tmp_path):
    bundle = ranked.copy(tmp_path)

    def uncited(record):
        # Every check is said to rest on the report of the search; the levels stay.
        stored = record["checks"][0]["evidence"][0]
        for check in record["checks"]:
            check["evidence"] = [name for name in check["evidence"] if name != stored]

    graded, _ = reverdicted(bundle, uncited)
    report = bundle.check(False)
    assert report.integrity.status == FAILED
    assert report.integrity.where == (
        f"ledger.ndjson line {graded + 1} (event {graded}) /payload/costs/0"
    )
    assert "cites no report of a rerun" in report.integrity.detail


def test_the_rerun_report_of_an_l1_grade_is_held_to_its_contract(ranked, tmp_path):
    bundle = ranked.copy(tmp_path)
    rerun = cited_verdict(bundle)["checks"][0]["evidence"][0]
    entry = next(e for e in bundle.index["artifacts"] if e["digest"] == rerun)
    record = strict_loads((bundle.bundle / entry["path"]).read_bytes())
    assert record["schema"] == "pilot.job-report/v1"
    assert check_record(record, "pilot.job-report/v1") == []
    # Changed, it is no longer the object the verdict cites.
    (bundle.bundle / entry["path"]).write_bytes(canonical_bytes({**record, "promoted": False}))
    assert not verify(bundle.bundle).verified


# -- the command ----------------------------------------------------------------------------


def started(tmp_path: Path, fake: Fake) -> Path:
    record = sipath_manifest()
    record["task"]["tolerance_report"] = None
    record = declared(record, fake, tmp_path)
    (tmp_path / "campaign.json").write_text(json.dumps(record))
    (tmp_path / "worker.json").write_text(json.dumps(fake.settings()))
    root = tmp_path / "campaign"
    policy = [sys.executable, str(GRID), "--points", "3", "--name", "grid", "--build", "0.1.0"]
    worker = ["--worker", "sipath", "--worker-config", str(tmp_path / "worker.json")]
    argv = ["run", str(tmp_path / "campaign.json"), "--dir", str(root)]
    assert main([*argv, *worker, "--poll-interval", "0.02", "--", *policy]) == EXIT_OK
    return root


def count_of(root: Path) -> int:
    store = CampaignStore.open(root)
    try:
        return store.count
    finally:
        store.close()


def test_the_command_grades_at_l1_where_the_worker_can(tmp_path, capsys):
    fake = Fake(tmp_path / "fake")
    root = started(tmp_path, fake)
    capsys.readouterr()
    assert main(["grade", str(root)]) == EXIT_OK
    said = capsys.readouterr().out
    assert "asked at L1, reached L1, eligible" in said
    assert "pass at L1: flow, equivalence, drc, lvs, antenna, setup, hold" in said
    assert "rerun " in said and "synth" in said and "signoff" in said
    assert "not asked above" not in said
    count = count_of(root)
    # Asked again at the level it has, the recorded grade is reported and nothing is run.
    calls = len(fake.calls())
    assert main(["grade", str(root), "--level", "L1"]) == EXIT_OK
    assert "already recorded; nothing was written" in capsys.readouterr().out
    assert main(["grade", str(root), "--level", "L0"]) == EXIT_USAGE
    assert "asked at L1; a scope is graded once" in capsys.readouterr().err
    assert count_of(root) == count and len(fake.calls()) == calls
    # The bundle of it verifies in a process that has only the bundle.
    assert main(["export", "--dir", str(root), "--out", str(tmp_path / "bundle")]) == EXIT_OK
    assert main(["verify", str(tmp_path / "bundle")]) == EXIT_OK


def test_the_command_refuses_l1_of_a_run_sipath_cannot_fork_and_grades_it_at_l0(tmp_path, capsys):
    fake = Fake(tmp_path / "fake")
    fake.set(unverified={"decks": ["/pdk/tech/a.drc"]})
    root = started(tmp_path, fake)
    count, calls = count_of(root), len(fake.calls())
    capsys.readouterr()
    assert main(["grade", str(root), "--level", "L1"]) == EXIT_USAGE
    said = capsys.readouterr().err
    assert "cannot be graded at L1" in said and "1 rule deck file (a.drc)" in said
    assert "Nothing was written" in said
    assert count_of(root) == count and len(fake.calls()) == calls
    assert not (root / "worker" / "regrades").exists()
    assert main(["grade", str(root)]) == EXIT_OK
    said = capsys.readouterr().out
    assert "asked at L0, reached L0, eligible" in said
    assert "not asked above L0: SiPath does not continue a run" in said
    assert len(fake.calls()) == calls


def test_the_command_fails_when_the_rerun_cannot_be_made(tmp_path, capsys):
    fake = Fake(tmp_path / "fake")
    root = started(tmp_path, fake)
    count = count_of(root)
    fake.update(omit_tools=["fork_run"])
    capsys.readouterr()
    assert main(["grade", str(root), "--level", "L1"]) == EXIT_INVALID
    assert "could not be run again, and nothing was recorded" in capsys.readouterr().err
    assert count_of(root) == count


def test_the_command_refuses_l1_on_the_simulated_worker(tmp_path, capsys):
    path = tmp_path / "manifest.json"
    path.write_text(json.dumps(sim_manifest()), encoding="utf-8")
    root = tmp_path / "campaign"
    policy = [sys.executable, str(GRID), "--name", "grid", "--points", "2"]
    argv = ["run", str(path), "--dir", str(root), "--poll-interval", "0.01"]
    assert main([*argv, "--", *policy]) == EXIT_OK
    count = count_of(root)
    capsys.readouterr()
    assert main(["grade", str(root), "--level", "L1"]) == EXIT_USAGE
    assert "the worker runs no check again" in capsys.readouterr().err
    assert count_of(root) == count
    assert main(["grade", str(root), "--scope", "development"]) == EXIT_OK
    said = capsys.readouterr().out
    assert "asked at L0" in said and "not asked above L0: the worker runs no check again" in said
