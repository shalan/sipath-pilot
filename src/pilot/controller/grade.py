# SPDX-License-Identifier: Apache-2.0
"""The visible grade used during search (plan sections 4 A2, 6 and 15.2).

This compares a candidate with the incumbent from the reports a worker
returned. It is a level L0 grade: it recomputes a verdict from stored reports
and reruns nothing. The independent L1 regrade that the plan requires before
an incumbent update is the grader of PR A4; until then an incumbent in this
controller is a screening result and must not be ranked or published.

Two rules keep a report from being read more favourably than it is:

* A required check passes only if the report states it at least once and
  every statement of it passes. A check reported for several corners or
  modes passes only if it passes in all of them.
* A cost is one measurement, found by its metric name and the exact corner,
  mode and workload the objective declares, and converted to the unit the
  objective declares. A value in a unit that cannot be converted is not a
  cost, whatever its number.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from pilot.units import convert

LEVEL = "L0"
CONDITIONS = ("corner", "mode", "workload")
"""Members that, with its name, say which measurement or check a record means."""


@dataclass(frozen=True)
class Grade:
    outcome: str
    log_gain: float | None
    failed_checks: tuple[str, ...]

    @property
    def improved(self) -> bool:
        return self.outcome == "improved"


def failed_checks(task: Mapping[str, Any], report: Mapping[str, Any]) -> tuple[str, ...]:
    """Required checks that did not pass.

    A check the report omits did not pass. A check the report states more
    than once, for different corners or modes, passes only if all pass.
    """
    statuses: dict[str, list[str]] = {}
    for check in report["checks"]:
        statuses.setdefault(check["name"], []).append(check["status"])
    failed = (
        check["name"]
        for check in task["checks"]
        if check["required"]
        and not (
            statuses.get(check["name"])
            and all(status == "pass" for status in statuses[check["name"]])
        )
    )
    return tuple(dict.fromkeys(failed))


def cost(report: Mapping[str, Any], wanted: Mapping[str, Any]) -> float | None:
    """The one positive finite value reported for a declared cost, in its unit.

    ``wanted`` is an entry of ``measurement.objective.costs``. None is
    returned when no measurement, or more than one, matches its metric and
    conditions, when the unit cannot be converted, or when the value is not
    positive and finite.
    """
    matching = [
        m
        for m in report["measurements"]
        if m["name"] == wanted["metric"]
        and all(m.get(member) == wanted.get(member) for member in CONDITIONS)
    ]
    if len(matching) != 1:
        return None
    value = convert(matching[0]["value"], matching[0]["unit"], wanted["unit"])
    return value if value is not None and value > 0 else None


def unmeasured(objective: Mapping[str, Any], report: Mapping[str, Any]) -> tuple[str, ...]:
    """The metrics of the objective that the report does not measure as declared.

    A metric is named once, however many of its declared conditions are
    missing: an objective may ask for one metric in two modes, and a report
    that has neither is short of one metric, not two.
    """
    missing = (wanted["metric"] for wanted in objective["costs"] if cost(report, wanted) is None)
    return tuple(dict.fromkeys(missing))


def qualifies(
    task: Mapping[str, Any], objective: Mapping[str, Any], report: Mapping[str, Any]
) -> tuple[str, ...]:
    """Everything that keeps a report from serving as a reference: empty if nothing does.

    Each blocker is named once. A task may name a required check
    ``objective.<metric>``; if that check fails and the metric is missing as
    well, both say the same thing under the same name.
    """
    blockers = failed_checks(task, report) + tuple(
        f"objective.{name}" for name in unmeasured(objective, report)
    )
    return tuple(dict.fromkeys(blockers))


def log_gain(
    objective: Mapping[str, Any], reference: Mapping[str, Any], candidate: Mapping[str, Any]
) -> float:
    """Mean of ln(reference cost / candidate cost) over the declared costs."""
    terms = []
    for wanted in objective["costs"]:
        before, after = cost(reference, wanted), cost(candidate, wanted)
        if before is None or after is None:
            raise ValueError(f"cost '{wanted['metric']}' is missing or not positive")
        # A difference of logarithms is finite for any two positive values.
        terms.append(math.log(before) - math.log(after))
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
