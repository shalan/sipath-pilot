# SPDX-License-Identifier: Apache-2.0
"""Qualify a verdict against the campaign it claims to grade (plan sections 5 and 15).

Standalone validation sees one record. It can show that a verdict is
consistent with itself: its level follows from its checks, its score from its
costs. It cannot show that the verdict covers what the campaign demands. A
verdict that lists one passing check is valid on its own and worthless if the
campaign required five.

``qualify_verdict`` closes that gap. It takes the verdict and the frozen
campaign manifest and returns the rules the pair breaks, as issues of stage
``qualification``. An empty list means the verdict may be used for what it
claims: a score for ranking, eligibility for screening.

What it does not do: open the cited evidence, rerun a check or confirm that
the calibration report exists. Those need the artifacts and belong to the
grader and to ``pilot verify`` (PR A4).
"""

from __future__ import annotations

from typing import Any

from pilot.canonical import FormatError, check_value
from pilot.contracts.manifest import manifest_digest
from pilot.contracts.registry import Issue, pointer, validate
from pilot.contracts.semantic import check as check_semantics

STAGE = "qualification"
_LEVELS = {"L0": 0, "L1": 1, "L2": 2}
_SCORE_UNITS = {"energy": "energy", "performance": "time", "area": "area"}


def _issue(code: str, path: tuple[Any, ...], message: str) -> Issue:
    return Issue(STAGE, f"{STAGE}.{code}", pointer(path), message)


def _standalone(record: Any, contract: str) -> list[Issue]:
    try:
        check_value(record)
    except FormatError as exc:
        return [Issue("parse", exc.code, "", exc.detail)]
    return validate(record, contract) or check_semantics(record)


def qualify_verdict(verdict: Any, manifest: Any) -> list[Issue]:
    """Rules a verdict breaks against its campaign. Empty means it qualifies.

    Both records must first pass standalone validation. A verdict that does
    not is returned with its own issues. A manifest that does not yields one
    ``qualification.manifest_invalid`` issue, because nothing can be qualified
    against it.

    Rules, in order:

    * identity: the verdict names this campaign and the digest of this manifest;
    * scope: the verdict's scope is one the campaign permits;
    * coverage: every check of the task appears in the verdict, and the
      verdict has no check the task does not define;
    * flags: each check is marked required exactly as the task marks it;
    * levels: a verdict that carries a score, or that makes a candidate
      eligible in the final scope, reached at least the task's minimum level
      on every required check. A development verdict below that level may
      still screen; it cannot rank;
    * calibration: a score needs a task with a tolerance report;
    * units: a score states its costs in the platform's units.
    """
    issues = _standalone(verdict, "pilot.verdict/v1")
    if issues:
        return issues
    if _standalone(manifest, "pilot.campaign/v1"):
        return [_issue("manifest_invalid", (), "the campaign manifest is not a valid record")]

    out: list[Issue] = []
    task = manifest["task"]
    if verdict["campaign"] != manifest["campaign"]:
        out.append(_issue("campaign_mismatch", ("campaign",), "names another campaign"))
    if verdict["manifest"] != manifest_digest(manifest):
        out.append(_issue("manifest_mismatch", ("manifest",), "is not the digest of this manifest"))
    if verdict["scope"] not in manifest["measurement"]["verification_scope"]:
        out.append(
            _issue("scope_not_permitted", ("scope",), "the campaign does not permit this scope")
        )

    graded = {check["name"]: (index, check) for index, check in enumerate(verdict["checks"])}
    defined = {check["name"]: check for check in task["checks"]}
    scored = verdict["score"] is not None
    binding = scored or (verdict["scope"] == "final" and verdict["eligible"])
    for position, check in enumerate(task["checks"]):
        if check["name"] not in graded:
            out.append(
                _issue(
                    "check_not_covered",
                    ("checks",),
                    f"the verdict omits check {position} of the task",
                )
            )
    for name, (index, check) in graded.items():
        if name not in defined:
            out.append(
                _issue("unknown_check", ("checks", index, "name"), "the task defines no such check")
            )
            continue
        if check["required"] != defined[name]["required"]:
            out.append(
                _issue(
                    "required_flag_mismatch",
                    ("checks", index, "required"),
                    "differs from the task's flag for this check",
                )
            )
        minimum = _LEVELS[defined[name]["min_level"]]
        achieved = check["achieved"]
        below = achieved is None or _LEVELS[achieved] < minimum
        if binding and defined[name]["required"] and below:
            out.append(
                _issue(
                    "level_below_minimum",
                    ("checks", index, "achieved"),
                    "is below the minimum level the task sets for this check",
                )
            )

    if scored:
        if task["tolerance_report"] is None:
            out.append(_issue("uncalibrated", ("score",), "an uncalibrated task cannot be ranked"))
        units = manifest["platform"]["units"]
        for term, unit in _SCORE_UNITS.items():
            if verdict["score"][term]["unit"] != units[unit]:
                out.append(
                    _issue(
                        "unit_mismatch",
                        ("score", term, "unit"),
                        f"is not the platform's unit of {unit}",
                    )
                )
    return out
