# SPDX-License-Identifier: Apache-2.0
"""The command that gives a finished campaign the independent grade of its nomination."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Any

from pilot.cli import campaign
from pilot.controller.hold import Unheld
from pilot.controller.store import CampaignStore, StoreError
from pilot.evaluation.grader import LEVEL, RERUN, Graded, GradeError, grade_scopes, scopes

EXIT_OK = 0
EXIT_INVALID = 1
EXIT_USAGE = 2
EXIT_STOPPED = campaign.EXIT_STOPPED


def _fail(message: str, status: int) -> int:
    print(message, file=sys.stderr)
    return status


def _say(store: CampaignStore, done: Graded) -> None:
    payload = done.payload
    level = payload["level"] or "no level"
    eligible = "eligible" if payload["eligible"] else "not eligible"
    print(
        f"graded {store.campaign} in the {done.scope} scope: attempt {done.attempt}, "
        f"asked at {done.asked}, reached {level}, {eligible}"
    )
    print(f"{'verdict':<10} {payload['verdict']}")
    how = "" if done.appended else " (already recorded; nothing was written)"
    print(f"{'recorded':<10} event {done.sequence}{how}")
    if done.note:
        print(f"{'level':<10} not asked above {done.asked}: {done.note}")
    for line in _checks(store, payload["verdict"]):
        print(f"{'checks':<10} {line}")
    for cost in payload["costs"]:
        where = ", ".join(cost[m] for m in ("corner", "mode", "workload") if m in cost)
        name = f"{cost['metric']} ({where})" if where else cost["metric"]
        print(
            f"{'cost':<10} {name}: baseline {float(cost['baseline'])}, candidate "
            f"{float(cost['candidate'])} {cost['unit']}"
        )
    if done.resources:
        steps = ", ".join(
            f"{step.get('step')} {step.get('seconds')} s"
            + (f" and {step['peak_memory_mb']} MB at its peak" if "peak_memory_mb" in step else "")
            for step in done.resources.get("steps", [])
        )
        print(f"{'rerun':<10} {done.resources.get('wall_seconds')} s in all: {steps}")
    for problem in done.unusable:
        print(f"{'missing':<10} {problem}")
    if done.unusable:
        print(
            "no check could pass: the candidate's artifacts are not all at hand as the "
            "objects its report names"
            if done.asked == LEVEL
            else "no check could pass: what was run again was not shown to be the candidate's "
            "own objects"
        )


def _checks(store: CampaignStore, verdict: str) -> list[str]:
    """The checks of a recorded verdict, grouped by how they ended and at which level."""
    try:
        checks = store.get_record(verdict)["checks"]
    except (StoreError, KeyError, TypeError):
        return []
    groups: dict[str, list[str]] = {}
    for check in checks:
        at = f" at {check['achieved']}" if check["achieved"] else ""
        groups.setdefault(f"{check['status']}{at}", []).append(check["name"])
    return [f"{how}: {', '.join(names)}" for how, names in groups.items()]


def _grade(args: argparse.Namespace) -> int:
    root = Path(args.dir)
    try:
        store = CampaignStore.open(root)
    except StoreError as exc:
        return _fail(f"{args.dir}: {exc}", EXIT_INVALID)
    try:
        binding = campaign._binding(root)
        if not isinstance(binding.get("worker"), dict):
            return _fail(
                f"{args.dir}: no {campaign.BINDING}; the campaign was not started here, and "
                "the worker that holds its artifacts is not known",
                EXIT_USAGE,
            )
        try:
            worker = campaign._worker(root, store, binding)
        except (ValueError, TypeError, KeyError, AttributeError) as exc:
            return _fail(f"the worker's settings cannot be used: {exc}", EXIT_USAGE)
        wanted = scopes(store) if args.scope is None else [args.scope]
        # A worker that can run checks again says so by having the capability.
        again = worker if callable(getattr(worker, "regrade", None)) else None
        # One hold for the whole command, whichever scopes it grades.
        try:
            grade_scopes(
                store,
                worker.artifact,
                wanted,
                level=args.level,
                regrader=again,
                each=lambda done: _say(store, done),
            )
        except GradeError as exc:
            return _fail(f"{args.dir}: {exc}", EXIT_USAGE if exc.usage else EXIT_INVALID)
        except Unheld as exc:
            return _fail(
                f"stopped: {exc}\nrun the same command again when the other one has ended",
                EXIT_STOPPED,
            )
    finally:
        store.close()
    return EXIT_OK


def add_commands(commands: Any) -> None:
    out = commands.add_parser(
        "grade",
        help="grade the nomination of a finished campaign, independently of its search",
        description="Give the campaign in DIR the final grade of its locked nomination. "
        f"At level {LEVEL}: open the stored job reports of the nominated attempt and of the "
        "baseline, hold every artifact the candidate's report names to its digest and "
        "length, decide each check of the task and each cost of the objective from the "
        "reports again, write the verdict into the campaign's store and append the "
        f"final_grade event that cites it. Nothing is rerun. At level {RERUN}: do the same, "
        "and then have the worker run the nominated attempt's checks again in processes of "
        "their own, on the run the attempt left, which is only read. A check the rerun "
        f"decided is recorded at {RERUN} with the rerun's report and files as its evidence; "
        f"one it did not decide is read from the stored report and recorded at {LEVEL}; the "
        "candidate's side of each cost is what the rerun measured. A check passes only if "
        "it is stated as passed everywhere and the objects it was decided on are the "
        "candidate's; otherwise it is missing, failed or inconclusive, and the verdict makes "
        "nothing eligible. Without --level the grade is asked at the highest level the "
        f"worker can run the checks again at, which is {LEVEL} for a worker that runs "
        "nothing again; the reason is printed. One grade is recorded per grading scope, at "
        "one level: run again, the command reports the grade the ledger holds and writes "
        "nothing; interrupted, it finishes. "
        "Exit status: 0 graded, whatever the verdict says; 1 the campaign's ledger or store "
        "cannot be used, which includes a stored report that is gone or changed, or the "
        "rerun could not be made, and nothing was recorded; 2 usage, which includes a "
        "campaign with no nomination, one that nominated nothing, a scope the campaign does "
        "not permit, a level the worker cannot regrade the nomination at, and a scope that "
        "was already graded at another level; 4 another grade or export is at work on the "
        "campaign, and nothing was read or written.",
    )
    out.add_argument("dir", metavar="DIR")
    out.add_argument(
        "--scope",
        choices=("development", "final"),
        help="grade this scope only (default: every scope the campaign permits)",
    )
    out.add_argument(
        "--level",
        choices=(LEVEL, RERUN),
        help="the level to ask of every check (default: the highest the worker can run the "
        "nomination's checks again at)",
    )
    out.set_defaults(run=_grade)
