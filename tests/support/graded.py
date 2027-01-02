# SPDX-License-Identifier: Apache-2.0
"""A nomination with its final grade, for the tests of what follows one.

``grade_campaign`` grades a campaign with the grader. Where a test needs a
verdict the grader would not write, one that cites evidence of its own, the
verdict and the ``final_grade`` event are written here instead.
"""

from __future__ import annotations

import copy
from typing import Any

from conftest import load_valid
from pilot.canonical import canonical_bytes, digest, digest_bytes
from pilot.controller.state import replay
from pilot.controller.store import CampaignStore
from pilot.evaluation.grader import grade as grade_nomination
from pilot.evaluation.grader import recomputed

VERDICT = digest(load_valid("verdict-ranked-l1"))
COSTS = copy.deepcopy(load_valid("ledger-event-final-grade")["payload"]["costs"])
GRADED = "2027-01-04T12:00:00Z"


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


def screening_verdict(
    store: CampaignStore, scope: str = "development", evidence: tuple[str, ...] = ()
) -> dict[str, Any]:
    """An L0 verdict of the nominated attempt that cites its job report for every check.

    It covers the task's checks and carries no score, so it qualifies for
    screening against the campaign's manifest. ``evidence`` is cited by every
    check as well.
    """
    state = replay(store.events())
    nominated = state.nomination["attempt"]
    attempt = state.attempts[nominated]
    report = store.get_record(attempt.report)
    return {
        "schema": "pilot.verdict/v1",
        "campaign": store.campaign,
        "verdict": f"v-{scope}",
        "manifest": store.manifest_digest,
        "candidate": {
            "run": report["run"],
            "graph": report["graph"],
            "attempt": nominated,
            "artifacts": report["artifacts"],
        },
        "evaluator": {"name": "test-grader", "revision": "0"},
        "scope": scope,
        "checks": [
            {
                "name": check["name"],
                "required": check["required"],
                "requested": "L0",
                "achieved": "L0",
                "status": "pass",
                "evidence": [attempt.report, *evidence],
            }
            for check in store.manifest["task"]["checks"]
        ],
        "exclusions": [],
        "graded": GRADED,
        "level": "L0",
        "eligible": scope == "development",
        "score": None,
    }


def grade_campaign(
    store: CampaignStore,
    scope: str = "development",
    at: str = GRADED,
    evidence: tuple[str, ...] = (),
    artifact=None,
) -> str:
    """Record the final grade of the nomination. Returns the verdict's digest.

    ``artifact`` is where the grader finds the candidate's artifacts; without
    it none is at hand, as on the simulated worker. With ``evidence``, the
    stand-in verdict that cites it is written in the grader's place.
    """
    if not evidence:
        source = (lambda name: None) if artifact is None else artifact
        return grade_nomination(store, source, scope, at).payload["verdict"]
    verdict = screening_verdict(store, scope, evidence)
    name = store.put_record(verdict)
    state = replay(store.events())
    nominated = verdict["candidate"]["attempt"]
    costs = recomputed(
        store.manifest["measurement"]["objective"],
        store.get_record(state.attempts[state.baseline].report),
        store.get_record(state.attempts[nominated].report),
    )
    payload = grade(
        scope, verdict=name, level=verdict["level"], eligible=verdict["eligible"], costs=costs
    )
    store.append("final_grade", at, payload, attempt=nominated)
    return name


def simulated_artifacts(store: CampaignStore):
    """The artifacts of a campaign on the simulated worker, by digest.

    The simulation names a netlist in each report and keeps no file. This hands
    out the bytes it took the digest of, as a worker that kept them would.
    """
    held = {}
    for attempt in replay(store.events()).attempts.values():
        netlist = canonical_bytes(
            {"simulated": "netlist", "config": attempt.config, "seed": attempt.seed}
        )
        held[digest_bytes(netlist)] = netlist
    return held.get
