# SPDX-License-Identifier: Apache-2.0
"""The visible grade used during search (plan sections 4 A2, 6 and 15.2).

This compares a candidate with the incumbent from the reports a worker
returned. It is a level L0 grade: it recomputes a verdict from stored reports
and reruns nothing. The independent L1 regrade that the plan requires before
an incumbent update is the grader of PR A4; until then an incumbent in this
controller is a screening result and must not be ranked or published.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

LEVEL = "L0"


@dataclass(frozen=True)
class Grade:
    outcome: str
    log_gain: float | None
    failed_checks: tuple[str, ...]

    @property
    def improved(self) -> bool:
        return self.outcome == "improved"


def failed_checks(task: Mapping[str, Any], report: Mapping[str, Any]) -> tuple[str, ...]:
    """Required checks that did not pass. A check the report omits did not pass."""
    status = {check["name"]: check["status"] for check in report["checks"]}
    return tuple(
        check["name"]
        for check in task["checks"]
        if check["required"] and status.get(check["name"]) != "pass"
    )


def cost(report: Mapping[str, Any], name: str) -> float | None:
    """The one positive finite value reported for ``name``, or None."""
    values = [m["value"] for m in report["measurements"] if m["name"] == name]
    if len(values) != 1:
        return None
    value = values[0]
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return float(value) if math.isfinite(value) and value > 0 else None


def unmeasured(objective: Mapping[str, Any], report: Mapping[str, Any]) -> tuple[str, ...]:
    return tuple(name for name in objective["costs"] if cost(report, name) is None)


def qualifies(
    task: Mapping[str, Any], objective: Mapping[str, Any], report: Mapping[str, Any]
) -> tuple[str, ...]:
    """Everything that keeps a report from serving as a reference: empty if nothing does."""
    return failed_checks(task, report) + tuple(
        f"objective.{name}" for name in unmeasured(objective, report)
    )


def log_gain(
    objective: Mapping[str, Any], reference: Mapping[str, Any], candidate: Mapping[str, Any]
) -> float:
    """Mean of ln(reference cost / candidate cost) over the declared costs."""
    terms = []
    for name in objective["costs"]:
        before, after = cost(reference, name), cost(candidate, name)
        if before is None or after is None:
            raise ValueError(f"cost '{name}' is missing or not positive")
        terms.append(math.log(before / after))
    return sum(terms) / len(terms)


def visible_grade(
    task: Mapping[str, Any],
    objective: Mapping[str, Any],
    incumbent: Mapping[str, Any],
    candidate: Mapping[str, Any],
) -> Grade:
    """Grade ``candidate`` against the incumbent's report.

    A failed or missing required check, or a cost that cannot be ranked,
    is ``check_failed``. Otherwise the gain must clear the gating tolerance
    in either direction to count as improved or regressed; anything inside
    the band is neutral and leaves the incumbent in place.
    """
    blockers = qualifies(task, objective, candidate)
    if blockers:
        return Grade("check_failed", None, blockers)
    gain = log_gain(objective, incumbent, candidate)
    tolerance = objective["tolerance"]
    if gain > tolerance:
        return Grade("improved", gain, ())
    if gain < -tolerance:
        return Grade("regressed", gain, ())
    return Grade("neutral", gain, ())
