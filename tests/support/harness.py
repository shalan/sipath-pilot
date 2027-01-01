# SPDX-License-Identifier: Apache-2.0
"""Build and run small campaigns against the simulated worker."""

from __future__ import annotations

import copy
import json
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

from conftest import ROOT, load_valid
from pilot.contracts import check_record
from pilot.controller.budget import total
from pilot.controller.clock import ManualClock
from pilot.controller.engine import Engine, freeze
from pilot.controller.state import State, replay
from pilot.controller.store import CampaignStore
from pilot.workers.sim import SimWorker

GRID = ROOT / "policies" / "grid" / "policy.py"
SCRIPTED = ROOT / "policies" / "scripted" / "policy.py"
FAULT = ROOT / "tests" / "support" / "fault_policy.py"
BUDGETS = {"max_turns": 24, "max_proposals": 8, "max_promotions": 8}
OPTIMUM = {"optimum": {"place.density": 0.6}}


def manifest(name: str = "grid", build: str = "0.1.0", **changes: Any) -> dict[str, Any]:
    """The example campaign, bound to a policy and adjusted by ``a/b/c=value`` paths."""
    record = copy.deepcopy(load_valid("campaign"))
    record["policy"].update(name=name, build=build)
    record["task"]["budgets"] = dict(BUDGETS)
    for path, value in changes.items():
        node = record
        *parents, last = path.split("/")
        for part in parents:
            node = node[part]
        node[last] = value
    return record


class Campaign:
    """One campaign directory, its simulated worker and a clock that never waits."""

    def __init__(
        self,
        root: Path,
        record: dict[str, Any],
        policy: list[str],
        sim: dict[str, Any] | None = None,
        seed: int = 1,
    ) -> None:
        self.root = root
        self.record = record
        self.policy = policy
        self.sim = OPTIMUM if sim is None else sim
        self.clock = ManualClock(tick=1.0)
        self.cancel = False
        store = CampaignStore.create(root / "campaign", record)
        freeze(store, seed, self.clock)
        store.close()
        self.worker = self.new_worker()

    def new_worker(self) -> SimWorker:
        return SimWorker(self.root / "worker", self.record, self.sim)

    def store(self, factory: Callable[[Path], CampaignStore] = CampaignStore.open):
        return factory(self.root / "campaign")

    def engine(self, store: CampaignStore, **options: Any) -> Engine:
        options.setdefault("poll_interval", 1.0)
        options.setdefault("clock", self.clock)
        options.setdefault("cancelled", lambda: self.cancel)
        return Engine(store, self.worker, self.policy, **options)

    def run(self, **options: Any) -> State:
        store = self.store()
        try:
            return self.engine(store, **options).run()
        finally:
            store.close()

    # -- reading back ------------------------------------------------------

    def events(self) -> list[dict[str, Any]]:
        store = self.store()
        try:
            return store.events()
        finally:
            store.close()

    def kinds(self) -> list[str]:
        return [event["kind"] for event in self.events()]

    def of(self, kind: str) -> list[dict[str, Any]]:
        return [event for event in self.events() if event["kind"] == kind]

    def state(self) -> State:
        return replay(self.events())

    def record_of(self, name: str) -> dict[str, Any]:
        store = self.store()
        try:
            return store.get_record(name)
        finally:
            store.close()

    def results(self) -> list[dict[str, Any]]:
        """Every pilot.result/v1 the ledger cites, in ledger order."""
        out = []
        for event in self.events():
            name = event["payload"].get("result")
            if name is not None:
                out.append(self.record_of(name))
        return out

    def observations(self) -> list[dict[str, Any]]:
        return [self.record_of(e["payload"]["observation"]) for e in self.of("observation")]

    def rejection_codes(self) -> list[str]:
        return [event["payload"]["code"] for event in self.of("rejection")]

    def jobs(self) -> list[dict[str, Any]]:
        """What the worker holds, one entry per lease it ever started."""
        folder = self.root / "worker"
        return [json.loads(p.read_text()) for p in sorted(folder.glob("*.json"))]


def grid(points: int = 3, name: str = "grid", build: str = "0.1.0") -> list[str]:
    return [sys.executable, str(GRID), "--points", str(points), "--name", name, "--build", build]


def scripted(folder: Path, steps: list[dict[str, Any]], name: str = "grid") -> list[str]:
    return _with_script(SCRIPTED, folder, steps, name)


def fault(folder: Path, steps: list[dict[str, Any]], *extra: str, name: str = "grid"):
    return [*_with_script(FAULT, folder, steps, name), *extra]


def _with_script(program: Path, folder: Path, steps: list[dict[str, Any]], name: str):
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"script-{len(list(folder.glob('script-*.json')))}.json"
    path.write_text(json.dumps(steps), encoding="utf-8")
    return [sys.executable, str(program), "--script", str(path), "--name", name, "--build", "0.1.0"]


def variant(value: float, knob: str = "place.density") -> dict[str, Any]:
    return {"kind": "variant", "knob": knob, "value": value}


def check_invariants(campaign: Campaign) -> State:
    """What must hold for any ledger this controller wrote, however it got there."""
    store = campaign.store()
    try:
        assert store.verify() is None
        events = store.events()
        state = replay(events)
        limits = campaign.record["task"]["budgets"]
        for name in ("turns", "proposals", "promotions"):
            assert state.charged.get(name, 0) <= limits[f"max_{name}"], name
        assert not state.reserved, "nothing stays reserved once no attempt is in flight"
        # Every cost the ledger charged is accounted for by exactly one result.
        results = [
            store.get_record(e["payload"]["result"]) for e in events if "result" in e["payload"]
        ]
        attempts = [result["attempt"] for result in results]
        assert len(attempts) == len(set(attempts)), "an attempt has one result"
        # A time the worker never reported is null in the result and absent from the charge.
        known = [
            {name: value for name, value in result["costs"].items() if value is not None}
            for result in results
        ]
        assert total(*known) == _rounded(state.charged)
        for result in results:
            assert check_record(result) == [], result["attempt"]
        # One reservation per accepted key, and at most one retry of any attempt.
        originals = [
            e for e in events if e["kind"] == "reservation" and e["payload"]["purpose"] == "variant"
        ]
        keys = [e["idempotency_key"] for e in originals]
        assert len(keys) == len(set(keys))
        retried = [
            e["payload"]["retry_of"]
            for e in events
            if e["kind"] == "reservation" and "retry_of" in e["payload"]
        ]
        assert len(retried) == len(set(retried))
        # The worker never started more jobs than the ledger reserved, one per lease.
        leases = [e["payload"]["lease"] for e in events if e["kind"] == "reservation"]
        held = [job["lease"] for job in campaign.jobs()]
        assert len(held) == len(set(held)) and set(held) <= set(leases)
        return state
    finally:
        store.close()


def _rounded(resources: dict[str, Any]) -> dict[str, Any]:
    return total(resources)
