# SPDX-License-Identifier: Apache-2.0
"""Commands that write the offline evidence bundle of a campaign and verify one."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from pilot.bundle.export import ExportError, export
from pilot.bundle.verify import FAILED, Result, counted, verify
from pilot.cli import campaign
from pilot.controller.hold import Unheld
from pilot.controller.store import CampaignStore, StoreError

EXIT_OK = 0
EXIT_INVALID = 1
EXIT_USAGE = 2
EXIT_STOPPED = campaign.EXIT_STOPPED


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
        except Unheld as exc:
            return _fail(
                f"stopped: {exc}\nrun the same command again when the other one has ended",
                EXIT_STOPPED,
            )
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


def _line(name: str, result: Result) -> str:
    status = "FAILED" if result.status == FAILED else result.status
    detail = result.detail if result.where is None else f"{result.where}: {result.detail}"
    return f"{name:<10} {status:<12} {detail}"


def _verify(args: argparse.Namespace) -> int:
    root = Path(args.bundle)
    if not root.is_dir():
        return _fail(f"{args.bundle}: not a directory", EXIT_USAGE)
    if args.redaction is not None and args.review is None:
        return _fail("--redaction is checked against a review record; give --review", EXIT_USAGE)
    records: list[bytes | None] = []
    for given in (args.review, args.redaction):
        try:
            records.append(None if given is None else Path(given).read_bytes())
        except OSError as exc:
            return _fail(f"{given}: cannot read: {exc.strerror}", EXIT_USAGE)
    report = verify(root, *records)
    if args.format == "json":
        json.dump(report.as_dict(), sys.stdout, indent=2)
        sys.stdout.write("\n")
        return EXIT_OK if report.verified else EXIT_INVALID
    campaign = "" if report.campaign is None else f"  (campaign {report.campaign})"
    print(f"{'bundle':<10} {report.bundle}{campaign}")
    print(_line("integrity", report.integrity))
    print(_line("anchor", report.anchor))
    print(_line("evidence", report.evidence))
    if not report.verified:
        print("not verified")
        return EXIT_INVALID
    if not report.anchored:
        print("consistent with itself; not anchored to a review record")
    elif report.withheld:
        print(f"verified; {counted(report.withheld)} withheld, so this is not a full offline audit")
    else:
        print("verified: a full offline audit")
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
        "Nothing the command did not write is written over: an OUT, a review record or a "
        "redaction record that holds anything but what this export writes is refused and "
        "left as it is, and so is a bundle in place that was cut or changed. One grade or "
        "export at a time works on a campaign; a second is refused at once. "
        "Exit status: 0 exported, 1 the campaign's ledger or store cannot be used, 2 usage, "
        "which includes a campaign with no final grade, an OUT that holds something else, "
        "an OUT in the campaign directory and a review record in the bundle or in the place "
        "of the redaction record, 4 another grade or export is at work on the campaign.",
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
        help="where to write the review record, outside the bundle (default: OUT.review.json)",
    )
    out.set_defaults(run=_export)

    check = commands.add_parser(
        "verify",
        help="check an evidence bundle offline, against its review record",
        description="Check the bundle directory BUNDLE with nothing but the bundle: no "
        "campaign database, no worker, no network. Three results are reported separately. "
        "Integrity: the index, the manifest, the chain of the ledger and every included file "
        "are what the index states, and the events are a history a controller writes. "
        "Anchor: the bundle is the one the review record retains; without --review this is "
        "not checked and the bundle is only shown consistent with itself. Evidence: every "
        "reference resolves; an object declared as withheld resolves, is unverified, and "
        "keeps the bundle from being a full offline audit. A failure names the first "
        "event, member or path that is wrong. "
        "Exit status: 0 nothing that was checked failed, 1 a check failed, 2 the bundle is "
        "not a directory or a record given cannot be read.",
    )
    check.add_argument("bundle", metavar="BUNDLE")
    check.add_argument(
        "--review",
        metavar="RECORD",
        help="the review record kept outside the bundle (pilot.review-record/v1)",
    )
    check.add_argument(
        "--redaction",
        metavar="RECORD",
        help="the redaction record of a restricted export, which its review record cites",
    )
    check.add_argument("--format", choices=("text", "json"), default="text")
    check.set_defaults(run=_verify)
