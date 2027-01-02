# SPDX-License-Identifier: Apache-2.0
"""Commands that write the offline evidence bundle of a campaign."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Any

from pilot.bundle.export import ExportError, export
from pilot.cli import campaign
from pilot.controller.store import CampaignStore, StoreError

EXIT_OK = 0
EXIT_INVALID = 1
EXIT_USAGE = 2


def _fail(message: str, status: int) -> int:
    print(message, file=sys.stderr)
    return status


def _export(args: argparse.Namespace) -> int:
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
        try:
            done = export(
                store, args.out, worker.artifact, withhold=args.withhold, review=args.review
            )
        except ExportError as exc:
            return _fail(f"{args.dir}: {exc}", EXIT_USAGE if exc.usage else EXIT_INVALID)
    finally:
        store.close()
    ledger = done.index["ledger"]
    included = len(done.index["artifacts"]) - done.withheld
    print(
        f"exported {done.index['campaign']} to {done.out}: events {ledger['first_sequence']}.."
        f"{ledger['last_sequence']}, {included} objects included, {done.withheld} withheld"
    )
    print(f"{'inventory':<10} {done.index['inventory']}")
    how = "" if done.appended else " (already recorded)"
    print(f"{'recorded':<10} event {done.sequence}{how}")
    print(f"{'review':<10} {done.review}")
    if done.redaction is not None:
        print(f"{'redaction':<10} {done.redaction}")
    return EXIT_OK


def add_commands(commands: Any) -> None:
    out = commands.add_parser(
        "export",
        help="write the offline evidence bundle of a graded campaign",
        description="Write the bundle of the campaign in DIR at OUT: the manifest, the ledger "
        "up to its last event that is not an export, every record those events cite, the "
        "verdicts and the artifacts, with an index that lists each object by role, digest and "
        "length. An artifact the worker keeps no file for is declared withheld. Append the "
        "export to the ledger and write the review record, which anchors the bundle, beside "
        "it: keep that record where the holder of the bundle cannot change it. Run again, the "
        "command writes the same bundle and records nothing twice; interrupted, it continues. "
        "Exit status: 0 exported, 1 the campaign's ledger or store cannot be used, 2 usage, "
        "which includes a campaign with no final grade and an OUT that holds something else.",
    )
    out.add_argument("--dir", required=True, metavar="DIR", help="the campaign directory")
    out.add_argument("--out", required=True, metavar="OUT", help="the bundle directory to write")
    out.add_argument(
        "--withhold",
        action="append",
        default=[],
        metavar="ROLE",
        help="make a restricted export: keep back every included object of this role, "
        "declare it withheld as private and write a redaction record (repeatable)",
    )
    out.add_argument(
        "--review",
        metavar="FILE",
        help="where to write the review record (default: OUT.review.json)",
    )
    out.set_defaults(run=_export)
