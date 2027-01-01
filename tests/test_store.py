# SPDX-License-Identifier: Apache-2.0
"""The campaign store: atomic appends, one writer, verified reads."""

from __future__ import annotations

import sqlite3

import pytest

from pilot.canonical import canonical_bytes, digest
from pilot.contracts.evidence import GENESIS, seal, verify_chain
from pilot.contracts.registry import contract_identity
from pilot.controller.store import (
    CampaignStore,
    LedgerConflict,
    LedgerCorrupt,
    ObjectCorrupt,
    ObjectMissing,
    StoreError,
)
from support.harness import manifest

AT = "2027-01-04T09:00:00Z"
FROZEN = {"seed": 1, "contracts": contract_identity()}


@pytest.fixture
def store(tmp_path):
    opened = CampaignStore.create(tmp_path / "c", manifest())
    yield opened
    opened.close()


def _edit(store, statement, *parameters):
    connection = sqlite3.connect(store.root / "ledger.sqlite")
    connection.execute(statement, parameters)
    connection.commit()
    connection.close()


def test_a_new_store_is_empty_and_anchored_at_genesis(store):
    assert store.count == 0 and store.head == GENESIS
    assert store.events() == []
    assert store.manifest_digest == digest(manifest())
    assert store.verify() is None


def test_append_seals_chains_and_moves_the_head(store):
    first = store.append("campaign_frozen", AT, FROZEN)
    second = store.append(
        "preflight",
        AT,
        {
            "ok": True,
            "execution": digest({}),
            "mismatch": [],
            "worker": "sim",
            "harness": "test",
            "policy_command": digest([]),
            "handshake": "ok",
        },
    )
    assert first["sequence"] == 0 and first["prev"] == GENESIS
    assert second["sequence"] == 1 and second["prev"] == first["digest"]
    assert store.head == second["digest"] and store.count == 2
    assert verify_chain(store.events()) is None
    assert first["manifest"] == store.manifest_digest


def test_a_reopened_store_continues_the_same_chain(store):
    store.append("campaign_frozen", AT, FROZEN)
    again = CampaignStore.open(store.root)
    assert (again.count, again.head) == (store.count, store.head)
    assert again.manifest == store.manifest
    again.close()


def test_an_invalid_event_is_refused_and_nothing_is_written(store):
    with pytest.raises(StoreError, match="invalid campaign_frozen"):
        store.append("campaign_frozen", AT, {**FROZEN, "note": "free text"})
    with pytest.raises(StoreError, match="invalid dispatch"):
        store.append("dispatch", AT, {"lease": "l", "job": "j"})  # no attempt
    assert store.count == 0 and store.events() == []


def test_a_second_writer_cannot_fork_the_chain(store):
    other = CampaignStore.open(store.root)
    store.append("campaign_frozen", AT, FROZEN)
    with pytest.raises(LedgerConflict):
        other.append("campaign_frozen", AT, {**FROZEN, "seed": 2})
    other.close()
    assert [event["payload"] for event in store.events()] == [FROZEN]


def test_the_manifest_must_be_valid_and_a_directory_is_used_once(tmp_path):
    broken = manifest()
    del broken["task"]["budgets"]
    with pytest.raises(StoreError, match="not valid"):
        CampaignStore.create(tmp_path / "bad", broken)
    CampaignStore.create(tmp_path / "once", manifest()).close()
    with pytest.raises(StoreError, match="already exists"):
        CampaignStore.create(tmp_path / "once", manifest())
    with pytest.raises(StoreError, match="does not exist"):
        CampaignStore.open(tmp_path / "nowhere")


def test_a_changed_event_is_found_on_open(store):
    store.append("campaign_frozen", AT, FROZEN)
    event = store.events()[0]
    event["payload"]["seed"] = 2
    _edit(store, "UPDATE events SET body = ? WHERE sequence = 0", canonical_bytes(event))
    with pytest.raises(LedgerCorrupt) as caught:
        CampaignStore.open(store.root)
    assert caught.value.fault.reason == "digest" and caught.value.fault.event == "ev-000000"


def test_a_resealed_event_breaks_the_stored_head(store):
    store.append("campaign_frozen", AT, FROZEN)
    event = store.events()[0]
    event["payload"]["seed"] = 2
    _edit(store, "UPDATE events SET body = ? WHERE sequence = 0", canonical_bytes(seal(event)))
    with pytest.raises(LedgerCorrupt) as caught:
        CampaignStore.open(store.root)
    assert caught.value.fault.reason == "head"


def test_a_dropped_tail_is_found_on_open(store):
    store.append("campaign_frozen", AT, FROZEN)
    _edit(store, "DELETE FROM events WHERE sequence = 0")
    with pytest.raises(LedgerCorrupt) as caught:
        CampaignStore.open(store.root)
    assert caught.value.fault.reason == "head"


def test_a_swapped_manifest_is_found_on_open(store):
    other = manifest(build="9.9.9")
    _edit(
        store,
        "UPDATE meta SET value = ? WHERE key = 'manifest'",
        canonical_bytes(other).decode(),
    )
    with pytest.raises(LedgerCorrupt, match="manifest"):
        CampaignStore.open(store.root)


def test_objects_are_named_by_digest_and_verified_when_read(store):
    name = store.put_bytes(b"a reply, exactly as received")
    assert store.put_bytes(b"a reply, exactly as received") == name
    assert store.get_bytes(name) == b"a reply, exactly as received"
    record = {"b": 1, "a": [1.0, "x"]}
    assert store.put_record(record) == digest(record)
    assert store.get_record(digest(record)) == record
    assert store.has_object(name)
    with pytest.raises(ObjectMissing):
        store.get_bytes(digest("never stored"))
    path = next(p for p in (store.root / "objects").rglob("*") if p.is_file())
    path.write_bytes(b"changed on disk")
    with pytest.raises(ObjectCorrupt):
        for candidate in (name, digest(record)):
            store.get_bytes(candidate)
    with pytest.raises(ValueError):
        store.get_bytes("sha256:../../etc/passwd")
