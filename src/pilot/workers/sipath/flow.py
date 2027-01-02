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
import posixpath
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
        # A choice is a list of values, and each is held to everything SiPath
        # says of the parameter: its type and bounds as well as its enumeration.
        values = knob.get("values", [])
        allowed = described.get("enum")
        if isinstance(allowed, list):
            extra = [value for value in values if value not in allowed]
            if extra:
                problems.append(f"SiPath does not accept {extra}")
        for value in values:
            problems.extend(_value_problems(value, described, accepted))
    return problems


def _value_problems(value: Any, described: Mapping[str, Any], accepted: set[str]) -> list[str]:
    """Why one value is not one SiPath's parameter takes: its type, then its bounds."""
    if isinstance(value, bool):
        kinds = {"boolean"}
    elif isinstance(value, int):
        kinds = {"integer", "number"}
    elif isinstance(value, float):
        kinds = {"number"}
    else:
        kinds = {"string"}
    if accepted and not accepted & kinds:
        return [f"SiPath takes {sorted(accepted)}, the profile offers {value!r}"]
    if not _number(value):
        return []
    problems = []
    low, high = described.get("minimum"), described.get("maximum")
    above, below = described.get("exclusiveMinimum"), described.get("exclusiveMaximum")
    if (_number(low) and value < low) or (_number(above) and value <= above):
        problems.append(f"the profile offers {value!r}, below what SiPath takes")
    if (_number(high) and value > high) or (_number(below) and value >= below):
        problems.append(f"the profile offers {value!r}, above what SiPath takes")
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


def chain_problem(
    chain: Sequence[Mapping[str, Any]],
    done: Sequence[Mapping[str, Any]],
    graph: Mapping[str, Any],
) -> str | None:
    """Why the attempt graph does not show the steps this job ran. None if it does.

    ``done`` is what the runner saw: each step it ran, how that step's job
    ended and the attempt it selected. The chain must be exactly the steps
    that completed, in order: one selected attempt per step, each the one
    its job named, each the child of the one before, and the last of them
    the head SiPath recorded for the run. Anything else is a graph of
    something other than this job, and nothing is measured from it.

    The chain is what SiPath's server answered. ``graph`` is what SiPath
    wrote into the run directory, which is what is archived. The two must
    tell one story: every attempt of the chain is in the stored graph under
    the same identifier, with the same step, status, parent, parameters and
    metrics, and the graph names it as the attempt its step selected.
    """
    ran = [entry for entry in done if entry.get("status") == "done" and entry.get("selected")]
    if len(chain) != len(ran):
        return f"the selected chain holds {len(chain)} attempts for {len(ran)} completed steps"
    previous = None
    for attempt, entry in zip(chain, ran, strict=True):
        name = entry["step"]
        if attempt.get("id") != entry["selected"] or attempt.get("step") != name:
            return f"step '{name}': the chain holds another attempt than the one its job selected"
        if attempt.get("status") != "selected":
            return f"step '{name}': its attempt is recorded as '{attempt.get('status')}'"
        if attempt.get("parent") != previous:
            return f"step '{name}': its attempt does not follow the step before it"
        previous = attempt["id"]
    if graph.get("head") != previous:
        return "the head SiPath recorded for the run is not the last attempt this job selected"
    return _stored_problem(chain, graph)


STORED = ("step", "status", "parent", "params", "metrics")


def _stored_problem(chain: Sequence[Mapping[str, Any]], graph: Mapping[str, Any]) -> str | None:
    """Why the graph in the run directory is not the chain the server answered with."""
    listed = graph.get("attempts")
    if isinstance(listed, Mapping):
        # A graph that keeps its attempts by identifier must keep each under its own.
        for key, entry in listed.items():
            if not isinstance(entry, Mapping) or not same_json(entry.get("id"), key):
                return "the stored graph keeps an attempt under another identifier than its own"
        listed = list(listed.values())
    if not isinstance(listed, list):
        return "the stored graph lists no attempts" if chain else None
    stored: dict[str, Any] = {}
    for entry in listed:
        if not isinstance(entry, Mapping) or not isinstance(entry.get("id"), str):
            return "the stored graph holds an attempt without an identifier"
        if entry["id"] in stored:
            return "the stored graph's attempts are not distinct records"
        stored[entry["id"]] = entry
    steps = graph.get("steps")
    for attempt in chain:
        name = attempt.get("step")
        identifier = attempt.get("id")
        kept = stored.get(identifier) if isinstance(identifier, str) else None
        if kept is None:
            return f"step '{name}': the stored graph does not hold the selected attempt"
        for member in STORED:
            if not same_json(kept.get(member), attempt.get(member)):
                return (
                    f"step '{name}': the stored graph records another {member} "
                    "for the selected attempt than the server reported"
                )
        chosen = steps.get(name) if isinstance(steps, Mapping) else None
        if not isinstance(chosen, Mapping) or not same_json(chosen.get("selected"), identifier):
            return f"step '{name}': the stored graph does not name this attempt as selected"
    return None


def same_json(one: Any, other: Any) -> bool:
    """Whether two values read from JSON are the same JSON value.

    Python's own equality is not that: it takes ``True`` for 1 and ``False``
    for 0, so a graph that records a seed as ``true`` would equal a report
    of seed 1. Here true, false and null equal only themselves, a string
    only a string, and a number only a number of the same value, in
    whichever spelling (1 and 1.0 are one number). Objects are the same when
    they have the same keys with the same values, arrays when they have the
    same values in the same order. Anything that is not JSON equals nothing.
    """
    if one is None or other is None or isinstance(one, bool) or isinstance(other, bool):
        return one is other
    if isinstance(one, str) or isinstance(other, str):
        return isinstance(one, str) and isinstance(other, str) and one == other
    if isinstance(one, int | float) or isinstance(other, int | float):
        return isinstance(one, int | float) and isinstance(other, int | float) and one == other
    if isinstance(one, Mapping) or isinstance(other, Mapping):
        return (
            isinstance(one, Mapping)
            and isinstance(other, Mapping)
            and len(one) == len(other)
            and all(key in other and same_json(value, other[key]) for key, value in one.items())
        )
    if isinstance(one, list) and isinstance(other, list):
        return len(one) == len(other) and all(map(same_json, one, other))
    return False


def promoted(chain: Sequence[Mapping[str, Any]], flow: Sequence[str]) -> bool:
    """Whether the candidate advanced past placement: a later step was started."""
    if PLACEMENT not in flow:
        return False
    later = set(flow[flow.index(PLACEMENT) + 1 :])
    return any(attempt.get("step") in later for attempt in chain)


def _whole(value: Any) -> bool:
    return isinstance(value, int) or (isinstance(value, float) and value.is_integer())


def _same(asked: Any, found: Any) -> bool:
    """Whether the value a run recorded is the value it was asked to use.

    A whole number is compared exactly, whichever of the two forms it was
    written in: a seed one off is another seed, and 2000000001.0 is not
    2000000000. Only two values that are not whole are allowed the rounding
    of a decimal fraction.
    """
    if _number(asked) and _number(found):
        if _whole(asked) or _whole(found):
            return asked == found
        return math.isclose(asked, found, rel_tol=1e-9, abs_tol=1e-12)
    return type(asked) is type(found) and asked == found


def applied_seed(chain: Sequence[Mapping[str, Any]], seed_parameters: Sequence[str]) -> int | None:
    """The seed a run recorded, if every seed parameter recorded the same whole number.

    None if the worker sets no parameter from the seed, if a step that takes
    one has no attempt in the chain, or if the recorded values are not one
    integer. A run without an established seed says nothing about seeds.
    """
    by_step = {attempt.get("step"): attempt for attempt in chain}
    found: set[int] = set()
    for name in seed_parameters:
        step, parameter = split_knob(name)
        attempt = by_step.get(step)
        recorded = attempt.get("params") if isinstance(attempt, Mapping) else None
        value = recorded.get(parameter) if isinstance(recorded, Mapping) else None
        if isinstance(value, bool) or not _number(value) or not _whole(value):
            return None
        found.add(int(value))
    return found.pop() if len(found) == 1 else None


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
        fraction = profile.get("power_activity_coverage")
        if _fraction(fraction):  # a share of the design's pins; anything else is not one
            out.append(_metric("activity_coverage", fraction, "ratio", **conditions))
        if _number(average) and _number(period):
            # W x ns = nJ; one clock cycle of the supplied workload.
            out.append(_metric("energy_per_cycle", average * period * 1000.0, "pJ", **conditions))
    return [metric for metric in out if metric is not None]


def _fraction(value: Any) -> bool:
    return _number(value) and 0.0 <= value <= 1.0


def coverage_ok(chain: Sequence[Mapping[str, Any]], minimum: float) -> bool | None:
    """Whether the workload annotated enough of the design. None without a power profile.

    The coverage is a share of the design's pins, so it is a finite number
    from 0 to 1. A profile that states anything else has not stated its
    coverage, and does not pass, however large the number.
    """
    for attempt in reversed(chain):
        metrics = attempt.get("metrics") or {}
        if "power_activity_coverage" in metrics or "power_activity_total_w" in metrics:
            fraction = metrics.get("power_activity_coverage")
            return _fraction(fraction) and fraction >= minimum
    return None


# -- what SiPath says about a run -----------------------------------------

PROVENANCE = ("image", "platform", "threads", "cpus", "sipath", "pdk", "pdk_match", "runtime")
"""The members that must be the same in the preflight probe and in every job."""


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
        # Whether the installed PDK is the release SiPath locks, as SiPath said it.
        # Only a plain true is a yes: absent, null, 1 and "true" are not.
        "pdk_match": release.get("match"),
    }


PDK_UNCONFIRMED = (
    "SiPath did not confirm that the PDK is the release it locks: "
    "the run's record must say so with a plain true"
)


def provenance_problems(found: Mapping[str, Any], expected: Mapping[str, Any]) -> list[str]:
    """Why a job's run is not comparable with the probe that admitted it. Empty if it is."""
    problems = []
    if found.get("pdk_match") is not True:
        problems.append(PDK_UNCONFIRMED)
    differs = sorted(key for key in PROVENANCE if found.get(key) != expected.get(key))
    if differs:
        problems.append(
            "the run's environment differs from the one verified at preflight: "
            + ", ".join(differs)
        )
    return problems


# -- what a run was made from ---------------------------------------------

# The member of a power activity attempt's outputs that names its record.
ACTIVITY_RECORD = "power_activity"


def inputs_of(graph: Mapping[str, Any]) -> dict[str, Any]:
    """What SiPath resolved a run from, in a form that names no place on this machine.

    SiPath records, in the run's graph, a digest of the resolved design
    description and the content hash of every input file it read: the RTL,
    the constraints, the PDK views, its own decks. The files are listed here
    by name and content, without their directories.

    ``description`` is SiPath's own digest. It covers the design file's
    settings, so a change behind an unchanged design path shows. It also
    covers the places the design was resolved to, so it is the same only
    where the design and SiPath are installed in the same places.
    """
    recorded = graph.get("inputs")
    recorded = recorded if isinstance(recorded, Mapping) else {}
    files = recorded.get("files")
    listed = sorted(
        [posixpath.basename(str(path)), content]
        for path, content in (files.items() if isinstance(files, Mapping) else ())
        if isinstance(content, str) and content
    )
    name, description = graph.get("design"), recorded.get("design")
    return {
        "design": name if isinstance(name, str) else None,
        "description": description if isinstance(description, str) else None,
        "files": listed,
    }


def _among(stated: Any, contents: Sequence[str]) -> bool:
    """Whether a frozen sha256 digest is the content of one of the run's input files.

    SiPath keeps the leading digits of a file's sha256. The comparison is
    over the digits it kept, and never over fewer than sixteen.
    """
    digits = stated.partition(":")[2] if isinstance(stated, str) else ""
    return any(len(content) >= 16 and digits.startswith(content) for content in contents)


def source_problems(task: Mapping[str, Any], inputs: Mapping[str, Any]) -> list[str]:
    """Why a run was not made from what the task froze. Empty if it was.

    The task states the digest of the design source and of the
    implementation constraints. A run stands for the task only if SiPath
    read files with exactly those contents. Without this, a worker pointed
    at another design, or at an edited file under the same name, would
    produce results the campaign takes for its own.
    """
    contents = [content for _, content in inputs.get("files", [])]
    if inputs.get("description") is None or not contents:
        return ["SiPath recorded no inputs for the run, so nothing shows what it was made from"]
    problems = []
    if not _among(task["source"]["digest"], contents):
        problems.append("no input of the run has the content the task freezes as its source")
    constraints = task.get("constraints", {}).get("implementation_sdc")
    if constraints is not None and not _among(constraints, contents):
        problems.append(
            "no input of the run has the content the task freezes as its implementation constraints"
        )
    return problems


def activity_testbench(
    chain: Sequence[Mapping[str, Any]], records: Mapping[str, Mapping[str, Any]]
) -> str | None:
    """The sha256 of the testbench that drove the run's workload, or None if none is recorded.

    ``records`` maps an attempt to the activity record SiPath's power plugin
    wrote for it, as read by the caller.
    """
    for attempt in reversed(chain):
        record = records.get(str(attempt.get("id")))
        simulation = record.get("simulation") if isinstance(record, Mapping) else None
        stated = simulation.get("testbench") if isinstance(simulation, Mapping) else None
        if isinstance(stated, list) and len(stated) == 2 and isinstance(stated[1], str):
            return stated[1]
    return None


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
