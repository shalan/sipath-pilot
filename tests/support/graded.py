# SPDX-License-Identifier: Apache-2.0
"""A nomination with its final grade, for the tests of what follows one.

No grader exists yet. Until it does, a test writes what the grader will: a
verdict in the campaign's store and the ``final_grade`` event that cites it.
"""

from __future__ import annotations

import copy
from typing import Any

from conftest import load_valid
from pilot.canonical import digest
from pilot.controller.state import replay
from pilot.controller.store import CampaignStore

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
) -> str:
    """Write the verdict and the final grade of the nomination. Returns the verdict's digest."""
    verdict = screening_verdict(store, scope, evidence)
    name = store.put_record(verdict)
    payload = grade(
        scope, verdict=name, level=verdict["level"], eligible=verdict["eligible"], costs=[]
    )
    store.append("final_grade", at, payload, attempt=verdict["candidate"]["attempt"])
    return name
