# SPDX-License-Identifier: Apache-2.0
"""Whether a well-formed proposal is allowed (plan sections 5 and 14, G4).

``pilot.contracts.protocol.classify_reply`` decides whether a reply is a
proposal at all. This module decides whether that proposal may act, against
the observation it answers and the budget. It runs before any reservation, so
a refused proposal never reaches a worker.

The checks run in a fixed order and stop at the first that fails, which is
the boundary an attempt is classified at.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from pilot.contracts.semantic import is_protected
from pilot.controller.budget import Budget

VARIANT_RESERVATION = {"proposals": 1, "promotions": 1, "trials": 1}
"""What one accepted variant holds until its job ends."""


@dataclass(frozen=True)
class Refusal:
    code: str
    pointer: str


def check_proposal(
    proposal: Mapping[str, Any],
    proposal_digest: str,
    observation: Mapping[str, Any],
    operations: Mapping[str, Mapping[str, Any]],
    budget: Budget,
    keys: Mapping[str, str] | None = None,
) -> Refusal | None:
    """The first reason to refuse ``proposal``, or None if it may proceed.

    ``operations`` holds every accepted action by its key, whatever its
    kind. ``keys`` holds the digest of the first proposal received under
    each key, accepted or not. A key names one proposal for the whole
    episode: a different proposal under a known key is refused, including a
    changed answer to a correction and a key first used by a read, a stop or
    an abstention.
    """
    if proposal["campaign"] != observation["campaign"]:
        return Refusal("policy.unknown_request", "/campaign")
    key = proposal["idempotency_key"]
    known = operations.get(key)
    first = (keys or {}).get(key)
    if (known is not None and known["proposal"] != proposal_digest) or (
        first is not None and first != proposal_digest
    ):
        return Refusal("policy.key_reuse_conflict", "/idempotency_key")
    if proposal["request"] != observation["request"]:
        return Refusal("policy.unknown_request", "/request")
    if proposal["role"] != observation["role"]:
        return Refusal("policy.role_mismatch", "/role")
    if proposal["parent"] != observation["parent"]:
        return Refusal("policy.stale_parent", "/parent")
    action = proposal["action"]
    legal = observation["legal_actions"]
    kind = action["kind"]
    if kind == "variant" and is_protected(action["knob"]):
        return Refusal("policy.constraint_change", "/action/knob")
    if kind not in legal["kinds"]:
        return Refusal("policy.action_not_legal", "/action/kind")
    citable = set(observation["reports"])
    citable.update(m["source"] for m in observation["metrics"] if "source" in m)
    if kind == "read":
        if action["target"] not in observation["reports"]:
            return Refusal("policy.path_not_allowed", "/action/target")
        return None
    if kind != "variant":
        return None
    knob = next((k for k in legal["knobs"] if k["name"] == action["knob"]), None)
    if knob is None:
        return Refusal("policy.knob_not_allowed", "/action/knob")
    if not value_allowed(knob, action["value"]):
        return Refusal("policy.value_out_of_bounds", "/action/value")
    for index, reference in enumerate(proposal["evidence"]):
        if reference not in citable:
            return Refusal("policy.path_not_allowed", f"/evidence/{index}")
    if budget.shortfall(VARIANT_RESERVATION) is not None:
        return Refusal("policy.budget_exceeded", "/action")
    return None


def _same_choice(value: Any, option: Any) -> bool:
    """Whether a proposed value is one option of a choice knob.

    Numbers are compared by value: 1 and 1.0 are one JSON number, and the
    canonical form a proposal is stored in does not keep the spelling. A
    decision must not depend on whether the proposal was just parsed or read
    back from the store. A boolean is never a number here, and a string only
    equals a string.
    """
    number = (int, float)
    if isinstance(value, bool) or isinstance(option, bool):
        return isinstance(value, bool) and isinstance(option, bool) and value == option
    if isinstance(value, number) and isinstance(option, number):
        return value == option
    return type(value) is type(option) and value == option


def value_allowed(knob: Mapping[str, Any], value: Any) -> bool:
    """Whether ``value`` has the knob's type and lies within its bounds."""
    kind = knob["type"]
    if kind == "boolean":
        return isinstance(value, bool)
    if isinstance(value, bool):
        return False
    if kind == "choice":
        return any(_same_choice(value, option) for option in knob["values"])
    if not isinstance(value, int | float):
        return False
    if kind == "integer" and float(value) != int(value):
        return False
    return knob["min"] <= value <= knob["max"]
