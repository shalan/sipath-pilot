# SPDX-License-Identifier: Apache-2.0
"""Rules a JSON Schema cannot express.

Each function takes a record that already conforms to its schema and returns
the cross-field rules it breaks. Codes start with ``semantic.``. Messages name
fields and rules, never values.
"""

from __future__ import annotations

import math
import sys
from collections.abc import Callable, Iterable, Mapping, Sequence
from datetime import datetime
from fractions import Fraction
from typing import Any

from pilot.canonical import MAX_SAFE_INTEGER, FormatError
from pilot.contracts.evidence import GENESIS, event_digest, inventory_digest
from pilot.contracts.registry import Issue, pointer

_LEVELS = {"L0": 0, "L1": 1, "L2": 2}
_RANKED_LEVEL = _LEVELS["L1"]
_RELATIVE_TOLERANCE = 1e-9


def _issue(code: str, path: Iterable[Any], message: str) -> Issue:
    return Issue("semantic", f"semantic.{code}", pointer(tuple(path)), message)


def _duplicates(items: list[Any], key: str, base: tuple[Any, ...]) -> list[Issue]:
    seen: set[Any] = set()
    out: list[Issue] = []
    for index, item in enumerate(items):
        value = item[key] if isinstance(item, Mapping) else item
        if value in seen:
            out.append(_issue("duplicate_name", (*base, index), f"repeats an earlier '{key}'"))
        seen.add(value)
    return out


def _time(text: str) -> datetime | None:
    try:
        return datetime.fromisoformat(text)
    except ValueError:
        return None


def _timestamps(record: Mapping[str, Any], fields: Iterable[str]) -> list[Issue]:
    return [
        _issue("invalid_timestamp", (field,), "is not a real date and time")
        for field in fields
        if field in record and _time(record[field]) is None
    ]


def _knobs(knobs: list[Mapping[str, Any]], base: tuple[Any, ...]) -> list[Issue]:
    out = _duplicates(knobs, "name", base)
    for index, knob in enumerate(knobs):
        if "min" not in knob:
            continue
        if knob["min"] > knob["max"]:
            out.append(_issue("knob_bounds", (*base, index), "min is greater than max"))
        if knob["type"] == "integer" and not (
            float(knob["min"]).is_integer() and float(knob["max"]).is_integer()
        ):
            out.append(_issue("knob_bounds", (*base, index), "integer knob has fractional bounds"))
    return out


def check_task(task: Mapping[str, Any], base: tuple[Any, ...] = ()) -> list[Issue]:
    out = _duplicates(task["constraints"]["clocks"], "name", (*base, "constraints", "clocks"))
    out += _duplicates(task["checks"], "name", (*base, "checks"))
    budgets = task["budgets"]
    if not budgets["max_promotions"] <= budgets["max_proposals"] <= budgets["max_turns"]:
        out.append(
            _issue(
                "budget_order",
                (*base, "budgets"),
                "requires max_promotions <= max_proposals <= max_turns",
            )
        )
    return out


PROTECTED_PREFIXES = (
    "sdc.",
    "constraints.",
    "checks.",
    "grader.",
    "workload.",
    "budgets.",
    "limits.",
)
"""Knob namespaces no platform may define and no policy may set (plan section 5)."""


def is_protected(knob: str) -> bool:
    """True for a name that would change a constraint, a check, a workload or a quota."""
    return knob.startswith(PROTECTED_PREFIXES)


def check_platform(platform: Mapping[str, Any], base: tuple[Any, ...] = ()) -> list[Issue]:
    out = _duplicates(platform["corners"], "name", (*base, "corners"))
    out += _duplicates(platform["libraries"], "name", (*base, "libraries"))
    out += _knobs(platform["knobs"], (*base, "knobs"))
    for index, knob in enumerate(platform["knobs"]):
        if is_protected(knob["name"]):
            out.append(
                _issue(
                    "protected_knob",
                    (*base, "knobs", index, "name"),
                    "constraints, checks, workloads and quotas are not knobs",
                )
            )
    return out


def check_execution(execution: Mapping[str, Any], base: tuple[Any, ...] = ()) -> list[Issue]:
    out = _duplicates(execution["images"], "name", (*base, "images"))
    if execution["host_arch"] != execution["container_arch"] and not execution["emulated"]:
        out.append(
            _issue(
                "emulation_flag",
                (*base, "emulated"),
                "host and container architectures differ, so execution is emulated",
            )
        )
    return out


_MAX_COST_NAME = 128 - len("objective.")
"""A missing cost is reported as ``objective.<metric>``, which must itself be an identifier."""


def _objective(manifest: Mapping[str, Any]) -> list[Issue]:
    """Each cost is one identifiable measurement under conditions the campaign defines."""
    measurement, task, platform = manifest["measurement"], manifest["task"], manifest["platform"]
    known = {
        "corner": {corner["name"] for corner in platform["corners"]},
        "mode": set(task["constraints"]["modes"]),
        "workload": {task["workloads"]["visible"]["id"]},
    }
    out: list[Issue] = []
    seen: set[tuple[Any, ...]] = set()
    for index, cost in enumerate(measurement.get("objective", {}).get("costs", [])):
        at = ("measurement", "objective", "costs", index)
        if len(cost["metric"]) > _MAX_COST_NAME:
            out.append(
                _issue(
                    "cost_name_too_long",
                    (*at, "metric"),
                    f"a ranked metric is named in at most {_MAX_COST_NAME} characters, so that "
                    "'objective.<metric>' is still an identifier",
                )
            )
        if cost["metric"] not in measurement["resolution"]:
            out.append(
                _issue(
                    "resolution_missing",
                    (*at, "metric"),
                    "a cost the campaign ranks on has no reporting resolution",
                )
            )
        for member, names in known.items():
            if member in cost and cost[member] not in names:
                out.append(
                    _issue(
                        "unknown_condition",
                        (*at, member),
                        f"the campaign defines no such {member}",
                    )
                )
        identity = (cost["metric"], *(cost.get(member) for member in known))
        if identity in seen:
            out.append(
                _issue(
                    "duplicate_cost",
                    at,
                    "names the same measurement as an earlier cost",
                )
            )
        seen.add(identity)
    return out


def check_campaign(manifest: Mapping[str, Any]) -> list[Issue]:
    task, platform, execution = manifest["task"], manifest["platform"], manifest["execution"]
    out = _timestamps(manifest, ("created",))
    out += check_task(task, ("task",))
    out += check_platform(platform, ("platform",))
    out += check_execution(execution, ("execution",))
    if task["campaign"] != manifest["campaign"]:
        out.append(_issue("campaign_mismatch", ("task", "campaign"), "differs from the manifest"))
    if task["platform"] != platform["id"]:
        out.append(_issue("platform_mismatch", ("task", "platform"), "does not name the platform"))
    if task["execution_profile"] != execution["id"]:
        out.append(
            _issue(
                "execution_mismatch",
                ("task", "execution_profile"),
                "does not name the execution profile",
            )
        )
    if execution["recorded"] != "declared":
        out.append(
            _issue("execution_not_declared", ("execution", "recorded"), "a manifest declares")
        )
    known = {knob["name"] for knob in platform["knobs"]}
    for index, name in enumerate(task["allowed_edits"]["knobs"]):
        if name not in known:
            out.append(
                _issue(
                    "knob_not_in_platform",
                    ("task", "allowed_edits", "knobs", index),
                    "the platform profile does not define this knob",
                )
            )
    out += _objective(manifest)
    timeouts = manifest["measurement"]["timeouts"]
    if timeouts["step_seconds"] > timeouts["episode_seconds"]:
        out.append(
            _issue(
                "timeout_order",
                ("measurement", "timeouts"),
                "a step cannot outlast the episode",
            )
        )
    policy = manifest["policy"]
    permissions = manifest["permissions"]
    if "model" in policy and permissions["network"] == "none":
        out.append(
            _issue(
                "model_without_network",
                ("permissions", "network"),
                "a model-backed policy needs a brokered endpoint",
            )
        )
    elif "model" in policy and policy["model"]["endpoint"] not in permissions["endpoints"]:
        out.append(
            _issue(
                "endpoint_not_approved",
                ("policy", "model", "endpoint"),
                "is not among the approved endpoints",
            )
        )
    return out


def check_observation(observation: Mapping[str, Any]) -> list[Issue]:
    out = _timestamps(observation, ("deadline",))
    out += _knobs(observation["legal_actions"]["knobs"], ("legal_actions", "knobs"))
    return out


def check_result(result: Mapping[str, Any]) -> list[Issue]:
    out = _timestamps(result, ("started", "finished"))
    code = result.get("rejection_code")
    if code is not None and code.split(".", 1)[0] != result.get("rejection_class"):
        out.append(_issue("rejection_code_class", ("rejection_code",), "belongs to another class"))
    started, finished = _time(result["started"]), _time(result["finished"])
    if started and finished and finished < started:
        out.append(_issue("time_order", ("finished",), "is earlier than 'started'"))
    if result["retry_of"] == result["attempt"]:
        out.append(_issue("self_retry", ("retry_of",), "an attempt cannot retry itself"))
    dispatched = result["execution"]["status"] != "not_dispatched"
    if code == "infrastructure.step_timeout" and not dispatched:
        out.append(_issue("timeout_without_job", ("rejection_code",), "a step timeout needs a job"))
    if code == "infrastructure.policy_timeout" and dispatched:
        out.append(
            _issue(
                "timeout_with_job",
                ("rejection_code",),
                "a reply that never arrived dispatched nothing",
            )
        )
    if result["outcome"] == "rejected_format" or code in _UNANSWERED:
        out += _no_proposal(result, code, dispatched)
    return out


_UNANSWERED = ("infrastructure.policy_timeout", "infrastructure.policy_lost")
"""The codes of a request the policy never answered."""
_ACCEPTED_WORK = ("proposals", "trials", "promotions")
"""The charges that only follow a proposal that was read and accepted."""


def _no_proposal(result: Mapping[str, Any], code: str | None, dispatched: bool) -> list[Issue]:
    """Hold a result that says no proposal was read to everything that follows from it.

    A reply that could not be parsed and a request that was never answered
    gave the controller no proposal. So nothing was accepted, nothing was
    sent to a worker and nothing was promoted, and the attempt is not a
    worker's retry of another. The turn is charged all the same, and so are
    tokens a model spent on a reply that could not be used. (A job under a
    reply that timed out is reported by the rule above, under its own code.)
    """
    out: list[Issue] = []
    if dispatched and code != "infrastructure.policy_timeout":
        out.append(
            _issue(
                "no_proposal_with_job",
                ("execution", "status"),
                "a reply that gave no proposal dispatched nothing",
            )
        )
    for name in _ACCEPTED_WORK:
        if result["costs"].get(name):
            out.append(
                _issue(
                    "no_proposal_charged",
                    ("costs", name),
                    "a reply that gave no proposal is not charged for accepted work",
                )
            )
    if result["retry_of"] is not None:
        out.append(
            _issue("no_proposal_retry", ("retry_of",), "only a job a worker ran is run again")
        )
    return out


def _close(actual: float, expected: float) -> bool:
    """Whether a stated logarithm is the computed one.

    A logarithm may be zero or next to it, so a small absolute difference is
    allowed beside the relative one.
    """
    return math.isclose(actual, expected, rel_tol=_RELATIVE_TOLERANCE, abs_tol=_RELATIVE_TOLERANCE)


_SMALLEST_NORMAL = sys.float_info.min
_STEP = Fraction(1, 2**1074)
"""Below the normal range doubles are this fixed step apart."""
_HALF = Fraction(1, 2)
_RELATIVE = Fraction(1, 10**9)
"""``_RELATIVE_TOLERANCE`` as an exact number."""
_ARITHMETIC = Fraction(1, 2**38)
"""How far a gain computed in doubles can lie from the exact one, as a share of it.

A log gain is a mean of differences of logarithms. Where the gain is below
the normal range those logarithms are as large as 745, and a double of that
size is known to about 1.1e-13. A few such errors add up in the mean, so the
exponent is known to about 1e-12 and the gain to about one part in 10**12.
Two to the power of -38 is 3.6e-12.
"""


def _nearest_to(steps: Fraction) -> tuple[Fraction, Fraction]:
    """The gains, in steps, for which a stated gain of ``steps`` steps is accepted."""
    lowest = min((steps - _HALF) / (1 + _ARITHMETIC), steps * (1 - _RELATIVE))
    highest = max((steps + _HALF) / (1 - _ARITHMETIC), steps / (1 - _RELATIVE))
    return lowest, highest


def _in_steps(ratios: Sequence[Fraction]) -> Fraction:
    """The product of the cost ratios, each counted in steps. Nothing is rounded."""
    product = Fraction(1)
    for ratio in ratios:
        product *= ratio / _STEP
    return product


def _underflows(mean: float, ratios: Sequence[Fraction]) -> bool:
    """Whether the gain of these cost ratios is too small for any positive double.

    The smallest positive double is one step. It is the nearest double of
    the gains in the first rounding interval, from half a step to one and a
    half steps, and of exactly half a step together with zero, which is no
    gain. Above one and a half steps the nearest double is a larger one, and
    ``_close_gain`` decides which statements pass. So a gain underflows when
    it lies below the least gain for which one step is accepted: half a
    step, less the allowance ``_ARITHMETIC`` that every midpoint carries.
    That is decided on the ratios, as the comparison itself is.
    ``math.exp`` cannot decide it: it rounds the mean logarithm first, and
    returns zero for gains that are above half a step.
    """
    if math.exp(mean) >= _SMALLEST_NORMAL:
        return False  # nowhere near: no rounding of the mean reaches from here to the bottom
    lowest, _highest = _nearest_to(Fraction(1))
    return _in_steps(ratios) < lowest ** len(ratios)


def _close_gain(actual: float, log_gain: float, ratios: Sequence[Fraction]) -> bool:
    """Whether a stated gain is exp(``log_gain``), at the scale of the gain itself.

    ``ratios`` are the cost ratios the log gain is the mean logarithm of, as
    exact numbers. The gain is their geometric mean.

    A gain is strictly positive and can be any size: 1e-15 is a gain, and
    5e-10 is not that gain. So the comparison is relative only. An absolute
    allowance, however small it looks, would accept every value below it as
    equal to every other.

    Below the normal range a relative allowance alone would refuse honest
    records, because doubles there are a fixed step apart: the double
    nearest to a value can be further from it than one part in a billion,
    up to a factor of two at the very bottom. So there the double nearest to
    the gain, which is the correctly rounded gain, is accepted as well. Its
    neighbours are not. A neighbouring double is a different ratio, however
    few steps away it is. A gain that lies exactly halfway between two
    doubles has two nearest doubles, and either is accepted.

    Which double is nearest is decided on exact numbers, not on a computed
    exponential: the stated gain is nearest when the product of the ratios
    lies between the cubes (for three ratios) of the two midpoints beside it.
    Nothing is rounded in that test, so it has no allowance of its own. The
    one allowance is for whoever wrote the record with ordinary doubles: a
    gain computed that way can miss the exact one by ``_ARITHMETIC`` of
    itself, and can therefore fall on the other side of a midpoint it is
    that close to. Only there are two doubles accepted for a gain that is
    not a tie.
    """
    if not actual > 0:
        return False
    expected = math.exp(log_gain)
    if max(actual, expected) >= _SMALLEST_NORMAL:
        return abs(actual - expected) <= _RELATIVE_TOLERANCE * max(actual, expected)
    # Everything from here on is exact. In units of the step, the stated gain
    # is a whole number and the true gain is the root of ``product``.
    power = len(ratios)
    lowest, highest = _nearest_to(Fraction(actual) / _STEP)
    return lowest**power <= _in_steps(ratios) <= highest**power


_MAX_LOG_GAIN = math.log(MAX_SAFE_INTEGER)
"""Largest log gain whose exponential a record can still hold."""


def log_ratio(baseline: float, candidate: float) -> float:
    """ln(baseline / candidate) for two positive costs.

    It is computed as a difference of logarithms. The quotient of two finite
    doubles can overflow to infinity or underflow to zero; the difference of
    their logarithms cannot.
    """
    return math.log(baseline) - math.log(candidate)


def _score(score: Mapping[str, Any]) -> list[Issue]:
    out: list[Issue] = []
    total = 0.0
    ratios = []
    for name in ("energy", "performance", "area"):
        term = score[name]
        expected = log_ratio(term["baseline"], term["candidate"])
        total += expected
        ratios.append(Fraction(term["baseline"]) / Fraction(term["candidate"]))
        if not _close(term["log_ratio"], expected):
            out.append(
                _issue(
                    "score_arithmetic",
                    ("score", name, "log_ratio"),
                    "must equal ln(baseline / candidate)",
                )
            )
    mean = total / 3
    if not _close(score["log_gain"], mean):
        out.append(
            _issue("score_arithmetic", ("score", "log_gain"), "must equal the mean log ratio")
        )
    # A gain above the largest number a record holds, or too small for any
    # positive double, is one no record can state. Both are reported instead
    # of compared. The lower end is decided on the cost ratios themselves.
    if mean > _MAX_LOG_GAIN or _underflows(mean, ratios):
        out.append(
            _issue(
                "score_out_of_range",
                ("score", "gain"),
                "the costs differ by more than a gain can express",
            )
        )
    elif not _close_gain(score["gain"], mean, ratios):
        out.append(_issue("score_arithmetic", ("score", "gain"), "must equal exp(log_gain)"))
    return out


def check_verdict(verdict: Mapping[str, Any]) -> list[Issue]:
    checks = verdict["checks"]
    out = _timestamps(verdict, ("graded",))
    out += _duplicates(checks, "name", ("checks",))
    names = {check["name"] for check in checks}
    excluded = {entry["check"] for entry in verdict["exclusions"]}

    for index, entry in enumerate(verdict["exclusions"]):
        if entry["check"] not in names:
            out.append(_issue("exclusion_unknown_check", ("exclusions", index), "names no check"))

    required_levels: list[int | None] = []
    blocked = False
    for index, check in enumerate(checks):
        status, achieved = check["status"], check["achieved"]
        ran = status in {"pass", "fail", "inconclusive"}
        if ran != (achieved is not None):
            out.append(
                _issue(
                    "achieved_inconsistent",
                    ("checks", index, "achieved"),
                    "a check that ran has a level; one that did not has none",
                )
            )
        if (status == "excluded") != (check["name"] in excluded):
            out.append(
                _issue(
                    "exclusion_missing",
                    ("checks", index, "status"),
                    "an excluded check and its exclusion entry must both be present",
                )
            )
        if status == "pass" and not check["evidence"]:
            out.append(
                _issue(
                    "pass_without_evidence",
                    ("checks", index, "evidence"),
                    "a check that passed cites the evidence it passed on",
                )
            )
        if not check["required"]:
            continue
        required_levels.append(_LEVELS[achieved] if achieved is not None else None)
        below = achieved is None or _LEVELS[achieved] < _LEVELS[check["requested"]]
        if status != "pass" or below:
            blocked = True

    if any(level is None for level in required_levels) or not required_levels:
        aggregate = None
    else:
        aggregate = min(level for level in required_levels if level is not None)
    declared = _LEVELS[verdict["level"]] if verdict["level"] is not None else None
    if declared != aggregate:
        out.append(
            _issue(
                "level_mismatch",
                ("level",),
                "must be the lowest level achieved across required checks",
            )
        )

    if verdict["eligible"] and blocked:
        out.append(
            _issue(
                "eligible_with_open_check",
                ("eligible",),
                "a required check did not pass at its requested level",
            )
        )
    if verdict["eligible"] and not required_levels:
        out.append(
            _issue(
                "eligible_without_required_check",
                ("eligible",),
                "a verdict with no required check is diagnostic and makes nothing eligible",
            )
        )

    score = verdict["score"]
    if score is not None:
        if not verdict["eligible"]:
            out.append(_issue("score_without_eligibility", ("score",), "only eligible ranks"))
        if aggregate is None or aggregate < _RANKED_LEVEL:
            out.append(
                _issue("score_below_l1", ("score",), "a ranked result needs L1 on every check")
            )
        out += _score(score)
    return out


def check_ledger_event(event: Mapping[str, Any]) -> list[Issue]:
    out = _timestamps(event, ("at",))
    if event["sequence"] == 0 and event["prev"] != GENESIS:
        out.append(_issue("genesis_prev", ("prev",), "the first event chains from 32 zero bytes"))
    try:
        matches = event["digest"] == event_digest(event)
    except FormatError:
        matches = False
    if not matches:
        out.append(_issue("digest_mismatch", ("digest",), "does not match the event's content"))
    return out


def _ledger_bounds(ledger: Mapping[str, Any], base: tuple[Any, ...]) -> list[Issue]:
    if ledger["count"] != ledger["last_sequence"] - ledger["first_sequence"] + 1:
        return [_issue("ledger_count", (*base, "count"), "does not match the sequence bounds")]
    return []


def check_bundle(bundle: Mapping[str, Any]) -> list[Issue]:
    ledger = bundle["ledger"]
    out = _timestamps(bundle, ("created",))
    out += _ledger_bounds(ledger, ("ledger",))
    if ledger["interval"] == "full" and (
        ledger["first_sequence"] != 0 or ledger["start_prev"] != GENESIS
    ):
        out.append(
            _issue(
                "interval_not_full",
                ("ledger", "interval"),
                "a full interval starts at sequence 0 from the genesis value",
            )
        )
    for index, sequence in enumerate(bundle["candidate"]["lineage"]):
        if not ledger["first_sequence"] <= sequence <= ledger["last_sequence"]:
            out.append(
                _issue(
                    "lineage_out_of_bounds",
                    ("candidate", "lineage", index),
                    "is outside the included ledger interval",
                )
            )
    paths = [bundle["manifest"], {"path": ledger["path"]}, *bundle["verdicts"]]
    paths += [item for item in bundle["artifacts"] if "path" in item]
    seen: set[str] = set()
    for item in paths:
        if item["path"] in seen:
            out.append(_issue("duplicate_path", (), "two entries share one bundle path"))
            break
        seen.add(item["path"])
    if bundle["inventory"] != inventory_digest(bundle):
        out.append(_issue("inventory_mismatch", ("inventory",), "does not match the index"))
    return out


def check_review_record(review: Mapping[str, Any]) -> list[Issue]:
    return _timestamps(review, ("recorded",)) + _ledger_bounds(review["ledger"], ("ledger",))


def check_redaction(redaction: Mapping[str, Any]) -> list[Issue]:
    if redaction["original_inventory"] == redaction["redacted_inventory"]:
        return [
            _issue(
                "redaction_unchanged",
                ("redacted_inventory",),
                "a redacted export cannot have the original's inventory",
            )
        ]
    return []


CHECKS: Mapping[str, Callable[[Mapping[str, Any]], list[Issue]]] = {
    "pilot.task/v1": check_task,
    "pilot.platform/v1": check_platform,
    "pilot.execution/v1": check_execution,
    "pilot.campaign/v1": check_campaign,
    "pilot.observation/v1": check_observation,
    "pilot.result/v1": check_result,
    "pilot.verdict/v1": check_verdict,
    "pilot.ledger-event/v1": check_ledger_event,
    "pilot.bundle/v1": check_bundle,
    "pilot.review-record/v1": check_review_record,
    "pilot.redaction/v1": check_redaction,
}


def check(record: Mapping[str, Any]) -> list[Issue]:
    """Apply the cross-field rules for a schema-valid record."""
    rule = CHECKS.get(record.get("schema", ""))
    return rule(record) if rule else []
