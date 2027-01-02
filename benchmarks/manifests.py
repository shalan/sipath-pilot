# SPDX-License-Identifier: Apache-2.0
"""Build the campaign manifest of a fixture from what is installed here.

A manifest freezes identities: the design sources, the PDK files, the tool
image, the machine. None of those can be written by hand and stay true, so
they are read:

* the design sources and the locked PDK release, from the SiPath package the
  given interpreter imports;
* the PDK files the flow reads, from the installed PDK tree;
* the execution environment, from SiPath itself: the worker runs the first
  step of the flow and reads the provenance SiPath records.

What differs between platforms and fixtures is data: a platform table and a
fixture table, which ``sky130.py`` and ``ihp.py`` hold. This module holds
what is common, and the command both scripts run.

A platform table:

    id          the platform profile's identifier
    family      the PDK's entry in SiPath's toolchain lock
    variant     the PDK tree under the PDK root, and the PDK's name
    source      what the lock's release is a release of
    library     the standard-cell library
    libraries   the library's files the flow reads, from the tree
    corners     the signoff corners
    rules       the extraction rule files, from the tree
    decks       per deck, where it is kept ("pdk" or "sipath") and its path
    knobs       what a policy may be allowed to change

A fixture table:

    design      SiPath's example of that name; None when a design file says
    sources     the design's files, in the SiPath package
    beside      the files read from beside a design file, when one is given
    source      the identifier and the top module of the design
    ports       the interface, as the source declares it
    clock       the clock of the implementation constraints
    reset       the reset, if the design has one
    reference   the name of the grading reference
    required    the checks a result must pass
    reported    the checks that are reported and not required
    workload    the visible workload, if there is one
    power_corner  the corner its power is profiled at
    costs       the objective
    resolution  the reporting resolution of each metric gated or ranked on
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

from pilot import __version__
from pilot.canonical import digest
from pilot.contracts import check_record
from pilot.evaluation.calibrate import binding_problems
from pilot.workers.sipath import SiPathWorker
from pilot.workers.sipath.binding import files_digest

MODE = "func"
KNOBS = [
    {"name": "place.density", "type": "number", "min": 0.45, "max": 0.85},
    {"name": "place.timing_driven", "type": "boolean"},
]


def sha256_file(path: Path) -> str:
    sha = hashlib.sha256()
    with open(path, "rb") as source:
        while block := source.read(1 << 20):
            sha.update(block)
    return "sha256:" + sha.hexdigest()


def sha256_files(root: Path, names: list[str]) -> str:
    """One digest for a set of files: the digest of their names and digests.

    The worker holds the profile to this form at its probe, with the names
    the worker's settings give it (``platform_files``).
    """
    return files_digest({name: sha256_file(root / name) for name in sorted(names)})


def sipath_package(python: str) -> tuple[Path, dict[str, Any]]:
    """Where the interpreter's SiPath package lives, and its toolchain lock."""
    code = "import os, sipath; print(os.path.dirname(os.path.abspath(sipath.__file__)))"
    found = subprocess.run(
        [python, "-c", code], capture_output=True, text=True, check=True, timeout=60
    )
    package = Path(found.stdout.strip())
    return package, json.loads((package / "toolchain.json").read_text(encoding="utf-8"))


def stated_release(tree: Path) -> str:
    """What an installed tree says of its release.

    open_pdks writes a ``SOURCES`` file into the tree. The IHP tree has none:
    its release is the ``versions/<release>`` directory it is installed under.
    """
    sources = tree / "SOURCES"
    recorded = sources.read_text(encoding="utf-8") if sources.exists() else ""
    return recorded + "\n" + tree.resolve().as_posix()


def platform(
    table: dict[str, Any], pdk_root: Path, package: Path, lock: dict[str, Any]
) -> dict[str, Any]:
    """The platform profile of an installed PDK tree."""
    tree = pdk_root / table["variant"]
    entry = lock.get("pdks", {}).get(table["family"])
    release = entry["version"] if entry else None
    if release is None or release not in stated_release(tree):
        raise SystemExit(f"{tree} is not the {table['source']} release SiPath locks")
    roots = {"pdk": tree, "sipath": package}
    return {
        "schema": "pilot.platform/v1",
        "id": table["id"],
        "version": release[:12],
        "pdk": {"name": table["variant"], "revision": f"{table['source']} {release}"},
        "libraries": [
            {
                "name": table["library"],
                "kind": "standard_cell",
                "digest": sha256_files(tree, table["libraries"]),
            }
        ],
        "corners": table["corners"],
        "extraction": {"rules": sha256_files(tree, table["rules"])},
        "decks": {
            name: sha256_file(roots[kept] / path) for name, (kept, path) in table["decks"].items()
        },
        "units": {"time": "ns", "area": "um^2", "power": "W", "energy": "pJ"},
        "knobs": table["knobs"],
    }


def task(
    name: str, fixture: dict[str, Any], sources: dict[str, Path], profile: str
) -> dict[str, Any]:
    required, workload = fixture["required"], fixture["workload"]
    checks = [{"name": check, "required": True, "min_level": "L1"} for check in required]
    checks += [
        {"name": check, "required": False, "min_level": "L0"} for check in fixture["reported"]
    ]
    visible = {"id": "none", "digest": "sha256:" + hashlib.sha256(b"").hexdigest()}
    if workload is not None:
        checks.append({"name": "activity_coverage", "required": True, "min_level": "L1"})
        visible = {"id": workload, "digest": sha256_file(sources["testbench"])}
    constraints: dict[str, Any] = {"clocks": [fixture["clock"]]}
    if fixture["reset"] is not None:
        constraints["reset"] = fixture["reset"]
    constraints.update(
        modes=[MODE],
        interface=digest(fixture["ports"]),
        implementation_sdc=sha256_file(sources["sdc"]),
        grading_reference=fixture["reference"],
    )
    return {
        "schema": "pilot.task/v1",
        "campaign": name,
        "task": f"{name}-place",
        "source": {
            "id": fixture["source"]["id"],
            "digest": sha256_file(sources["rtl"]),
            "top": fixture["source"]["top"],
        },
        "platform": profile,
        "execution_profile": "local",
        "constraints": constraints,
        "workloads": {"visible": visible, "held_out": {"id": "none"}},
        "checks": checks,
        "tolerance_report": None,
        "split": "development",
        "snapshot": None,
        "allowed_edits": {"knobs": ["place.density"], "rtl_paths": []},
        "budgets": {
            "max_turns": 16,
            "max_proposals": 5,
            "max_promotions": 5,
            "max_trials": 8,
            "max_wall_seconds": 3600,
        },
        "limits": {"max_reply_bytes": 65536, "reply_deadline_seconds": 30, "max_corrections": 1},
        "privacy": "public",
    }


def manifest(
    name: str,
    fixture: dict[str, Any],
    sources: dict[str, Path],
    profile: dict[str, Any],
    tolerance: float,
) -> dict[str, Any]:
    """The campaign of a fixture, with an execution profile still to be declared."""
    return {
        "schema": "pilot.campaign/v1",
        "campaign": name,
        "created": "2027-01-01T00:00:00Z",
        "task": task(name, fixture, sources, profile["id"]),
        "platform": profile,
        "execution": {
            "schema": "pilot.execution/v1",
            "id": "local",
            "recorded": "declared",
            "hardware_class": "unknown",
            "host_arch": "arm64",
            "container_arch": "arm64",
            "emulated": False,
            "workers": 1,
            "cpus_per_worker": 1,
            "threads_per_trial": 1,
            "threads_per_tool": {"openroad": 1},
            "images": [{"name": "sipath-tools", "digest": "sha256:" + "0" * 64}],
            "runtimes": {"python": "unknown"},
        },
        "measurement": {
            "seeds": [1, 2, 3, 4, 5],
            "scorer": {"name": "pilot-visible-grade", "revision": __version__},
            "resolution": dict(fixture["resolution"]),
            "timeouts": {"step_seconds": 1800, "episode_seconds": 14400},
            "verification_scope": ["development"],
            "objective": {"costs": fixture["costs"], "tolerance": tolerance},
        },
        "policy": {
            "name": "grid-density",
            "kind": "grid",
            "build": "0.1.0a1",
            "protocols": ["pilot.policy/v1"],
            "roles": ["placement"],
        },
        "permissions": {"network": "none"},
    }


def main(
    table: dict[str, Any],
    fixtures: dict[str, dict[str, Any]],
    prefix: str,
    description: str,
    argv: list[str] | None = None,
) -> int:
    """Write ``campaign.json`` and ``worker.json`` of one fixture of a platform."""
    parser = argparse.ArgumentParser(description=description.split("\n\n")[0])
    parser.add_argument("fixture", choices=sorted(fixtures))
    parser.add_argument("--sipath-python", required=True, help="interpreter that imports sipath")
    parser.add_argument("--threads", type=int, required=True, help="threads per job")
    parser.add_argument("--out", required=True, help="directory to write into")
    parser.add_argument("--name", help=f"campaign identifier (default: {prefix}-<fixture>)")
    parser.add_argument("--design-file", help="design file, for a fixture that is not an example")
    parser.add_argument("--pdk-root", default=os.environ.get("PDK_ROOT", "~/.ciel"))
    parser.add_argument("--calibration", help="calibration report to bind")
    parser.add_argument("--pythonpath", help="PYTHONPATH for the server, for SiPath plugins")
    args = parser.parse_args(argv)

    fixture = fixtures[args.fixture]
    python = os.path.abspath(args.sipath_python)
    package, lock = sipath_package(python)
    pdk_root = Path(os.path.expanduser(args.pdk_root)).resolve()
    name = args.name or f"{prefix}-{args.fixture.replace('_', '-')}"

    sources = {kind: package / path for kind, path in fixture["sources"].items()}
    if args.design_file:
        if "beside" not in fixture:
            parser.error(f"{args.fixture} is built from SiPath's example, not from a design file")
        design = os.path.abspath(args.design_file)
        where = Path(design).parent
        sources.update({kind: where / path for kind, path in fixture["beside"].items()})
    elif fixture["design"] is None:
        parser.error(f"{args.fixture} needs --design-file")
    else:
        design = fixture["design"]

    tolerance = 0.0
    report = None
    if args.calibration:
        report = json.loads(Path(args.calibration).read_text(encoding="utf-8"))
        gating = {entry["threads"]: entry["log_gain"] for entry in report["gating"]}
        if gating.get(args.threads) is None:
            raise SystemExit(f"the report holds no calibrated profile of {args.threads} threads")
        tolerance = gating[args.threads]

    profile = platform(table, pdk_root, package, lock)
    record = manifest(name, fixture, sources, profile, tolerance)
    if report is not None:
        record["task"]["tolerance_report"] = digest(report)
    settings: dict[str, Any] = {
        "server": [python, "-m", "sipath", "mcp"],
        "design": design,
        "threads": args.threads,
        "mode": MODE,
        # Which files the profile's set digests are of. The worker's probe holds
        # the profile to what SiPath read of them.
        "platform_files": {
            "libraries": {table["library"]: table["libraries"]},
            "rules": table["rules"],
            # Which file is the deck of each check. A deck kept in SiPath's package
            # is named by its path below the package.
            "decks": {name: path for name, (_, path) in table["decks"].items()},
        },
        "env": {"PDK_ROOT": str(pdk_root)},
    }
    if args.pythonpath:
        settings["env"]["PYTHONPATH"] = args.pythonpath
    if fixture["workload"] is not None:
        settings.update(workload=fixture["workload"], power_corner=fixture["power_corner"])

    with tempfile.TemporaryDirectory() as scratch:
        effective = SiPathWorker(scratch, record, settings).environment()
    record["execution"] = {**effective, "recorded": "declared"}

    if report is not None:
        problems = binding_problems(record, report, "sipath")
        if problems:
            raise SystemExit("the calibration report does not fit: " + "; ".join(problems))
    issues = check_record(record, "pilot.campaign/v1")
    if issues:
        for issue in issues:
            print(f"{issue.code} at {issue.pointer or '/'}: {issue.message}", file=sys.stderr)
        return 1
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    for file, content in (("campaign.json", record), ("worker.json", settings)):
        (out / file).write_text(json.dumps(content, indent=2) + "\n", encoding="utf-8")
    print(f"{out / 'campaign.json'}: campaign {name}, manifest {digest(record)}")
    return 0
