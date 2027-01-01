# SPDX-License-Identifier: Apache-2.0
"""How a campaign's terms map onto SiPath's, in both directions.

Going in: a knob named ``place.density`` is parameter ``density`` of SiPath's
step ``place``, the naming SiPath's own tuning uses. Coming out: SiPath's
attempt graph, its verification verdict and its metrics become the checks,
measurements and artifacts of a job report.

Every function here is pure. None of them talks to SiPath, so the mapping is
tested without a tool.
"""

from __future__ import annotations

import math
import re
from collections.abc import Iterable, Mapping, Sequence
from typing import Any

# SiPath's verdict for a check -> the status a job report states.
VERDICTS = {"passed": "pass", "failed": "fail"}

# The step after which a candidate counts as promoted (plan section 16).
PLACEMENT = "place"

# The check the worker adds: every planned step produced a selected attempt.
FLOW_CHECK = "flow"

# The check the worker adds for a workload-driven power measurement.
COVERAGE_CHECK = "activity_coverage"

# The check the worker adds: the run used the parameters the job asked for.
APPLIED_CHECK = "applied"

# Metrics in which SiPath states the value a parameter actually took. SiPath
# may adjust a parameter it cannot honour (it raises a placement density the
# design does not fit in), and says so only here.
ECHOES = {("place", "density"): "placement_density"}

_NAME = re.compile(r"[A-Za-z][A-Za-z0-9_]*")
_CORNER = re.compile(r"[A-Za-z0-9][A-Za-z0-9_]*")


class PlanError(ValueError):
    """A knob or setting that SiPath's step interface cannot carry."""


def split_knob(name: str) -> tuple[str, str]:
    """``place.density`` -> (``place``, ``density``)."""
    step, dot, parameter = name.partition(".")
    if not dot or not _NAME.fullmatch(step) or not _NAME.fullmatch(parameter):
        raise PlanError(f"knob '{name}' is not of the form <step>.<parameter>")
    return step, parameter


def step_parameters(
    config: Mapping[str, Any], seed: int, seed_parameters: Sequence[str]
) -> dict[str, dict[str, Any]]:
    """The parameters each step runs with: the job's knobs, then the campaign seed.

    A seed parameter is set from the campaign seed and cannot also be a knob:
    a policy must not choose the seed it is measured at.
    """
    steps: dict[str, dict[str, Any]] = {}
    for name in sorted(config):
        if name in seed_parameters:
            raise PlanError(f"'{name}' is set from the campaign seed and cannot be a knob")
        step, parameter = split_knob(name)
        steps.setdefault(step, {})[parameter] = config[name]
    for name in seed_parameters:
        step, parameter = split_knob(name)
        steps.setdefault(step, {})[parameter] = seed
    return steps


def knob_problems(
    knobs: Iterable[Mapping[str, Any]],
    seed_parameters: Sequence[str],
    schemas: Mapping[str, Any],
    flow: Sequence[str],
) -> list[str]:
    """Why SiPath cannot run the knobs a platform profile permits. Empty if it can.

    ``schemas`` is what ``describe_step`` returned: a JSON Schema per step.
    The profile may be narrower than SiPath. It may never be wider.
    """
    problems: list[str] = []
    wanted = [(knob["name"], knob) for knob in knobs]
    wanted += [(name, {"name": name, "type": "integer"}) for name in seed_parameters]
    for name, knob in wanted:
        try:
            step, parameter = split_knob(name)
        except PlanError as exc:
            problems.append(str(exc))
            continue
        if step not in flow:
            problems.append(f"knob '{name}': the design's flow has no step '{step}'")
            continue
        schema = schemas.get(step)
        properties = schema.get("properties") if isinstance(schema, Mapping) else None
        described = properties.get(parameter) if isinstance(properties, Mapping) else None
        if not isinstance(described, Mapping):
            problems.append(f"knob '{name}': step '{step}' has no parameter '{parameter}'")
            continue
        problems.extend(f"knob '{name}': {text}" for text in _bound_problems(knob, described))
    return problems


def _bound_problems(knob: Mapping[str, Any], described: Mapping[str, Any]) -> list[str]:
    kind = knob.get("type")
    accepted = described.get("type")
    accepted = {
        name
        for name in (accepted if isinstance(accepted, list) else [accepted])
        if isinstance(name, str)
    }
    problems = []
    if kind in ("integer", "number"):
        if not accepted & {"number", "integer"} or (kind == "number" and "number" not in accepted):
            return [f"SiPath takes {sorted(map(str, accepted))}, the profile declares {kind}"]
        low, high = described.get("minimum"), described.get("maximum")
        if "min" in knob and _number(low) and knob["min"] < low:
            problems.append(f"the profile allows {knob['min']}, below SiPath's minimum {low}")
        if "max" in knob and _number(high) and knob["max"] > high:
            problems.append(f"the profile allows {knob['max']}, above SiPath's maximum {high}")
    elif kind == "boolean":
        if "boolean" not in accepted:
            problems.append(f"SiPath takes {sorted(map(str, accepted))}, the profile a boolean")
    elif kind == "choice":
        allowed = described.get("enum")
        if isinstance(allowed, list):
            extra = [value for value in knob.get("values", []) if value not in allowed]
            if extra:
                problems.append(f"SiPath does not accept {extra}")
    return problems


def _number(value: Any) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool) and math.isfinite(value)


# -- from SiPath's attempt graph to a job report ----------------------------


def selected_chain(attempts: Sequence[Mapping[str, Any]], head: str | None) -> list[dict[str, Any]]:
    """The attempts from the first step to ``head``, following ``parent``."""
    by_id = {a.get("id"): a for a in attempts if isinstance(a, Mapping)}
    chain: list[dict[str, Any]] = []
    seen: set[str] = set()
    current = head
    while isinstance(current, str) and current in by_id and current not in seen:
        seen.add(current)
        chain.append(dict(by_id[current]))
        current = by_id[current].get("parent")
    chain.reverse()
    return chain


def promoted(chain: Sequence[Mapping[str, Any]], flow: Sequence[str]) -> bool:
    """Whether the candidate advanced past placement: a later step was started."""
    if PLACEMENT not in flow:
        return False
    later = set(flow[flow.index(PLACEMENT) + 1 :])
    return any(attempt.get("step") in later for attempt in chain)


def _same(asked: Any, found: Any) -> bool:
    if _number(asked) and _number(found):
        if isinstance(asked, int) and isinstance(found, int):
            return asked == found  # a seed one off is another seed
        return math.isclose(asked, found, rel_tol=1e-9, abs_tol=1e-12)
    return type(asked) is type(found) and asked == found


def applied_problems(
    chain: Sequence[Mapping[str, Any]],
    parameters: Mapping[str, Mapping[str, Any]],
    completed: bool = True,
) -> list[str]:
    """Where the run did not use the parameters the job asked for. Empty if it did.

    Two things are compared for every parameter asked for: what SiPath
    recorded as the attempt's parameters, and, where SiPath reports the value
    a parameter took, that value. When the flow ran to its end, a step that
    was given parameters and has no attempt in the chain is itself a problem:
    nothing shows what that step ran with. When the flow stopped early, a
    step it did not reach is not: the flow check already says so.
    """
    by_step = {attempt.get("step"): attempt for attempt in chain}
    problems = []
    for step in sorted(parameters):
        attempt = by_step.get(step)
        if attempt is None:
            if completed and parameters[step]:
                problems.append(f"{step}: no attempt of the step is in the selected chain")
            continue
        recorded = attempt.get("params") if isinstance(attempt.get("params"), Mapping) else {}
        metrics = attempt.get("metrics") if isinstance(attempt.get("metrics"), Mapping) else {}
        for name in sorted(parameters[step]):
            asked = parameters[step][name]
            if name not in recorded or not _same(asked, recorded[name]):
                problems.append(f"{step}.{name}: asked {asked!r}, recorded {recorded.get(name)!r}")
                continue
            echo = ECHOES.get((step, name))
            if echo in metrics and not _same(asked, metrics[echo]):
                problems.append(f"{step}.{name}: asked {asked!r}, SiPath used {metrics[echo]!r}")
    return problems


def checks(
    verification: Mapping[str, Any] | None,
    completed: bool,
    coverage: bool | None,
    applied: bool | None = None,
) -> list[dict[str, Any]]:
    """SiPath's verdict per check, plus the worker's own.

    Anything SiPath did not state as passed or failed is inconclusive: a
    skipped or omitted check has not passed.
    """
    stated = verification.get("checks") if isinstance(verification, Mapping) else None
    out = [{"name": FLOW_CHECK, "status": "pass" if completed else "fail"}]
    if applied is not None:
        out.append({"name": APPLIED_CHECK, "status": "pass" if applied else "fail"})
    own = (FLOW_CHECK, COVERAGE_CHECK, APPLIED_CHECK)
    if isinstance(stated, Mapping):
        for name in sorted(stated):
            if name in own or not _NAME.fullmatch(str(name)):
                continue
            out.append({"name": name, "status": VERDICTS.get(stated[name], "inconclusive")})
    if coverage is not None:
        out.append({"name": COVERAGE_CHECK, "status": "pass" if coverage else "fail"})
    return out


def _metric(name: str, value: Any, unit: str, **conditions: str | None) -> dict[str, Any] | None:
    if not _number(value):
        return None
    out: dict[str, Any] = {"name": name, "value": float(value), "unit": unit}
    out.update({key: text for key, text in conditions.items() if text})
    return out


def _corners(metrics: Mapping[str, Any], prefix: str) -> list[str]:
    found = [key[len(prefix) :] for key in metrics if key.startswith(prefix)]
    return sorted(corner for corner in found if _CORNER.fullmatch(corner))


def measurements(
    chain: Sequence[Mapping[str, Any]],
    mode: str | None,
    workload: str | None,
    power_corner: str | None,
) -> list[dict[str, Any]]:
    """The measurements of a completed flow, each with its unit and conditions.

    Timing is taken from the last attempt that reports signoff timing
    (``sta_*`` per corner), else from the last attempt that reports timing at
    all. The clock period is the one synthesis was constrained to. The
    effective period of a corner is that period less the corner's setup slack.
    """
    by_step = {attempt.get("step"): attempt.get("metrics") or {} for attempt in chain}
    head = (chain[-1].get("metrics") or {}) if chain else {}
    out: list[dict[str, Any] | None] = []

    period = next(
        (m["synth_period_ns"] for m in by_step.values() if _number(m.get("synth_period_ns"))),
        None,
    )
    timed = next(
        (m for m in reversed(list(by_step.values())) if _corners(m, "sta_wns_")),
        None,
    )
    prefix = "sta_"
    if timed is None:
        timed = next((m for m in reversed(list(by_step.values())) if _corners(m, "wns_")), {})
        prefix = ""
    for corner in _corners(timed, f"{prefix}wns_"):
        setup = timed.get(f"{prefix}wns_{corner}")
        out.append(_metric("setup_slack", setup, "ns", corner=corner, mode=mode))
        out.append(
            _metric(
                "hold_slack", timed.get(f"{prefix}whs_{corner}"), "ns", corner=corner, mode=mode
            )
        )
        if _number(period) and _number(setup):
            out.append(_metric("effective_period", period - setup, "ns", corner=corner, mode=mode))
    out.append(_metric("clock_period", period, "ns", mode=mode))

    out.append(_metric("cell_area", head.get("cell_area_um2"), "um^2"))
    out.append(_metric("utilization", head.get("std_util"), "ratio"))
    out.append(_metric("wirelength_hpwl", head.get("hpwl_um"), "um"))
    out.append(_metric("instances", head.get("insts"), "cells"))

    extracted = next(
        (m for m in reversed(list(by_step.values())) if _corners(m, "power_total_w_")), {}
    )
    for corner in _corners(extracted, "power_total_w_"):
        # OpenROAD's estimate at default switching activity: no workload stands behind it.
        out.append(
            _metric(
                "power_default_activity", extracted[f"power_total_w_{corner}"], "W", corner=corner
            )
        )

    seconds = [a.get("seconds") for a in chain if _number(a.get("seconds"))]
    out.append(_metric("tool_seconds", sum(seconds), "s") if seconds else None)

    profile = next(
        (m for m in reversed(list(by_step.values())) if "power_activity_total_w" in m), None
    )
    if profile is not None:
        conditions = {"corner": power_corner, "mode": mode, "workload": workload}
        average = profile.get("power_activity_total_w")
        out.append(_metric("power_workload", average, "W", **conditions))
        out.append(_metric("power_workload_peak", profile.get("power_peak_w"), "W", **conditions))
        out.append(
            _metric(
                "activity_coverage", profile.get("power_activity_coverage"), "ratio", **conditions
            )
        )
        if _number(average) and _number(period):
            # W x ns = nJ; one clock cycle of the supplied workload.
            out.append(_metric("energy_per_cycle", average * period * 1000.0, "pJ", **conditions))
    return [metric for metric in out if metric is not None]


def coverage_ok(chain: Sequence[Mapping[str, Any]], minimum: float) -> bool | None:
    """Whether the workload annotated enough of the design. None without a power profile."""
    for attempt in reversed(chain):
        metrics = attempt.get("metrics") or {}
        if "power_activity_coverage" in metrics or "power_activity_total_w" in metrics:
            fraction = metrics.get("power_activity_coverage")
            return _number(fraction) and fraction >= minimum
    return None


# -- what SiPath says about a run -----------------------------------------

PROVENANCE = ("image", "platform", "threads", "sipath", "pdk", "runtime")


def provenance_of(graph: Mapping[str, Any]) -> dict[str, Any]:
    """The members of a run's provenance that decide whether two runs are comparable."""
    found = graph.get("provenance")
    found = found if isinstance(found, Mapping) else {}
    code = found.get("sipath") if isinstance(found.get("sipath"), Mapping) else {}
    release = found.get("pdk_release") if isinstance(found.get("pdk_release"), Mapping) else {}
    return {
        "runtime": found.get("kind"),
        "image": found.get("id"),
        "platform": found.get("platform"),
        "threads": found.get("threads"),
        "cpus": found.get("cpus"),
        "sipath": {"version": code.get("version"), "code": code.get("code_digest")},
        "pdk": {"name": graph.get("pdk"), "release": release.get("version")},
    }


def flow_names(opened: Mapping[str, Any]) -> list[str]:
    """The step names of the design's flow, as ``open_run`` lists them."""
    listed = opened.get("flow")
    names = []
    for entry in listed if isinstance(listed, list) else []:
        if isinstance(entry, Mapping):
            name = entry.get("name") or entry.get("step")
            if isinstance(name, str):
                names.append(name)
    return names
