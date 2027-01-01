# SPDX-License-Identifier: Apache-2.0
"""The ledger hash chain and the bundle anchor (plan section 18)."""

from __future__ import annotations

import copy
import hashlib

import pytest

from pilot.contracts import check_record
from pilot.contracts.evidence import (
    GENESIS,
    ChainFault,
    anchor_mismatch,
    event_digest,
    inventory_digest,
    seal,
    verify_chain,
)


@pytest.fixture
def chain(example):
    return [example(f"ledger-event-{index}") for index in range(3)]


def _extend(chain, count):
    """Append sealed events so that longer chains can be tampered with."""
    out = list(chain)
    for _ in range(count):
        last = out[-1]
        body = {
            "schema": "pilot.ledger-event/v1",
            "campaign": last["campaign"],
            "manifest": last["manifest"],
            "sequence": last["sequence"] + 1,
            "event": f"ev-{last['sequence'] + 1:04d}",
            "kind": "charge",
            "at": "2027-01-04T09:30:00Z",
            "prev": last["digest"],
            "charge": {"turns": 1},
            "payload": {},
        }
        out.append(seal(body))
    return out


def test_genesis_is_32_zero_bytes():
    assert GENESIS == "sha256:" + "0" * 64


def test_event_digest_matches_a_standard_library_computation():
    """Previous digest bytes, then the canonical body written out by hand."""
    event = {
        "schema": "pilot.ledger-event/v1",
        "campaign": "c1",
        "manifest": "sha256:" + "ab" * 32,
        "sequence": 0,
        "event": "ev-0",
        "kind": "campaign_frozen",
        "at": "2027-01-04T09:00:00Z",
        "prev": GENESIS,
        "payload": {"seed": 1, "contracts": {"revision": 3, "digest": "sha256:" + "cd" * 32}},
    }
    body = (
        '{"at":"2027-01-04T09:00:00Z","campaign":"c1","event":"ev-0",'
        '"kind":"campaign_frozen","manifest":"sha256:' + "ab" * 32 + '","payload":{"contracts":'
        '{"digest":"sha256:' + "cd" * 32 + '","revision":3},"seed":1},'
        '"prev":"sha256:' + "00" * 32 + '","schema":"pilot.ledger-event/v1","sequence":0}'
    )
    expected = "sha256:" + hashlib.sha256(bytes(32) + body.encode()).hexdigest()
    assert expected == "sha256:f63a95e2c3c1f94a9da144ad0249d90911e006b103ae27cfa073c65814e8951f"
    assert event_digest(event) == expected
    sealed = seal(event)
    assert sealed["digest"] == expected
    assert check_record(sealed) == []
    assert "digest" not in event, "seal must not modify its argument"


def test_digest_ignores_a_stale_digest_member():
    event = seal(
        {
            "schema": "pilot.ledger-event/v1",
            "campaign": "c1",
            "manifest": GENESIS,
            "sequence": 0,
            "event": "ev-0",
            "kind": "preflight",
            "at": "2027-01-04T09:00:00Z",
            "prev": GENESIS,
            "payload": {},
        }
    )
    assert seal({**event, "digest": "sha256:" + "ff" * 32}) == event


def test_clean_chain_verifies(chain):
    assert verify_chain(chain) is None
    assert verify_chain(_extend(chain, 20), first_sequence=0) is None
    assert verify_chain([]) is None


@pytest.mark.parametrize("index", [0, 1, 2])
@pytest.mark.parametrize("member", ["at", "kind", "payload", "manifest", "event"])
def test_any_changed_member_is_located(chain, index, member):
    tampered = copy.deepcopy(chain)
    replacement = {
        "at": "2027-01-05T00:00:00Z",
        "kind": "export",
        "payload": {"changed": True},
        "manifest": "sha256:" + "11" * 32,
        "event": "ev-9999",
    }[member]
    tampered[index][member] = replacement
    fault = verify_chain(tampered)
    assert isinstance(fault, ChainFault)
    assert (fault.index, fault.sequence, fault.reason) == (index, index, "digest")


def test_changed_charge_is_located(chain):
    tampered = copy.deepcopy(chain)
    tampered[2]["charge"]["cpu_seconds"] = 1.0
    assert verify_chain(tampered) == ChainFault(2, 2, "ev-0002", "digest")


def test_resealed_event_breaks_the_next_link(chain):
    """Recomputing one digest is not enough: the successor still points at the old one."""
    tampered = copy.deepcopy(chain)
    tampered[1]["payload"] = {"changed": True}
    tampered[1] = seal(tampered[1])
    assert verify_chain(tampered) == ChainFault(2, 2, "ev-0002", "prev")


def test_removed_event_is_located(chain):
    long = _extend(chain, 3)
    del long[3]
    fault = verify_chain(long)
    assert (fault.index, fault.sequence, fault.reason) == (3, 4, "sequence")


def test_reordered_events_are_located(chain):
    long = _extend(chain, 2)
    long[2], long[3] = long[3], long[2]
    fault = verify_chain(long)
    assert (fault.index, fault.reason) == (2, "sequence")


def test_repeated_event_is_located(chain):
    fault = verify_chain([chain[0], chain[1], chain[1], chain[2]])
    assert (fault.index, fault.reason) == (2, "sequence")


def test_event_from_another_campaign_is_located(chain):
    other = seal({**chain[1], "campaign": "demo-02"})
    fault = verify_chain([chain[0], other])
    assert (fault.index, fault.reason) == (1, "campaign")


def test_first_sequence_is_enforced_when_given(chain):
    assert verify_chain(chain[1:], start_prev=chain[0]["digest"], first_sequence=1) is None
    fault = verify_chain(chain[1:], start_prev=chain[0]["digest"], first_sequence=0)
    assert (fault.index, fault.reason) == (0, "sequence")


def test_segment_needs_its_retained_predecessor(chain):
    assert verify_chain(chain[1:], start_prev=chain[0]["digest"]) is None
    fault = verify_chain(chain[1:])
    assert (fault.index, fault.reason) == (0, "prev")


@pytest.mark.parametrize("sequence", [None, "1", 1.5, True])
def test_malformed_sequence_is_a_fault_not_a_crash(chain, sequence):
    broken = copy.deepcopy(chain)
    broken[1]["sequence"] = sequence
    fault = verify_chain(broken)
    assert (fault.index, fault.reason) == (1, "sequence")


def test_malformed_prev_is_a_fault_not_a_crash(chain):
    broken = copy.deepcopy(chain)
    broken[0]["prev"] = "not-a-digest"
    assert verify_chain(broken, start_prev="not-a-digest").reason == "digest"


def test_truncation_needs_the_external_head(chain, example):
    """A chain alone cannot show that its tail was dropped; the review record can."""
    bundle, review = example("bundle"), example("review-record")
    truncated = chain[:2]
    assert verify_chain(truncated) is None
    bundle["ledger"].update(last_sequence=1, count=2, head=truncated[-1]["digest"])
    bundle["candidate"]["lineage"] = [1]
    bundle["inventory"] = inventory_digest(bundle)
    assert check_record(bundle) == [], "the rewritten index is internally consistent"
    assert anchor_mismatch(bundle, review) == [
        "/ledger/last_sequence",
        "/ledger/count",
        "/ledger/head",
        "/inventory",
    ]


def test_rewritten_chain_is_caught_only_by_the_anchor(chain, example):
    bundle, review = example("bundle"), example("review-record")
    rewritten = []
    prev = GENESIS
    for event in chain:
        body = {**event, "prev": prev, "at": "2027-02-01T00:00:00Z"}
        rewritten.append(seal(body))
        prev = rewritten[-1]["digest"]
    assert verify_chain(rewritten) is None
    bundle["ledger"]["head"] = prev
    bundle["inventory"] = inventory_digest(bundle)
    assert anchor_mismatch(bundle, review) == ["/ledger/head", "/inventory"]


def test_anchor_covers_manifest_and_campaign(example):
    bundle, review = example("bundle"), example("review-record")
    assert anchor_mismatch(bundle, review) == []
    bundle["campaign"] = "demo-02"
    bundle["manifest"]["digest"] = "sha256:" + "22" * 32
    assert anchor_mismatch(bundle, review)[:2] == ["/campaign", "/manifest"]


def test_inventory_binds_every_index_member(example):
    bundle = example("bundle")
    original = bundle["inventory"]
    assert inventory_digest(bundle) == original
    for change in (
        lambda b: b["artifacts"].pop(),
        lambda b: b["artifacts"][-1]["withheld"].update(reason="size"),
        lambda b: b["candidate"].update(attempt="place.2"),
        lambda b: b["verdicts"][0].update(path="verdicts/other.json"),
        lambda b: b.update(scope="release"),
    ):
        changed = copy.deepcopy(bundle)
        change(changed)
        assert inventory_digest(changed) != original
