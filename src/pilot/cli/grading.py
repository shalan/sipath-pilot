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
from pilot.evaluation.grader import LEVEL, Graded, GradeError, grade, scopes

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
        f"{level}, {eligible}"
    )
    print(f"{'verdict':<10} {payload['verdict']}")
    how = "" if done.appended else " (already recorded; nothing was written)"
    print(f"{'recorded':<10} event {done.sequence}{how}")
    for cost in payload["costs"]:
        where = ", ".join(cost[m] for m in ("corner", "mode", "workload") if m in cost)
        name = f"{cost['metric']} ({where})" if where else cost["metric"]
        print(
            f"{'cost':<10} {name}: baseline {float(cost['baseline'])}, candidate "
            f"{float(cost['candidate'])} {cost['unit']}"
        )
    for problem in done.unusable:
        print(f"{'missing':<10} {problem}")
    if done.unusable:
        print(
            "no check could pass: the candidate's artifacts are not all at hand as the "
            "objects its report names"
        )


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
        for scope in wanted:
            try:
                done = grade(store, worker.artifact, scope)
            except GradeError as exc:
                return _fail(f"{args.dir}: {exc}", EXIT_USAGE if exc.usage else EXIT_INVALID)
            except Unheld as exc:
                return _fail(
                    f"stopped: {exc}\nrun the same command again when the other one has ended",
                    EXIT_STOPPED,
                )
            _say(store, done)
    finally:
        store.close()
    return EXIT_OK


def add_commands(commands: Any) -> None:
    out = commands.add_parser(
        "grade",
        help="grade the nomination of a finished campaign, independently of its search",
        description="Give the campaign in DIR the final grade of its locked nomination, at "
        f"level {LEVEL}: open the stored job reports of the nominated attempt and of the "
        "baseline, hold every artifact the candidate's report names to its digest and "
        "length, decide each check of the task and each cost of the objective from the "
        "reports again, write the verdict into the campaign's store and append the "
        "final_grade event that cites it. Nothing is rerun. A check passes only if the "
        "report states it as passed everywhere and every artifact is at hand as the object "
        "the report names; otherwise it is missing, failed or inconclusive, and the verdict "
        "makes nothing eligible. One grade is recorded per grading scope: run again, the "
        "command reports the grade the ledger holds and writes nothing; interrupted, it "
        "finishes. "
        "Exit status: 0 graded, whatever the verdict says; 1 the campaign's ledger or store "
        "cannot be used, which includes a stored report that is gone or changed; 2 usage, "
        "which includes a campaign with no nomination, one that nominated nothing and a "
        "scope the campaign does not permit; 4 another grade or export is at work on the "
        "campaign, and nothing was read or written.",
    )
    out.add_argument("dir", metavar="DIR")
    out.add_argument(
        "--scope",
        choices=("development", "final"),
        help="grade this scope only (default: every scope the campaign permits)",
    )
    out.set_defaults(run=_grade)
