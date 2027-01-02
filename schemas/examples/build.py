# SPDX-License-Identifier: Apache-2.0
"""Build the example records under ``schemas/examples``.

The examples are generated so that every digest in them is consistent: the
manifest digest an event cites is the digest of the example manifest, the
ledger events chain, and the bundle inventory matches its index. Each invalid
example is one explicit change to a valid one, which documents exactly what
the validator must refuse.

    python schemas/examples/build.py           rewrite the examples
    python schemas/examples/build.py --check   fail if the files are out of date

Digests of things that do not exist here (a cell library, a rule deck) are
the SHA-256 of a descriptive label. They are placeholders, not real files.
"""

from __future__ import annotations

import argparse
import copy
import json
import math
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

from pilot.canonical import digest, digest_bytes
from pilot.contracts.evidence import GENESIS, inventory_digest, seal
from pilot.contracts.registry import contract_identity
from pilot.evaluation.calibrate import plan_of, schedule, summarize

HERE = Path(__file__).resolve().parent
CAMPAIGN = "demo-01"
CORNER = "tt_025C_1v80"
Record = dict[str, Any]


def label(text: str) -> str:
    """Placeholder digest for an object that is not part of the examples."""
    return digest_bytes(f"example:{text}".encode())


# --------------------------------------------------------------------------
# Valid records
# --------------------------------------------------------------------------

DENSITY_KNOB = {"name": "place.density", "type": "number", "min": 0.3, "max": 0.9}
LIMITS = {"max_reply_bytes": 65536, "reply_deadline_seconds": 30, "max_corrections": 1}
PARENT = {"run": "run-1", "graph": "g-42", "attempt": "place.0"}

PLATFORM: Record = {
    "schema": "pilot.platform/v1",
    "id": "sky130hd-example",
    "version": "1",
    "pdk": {"name": "sky130A", "revision": "example-revision"},
    "libraries": [
        {
            "name": "sky130_fd_sc_hd",
            "kind": "standard_cell",
            "digest": label("sky130_fd_sc_hd timing and physical views"),
        }
    ],
    "corners": [
        {"name": CORNER, "process": "tt", "voltage_v": 1.8, "temperature_c": 25, "rc": "nom"}
    ],
    "extraction": {"rules": label("extraction rules")},
    "decks": {
        "drc": label("DRC deck"),
        "lvs": label("LVS deck"),
        "antenna": label("antenna deck"),
    },
    "units": {"time": "ns", "area": "um^2", "power": "mW", "energy": "pJ"},
    "knobs": [
        DENSITY_KNOB,
        {"name": "synth.strategy", "type": "choice", "values": ["area", "delay"]},
        {"name": "route.antenna_repair", "type": "boolean"},
    ],
}

EXECUTION: Record = {
    "schema": "pilot.execution/v1",
    "id": "example-arm64-4t",
    "recorded": "declared",
    "hardware_class": "example-host",
    "host_arch": "arm64",
    "container_arch": "arm64",
    "emulated": False,
    "workers": 1,
    "cpus_per_worker": 4,
    "threads_per_trial": 4,
    "threads_per_tool": {"openroad": 4, "yosys": 1},
    "images": [{"name": "eda-tools", "digest": label("EDA tool image")}],
    "runtimes": {"python": "3.12"},
}

TASK: Record = {
    "schema": "pilot.task/v1",
    "campaign": CAMPAIGN,
    "task": "example-block-place",
    "source": {"id": "example_block", "digest": label("example_block RTL"), "top": "example_block"},
    "platform": PLATFORM["id"],
    "execution_profile": EXECUTION["id"],
    "constraints": {
        "clocks": [{"name": "clk", "port": "clk", "period_ns": 10.0}],
        "reset": {"port": "rst_n", "active": "low"},
        "modes": ["func"],
        "interface": label("example_block port list"),
        "implementation_sdc": label("example_block implementation SDC"),
        "grading_reference": "ref-example-01",
    },
    "workloads": {
        "visible": {"id": "wl-visible-01", "digest": label("visible workload")},
        "held_out": {"id": "wl-heldout-01"},
    },
    "checks": [
        {"name": "sta.setup", "required": True, "min_level": "L1"},
        {"name": "sta.hold", "required": True, "min_level": "L1"},
        {"name": "lec.rtl_netlist", "required": True, "min_level": "L1"},
        {"name": "drc", "required": True, "min_level": "L1"},
        {"name": "lvs", "required": True, "min_level": "L1"},
        {"name": "antenna", "required": False, "min_level": "L0"},
    ],
    "tolerance_report": label("calibration report"),
    "split": "development",
    "snapshot": None,
    "allowed_edits": {"knobs": ["place.density"], "rtl_paths": []},
    "budgets": {"max_turns": 24, "max_proposals": 6, "max_promotions": 2},
    "limits": LIMITS,
    "privacy": "public",
}

MANIFEST: Record = {
    "schema": "pilot.campaign/v1",
    "campaign": CAMPAIGN,
    "created": "2027-01-04T09:00:00Z",
    "task": TASK,
    "platform": PLATFORM,
    "execution": EXECUTION,
    "measurement": {
        "seeds": [1, 2],
        "scorer": {"name": "pilot-scorer", "revision": "example"},
        "resolution": {
            "setup_slack": 0.001,
            "effective_period": 0.001,
            "cell_area": 0.01,
            "energy_per_op": 0.001,
        },
        "timeouts": {"step_seconds": 1800, "episode_seconds": 14400},
        "verification_scope": ["development", "final"],
        "objective": {
            "costs": [
                {"metric": "effective_period", "unit": "ns", "corner": CORNER, "mode": "func"},
                {"metric": "cell_area", "unit": "um^2"},
            ],
            "tolerance": 0.002,
        },
    },
    "policy": {
        "name": "grid-density",
        "kind": "grid",
        "build": "0.1.0a1",
        "protocols": ["pilot.policy/v1"],
        "roles": ["placement"],
    },
    "permissions": {"network": "none"},
}
MANIFEST_DIGEST = digest(MANIFEST)

# A model-backed campaign. Phase A runs none; the example shows what has to be
# pinned before one could.
ENDPOINT = "https://broker.example/v1/messages"
MANIFEST_MODEL: Record = {
    **MANIFEST,
    "campaign": "demo-02",
    "task": {**TASK, "campaign": "demo-02"},
    "policy": {
        "name": "example-generalist",
        "kind": "pi",
        "build": "0.1.0a1",
        "protocols": ["pilot.policy/v1"],
        "adapter": {"name": "example-adapter", "revision": "0.1.0a1"},
        "prompt": label("frozen prompt set"),
        "model": {
            "provider": "example-provider",
            "revision": "example-model-2027-01-01",
            "endpoint": ENDPOINT,
            "sampling": {"temperature": 0, "max_output_tokens": 2048, "top_p": None},
            "constrained_sampling": {"available": True, "requested": True},
        },
    },
    "permissions": {"network": "broker", "endpoints": [ENDPOINT]},
}

HELLO: Record = {
    "schema": "pilot.hello/v1",
    "campaign": CAMPAIGN,
    "manifest": MANIFEST_DIGEST,
    "protocols": ["pilot.policy/v1"],
    "roles": ["placement"],
    "limits": LIMITS,
}

READY: Record = {
    "schema": "pilot.ready/v1",
    "campaign": CAMPAIGN,
    "protocol": "pilot.policy/v1",
    "policy": {"name": "grid-density", "build": "0.1.0a1"},
}

OBSERVATION: Record = {
    "schema": "pilot.observation/v1",
    "campaign": CAMPAIGN,
    "request": "req-07",
    "role": "placement",
    "parent": PARENT,
    "metrics": [
        {
            "name": "setup_slack",
            "value": 0.0,
            "unit": "ns",
            "corner": CORNER,
            "mode": "func",
            "source": "obs-07/sta/setup",
        },
        {"name": "rudy_peak", "value": 0.92, "unit": "ratio", "source": "obs-07/rudy/peak"},
    ],
    "reports": ["obs-07/rudy/peak", "obs-07/sta/setup"],
    "legal_actions": {"kinds": ["variant", "read", "stop", "abstain"], "knobs": [DENSITY_KNOB]},
    "deadline": "2027-01-04T09:30:00Z",
    "remaining": {"turns": 20, "proposals": 4, "promotions": 2},
}

# The example reply from section 5 of the plan, member for member.
PROPOSAL: Record = {
    "schema": "pilot.proposal/v1",
    "campaign": CAMPAIGN,
    "request": "req-07",
    "idempotency_key": "req-07-a",
    "role": "placement",
    "parent": PARENT,
    "action": {"kind": "variant", "knob": "place.density", "value": 0.55},
    "evidence": ["obs-07/rudy/peak", "obs-07/sta/setup"],
    "hypothesis": "More whitespace may ease congestion near the bus.",
    "stop_if": "no_route_improvement",
    "max_trials": 1,
}


def _other_proposal(key: str, action: Record) -> Record:
    return {
        "schema": "pilot.proposal/v1",
        "campaign": CAMPAIGN,
        "request": "req-07",
        "idempotency_key": key,
        "role": "placement",
        "parent": PARENT,
        "action": action,
    }


PROPOSAL_READ = _other_proposal("req-07-b", {"kind": "read", "target": "obs-07/sta/setup"})
PROPOSAL_STOP = _other_proposal("req-07-c", {"kind": "stop", "reason": "goal_reached"})
PROPOSAL_ABSTAIN = _other_proposal(
    "req-07-d", {"kind": "abstain", "reason": "insufficient_evidence"}
)

CORRECTION: Record = {
    "schema": "pilot.correction/v1",
    "campaign": CAMPAIGN,
    "request": "req-07",
    "rejection_class": "format",
    "code": "format.schema_violation",
    "pointer": "/action/value",
    "corrections_left": 0,
}

CLOSE: Record = {"schema": "pilot.close/v1", "campaign": CAMPAIGN, "reason": "completed"}

ODB = {"role": "odb", "digest": label("place.1 routed database"), "bytes": 1843200}
NETLIST = {"role": "netlist", "digest": label("place.1 netlist"), "bytes": 96211}
SPEF = {"role": "spef", "digest": label("place.1 parasitics"), "bytes": 410877}
GDS = {"role": "gds", "digest": label("place.1 layout"), "bytes": 2250344}

RESULT_IMPROVED: Record = {
    "schema": "pilot.result/v1",
    "campaign": CAMPAIGN,
    "origin": "proposal",
    "request": "req-07",
    "idempotency_key": "req-07-a",
    "attempt": "place.1",
    "outcome": "improved",
    "artifacts": [ODB],
    "measurements": [
        {"name": "setup_slack", "value": 0.5, "unit": "ns", "corner": CORNER, "mode": "func"}
    ],
    "revisions": {"policy": "0.1.0a1", "harness": "0.1.0a1"},
    "execution": {"status": "succeeded", "exit_code": 0},
    "costs": {
        "turns": 1,
        "proposals": 1,
        "promotions": 1,
        "trials": 1,
        "cpu_seconds": 812.5,
        "wall_seconds": 240.25,
    },
    "retry_of": None,
    "started": "2027-01-04T09:10:00Z",
    "finished": "2027-01-04T09:14:00.250Z",
}

NOT_DISPATCHED = {"status": "not_dispatched", "exit_code": None}

RESULT_REGRESSED: Record = {
    **RESULT_IMPROVED,
    "request": "req-09",
    "idempotency_key": "req-09-a",
    "attempt": "place.2",
    "outcome": "regressed",
    "rejection_class": "engineering",
    "rejection_code": "engineering.regression",
    "artifacts": [],
    "measurements": [
        {"name": "setup_slack", "value": -0.12, "unit": "ns", "corner": CORNER, "mode": "func"}
    ],
}

RESULT_REJECTED_FORMAT: Record = {
    "schema": "pilot.result/v1",
    "campaign": CAMPAIGN,
    "origin": "proposal",
    "request": "req-08",
    "attempt": "req-08.reply.0",
    "outcome": "rejected_format",
    "rejection_class": "format",
    "rejection_code": "format.not_json",
    "artifacts": [],
    "measurements": [],
    "revisions": {"policy": "0.1.0a1", "harness": "0.1.0a1"},
    "execution": NOT_DISPATCHED,
    "costs": {
        "turns": 1,
        "proposals": 0,
        "promotions": 0,
        "trials": 0,
        "cpu_seconds": 0,
        "wall_seconds": 0,
    },
    "retry_of": None,
    "started": "2027-01-04T09:15:00Z",
    "finished": "2027-01-04T09:15:01Z",
}

# No reply arrived, so there is no key to record. The turn is still charged.
RESULT_POLICY_TIMEOUT: Record = {
    **RESULT_REJECTED_FORMAT,
    "request": "req-10",
    "attempt": "req-10.reply.0",
    "outcome": "timed_out",
    "rejection_class": "infrastructure",
    "rejection_code": "infrastructure.policy_timeout",
    "started": "2027-01-04T09:16:00Z",
    "finished": "2027-01-04T09:16:30Z",
}

# The job ran past the step deadline and was cancelled. The worker reported
# the wall time it used and no CPU time: that is unknown, not zero.
RESULT_STEP_TIMEOUT: Record = {
    **RESULT_IMPROVED,
    "request": "req-11",
    "idempotency_key": "req-11-a",
    "attempt": "place.3",
    "outcome": "timed_out",
    "rejection_class": "infrastructure",
    "rejection_code": "infrastructure.step_timeout",
    "artifacts": [],
    "measurements": [],
    "execution": {"status": "timed_out", "exit_code": None},
    "costs": {
        "turns": 1,
        "proposals": 1,
        "promotions": 0,
        "trials": 1,
        "cpu_seconds": None,
        "wall_seconds": 1800,
    },
    "started": "2027-01-04T09:17:00Z",
    "finished": "2027-01-04T09:47:00Z",
}

# The proposal was accepted and its resources reserved, and the campaign was
# cancelled before the job started. Nothing ran, and the result still names
# the proposal it answers.
RESULT_WITHDRAWN: Record = {
    **RESULT_STEP_TIMEOUT,
    "request": "req-12",
    "idempotency_key": "req-12-a",
    "attempt": "place.4",
    "outcome": "cancelled",
    "execution": NOT_DISPATCHED,
    "costs": {
        "turns": 1,
        "proposals": 1,
        "promotions": 0,
        "trials": 0,
        "cpu_seconds": 0,
        "wall_seconds": 0,
    },
    "started": "2027-01-04T09:48:00Z",
    "finished": "2027-01-04T09:48:01Z",
}
del RESULT_WITHDRAWN["rejection_class"], RESULT_WITHDRAWN["rejection_code"]

# A read was accepted and the worker could not deliver the file. No job is
# involved; the proposal was read, so its key is recorded.
RESULT_READ_UNDELIVERED: Record = {
    **RESULT_POLICY_TIMEOUT,
    "request": "req-13",
    "idempotency_key": "req-13-a",
    "attempt": "req-13.reply.0",
    "outcome": "infrastructure_error",
    "rejection_code": "infrastructure.tool_error",
    "started": "2027-01-04T09:49:00Z",
    "finished": "2027-01-04T09:49:02Z",
}

# The policy went away before it answered. Like a reply that timed out, there
# is no proposal and no key, and the code is what says so.
RESULT_POLICY_LOST: Record = {
    **RESULT_POLICY_TIMEOUT,
    "request": "req-14",
    "attempt": "req-14.reply.0",
    "outcome": "infrastructure_error",
    "rejection_code": "infrastructure.policy_lost",
    "started": "2027-01-04T09:50:00Z",
    "finished": "2027-01-04T09:50:05Z",
}


def _check(name: str, required: bool, level: str | None, status: str, requested: str) -> Record:
    return {
        "name": name,
        "required": required,
        "requested": requested,
        "achieved": level,
        "status": status,
        "evidence": [label(f"{name} report")] if level else [],
    }


def _checks(level: str, requested: str = "L1", **override: tuple[str | None, str]) -> list[Record]:
    out = []
    for check in TASK["checks"]:
        name = check["name"]
        achieved, status = override.get(name.replace(".", "_"), (level, "pass"))
        asked = requested if check["required"] else "L0"
        out.append(_check(name, check["required"], achieved, status, asked))
    return out


def _term(baseline: float, candidate: float, unit: str) -> Record:
    return {
        "baseline": baseline,
        "candidate": candidate,
        "unit": unit,
        "log_ratio": math.log(baseline) - math.log(candidate),
    }


def _score() -> Record:
    """The 10 ns example from section 15: 0.50 ns of slack against none."""
    terms = {
        "energy": _term(1.25, 1.25, "pJ"),
        "performance": _term(10.0, 9.5, "ns"),
        "area": _term(1500.0, 1500.0, "um^2"),
    }
    log_gain = sum(term["log_ratio"] for term in terms.values()) / 3
    return {**terms, "log_gain": log_gain, "gain": math.exp(log_gain)}


def _verdict(name: str, scope: str, checks: list[Record], **rest: Any) -> Record:
    return {
        "schema": "pilot.verdict/v1",
        "campaign": CAMPAIGN,
        "verdict": name,
        "manifest": MANIFEST_DIGEST,
        "candidate": {
            "run": "run-1",
            "graph": "g-43",
            "attempt": "place.1",
            "artifacts": [NETLIST, SPEF, GDS],
        },
        "evaluator": {"name": "pilot-grader", "revision": "0.1.0a1"},
        "scope": scope,
        "checks": checks,
        "exclusions": [],
        "graded": "2027-01-04T09:20:00Z",
        **rest,
    }


VERDICT_RANKED = _verdict(
    "v-0001", "development", _checks("L1"), level="L1", eligible=True, score=_score()
)
VERDICT_SCREENING = _verdict(
    "v-0002", "development", _checks("L0", requested="L0"), level="L0", eligible=True, score=None
)
VERDICT_FAILED = _verdict(
    "v-0003",
    "final",
    _checks("L1", sta_setup=("L1", "fail")),
    level="L1",
    eligible=False,
    score=None,
)
VERDICT_EXCLUDED = _verdict(
    "v-0004",
    "development",
    _checks("L1", lvs=(None, "excluded")),
    level=None,
    eligible=False,
    score=None,
    exclusions=[{"check": "lvs", "reason": "No LVS view exists for the macro in this fixture."}],
)


CONTRACTS = contract_identity()


def _event(sequence: int, kind: str, prev: str, **rest: Any) -> Record:
    return seal(
        {
            "schema": "pilot.ledger-event/v1",
            "campaign": CAMPAIGN,
            "manifest": MANIFEST_DIGEST,
            "sequence": sequence,
            "event": f"ev-{sequence:04d}",
            "kind": kind,
            "at": f"2027-01-04T09:{sequence:02d}:00Z",
            "prev": prev,
            **rest,
        }
    )


EVENT_0 = _event(0, "campaign_frozen", GENESIS, payload={"seed": 1, "contracts": CONTRACTS})
EVENT_1 = _event(
    1,
    "reservation",
    EVENT_0["digest"],
    attempt="place.1",
    parent_attempt="place.0",
    idempotency_key="req-07-a",
    reservation={"proposals": 1, "promotions": 1, "trials": 1},
    payload={
        "purpose": "variant",
        "lease": "lease-place.1",
        "spec": label("job specification of place.1"),
        "config": {"place.density": 0.55},
        "seed": 1,
        "proposal": digest(PROPOSAL),
    },
)
EVENT_2 = _event(
    2,
    "completion",
    EVENT_1["digest"],
    attempt="place.1",
    charge={"promotions": 1, "trials": 1, "cpu_seconds": 812.5, "wall_seconds": 240.25},
    payload={"status": "succeeded", "job": "job-0001", "report": label("job report of place.1")},
)


def _report(check: Record) -> Record:
    """Bundle entry for the synthetic report a check of the ranked verdict cites."""
    (item,) = check["evidence"]
    return {
        "role": "report",
        "digest": item,
        "bytes": 2048,
        "path": f"reports/{check['name'].replace('.', '-')}.rpt",
    }


def _bundle() -> Record:
    index: Record = {
        "schema": "pilot.bundle/v1",
        "campaign": CAMPAIGN,
        "created": "2027-01-04T10:00:00Z",
        "scope": "candidate",
        "contracts": CONTRACTS,
        "manifest": {"path": "manifest.json", "digest": MANIFEST_DIGEST},
        "ledger": {
            "path": "ledger.ndjson",
            "interval": "full",
            "first_sequence": 0,
            "last_sequence": 2,
            "count": 3,
            "start_prev": GENESIS,
            "head": EVENT_2["digest"],
        },
        "candidate": {"attempt": "place.1", "lineage": [1, 2]},
        "verdicts": [{"path": "verdicts/v-0001.json", "digest": digest(VERDICT_RANKED)}],
        "artifacts": [
            {**NETLIST, "path": "artifacts/place.1.v"},
            {**SPEF, "path": "artifacts/place.1.spef"},
            {**GDS, "path": "artifacts/place.1.gds"},
            *[_report(check) for check in VERDICT_RANKED["checks"]],
            {
                "role": "grading_sdc",
                "digest": label("grading SDC"),
                "bytes": 2048,
                "withheld": {"reason": "private"},
            },
        ],
    }
    index["inventory"] = inventory_digest(index)
    return index


BUNDLE = _bundle()


def _review(bundle: Record, recorded: str, **rest: Any) -> Record:
    return {
        "schema": "pilot.review-record/v1",
        "campaign": CAMPAIGN,
        "manifest": bundle["manifest"]["digest"],
        "ledger": {
            key: value for key, value in bundle["ledger"].items() if key not in {"path", "interval"}
        },
        "inventory": bundle["inventory"],
        **rest,
        "recorded": recorded,
    }


REVIEW_RECORD = _review(BUNDLE, "2027-01-04T10:05:00Z")


# A restricted export of the same bundle. The layout is withheld and one
# manifest field is replaced, so the manifest it ships has another digest.
# Order matters: both indexes are final first, then the redaction record names
# their inventories, then the review record of the export cites the redaction.
def _restricted() -> Record:
    manifest = copy.deepcopy(MANIFEST)
    manifest["task"]["constraints"]["grading_reference"] = "ref-redacted-01"
    index = copy.deepcopy(BUNDLE)
    index["created"] = "2027-01-05T10:00:00Z"
    index["manifest"]["digest"] = digest(manifest)
    for entry in index["artifacts"]:
        if entry["digest"] == GDS["digest"]:
            del entry["path"]
            entry["withheld"] = {"reason": "private"}
    index["inventory"] = inventory_digest(index)
    return index


BUNDLE_RESTRICTED = _restricted()

REDACTION: Record = {
    "schema": "pilot.redaction/v1",
    "campaign": CAMPAIGN,
    "original_inventory": BUNDLE["inventory"],
    "redacted_inventory": BUNDLE_RESTRICTED["inventory"],
    "entries": [
        {"target": "artifact", "digest": GDS["digest"], "reason": "private"},
        {
            "target": "field",
            "record": "manifest.json",
            "pointer": "/task/constraints/grading_reference",
            "replacement": "ref-redacted-01",
            "reason": "private",
        },
    ],
}

OBSERVATION_AFTER_READ: Record = {
    **OBSERVATION,
    "request": "req-08",
    "last": {"request": "req-07", "attempt": "req-07.reply.0", "outcome": "read"},
    "read": {
        "target": "obs-07/rudy/peak",
        "content": "peak 0.92 at (14, 9); 3 bins above 0.85",
        "truncated": False,
    },
    "remaining": {"turns": 19, "proposals": 4, "promotions": 2},
}

RESULT_BASELINE: Record = {
    "schema": "pilot.result/v1",
    "campaign": CAMPAIGN,
    "origin": "baseline",
    "attempt": "place.0",
    "outcome": "baseline",
    "artifacts": [],
    "measurements": [
        {"name": "setup_slack", "value": 0.0, "unit": "ns", "corner": CORNER, "mode": "func"}
    ],
    "revisions": {"policy": "0.1.0a1", "harness": "0.1.0a1"},
    "execution": {"status": "succeeded", "exit_code": 0},
    "costs": {
        "turns": 0,
        "proposals": 0,
        "promotions": 0,
        "trials": 1,
        "cpu_seconds": 800.0,
        "wall_seconds": 236.5,
    },
    "retry_of": None,
    "started": "2027-01-04T09:02:00Z",
    "finished": "2027-01-04T09:06:00Z",
}

REVIEW_RECORD_RESTRICTED = _review(
    BUNDLE_RESTRICTED, "2027-01-05T10:05:00Z", redaction=digest(REDACTION)
)

# What follows a locked nomination: its independent grade, then the exports.
# The three events continue the chain of the first three. The example ledger
# is a chain, not a whole episode: it has no nomination, which only a replay
# of a ledger would miss, and no single event can show.
_EFFECTIVE_PERIOD, _CELL_AREA = MANIFEST["measurement"]["objective"]["costs"]


def _interval(bundle: Record) -> Record:
    """The interval of events a bundle carries, as its review record states it."""
    return {
        key: value for key, value in bundle["ledger"].items() if key not in {"path", "interval"}
    }


EVENT_FINAL_GRADE = _event(
    3,
    "final_grade",
    EVENT_2["digest"],
    attempt="place.1",
    payload={
        "verdict": digest(VERDICT_RANKED),
        "scope": "development",
        "level": "L1",
        "eligible": True,
        "costs": [
            {**_EFFECTIVE_PERIOD, "baseline": 10.0, "candidate": 9.5},
            {**_CELL_AREA, "baseline": 1500.0, "candidate": 1500.0},
        ],
    },
)
EVENT_EXPORT = _event(
    4,
    "export",
    EVENT_FINAL_GRADE["digest"],
    payload={
        "scope": "candidate",
        "inventory": BUNDLE["inventory"],
        "ledger": _interval(BUNDLE),
        "restricted": False,
    },
)
EVENT_EXPORT_RESTRICTED = _event(
    5,
    "export",
    EVENT_EXPORT["digest"],
    payload={
        "scope": "candidate",
        "inventory": BUNDLE_RESTRICTED["inventory"],
        "ledger": _interval(BUNDLE_RESTRICTED),
        "restricted": True,
        "redaction": digest(REDACTION),
    },
)

# A reply produced by a model states its tokens and whether constrained sampling was in
# effect. Here that could not be confirmed, which is said, not left out.
RESULT_MODEL_BACKED = copy.deepcopy(RESULT_IMPROVED)
RESULT_MODEL_BACKED["revisions"]["model"] = "example-model-2027-01"
RESULT_MODEL_BACKED["costs"].update(tokens_in=1840, tokens_out=212)
RESULT_MODEL_BACKED["sampling"] = {"constrained": None, "settings": {"temperature": 0}}

# A job report, and the calibration report built from eighteen of them.


def _job_report(
    index: int, period: float, area: float, passed: bool = True, run: str | None = None
) -> Record:
    return {
        "schema": "pilot.job-report/v1",
        "run": run or f"run-{index}",
        "graph": "signoff.0",
        "promoted": True,
        "checks": [
            {"name": check["name"], "status": "pass" if passed else "fail"}
            for check in TASK["checks"]
        ],
        "measurements": [
            {"name": "effective_period", "value": period, "unit": "ns", "corner": CORNER,
             "mode": "func"},
            {"name": "setup_slack", "value": 10.0 - period, "unit": "ns", "corner": CORNER,
             "mode": "func"},
            {"name": "cell_area", "value": area, "unit": "um^2"},
        ],
        "artifacts": [
            {"role": "netlist", "digest": label(f"netlist of calibration run {index}"),
             "bytes": 37374}
        ],
        "reports": [f"cal.{index}/flow/summary"],
    }  # fmt: skip


JOB_REPORT = _job_report(0, 6.146, 1690.37)

# Same-seed repeats agree exactly in one profile and not in the other; seeds differ in both.
_NOISE = {
    4: {"repeat": [0.0, 0.0, 0.0, 0.0, 0.0], "seed": [0.012, -0.008, 0.02, 0.004]},
    2: {"repeat": [0.0, 0.002, 0.0, -0.001, 0.0], "seed": [0.01, -0.006, 0.018, 0.002]},
}


def _calibration_runs(threads: int) -> list[Record]:
    offsets = _NOISE[threads]["repeat"] + _NOISE[threads]["seed"]
    order = schedule(1, [2, 3, 4, 5], 5)
    return [
        {
            "index": index,
            "seed": seed,
            "applied_seed": seed,
            "repeat": repeat,
            "job": f"job-cal-t{threads}-s{seed}-r{repeat}",
            "state": "succeeded",
            "code": None,
            "run": f"run-t{threads}-{index}",
            "threads": threads,
            "wall_seconds": 49.0 + index,
            "report": _job_report(
                index,
                round(6.146 + offsets[index], 3),
                1690.37 + index % 2,
                run=f"run-t{threads}-{index}",
            ),
        }
        for index, (seed, repeat) in enumerate(order)
    ]


def _calibration(drop_last_in: int | None = None) -> Record:
    manifest = copy.deepcopy(MANIFEST)
    manifest["task"]["tolerance_report"] = None
    manifest["measurement"]["seeds"] = [1, 2, 3, 4, 5]
    profiles = []
    for threads in (4, 2):
        runs = _calibration_runs(threads)
        if threads == drop_last_in:
            runs[-1].update(state="failed", code="infrastructure.worker_lost", report=None)
        execution = {**EXECUTION, "recorded": "effective", "threads_per_trial": threads}
        execution["threads_per_tool"] = {"openroad": threads, "yosys": 1}
        profiles.append({"threads": threads, "execution": execution, "runs": runs})
    return summarize(
        manifest,
        plan_of(manifest, [4, 2], 5),
        profiles,
        "sim",
        {},
        "2027-01-04T08:00:00Z",
        "demo-01-noise",
    )


CALIBRATION = _calibration()
CALIBRATION_INCOMPLETE = _calibration(drop_last_in=2)

VALID: dict[str, Record] = {
    "job-report": JOB_REPORT,
    "calibration": CALIBRATION,
    "calibration-uncalibrated-profile": CALIBRATION_INCOMPLETE,
    "observation-after-read": OBSERVATION_AFTER_READ,
    "result-baseline": RESULT_BASELINE,
    "platform": PLATFORM,
    "execution-declared": EXECUTION,
    "execution-effective": {**EXECUTION, "recorded": "effective"},
    "task": TASK,
    "campaign": MANIFEST,
    "campaign-model-backed": MANIFEST_MODEL,
    "hello": HELLO,
    "ready": READY,
    "observation": OBSERVATION,
    "proposal-variant": PROPOSAL,
    "proposal-read": PROPOSAL_READ,
    "proposal-stop": PROPOSAL_STOP,
    "proposal-abstain": PROPOSAL_ABSTAIN,
    "correction": CORRECTION,
    "close": CLOSE,
    "result-improved": RESULT_IMPROVED,
    "result-model-backed": RESULT_MODEL_BACKED,
    "result-regressed": RESULT_REGRESSED,
    "result-rejected-format": RESULT_REJECTED_FORMAT,
    "result-policy-timeout": RESULT_POLICY_TIMEOUT,
    "result-step-timeout": RESULT_STEP_TIMEOUT,
    "result-withdrawn": RESULT_WITHDRAWN,
    "result-read-undelivered": RESULT_READ_UNDELIVERED,
    "result-policy-lost": RESULT_POLICY_LOST,
    "verdict-ranked-l1": VERDICT_RANKED,
    "verdict-screening-l0": VERDICT_SCREENING,
    "verdict-failed-check": VERDICT_FAILED,
    "verdict-excluded-scope": VERDICT_EXCLUDED,
    "ledger-event-0": EVENT_0,
    "ledger-event-1": EVENT_1,
    "ledger-event-2": EVENT_2,
    "ledger-event-final-grade": EVENT_FINAL_GRADE,
    "ledger-event-export": EVENT_EXPORT,
    "ledger-event-export-restricted": EVENT_EXPORT_RESTRICTED,
    "bundle": BUNDLE,
    "review-record": REVIEW_RECORD,
    "bundle-restricted": BUNDLE_RESTRICTED,
    "redaction": REDACTION,
    "review-record-restricted": REVIEW_RECORD_RESTRICTED,
}


# --------------------------------------------------------------------------
# Invalid records: one change each
# --------------------------------------------------------------------------


def put(path: str, value: Any) -> Callable[[Record], None]:
    """Set the member at a slash-separated path."""

    def change(record: Record) -> None:
        *parents, last = path.split("/")
        target: Any = record
        for part in parents:
            target = target[int(part)] if isinstance(target, list) else target[part]
        if isinstance(target, list):
            target[int(last)] = value
        else:
            target[last] = value

    return change


def drop(path: str) -> Callable[[Record], None]:
    """Remove the member at a slash-separated path."""

    def change(record: Record) -> None:
        *parents, last = path.split("/")
        target: Any = record
        for part in parents:
            target = target[int(part)] if isinstance(target, list) else target[part]
        del target[last]

    return change


def both(*changes: Callable[[Record], None]) -> Callable[[Record], None]:
    def change(record: Record) -> None:
        for one in changes:
            one(record)

    return change


def resealed(change: Callable[[Record], None]) -> Callable[[Record], None]:
    """Apply a change to a bundle index, then recompute its inventory."""

    def apply(record: Record) -> None:
        change(record)
        record["inventory"] = inventory_digest(record)

    return apply


def sealed_again(change: Callable[[Record], None]) -> Callable[[Record], None]:
    """Apply a change to a ledger event, then recompute its digest."""

    def apply(record: Record) -> None:
        change(record)
        record["digest"] = seal(record)["digest"]

    return apply


# name: (base example, change, stage, code, pointer)
Case = tuple[str, Callable[[Record], None], str, str, str]


def _repeat(path: str) -> Callable[[Record], None]:
    """State the first entry of a list a second time."""

    def change(record: Record) -> None:
        record[path].append(copy.deepcopy(record[path][0]))

    return change


def _repeat_in(path: str) -> Callable[[Record], None]:
    """State the first entry of a nested list a second time."""

    def change(record: Record) -> None:
        node: Any = record
        for part in path.split("/"):
            node = node[part]
        node.append(copy.deepcopy(node[0]))

    return change


def _at(path: str, value: Any) -> Callable[[Record], None]:
    """Set a member reached through names and list indexes, as in ``a/0/b``."""

    def change(record: Record) -> None:
        node: Any = record
        *parents, last = path.split("/")
        for part in parents:
            node = node[int(part)] if isinstance(node, list) else node[part]
        if isinstance(node, list):
            node[int(last)] = value
        else:
            node[last] = value

    return change


INVALID: dict[str, Case] = {
    # A job report.
    "job-report-without-contract": (
        "job-report",
        drop("schema"),
        "schema",
        "format.unknown_schema",
        "/schema",
    ),
    "job-report-unknown-status": (
        "job-report",
        _at("checks/0/status", "skipped"),
        "schema",
        "enum",
        "/checks/0/status",
    ),
    "job-report-measurement-without-unit": (
        "job-report",
        _at("measurements/0", {"name": "cell_area", "value": 1.0}),
        "schema",
        "required",
        "/measurements/0",
    ),
    "job-report-artifact-without-digest": (
        "job-report",
        _at("artifacts/0", {"role": "gds", "bytes": 1}),
        "schema",
        "required",
        "/artifacts/0",
    ),
    "job-report-extra-member": (
        "job-report",
        put("verdict", "good"),
        "schema",
        "additionalProperties",
        "",
    ),
    "job-report-check-stated-twice": (
        "job-report",
        _repeat("checks"),
        "semantic",
        "semantic.duplicate_check",
        "/checks/6",
    ),
    "job-report-measurement-stated-twice": (
        "job-report",
        _repeat("measurements"),
        "semantic",
        "semantic.duplicate_measurement",
        "/measurements/3",
    ),
    # A calibration report.
    "calibration-without-profiles": (
        "calibration",
        put("profiles", []),
        "schema",
        "minItems",
        "/profiles",
    ),
    "calibration-negative-range": (
        "calibration",
        _at("profiles/0/log_gain/seed_range", -0.1),
        "schema",
        "minimum",
        "/profiles/0/log_gain/seed_range",
    ),
    "calibration-declared-environment": (
        "calibration",
        _at("profiles/0/execution/recorded", "declared"),
        "semantic",
        "semantic.declared_environment",
        "/profiles/0/execution",
    ),
    "calibration-profile-at-other-threads": (
        "calibration",
        _at("profiles/1/execution/threads_per_trial", 4),
        "semantic",
        "semantic.thread_mismatch",
        "/profiles/1/execution",
    ),
    "calibration-run-at-other-threads": (
        "calibration",
        _at("profiles/0/runs/3/threads", 8),
        "semantic",
        "semantic.thread_mismatch",
        "/profiles/0/runs/3/threads",
    ),
    "calibration-tolerance-below-the-ranges": (
        "calibration",
        both(_at("profiles/0/log_gain/tolerance", 0.0), _at("gating/0/log_gain", 0.0)),
        "semantic",
        "semantic.tolerance_mismatch",
        "/profiles/0/log_gain/tolerance",
    ),
    "calibration-gating-not-the-profile": (
        "calibration",
        _at("gating/1/log_gain", 0.0),
        "semantic",
        "semantic.gating_mismatch",
        "/gating",
    ),
    "calibration-calibrated-with-a-failed-run": (
        "calibration-uncalibrated-profile",
        both(
            _at("profiles/1/log_gain/calibrated", True),
            _at("profiles/1/log_gain/repeat_range", 0.0),
            _at("profiles/1/log_gain/seed_range", 0.0),
        ),
        "semantic",
        "semantic.calibrated_without_runs",
        "/profiles/1/log_gain/calibrated",
    ),
    # A report is held to the runs it lists: its conclusions are derived again.
    "calibration-seed-range-not-the-samples": (
        "calibration",
        both(
            _at("profiles/0/log_gain/seed_range", 0.0),
            _at(
                "profiles/0/log_gain/tolerance",
                CALIBRATION["profiles"][0]["log_gain"]["resolution"],
            ),
            _at("gating/0/log_gain", CALIBRATION["profiles"][0]["log_gain"]["resolution"]),
        ),
        "semantic",
        "semantic.noise_mismatch",
        "/profiles/0/log_gain",
    ),
    "calibration-run-without-its-measurements": (
        "calibration",
        _at("profiles/0/runs/5/measurements", []),
        "semantic",
        "semantic.gain_mismatch",
        "/profiles/0/runs/5/log_gain",
    ),
    "calibration-gain-withheld": (
        "calibration",
        _at("profiles/0/runs/5/log_gain", None),
        "semantic",
        "semantic.gain_mismatch",
        "/profiles/0/runs/5/log_gain",
    ),
    "calibration-reference-names-another-run": (
        "calibration",
        _at("profiles/0/reference/run", "another-run"),
        "semantic",
        "semantic.reference_mismatch",
        "/profiles/0/reference/run",
    ),
    "calibration-one-job-counted-twice": (
        "calibration",
        _at("profiles/1/runs/0/job", CALIBRATION["profiles"][0]["runs"][0]["job"]),
        "semantic",
        "semantic.duplicate_run",
        "/profiles/1/runs/0/job",
    ),
    "calibration-run-at-another-seed": (
        "calibration",
        _at("profiles/0/runs/6/applied_seed", 1),
        "semantic",
        "semantic.seed_not_applied",
        "/profiles/0/runs/6/applied_seed",
    ),
    "calibration-between-profiles-not-the-references": (
        "calibration",
        _at("between_profiles/0/log_gain", 0.5),
        "semantic",
        "semantic.between_mismatch",
        "/between_profiles/0/log_gain",
    ),
    "calibration-without-scorer": (
        "calibration",
        _at("fixture/scorer", None),
        "schema",
        "type",
        "/fixture/scorer",
    ),
    "calibration-reference-not-the-first-run": (
        "calibration",
        _at("profiles/0/reference/index", 3),
        "semantic",
        "semantic.reference_mismatch",
        "/profiles/0/reference",
    ),
    "calibration-runs-out-of-schedule": (
        "calibration",
        _at("profiles/0/runs/5/seed", 9),
        "semantic",
        "semantic.schedule_mismatch",
        "/profiles/0/runs",
    ),
    "calibration-profiles-not-the-plan": (
        "calibration",
        _at("plan/threads", [2, 4]),
        "semantic",
        "semantic.profile_mismatch",
        "/profiles",
    ),
    # Schema: shape and vocabulary.
    "proposal-extra-member": (
        "proposal-variant",
        put("priority", "high"),
        "schema",
        "additionalProperties",
        "",
    ),
    "proposal-unknown-version": (
        "proposal-variant",
        put("schema", "pilot.proposal/v9"),
        "schema",
        "format.unknown_schema",
        "/schema",
    ),
    "proposal-missing-key": (
        "proposal-variant",
        drop("idempotency_key"),
        "schema",
        "required",
        "",
    ),
    "proposal-variant-without-cost": (
        "proposal-variant",
        drop("max_trials"),
        "schema",
        "required",
        "",
    ),
    "proposal-stop-with-cost": (
        "proposal-stop",
        put("max_trials", 1),
        "schema",
        "not",
        "",
    ),
    "proposal-unknown-action": (
        "proposal-variant",
        put("action", {"kind": "shell", "command": "make"}),
        "schema",
        "oneOf",
        "/action",
    ),
    "proposal-action-extra-member": (
        "proposal-variant",
        put("action/second_knob", "place.padding"),
        "schema",
        "additionalProperties",
        "/action",
    ),
    "observation-metric-without-unit": (
        "observation",
        drop("metrics/0/unit"),
        "schema",
        "required",
        "/metrics/0",
    ),
    "result-success-with-rejection": (
        "result-improved",
        put("rejection_class", "engineering"),
        "schema",
        "not",
        "",
    ),
    "result-rejection-without-class": (
        "result-rejected-format",
        both(drop("rejection_class"), drop("rejection_code")),
        "schema",
        "required",
        "",
    ),
    "result-rejection-wrong-class": (
        "result-rejected-format",
        put("rejection_class", "policy"),
        "schema",
        "const",
        "/rejection_class",
    ),
    "result-code-of-another-class": (
        "result-regressed",
        put("rejection_code", "policy.stale_parent"),
        "schema",
        "const",
        "/rejection_code",
    ),
    "result-regressed-with-check-code": (
        "result-regressed",
        put("rejection_code", "engineering.check_failed"),
        "schema",
        "const",
        "/rejection_code",
    ),
    "result-success-without-key": (
        "result-improved",
        drop("idempotency_key"),
        "schema",
        "required",
        "",
    ),
    "result-step-timeout-without-key": (
        "result-step-timeout",
        drop("idempotency_key"),
        "schema",
        "required",
        "",
    ),
    "result-withdrawn-without-key": (
        "result-withdrawn",
        drop("idempotency_key"),
        "schema",
        "required",
        "",
    ),
    "result-undelivered-read-without-key": (
        "result-read-undelivered",
        drop("idempotency_key"),
        "schema",
        "required",
        "",
    ),
    "result-unanswered-without-code": (
        "result-policy-timeout",
        drop("rejection_code"),
        "schema",
        "required",
        "",
    ),
    "result-model-without-sampling": (
        "result-model-backed",
        drop("sampling"),
        "schema",
        "required",
        "",
    ),
    "result-model-without-tokens": (
        "result-model-backed",
        drop("costs/tokens_out"),
        "schema",
        "required",
        "/costs",
    ),
    "result-empty-costs": (
        "result-rejected-format",
        put("costs", {}),
        "schema",
        "required",
        "/costs",
    ),
    "result-without-execution": (
        "result-improved",
        drop("execution"),
        "schema",
        "required",
        "",
    ),
    "result-rejected-with-job": (
        "result-rejected-format",
        put("execution", {"status": "succeeded", "exit_code": 0}),
        "schema",
        "const",
        "/execution/status",
    ),
    "result-success-with-failed-exit": (
        "result-improved",
        put("execution/exit_code", 2),
        "schema",
        "enum",
        "/execution/exit_code",
    ),
    "observation-empty-remaining": (
        "observation",
        put("remaining", {}),
        "schema",
        "required",
        "/remaining",
    ),
    "correction-code-of-another-class": (
        "correction",
        put("code", "policy.stale_parent"),
        "schema",
        "pattern",
        "/code",
    ),
    "correction-invalid-pointer-escape": (
        "correction",
        put("pointer", "/action/~2"),
        "schema",
        "pattern",
        "/pointer",
    ),
    "redaction-invalid-pointer-escape": (
        "redaction",
        put("entries/1/pointer", "/task/constraints/~grading"),
        "schema",
        "pattern",
        "/entries/1/pointer",
    ),
    "redaction-whole-record": (
        "redaction",
        put("entries/1/pointer", ""),
        "schema",
        "minLength",
        "/entries/1/pointer",
    ),
    "execution-without-interpreter": (
        "execution-declared",
        put("runtimes", {"tcl": "8.6"}),
        "schema",
        "required",
        "/runtimes",
    ),
    "campaign-empty-resolution": (
        "campaign",
        put("measurement/resolution", {}),
        "schema",
        "minProperties",
        "/measurement/resolution",
    ),
    "campaign-unknown-grading-scope": (
        "campaign",
        put("measurement/verification_scope", ["sealed"]),
        "schema",
        "enum",
        "/measurement/verification_scope/0",
    ),
    "campaign-model-without-sampling": (
        "campaign-model-backed",
        drop("policy/model/sampling"),
        "schema",
        "required",
        "/policy/model",
    ),
    "campaign-model-without-prompt": (
        "campaign-model-backed",
        drop("policy/prompt"),
        "schema",
        "dependentRequired",
        "/policy",
    ),
    "campaign-broker-without-endpoints": (
        "campaign-model-backed",
        drop("permissions/endpoints"),
        "schema",
        "required",
        "/permissions",
    ),
    "bundle-cites-its-redaction": (
        "bundle-restricted",
        resealed(put("redaction", label("redaction record"))),
        "schema",
        "additionalProperties",
        "",
    ),
    "bundle-without-contract-revision": (
        "bundle",
        resealed(drop("contracts")),
        "schema",
        "required",
        "",
    ),
    "execution-zero-threads": (
        "execution-declared",
        put("threads_per_trial", 0),
        "schema",
        "minimum",
        "/threads_per_trial",
    ),
    "task-malformed-digest": (
        "task",
        put("source/digest", "sha256:abc"),
        "schema",
        "pattern",
        "/source/digest",
    ),
    "task-path-escapes-root": (
        "task",
        put("allowed_edits/rtl_paths", ["../grader/grading.sdc"]),
        "schema",
        "pattern",
        "/allowed_edits/rtl_paths/0",
    ),
    "platform-knob-without-bounds": (
        "platform",
        drop("knobs/0/max"),
        "schema",
        "required",
        "/knobs/0",
    ),
    "correction-with-free-text": (
        "correction",
        put("message", "the hidden slack was -0.2 ns"),
        "schema",
        "additionalProperties",
        "",
    ),
    "bundle-artifact-included-and-withheld": (
        "bundle",
        put("artifacts/0/withheld", {"reason": "private"}),
        "schema",
        "oneOf",
        "/artifacts/0",
    ),
    "verdict-unknown-level": (
        "verdict-ranked-l1",
        put("checks/0/achieved", "L3"),
        "schema",
        "enum",
        "/checks/0/achieved",
    ),
    # Semantic: rules across members.
    "campaign-knob-not-in-platform": (
        "campaign",
        put("task/allowed_edits/knobs", ["place.density", "cts.skew_target"]),
        "semantic",
        "semantic.knob_not_in_platform",
        "/task/allowed_edits/knobs/1",
    ),
    "campaign-budget-order": (
        "campaign",
        put("task/budgets/max_proposals", 1),
        "semantic",
        "semantic.budget_order",
        "/task/budgets",
    ),
    "campaign-task-of-another-campaign": (
        "campaign",
        put("task/campaign", "demo-02"),
        "semantic",
        "semantic.campaign_mismatch",
        "/task/campaign",
    ),
    "campaign-effective-execution": (
        "campaign",
        put("execution/recorded", "effective"),
        "semantic",
        "semantic.execution_not_declared",
        "/execution/recorded",
    ),
    "campaign-impossible-date": (
        "campaign",
        put("created", "2027-02-30T09:00:00Z"),
        "semantic",
        "semantic.invalid_timestamp",
        "/created",
    ),
    "execution-unflagged-emulation": (
        "execution-declared",
        put("container_arch", "x86_64"),
        "semantic",
        "semantic.emulation_flag",
        "/emulated",
    ),
    "platform-inverted-bounds": (
        "platform",
        put("knobs/0/min", 0.95),
        "semantic",
        "semantic.knob_bounds",
        "/knobs/0",
    ),
    "result-self-retry": (
        "result-improved",
        put("retry_of", "place.1"),
        "semantic",
        "semantic.self_retry",
        "/retry_of",
    ),
    "result-policy-timeout-with-job": (
        "result-policy-timeout",
        # With a key, as a dispatched job must have: what is wrong is the job itself.
        both(
            put("execution", {"status": "timed_out", "exit_code": None}),
            put("idempotency_key", "req-10-a"),
        ),
        "semantic",
        "semantic.timeout_with_job",
        "/rejection_code",
    ),
    # A reply that gave no proposal caused no accepted work, whatever else it states.
    **{
        f"result-{kind}-charged-{name}": (
            f"result-{base}",
            put(f"costs/{name}", 1),
            "semantic",
            "semantic.no_proposal_charged",
            f"/costs/{name}",
        )
        for kind, base in (("unanswered", "policy-timeout"), ("unparsed", "rejected-format"))
        for name in ("proposals", "trials", "promotions")
    },
    "result-unanswered-as-a-retry": (
        "result-policy-timeout",
        put("retry_of", "place.1"),
        "semantic",
        "semantic.no_proposal_retry",
        "/retry_of",
    ),
    "result-unparsed-as-a-retry": (
        "result-rejected-format",
        put("retry_of", "place.1"),
        "semantic",
        "semantic.no_proposal_retry",
        "/retry_of",
    ),
    "result-policy-lost-with-job": (
        "result-policy-lost",
        # With a key, as a dispatched job must have: what is wrong is the job itself.
        both(
            put("execution", {"status": "failed", "exit_code": None}),
            put("idempotency_key", "req-14-a"),
        ),
        "semantic",
        "semantic.no_proposal_with_job",
        "/execution/status",
    ),
    "campaign-endpoint-not-approved": (
        "campaign-model-backed",
        put("permissions/endpoints", ["https://elsewhere.example/v1"]),
        "semantic",
        "semantic.endpoint_not_approved",
        "/policy/model/endpoint",
    ),
    "verdict-pass-without-evidence": (
        "verdict-ranked-l1",
        put("checks/0/evidence", []),
        "semantic",
        "semantic.pass_without_evidence",
        "/checks/0/evidence",
    ),
    "verdict-eligible-without-required-check": (
        "verdict-screening-l0",
        both(*[put(f"checks/{index}/required", False) for index in range(5)], put("level", None)),
        "semantic",
        "semantic.eligible_without_required_check",
        "/eligible",
    ),
    "verdict-gain-not-representable": (
        "verdict-ranked-l1",
        both(
            *[
                put(f"score/{name}", _term(9007199254740991.0, 5e-324, unit))
                for name, unit in (("energy", "pJ"), ("performance", "ns"), ("area", "um^2"))
            ],
            put("score/log_gain", math.log(9007199254740991.0) - math.log(5e-324)),
        ),
        "semantic",
        "semantic.score_out_of_range",
        "/score/gain",
    ),
    "result-finished-before-started": (
        "result-improved",
        put("finished", "2027-01-04T09:09:59Z"),
        "semantic",
        "semantic.time_order",
        "/finished",
    ),
    "verdict-eligible-with-failed-check": (
        "verdict-failed-check",
        put("eligible", True),
        "semantic",
        "semantic.eligible_with_open_check",
        "/eligible",
    ),
    "verdict-level-overstated": (
        "verdict-screening-l0",
        put("level", "L1"),
        "semantic",
        "semantic.level_mismatch",
        "/level",
    ),
    "verdict-ranked-at-l0": (
        "verdict-screening-l0",
        put("score", _score()),
        "semantic",
        "semantic.score_below_l1",
        "/score",
    ),
    "verdict-wrong-gain": (
        "verdict-ranked-l1",
        put("score/gain", 1.05),
        "semantic",
        "semantic.score_arithmetic",
        "/score/gain",
    ),
    "verdict-exclusion-not-declared": (
        "verdict-excluded-scope",
        put("exclusions", []),
        "semantic",
        "semantic.exclusion_missing",
        "/checks/4/status",
    ),
    "ledger-event-altered-payload": (
        "ledger-event-1",
        put("payload/proposal", label("another proposal")),
        "semantic",
        "semantic.digest_mismatch",
        "/digest",
    ),
    "ledger-event-reservation-without-lease": (
        "ledger-event-1",
        resealed(drop("payload/lease")),
        "schema",
        "required",
        "/payload",
    ),
    "ledger-event-completion-without-charge": (
        "ledger-event-2",
        resealed(drop("charge")),
        "schema",
        "required",
        "",
    ),
    "ledger-event-unknown-payload-member": (
        "ledger-event-0",
        resealed(put("payload/note", "free text")),
        "schema",
        "additionalProperties",
        "/payload",
    ),
    "platform-protected-knob": (
        "platform",
        put("knobs/0/name", "sdc.clock_period"),
        "semantic",
        "semantic.protected_knob",
        "/knobs/0/name",
    ),
    "observation-read-without-content": (
        "observation-after-read",
        drop("read/content"),
        "schema",
        "required",
        "/read",
    ),
    "result-baseline-with-rejection": (
        "result-baseline",
        put("rejection_class", "engineering"),
        "schema",
        "not",
        "",
    ),
    "campaign-objective-without-tolerance": (
        "campaign",
        drop("measurement/objective/tolerance"),
        "schema",
        "required",
        "/measurement/objective",
    ),
    "ledger-event-frozen-without-contracts": (
        "ledger-event-0",
        drop("payload/contracts"),
        "schema",
        "required",
        "/payload",
    ),
    "campaign-ranked-cost-without-resolution": (
        "campaign",
        drop("measurement/resolution/effective_period"),
        "semantic",
        "semantic.resolution_missing",
        "/measurement/objective/costs/0/metric",
    ),
    "campaign-cost-without-unit": (
        "campaign",
        drop("measurement/objective/costs/1/unit"),
        "schema",
        "required",
        "/measurement/objective/costs/1",
    ),
    "campaign-cost-at-unknown-corner": (
        "campaign",
        put("measurement/objective/costs/0/corner", "ss_100C_1v60"),
        "semantic",
        "semantic.unknown_condition",
        "/measurement/objective/costs/0/corner",
    ),
    "campaign-cost-name-too-long": (
        "campaign",
        # 119 characters: an identifier, but 'objective.' before it is not one any more.
        both(
            put("measurement/objective/costs/1/metric", "m" * 119),
            put("measurement/resolution/" + "m" * 119, 0.01),
        ),
        "semantic",
        "semantic.cost_name_too_long",
        "/measurement/objective/costs/1/metric",
    ),
    "campaign-cost-named-twice": (
        "campaign",
        put(
            "measurement/objective/costs",
            [{"metric": "cell_area", "unit": "um^2"}, {"metric": "cell_area", "unit": "mm^2"}],
        ),
        "semantic",
        "semantic.duplicate_cost",
        "/measurement/objective/costs/1",
    ),
    "result-without-origin": (
        "result-improved",
        drop("origin"),
        "schema",
        "required",
        "",
    ),
    "result-failed-check-without-request": (
        "result-regressed",
        drop("request"),
        "schema",
        "required",
        "",
    ),
    "result-baseline-origin-with-key": (
        "result-improved",
        put("origin", "baseline"),
        "schema",
        "not",
        "",
    ),
    "ledger-event-success-without-report": (
        "ledger-event-2",
        drop("payload/report"),
        "schema",
        "required",
        "/payload",
    ),
    "result-baseline-with-failed-job": (
        "result-baseline",
        put("execution", {"status": "failed", "exit_code": 1}),
        "schema",
        "const",
        "/execution/status",
    ),
    "result-improved-without-request": (
        "result-improved",
        drop("request"),
        "schema",
        "required",
        "",
    ),
    "result-baseline-answering-a-request": (
        "result-baseline",
        put("request", "req-01"),
        "schema",
        "not",
        "",
    ),
    "ledger-event-final-grade-without-attempt": (
        "ledger-event-final-grade",
        drop("attempt"),
        "schema",
        "required",
        "",
    ),
    "ledger-event-final-grade-without-scope": (
        "ledger-event-final-grade",
        drop("payload/scope"),
        "schema",
        "required",
        "/payload",
    ),
    "ledger-event-final-grade-eligible-without-level": (
        "ledger-event-final-grade",
        put("payload/level", None),
        "schema",
        "enum",
        "/payload/level",
    ),
    "ledger-event-final-grade-cost-not-positive": (
        "ledger-event-final-grade",
        put("payload/costs/1/candidate", 0),
        "schema",
        "exclusiveMinimum",
        "/payload/costs/1/candidate",
    ),
    "ledger-event-final-grade-cost-twice": (
        "ledger-event-final-grade",
        sealed_again(_repeat_in("payload/costs")),
        "semantic",
        "semantic.duplicate_cost",
        "/payload/costs/2",
    ),
    "ledger-event-export-restricted-without-redaction": (
        "ledger-event-export-restricted",
        drop("payload/redaction"),
        "schema",
        "required",
        "/payload",
    ),
    "ledger-event-export-redaction-of-a-full-export": (
        "ledger-event-export",
        put("payload/redaction", label("a redaction record")),
        "schema",
        "not",
        "/payload",
    ),
    "ledger-event-export-of-later-events": (
        "ledger-event-export",
        sealed_again(both(put("payload/ledger/last_sequence", 4), put("payload/ledger/count", 5))),
        "semantic",
        "semantic.export_interval",
        "/payload/ledger/last_sequence",
    ),
    "ledger-event-export-miscounted": (
        "ledger-event-export",
        sealed_again(put("payload/ledger/count", 2)),
        "semantic",
        "semantic.ledger_count",
        "/payload/ledger/count",
    ),
    "ledger-event-first-without-genesis": (
        "ledger-event-1",
        put("sequence", 0),
        "semantic",
        "semantic.genesis_prev",
        "/prev",
    ),
    "bundle-altered-after-export": (
        "bundle",
        put("artifacts/0/bytes", 1),
        "semantic",
        "semantic.inventory_mismatch",
        "/inventory",
    ),
    "bundle-lineage-outside-interval": (
        "bundle",
        resealed(put("candidate/lineage", [1, 7])),
        "semantic",
        "semantic.lineage_out_of_bounds",
        "/candidate/lineage/1",
    ),
    "bundle-segment-called-full": (
        "bundle",
        resealed(both(put("ledger/first_sequence", 1), put("ledger/count", 2))),
        "semantic",
        "semantic.interval_not_full",
        "/ledger/interval",
    ),
    "review-record-wrong-count": (
        "review-record",
        put("ledger/count", 2),
        "semantic",
        "semantic.ledger_count",
        "/ledger/count",
    ),
    "redaction-unchanged-inventory": (
        "redaction",
        put("redacted_inventory", BUNDLE["inventory"]),
        "semantic",
        "semantic.redaction_unchanged",
        "/redacted_inventory",
    ),
}

# Parse: text that is refused before any schema is consulted.
_PROPOSAL_TEXT = json.dumps(PROPOSAL, indent=2)
INVALID_TEXT: dict[str, tuple[str, str]] = {
    "parse-duplicate-key": (
        _PROPOSAL_TEXT.replace('"max_trials": 1', '"max_trials": 1,\n  "max_trials": 64'),
        "format.duplicate_key",
    ),
    "parse-not-a-number": (
        _PROPOSAL_TEXT.replace('"value": 0.55', '"value": NaN'),
        "format.non_finite_number",
    ),
    "parse-integer-out-of-range": (
        _PROPOSAL_TEXT.replace('"max_trials": 1', '"max_trials": 9007199254740993'),
        "format.integer_out_of_range",
    ),
    "parse-integer-too-long-to-convert": (
        _PROPOSAL_TEXT.replace('"max_trials": 1', '"max_trials": ' + "9" * 4301),
        "format.integer_out_of_range",
    ),
    "parse-truncated": (_PROPOSAL_TEXT[: len(_PROPOSAL_TEXT) // 2], "format.not_json"),
    "parse-not-an-object": ('["pilot.proposal/v1"]\n', "format.not_object"),
}


# --------------------------------------------------------------------------
# Output
# --------------------------------------------------------------------------


def _dump(record: Any) -> str:
    return json.dumps(record, indent=2, ensure_ascii=False) + "\n"


def render() -> dict[str, str]:
    """Relative path -> file content for every generated example."""
    files = {f"valid/{name}.json": _dump(record) for name, record in VALID.items()}
    expected: dict[str, dict[str, str]] = {}
    for name, (base, change, stage, code, where) in INVALID.items():
        record = copy.deepcopy(VALID[base])
        change(record)
        files[f"invalid/{name}.json"] = _dump(record)
        expected[f"{name}.json"] = {"base": base, "stage": stage, "code": code, "pointer": where}
    for name, (text, code) in INVALID_TEXT.items():
        files[f"invalid/{name}.json"] = text if text.endswith("\n") else text + "\n"
        stage = "schema" if code == "format.not_object" else "parse"
        expected[f"{name}.json"] = {
            "base": "proposal-variant",
            "stage": stage,
            "code": code,
            "pointer": "",
        }
    files["invalid/expected.json"] = _dump(dict(sorted(expected.items())))
    return files


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--check", action="store_true", help="fail if the files are out of date")
    args = parser.parse_args()
    files = render()
    stale = [
        path
        for path, content in files.items()
        if not (HERE / path).is_file() or (HERE / path).read_text(encoding="utf-8") != content
    ]
    known = {str(p.relative_to(HERE)) for p in HERE.glob("*/*.json")}
    extra = sorted(known - set(files))
    if args.check:
        for path in stale:
            print(f"out of date: {path}", file=sys.stderr)
        for path in extra:
            print(f"not generated: {path}", file=sys.stderr)
        return 1 if stale or extra else 0
    for path, content in files.items():
        (HERE / path).parent.mkdir(parents=True, exist_ok=True)
        (HERE / path).write_text(content, encoding="utf-8")
    for path in extra:
        (HERE / path).unlink()
    print(f"wrote {len(files)} files, removed {len(extra)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
