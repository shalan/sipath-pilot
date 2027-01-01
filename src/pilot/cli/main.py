# SPDX-License-Identifier: Apache-2.0
"""The ``pilot`` command.

Everything here works offline, with no EDA tool, no model and no network:
validating records, listing contracts, computing digests, running a campaign
against the simulated worker, resuming and inspecting it, and qualifying a
policy. ``grade``, ``export`` and ``verify`` arrive with the components that
implement them.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Iterable, Sequence
from pathlib import Path

from pilot import __version__
from pilot.canonical import FormatError, digest, strict_loads
from pilot.cli import campaign
from pilot.contracts import Issue, check_text, record_ids
from pilot.contracts.registry import load_schema

EXIT_OK = 0
EXIT_INVALID = 1
EXIT_USAGE = 2


def _files(paths: Iterable[str]) -> list[Path]:
    out: list[Path] = []
    for text in paths:
        path = Path(text)
        if path.is_dir():
            out.extend(sorted(p for p in path.rglob("*.json") if p.is_file()))
        else:
            out.append(path)
    return out


def _record_id(data: bytes) -> str | None:
    try:
        value = strict_loads(data)
    except FormatError:
        return None
    schema = value.get("schema") if isinstance(value, dict) else None
    return schema if isinstance(schema, str) else None


def _validate(args: argparse.Namespace) -> int:
    reports = []
    status = EXIT_OK
    for path in _files(args.paths):
        try:
            data = path.read_bytes()
        except OSError as exc:
            print(f"{path}: cannot read: {exc.strerror}", file=sys.stderr)
            return EXIT_USAGE
        issues: list[Issue] = check_text(data, args.expect)
        if issues:
            status = EXIT_INVALID
        reports.append((path, _record_id(data), issues))
    if not reports:
        print("no files to validate", file=sys.stderr)
        return EXIT_USAGE

    if args.format == "json":
        payload = [
            {
                "path": str(path),
                "schema": record_id,
                "valid": not issues,
                "issues": [issue.as_dict() for issue in issues],
            }
            for path, record_id, issues in reports
        ]
        json.dump(payload, sys.stdout, indent=2)
        sys.stdout.write("\n")
        return status

    for path, record_id, issues in reports:
        if not issues:
            print(f"{path}: ok ({record_id})")
            continue
        print(f"{path}: invalid")
        for issue in issues:
            where = issue.pointer or "/"
            print(f"  {issue.stage:<8} {issue.code:<32} {where}  {issue.message}")
    return status


def _schemas(args: argparse.Namespace) -> int:
    rows = [(record_id, digest(load_schema(record_id))) for record_id in record_ids()]
    if args.format == "json":
        json.dump([{"schema": r, "digest": d} for r, d in rows], sys.stdout, indent=2)
        sys.stdout.write("\n")
    else:
        for record_id, schema_digest in rows:
            print(f"{record_id:<26} {schema_digest}")
    return EXIT_OK


def _digest(args: argparse.Namespace) -> int:
    try:
        value = strict_loads(Path(args.path).read_bytes())
    except OSError as exc:
        print(f"{args.path}: cannot read: {exc.strerror}", file=sys.stderr)
        return EXIT_USAGE
    except FormatError as exc:
        print(f"{args.path}: {exc}", file=sys.stderr)
        return EXIT_INVALID
    print(digest(value))
    return EXIT_OK


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="pilot",
        description="SiPath Pilot: contract tools and the offline campaign harness.",
    )
    parser.add_argument("--version", action="version", version=f"pilot {__version__}")
    commands = parser.add_subparsers(dest="command", required=True)

    validate = commands.add_parser(
        "validate",
        help="check records against their schemas and cross-field rules",
        description="Validate JSON records. A directory is searched for *.json files. "
        "Exit status: 0 all valid, 1 at least one invalid, 2 a path could not be read.",
    )
    validate.add_argument("paths", nargs="+", metavar="PATH")
    validate.add_argument(
        "--expect",
        metavar="SCHEMA",
        choices=record_ids(),
        help="accept only this contract, for example pilot.campaign/v1",
    )
    validate.add_argument("--format", choices=("text", "json"), default="text")
    validate.set_defaults(run=_validate)

    schemas = commands.add_parser(
        "schemas",
        help="list the contracts this build understands, with their digests",
    )
    schemas.add_argument("--format", choices=("text", "json"), default="text")
    schemas.set_defaults(run=_schemas)

    one = commands.add_parser(
        "digest",
        help="print the canonical SHA-256 digest of a JSON file",
    )
    one.add_argument("path", metavar="PATH")
    one.set_defaults(run=_digest)
    campaign.add_commands(commands)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    words = list(sys.argv[1:] if argv is None else argv)
    policy: list[str] | None = None
    if "--" in words:
        # Everything after '--' is a policy command, never an option of ours.
        split = words.index("--")
        words, policy = words[:split], words[split + 1 :]
    parser = build_parser()
    args = parser.parse_args(words)
    if getattr(args, "takes_policy", False):
        args.policy = policy or []
    elif policy is not None:
        parser.error(f"'{args.command}' takes no policy command after '--'")
    return args.run(args)


if __name__ == "__main__":
    sys.exit(main())
