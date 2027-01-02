# SPDX-License-Identifier: Apache-2.0
"""The two events that follow a locked nomination (contracts revision 7).

``final_grade`` records the independent grade of the nominated attempt and
``export`` a bundle written from the ledger. These tests hold the payloads to
their contract and the order of the events to what a controller can write.
The grader and the exporter that write them come later; here the events are
appended directly.
"""

from __future__ import annotations

import copy
import json
import sys

import pytest

from conftest import load_valid
from pilot.canonical import digest
from pilot.cli.main import EXIT_OK, main
from pilot.contracts import check_record
from pilot.contracts.evidence import GENESIS, seal, verify_chain
from pilot.controller.state import LedgerError, replay
from pilot.controller.store import StoreError
from support.harness import GRID, Campaign, check_invariants, manifest, scripted, variant

STOP = {"kind": "stop", "reason": "done"}
VERDICT = digest(load_valid("verdict-ranked-l1"))
COSTS = copy.deepcopy(load_valid("ledger-event-final-grade")["payload"]["costs"])


def grade(scope="development", **changes):
    """The payload of a final grade."""
    payload = {
        "verdict": VERDICT,
        "scope": scope,
        "level": "L1",
        "eligible": True,
        "costs": copy.deepcopy(COSTS),
    }
    payload.update(changes)
    return payload


def interval(events, first=0, last=None):
    """The bounds of ``events[first..last]``, as a bundle index states them."""
    last = len(events) - 1 if last is None else last
    return {
        "first_sequence": first,
        "last_sequence": last,
        "count": last - first + 1,
        "start_prev": GENESIS if first == 0 else events[first - 1]["digest"],
        "head": events[last]["digest"],
    }


def export(events, first=0, last=None, **changes):
    """The payload of an export of ``events[first..last]``."""
    payload = {
        "scope": "candidate",
        "inventory": digest({"bundle": [first, last, len(events)]}),
        "ledger": interval(events, first, last),
        "restricted": False,
    }
    payload.update(changes)
    return payload


def extend(events, kind, payload, valid=True, **members):
    """The history with one more sealed event."""
    last = events[-1]
    event = seal(
        {
            "schema": "pilot.ledger-event/v1",
            "campaign": last["campaign"],
            "manifest": last["manifest"],
            "sequence": len(events),
            "event": f"ev-{len(events):06d}",
            "kind": kind,
            "at": "2027-01-04T12:00:00Z",
            "prev": last["digest"],
            "payload": payload,
            **members,
        }
    )
    if valid:
        assert check_record(event, "pilot.ledger-event/v1") == []
    return [*events, event]


@pytest.fixture(scope="module")
def history(tmp_path_factory):
    """A finished episode: three variants, one of them nominated."""
    tmp = tmp_path_factory.mktemp("history")
    run = Campaign(tmp, manifest(), scripted(tmp / "s", [variant(0.6), variant(0.5), STOP]))
    run.run()
    events = run.events()
    assert events[-1]["kind"] == "nomination" and "attempt" in events[-1]
    return events


@pytest.fixture(scope="module")
def nominated(history):
    return history[-1]["attempt"]


@pytest.fixture(scope="module")
def graded(history, nominated):
    return extend(history, "final_grade", grade(), attempt=nominated)


# -- the order a controller can write ------------------------------------------


def test_a_final_grade_and_an_export_follow_the_nomination(history, graded, nominated):
    events = extend(graded, "export", export(graded))
    assert verify_chain(events, first_sequence=0) is None
    state = replay(events)
    assert state.closed and state.nomination["attempt"] == nominated
    assert state.final_grades == {"development": grade()}
    assert [entry["sequence"] for entry in state.exports] == [len(graded)]
    assert state.exports[0]["ledger"]["head"] == graded[-1]["digest"]
    assert state.count == len(history) + 2 and state.head == events[-1]["digest"]


def test_each_grading_scope_is_graded_once(graded, nominated):
    events = extend(graded, "final_grade", grade("final"), attempt=nominated)
    assert sorted(replay(events).final_grades) == ["development", "final"]
    for scope in ("development", "final"):
        again = extend(events, "final_grade", grade(scope), attempt=nominated)
        with pytest.raises(LedgerError, match=f"grades the {scope} scope a second time"):
            replay(again)


def test_a_grade_in_another_scope_and_a_second_export_may_follow_an_export(graded, nominated):
    events = extend(graded, "export", export(graded))
    events = extend(events, "final_grade", grade("final"), attempt=nominated)
    events = extend(events, "export", export(events))
    state = replay(events)
    assert len(state.exports) == 2 and len(state.final_grades) == 2
    assert state.exports[1]["ledger"]["last_sequence"] == len(events) - 2


def test_an_export_may_carry_a_segment_or_an_earlier_interval(graded):
    segment = extend(graded, "export", export(graded, first=3))
    assert replay(segment).exports[0]["ledger"]["start_prev"] == graded[2]["digest"]
    earlier = extend(graded, "export", export(graded, last=len(graded) - 2))
    assert replay(earlier).exports[0]["ledger"]["count"] == len(graded) - 1


def test_a_restricted_export_cites_its_redaction(graded):
    payload = export(graded, restricted=True, redaction=digest(load_valid("redaction")))
    state = replay(extend(graded, "export", payload))
    assert state.exports[0]["restricted"] is True


def test_a_grade_that_is_not_eligible_is_recorded_as_such(history, nominated):
    payload = grade(level=None, eligible=False, costs=[])
    state = replay(extend(history, "final_grade", payload, attempt=nominated))
    assert state.final_grades["development"]["eligible"] is False


# -- the orders it cannot ------------------------------------------------------


def test_a_final_grade_needs_a_locked_nomination(history, nominated):
    open_episode = history[:-1]
    events = extend(open_episode, "final_grade", grade(), attempt=nominated)
    with pytest.raises(LedgerError, match="grades before the nomination is locked") as caught:
        replay(events)
    assert caught.value.sequence == len(open_episode)


def test_a_final_grade_names_the_nominated_attempt(history, nominated):
    other = next(
        event["attempt"]
        for event in history
        if event["kind"] == "reservation" and event["attempt"] != nominated
    )
    events = extend(history, "final_grade", grade(), attempt=other)
    with pytest.raises(LedgerError, match="grades an attempt other than the nominated one"):
        replay(events)
    unknown = extend(history, "final_grade", grade(), attempt="var.99")
    with pytest.raises(LedgerError, match="grades an attempt other than the nominated one"):
        replay(unknown)


def test_a_campaign_without_a_candidate_has_no_final_grade(tmp_path):
    sim = {"faults": [{"attempt": "base.0", "kind": "check_fail", "check": "lvs"}]}
    run = Campaign(tmp_path, manifest(), scripted(tmp_path / "s", [STOP]), sim=sim)
    run.run()
    events = run.events()
    assert events[-1]["kind"] == "nomination" and "attempt" not in events[-1]
    graded = extend(events, "final_grade", grade(), attempt="base.0")
    with pytest.raises(LedgerError, match="grades a campaign that nominated no candidate"):
        replay(graded)
    with pytest.raises(LedgerError, match="exports before the nomination has a final grade"):
        replay(extend(events, "export", export(events)))


def test_an_export_needs_a_final_grade(history):
    events = extend(history, "export", export(history))
    with pytest.raises(LedgerError, match="exports before the nomination has a final grade"):
        replay(events)
    with pytest.raises(LedgerError, match="exports before the nomination has a final grade"):
        replay(extend(history[:-1], "export", export(history[:-1])))


@pytest.mark.parametrize(
    ("name", "bounds"),
    [
        ("itself", lambda n: {"last_sequence": n, "count": n + 1}),
        ("a later event", lambda n: {"last_sequence": n + 3, "count": n + 4}),
        ("nothing", lambda n: {"first_sequence": n - 1, "last_sequence": n - 2, "count": 1}),
    ],
)
def test_an_export_carries_only_events_before_it(graded, name, bounds):
    payload = export(graded)
    payload["ledger"].update(bounds(len(graded)))
    events = extend(graded, "export", payload, valid=False)
    with pytest.raises(LedgerError, match="exports an interval that does not end before it"):
        replay(events)


@pytest.mark.parametrize("member", ["head", "start_prev"])
def test_an_export_carries_an_interval_of_its_own_ledger(graded, member):
    payload = export(graded, first=2)
    payload["ledger"][member] = digest({"another": "ledger"})
    with pytest.raises(LedgerError, match="exports an interval that is not part of this ledger"):
        replay(extend(graded, "export", payload))
    # The head of one event is not the head of another.
    shifted = export(graded, first=2)
    shifted["ledger"][member] = graded[5]["digest"]
    with pytest.raises(LedgerError, match="exports an interval that is not part of this ledger"):
        replay(extend(graded, "export", shifted))


def test_a_full_interval_starts_from_the_genesis_value(graded):
    payload = export(graded)
    payload["ledger"]["start_prev"] = graded[0]["digest"]
    with pytest.raises(LedgerError, match="exports an interval that is not part of this ledger"):
        replay(extend(graded, "export", payload))


def test_the_episode_stays_closed_after_its_grade(history, graded):
    observation = next(event for event in history if event["kind"] == "observation")
    events = [*graded, {**observation, "sequence": len(graded)}]
    with pytest.raises(LedgerError, match="observation follows the nomination"):
        replay(events)
    charge = extend(graded, "charge", {}, valid=False)
    with pytest.raises(LedgerError, match="charge is not written by this controller"):
        replay(charge)


# -- the payloads --------------------------------------------------------------


def event_of(graded, kind, payload, **members):
    return extend(graded, kind, payload, valid=False, **members)[-1]


def codes(event):
    return [(issue.code, issue.pointer) for issue in check_record(event, "pilot.ledger-event/v1")]


def test_a_final_grade_names_its_attempt_and_closes_its_payload(history, nominated):
    assert codes(event_of(history, "final_grade", grade(), attempt=nominated)) == []
    assert codes(event_of(history, "final_grade", grade())) == [("required", "")]
    for member in ("verdict", "scope", "level", "eligible", "costs"):
        payload = grade()
        del payload[member]
        found = codes(event_of(history, "final_grade", payload, attempt=nominated))
        assert found == [("required", "/payload")], member
    extra = codes(event_of(history, "final_grade", grade(log_gain=0.1), attempt=nominated))
    assert extra == [("additionalProperties", "/payload")]


@pytest.mark.parametrize(
    ("changes", "expected"),
    [
        ({"level": None, "eligible": False}, []),
        ({"level": "L0"}, []),
        ({"level": None}, [("enum", "/payload/level")]),
        ({"level": "L3"}, [("enum", "/payload/level")]),
        ({"scope": "visible"}, [("enum", "/payload/scope")]),
        ({"verdict": "v-0001"}, [("pattern", "/payload/verdict")]),
        ({"costs": []}, []),
    ],
    ids=["not eligible", "screening", "eligible without a level", "level", "scope", "id", "none"],
)
def test_what_a_final_grade_may_state(history, nominated, changes, expected):
    event = event_of(history, "final_grade", grade(**changes), attempt=nominated)
    assert codes(event) == expected


def test_a_recomputed_cost_is_one_positive_pair_of_one_measurement(history, nominated):
    def with_cost(index, **changes):
        payload = grade()
        payload["costs"][index].update(changes)
        return codes(event_of(history, "final_grade", payload, attempt=nominated))

    assert with_cost(0, candidate=0) == [("exclusiveMinimum", "/payload/costs/0/candidate")]
    assert with_cost(1, baseline=-1.0) == [("exclusiveMinimum", "/payload/costs/1/baseline")]
    assert with_cost(0, log_ratio=0.0) == [("additionalProperties", "/payload/costs/0")]
    # The same metric under another condition is another measurement.
    assert with_cost(1, metric=COSTS[0]["metric"], mode="scan") == []
    same = {key: COSTS[0][key] for key in ("metric", "corner", "mode")}
    assert with_cost(1, **same) == [("semantic.duplicate_cost", "/payload/costs/1")]


def test_what_an_export_may_state(graded):
    redaction = digest(load_valid("redaction"))
    assert codes(event_of(graded, "export", export(graded))) == []
    restricted = export(graded, restricted=True, redaction=redaction)
    assert codes(event_of(graded, "export", restricted)) == []
    assert codes(event_of(graded, "export", export(graded, restricted=True))) == [
        ("required", "/payload")
    ]
    assert codes(event_of(graded, "export", export(graded, redaction=redaction))) == [
        ("not", "/payload")
    ]
    assert codes(event_of(graded, "export", export(graded, scope="episode"))) == [
        ("enum", "/payload/scope")
    ]
    for member in ("scope", "inventory", "ledger", "restricted"):
        payload = export(graded)
        del payload[member]
        assert codes(event_of(graded, "export", payload)) == [("required", "/payload")], member
    miscounted = export(graded)
    miscounted["ledger"]["count"] += 1
    assert codes(event_of(graded, "export", miscounted)) == [
        ("semantic.ledger_count", "/payload/ledger/count")
    ]
    itself = export(graded)
    itself["ledger"].update(last_sequence=len(graded), count=len(graded) + 1)
    assert codes(event_of(graded, "export", itself)) == [
        ("semantic.export_interval", "/payload/ledger/last_sequence")
    ]


# -- a ledger that holds them --------------------------------------------------


def test_the_store_writes_both_and_a_resume_adds_nothing(tmp_path):
    run = Campaign(tmp_path, manifest(), scripted(tmp_path / "s", [variant(0.6), STOP]))
    state = run.run()
    nominated = state.nomination["attempt"]
    store = run.store()
    try:
        with pytest.raises(StoreError, match="invalid final_grade event: required"):
            store.append("final_grade", "2027-01-04T12:00:00Z", grade())
        store.append("final_grade", "2027-01-04T12:00:00Z", grade(), attempt=nominated)
        events = store.events()
        store.append("export", "2027-01-04T12:01:00Z", export(events))
        assert store.verify() is None
    finally:
        store.close()
    before = run.events()
    assert [event["kind"] for event in before[-3:]] == ["nomination", "final_grade", "export"]
    again = run.run()
    assert again.closed and again.final_grades and len(again.exports) == 1
    assert run.events() == before, "a finished, graded and exported campaign is left as it is"
    assert check_invariants(run).count == len(before)


def test_the_commands_read_a_graded_and_exported_campaign(tmp_path, capsys):
    path = tmp_path / "manifest.json"
    path.write_text(json.dumps(manifest()))
    root = tmp_path / "campaign"
    policy = ["--", sys.executable, str(GRID), "--points", "3"]
    assert main(["run", str(path), "--dir", str(root), *policy]) == EXIT_OK
    capsys.readouterr()
    assert main(["inspect", str(root), "--format", "json"]) == EXIT_OK
    info = json.loads(capsys.readouterr().out)

    from pilot.controller.store import CampaignStore

    store = CampaignStore.open(root)
    try:
        attempt = info["nomination"]["attempt"]
        store.append("final_grade", "2027-01-04T12:00:00Z", grade(), attempt=attempt)
        store.append("export", "2027-01-04T12:01:00Z", export(store.events()))
    finally:
        store.close()

    assert main(["resume", str(root)]) == EXIT_OK
    assert f"events       {info['events'] + 2}" in capsys.readouterr().out
    assert main(["resume", str(root)]) == EXIT_OK
    assert f"events       {info['events'] + 2}" in capsys.readouterr().out
    assert main(["inspect", str(root), "--events", "--format", "json"]) == EXIT_OK
    after = json.loads(capsys.readouterr().out)
    assert after["events"] == info["events"] + 2 and after["nomination"] == info["nomination"]
    assert [event["kind"] for event in after["ledger"][-2:]] == ["final_grade", "export"]
    assert main(["inspect", str(root), "--events"]) == EXIT_OK
    text = capsys.readouterr().out
    assert "final_grade" in text and "export" in text
