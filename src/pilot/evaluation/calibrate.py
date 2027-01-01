# SPDX-License-Identifier: Apache-2.0
"""Measure the noise floor of a fixture before anything is ranked on it.

Plan section 4, A5. In each thread profile the same frozen baseline is run
``repeats`` times at one seed and once at each of the other seeds, every run
fresh. Two ranges are reported per metric and per profile, and never pooled:

* the repeat range, over the runs at the repeated seed;
* the seed range, over the first scheduled run of each seed.

The composite log gain gets the same two ranges, every run measured against
one fixed reference: the first scheduled run of the repeated seed. The gating
tolerance is the larger of the two, and never less than what one reporting
step of every cost amounts to.

A run that fails, or fails a required check, is kept in the report and
leaves uncalibrated whatever it was needed for. Nothing is estimated around
a missing value.

``summarize`` is pure: it turns raw runs into a report. ``measure`` drives a
worker to produce the raw runs and can be interrupted and started again.
"""

from __future__ import annotations

import contextlib
import math
import time
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from pilot.canonical import digest
from pilot.contracts.manifest import execution_mismatch
from pilot.contracts.registry import contract_identity
from pilot.controller.grade import CONDITIONS, cost, failed_checks, log_gain
from pilot.workers.base import JobSpec, Worker, WorkerError, report_problem

SCHEMA = "pilot.calibration/v1"
FINAL = ("succeeded", "failed", "cancelled")
RETRIES = 2  # new runs made for one lost run in one call, after the first
LEASES = 64  # leases one scheduled run may ever use


class CalibrationError(Exception):
    """The calibration cannot be carried out or does not bind to a manifest."""


def schedule(repeated_seed: int, other_seeds: Sequence[int], repeats: int) -> list[tuple[int, int]]:
    """(seed, repeat) in the order the runs are made: the repeats first."""
    return [(repeated_seed, n) for n in range(repeats)] + [(seed, 0) for seed in other_seeds]


def plan_of(manifest: Mapping[str, Any], threads: Sequence[int], repeats: int) -> dict[str, Any]:
    seeds = list(manifest["measurement"]["seeds"])
    if len(seeds) < 2:
        raise CalibrationError("the manifest needs at least two seeds to measure a seed range")
    if repeats < 2:
        raise CalibrationError("a repeat range needs at least two runs")
    if not threads or len(set(threads)) != len(threads):
        raise CalibrationError("the thread profiles must be distinct")
    return {
        "threads": list(threads),
        "repeats": repeats,
        "repeated_seed": seeds[0],
        "other_seeds": seeds[1:],
    }


def unbound_task(task: Mapping[str, Any]) -> dict[str, Any]:
    """The task as it is before a tolerance report is bound to it."""
    return {**task, "tolerance_report": None}


def fixture_of(manifest: Mapping[str, Any], worker: str, config: Mapping[str, Any]) -> dict:
    platform = manifest["platform"]
    return {
        "source": dict(manifest["task"]["source"]),
        "platform": {
            "id": platform["id"],
            "version": platform["version"],
            "digest": digest(platform),
        },
        "task": digest(unbound_task(manifest["task"])),
        "worker": worker,
        "config": dict(config),
    }


# -- from raw runs to a report ------------------------------------------------


def _identity(metric: Mapping[str, Any]) -> tuple[Any, ...]:
    return (metric["name"], *(metric.get(member) for member in CONDITIONS))


def _spread(values: Sequence[float | None]) -> float | None:
    if not values or any(value is None for value in values):
        return None
    return max(values) - min(values)  # type: ignore[type-var,operator]


def _tolerance(*parts: float | None) -> float | None:
    repeat, seed, resolution = parts
    if repeat is None or seed is None:
        return None
    return max(repeat, seed, resolution or 0.0)


def _usable(task: Mapping[str, Any], run: Mapping[str, Any]) -> bool:
    report = run.get("report")
    return (
        run.get("state") == "succeeded"
        and report_problem(report) is None
        and not failed_checks(task, report)
    )


def _profile(
    manifest: Mapping[str, Any], plan: Mapping[str, Any], raw: Mapping[str, Any]
) -> tuple[dict[str, Any], Mapping[str, Any] | None]:
    """One profile of the report, and the job report of its reference run."""
    task = manifest["task"]
    objective = manifest["measurement"]["objective"]
    resolution = manifest["measurement"]["resolution"]
    runs = sorted(raw["runs"], key=lambda run: run["index"])
    usable = {run["index"]: _usable(task, run) for run in runs}
    repeated = [run for run in runs if run["seed"] == plan["repeated_seed"]]
    firsts = [run for run in runs if run["repeat"] == 0]
    complete = len(runs) == plan["repeats"] + len(plan["other_seeds"])

    first = runs[0] if runs else None
    reference_report = None
    reference = None
    if first is not None and usable[first["index"]]:
        costs = [cost(first["report"], wanted) for wanted in objective["costs"]]
        if all(value is not None for value in costs):
            reference_report = first["report"]
            reference = {
                "index": first["index"],
                "run": first["report"]["run"],
                "costs": [
                    {**wanted, "value": value}
                    for wanted, value in zip(objective["costs"], costs, strict=True)
                ],
            }

    gains: dict[int, float | None] = {}
    for run in runs:
        gains[run["index"]] = None
        if reference_report is not None and usable[run["index"]]:
            # A run that lacks a cost has no gain; it leaves the composite uncalibrated.
            with contextlib.suppress(ValueError):
                gains[run["index"]] = log_gain(objective, reference_report, run["report"])

    def values(identity: tuple[Any, ...], chosen: Sequence[Mapping[str, Any]]):
        out: list[float | None] = []
        for run in chosen:
            found = None
            if usable[run["index"]]:
                matching = [m for m in run["report"]["measurements"] if _identity(m) == identity]
                if len(matching) == 1 and matching[0]["unit"] == units[identity]:
                    found = matching[0]["value"]
            out.append(found)
        return out

    units: dict[tuple[Any, ...], str] = {}
    for run in runs:
        if usable[run["index"]]:
            for metric in run["report"]["measurements"]:
                units.setdefault(_identity(metric), metric["unit"])
    metrics = []
    for identity in sorted(units, key=lambda key: tuple(str(part or "") for part in key)):
        repeat_range = _spread(values(identity, repeated)) if complete else None
        seed_range = _spread(values(identity, firsts)) if complete else None
        step = resolution.get(identity[0])
        entry: dict[str, Any] = {"metric": identity[0], "unit": units[identity]}
        entry.update(
            {member: value for member, value in zip(CONDITIONS, identity[1:], strict=True) if value}
        )
        entry.update(
            calibrated=repeat_range is not None and seed_range is not None,
            repeat_range=repeat_range,
            seed_range=seed_range,
            resolution=step,
            tolerance=_tolerance(repeat_range, seed_range, step),
        )
        metrics.append(entry)

    gain_repeat = _spread([gains[run["index"]] for run in repeated]) if complete else None
    gain_seed = _spread([gains[run["index"]] for run in firsts]) if complete else None
    step = _gain_step(objective, resolution, reference_report)
    noise = {
        "calibrated": gain_repeat is not None and gain_seed is not None,
        "repeat_range": gain_repeat,
        "seed_range": gain_seed,
        "resolution": step,
        "tolerance": _tolerance(gain_repeat, gain_seed, step),
    }

    listed = []
    for run in runs:
        report = run.get("report")
        entry = {
            "index": run["index"],
            "seed": run["seed"],
            "repeat": run["repeat"],
            "job": run["job"],
            "state": run["state"],
            "usable": usable[run["index"]],
            "run": report["run"] if usable[run["index"]] else run.get("run"),
            "threads": run.get("threads"),
            "wall_seconds": run.get("wall_seconds"),
            "report": digest(report) if report_problem(report) is None else None,
            "measurements": list(report["measurements"]) if usable[run["index"]] else [],
            "log_gain": gains[run["index"]],
        }
        if run.get("code"):
            entry["code"] = run["code"]
        listed.append(entry)
    profile = {
        "threads": raw["threads"],
        "execution": raw["execution"],
        "reference": reference,
        "runs": listed,
        "metrics": metrics,
        "log_gain": noise,
    }
    return profile, reference_report


def _gain_step(
    objective: Mapping[str, Any],
    resolution: Mapping[str, float],
    reference: Mapping[str, Any] | None,
) -> float | None:
    """The log gain that one reporting step of every cost amounts to at the reference.

    A resolution is stated in the unit the metric is reported in, so each
    step is taken relative to the reported value, whatever unit the objective
    compares in.
    """
    if reference is None:
        return None
    terms = []
    for wanted in objective["costs"]:
        matching = [
            m
            for m in reference["measurements"]
            if m["name"] == wanted["metric"]
            and all(m.get(member) == wanted.get(member) for member in CONDITIONS)
        ]
        step = resolution.get(wanted["metric"])
        if len(matching) != 1 or step is None or matching[0]["value"] <= step:
            return None
        terms.append(-math.log1p(-step / matching[0]["value"]))
    return sum(terms) / len(terms)


def summarize(
    manifest: Mapping[str, Any],
    plan: Mapping[str, Any],
    profiles: Sequence[Mapping[str, Any]],
    worker: str,
    config: Mapping[str, Any],
    created: str,
    identifier: str | None = None,
) -> dict[str, Any]:
    """Build the calibration report from the raw runs of each thread profile."""
    objective = manifest["measurement"]["objective"]
    built, references = [], []
    for raw in profiles:
        profile, reference = _profile(manifest, plan, raw)
        built.append(profile)
        references.append(reference)
    between = []
    for profile, reference in zip(built[1:], references[1:], strict=True):
        gain = None
        if references[0] is not None and reference is not None:
            gain = log_gain(objective, references[0], reference)
        between.append(
            {"threads": profile["threads"], "against": built[0]["threads"], "log_gain": gain}
        )
    return {
        "schema": SCHEMA,
        "id": identifier or f"{manifest['campaign']}-noise",
        "created": created,
        "contracts": contract_identity(),
        "fixture": fixture_of(manifest, worker, config),
        "objective": [dict(wanted) for wanted in objective["costs"]],
        "resolution": dict(manifest["measurement"]["resolution"]),
        "plan": dict(plan),
        "profiles": built,
        "between_profiles": between,
        "gating": [
            {"threads": profile["threads"], "log_gain": profile["log_gain"]["tolerance"]}
            for profile in built
        ],
    }


# -- binding a report to a manifest --------------------------------------------


def binding_problems(
    manifest: Mapping[str, Any], report: Mapping[str, Any], worker: str | None = None
) -> list[str]:
    """Why this calibration report does not stand behind this manifest. Empty if it does.

    The report must be the one the task cites, must have measured this task,
    platform and objective over the manifest's own seeds, and must hold a
    calibrated profile whose effective environment is the one the manifest
    declares. The objective's tolerance must be that profile's gating
    tolerance, no smaller. ``worker`` names the kind of worker the campaign
    runs on; the report must have been measured with the same kind, because a
    simulated worker reports whatever environment it is told to.
    """
    problems = []
    task, measurement = manifest["task"], manifest["measurement"]
    if task["tolerance_report"] != digest(report):
        problems.append("the task cites another tolerance report")
    fixture = report["fixture"]
    if worker is not None and fixture["worker"] != worker:
        problems.append(
            f"the report was measured with worker '{fixture['worker']}', not '{worker}'"
        )
    seeds = list(measurement["seeds"])
    plan = report["plan"]
    if [plan["repeated_seed"], *plan["other_seeds"]] != seeds:
        problems.append("the report was measured over other seeds than the manifest's")
    if fixture["task"] != digest(unbound_task(task)):
        problems.append("the report was measured for another task")
    if fixture["platform"]["digest"] != digest(manifest["platform"]):
        problems.append("the report was measured on another platform profile")
    if report["objective"] != [dict(wanted) for wanted in measurement["objective"]["costs"]]:
        problems.append("the report was measured for another objective")
    if report["resolution"] != dict(measurement["resolution"]):
        problems.append("the report was measured at another reporting resolution")
    matching = [
        profile
        for profile in report["profiles"]
        if not execution_mismatch(manifest["execution"], profile["execution"])
    ]
    if not matching:
        problems.append("no profile of the report was run in the manifest's environment")
        return problems
    tolerance = matching[0]["log_gain"]["tolerance"]
    if tolerance is None:
        problems.append("the composite log gain is not calibrated in the manifest's profile")
    elif measurement["objective"]["tolerance"] < tolerance:
        problems.append("the objective's tolerance is below the measured gating tolerance")
    return problems


# -- making the runs -------------------------------------------------------------


def measure(
    manifest: Mapping[str, Any],
    plan: Mapping[str, Any],
    workers: Callable[[int], Worker],
    config: Mapping[str, Any] | None = None,
    poll_seconds: float = 1.0,
    progress: Callable[[str], None] = lambda line: None,
    sleep: Callable[[float], None] = time.sleep,
    setup: Any = None,
) -> list[dict[str, Any]]:
    """Run the schedule in every thread profile and return the raw runs.

    ``workers(threads)`` builds the worker of a profile. A lease is a function
    of the profile, seed and repeat, and of what the runs are made with: the
    manifest, ``setup`` (whatever the caller says configures its workers) and
    the environment the worker reports. So calling this again with the same
    workers picks up the runs already made instead of repeating them, and
    calling it after the settings or the tool image changed starts afresh
    instead of mixing old runs into a report about the new environment.
    Every job gets its own lease and so its own fresh run: nothing is reused.

    A run lost to a transient fault of the infrastructure is made again under
    a lease of its own, up to ``RETRIES`` times in one call. Calling again
    walks past the lost ones and tries again, so an outage that has ended
    never leaves a profile that cannot be completed.
    """
    config = dict(config or {})
    identity = digest(manifest)
    profiles = []
    for threads in plan["threads"]:
        worker = workers(threads)
        execution = worker.environment()
        if execution["threads_per_trial"] != threads:
            raise CalibrationError(f"the worker did not come up with {threads} threads")
        made_with = digest({"manifest": identity, "setup": setup, "execution": execution})
        tag = made_with.rpartition(":")[2][:12]
        runs = []
        order = schedule(plan["repeated_seed"], plan["other_seeds"], plan["repeats"])
        for index, (seed, repeat) in enumerate(order):
            spec = JobSpec(
                manifest["campaign"], identity, f"cal.{index}", "baseline", None, config, seed
            )
            status, made = None, 0
            for again in range(LEASES):
                lease = f"cal-{tag}-t{threads}-s{seed}-r{repeat}" + (f"-a{again}" if again else "")
                try:
                    held = worker.lookup(lease)
                    if held is None:
                        if made > RETRIES:
                            break  # enough new runs for one call; the last lost one stands
                        made += 1
                        held = worker.submit(lease, spec)
                    while held.state not in FINAL:
                        sleep(poll_seconds)
                        held = worker.poll(held.job)
                except WorkerError as exc:
                    raise CalibrationError(f"{lease}: {exc}") from None
                status = held
                if not (status.state == "failed" and status.transient):
                    break
                progress(f"threads={threads} seed={seed} repeat={repeat}: lost ({status.code})")
            assert status is not None  # the first lease is always looked up or made
            details = getattr(worker, "details", lambda job: {})(status.job)
            run = {
                "index": index,
                "seed": seed,
                "repeat": repeat,
                "job": status.job,
                "state": status.state,
                "code": status.code,
                "run": details.get("run"),
                "threads": details.get("threads"),
                "wall_seconds": status.costs.get("wall_seconds"),
                "report": status.report,
            }
            runs.append(run)
            progress(
                f"threads={threads} seed={seed} repeat={repeat}: {status.state}"
                + (f" ({status.code})" if status.code else "")
            )
        profiles.append({"threads": threads, "execution": execution, "runs": runs})
    return profiles
