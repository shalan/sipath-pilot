#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Build the campaign manifest of a SKY130 fixture from what is installed here.

A manifest freezes identities: the design sources, the PDK files, the tool
image, the machine. None of those can be written by hand and stay true, so
this script reads them:

* the design sources and the locked PDK release, from the SiPath package the
  given interpreter imports;
* the PDK files the flow reads, from the installed open_pdks tree;
* the execution environment, from SiPath itself: the worker runs the first
  step of the flow and reads the provenance SiPath records.

It writes ``campaign.json`` and ``worker.json`` into ``--out``. The second
holds paths of this machine and is not meant to be shared.

    python benchmarks/sky130.py gcd8 --sipath-python PY --threads 12 --out DIR
    python benchmarks/sky130.py gcd8_power --sipath-python PY --threads 12 \
        --design-file .../plugins/power/examples/gcd8_power.yaml --out DIR

``--calibration FILE`` binds a calibration report (``pilot calibrate``): its
digest becomes the task's tolerance report and its gating tolerance the
objective's. Without it the task is uncalibrated and its results cannot be
ranked.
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

VARIANT = "sky130A"
LIBRARY = "sky130_fd_sc_hd"
PVT = {
    "tt": ("tt_025C_1v80", 1.80, 25),
    "ss": ("ss_100C_1v60", 1.60, 100),
    "ff": ("ff_n40C_1v95", 1.95, -40),
}
RC = ("nom", "min", "max")
OBJECTIVE_CORNER = "ss_max"  # the slowest signoff corner for setup
MODE = "func"
PORTS = [  # the interface of gcd8, as its RTL declares it
    {"name": "clk", "direction": "input", "width": 1},
    {"name": "rst_n", "direction": "input", "width": 1},
    {"name": "start", "direction": "input", "width": 1},
    {"name": "a", "direction": "input", "width": 8},
    {"name": "b", "direction": "input", "width": 8},
    {"name": "result", "direction": "output", "width": 8},
    {"name": "done", "direction": "output", "width": 1},
]
# The worker's own "flow" and "applied", then SiPath's signoff checks on this fixture.
# "unconstrained" is reported and not required.
REQUIRED = (
    "flow",
    "applied",
    "equivalence",
    "drc",
    "density",
    "lvs",
    "antenna",
    "setup",
    "hold",
    "drv",
)
REPORTED = ("annotation", "unconstrained")
KNOBS = [
    {"name": "place.density", "type": "number", "min": 0.45, "max": 0.85},
    {"name": "place.timing_driven", "type": "boolean"},
]
FIXTURES = {
    "gcd8": {"design": "gcd8", "sdc": "examples/rtl/gcd8.sdc", "workload": None},
    "gcd8_power": {"design": None, "sdc": None, "workload": "gcd8-power-tb"},
}


def sha256_file(path: Path) -> str:
    sha = hashlib.sha256()
    with open(path, "rb") as source:
        while block := source.read(1 << 20):
            sha.update(block)
    return "sha256:" + sha.hexdigest()


def sha256_files(root: Path, names: list[str]) -> str:
    """One digest for a set of files: the digest of their names and digests."""
    return digest({name: sha256_file(root / name) for name in sorted(names)})


def sipath_package(python: str) -> tuple[Path, dict[str, Any]]:
    """Where the interpreter's SiPath package lives, and its toolchain lock."""
    code = "import os, sipath; print(os.path.dirname(os.path.abspath(sipath.__file__)))"
    found = subprocess.run(
        [python, "-c", code], capture_output=True, text=True, check=True, timeout=60
    )
    package = Path(found.stdout.strip())
    return package, json.loads((package / "toolchain.json").read_text(encoding="utf-8"))


def platform(pdk_root: Path, lock: dict[str, Any]) -> dict[str, Any]:
    tree = pdk_root / VARIANT
    ref = f"libs.ref/{LIBRARY}"
    libraries = [f"{ref}/lib/{LIBRARY}__{name}.lib" for name, _, _ in PVT.values()]
    libraries += [f"{ref}/lef/{LIBRARY}.lef", f"{ref}/lef/sky130_ef_sc_hd.lef"]
    libraries += [f"{ref}/techlef/{LIBRARY}__{rc}.tlef" for rc in RC]
    rules = [f"libs.tech/openlane/rules.openrcx.{VARIANT}.{rc}.calibre" for rc in RC]
    release = lock["pdks"]["sky130"]["version"] if "pdks" in lock else None
    sources = tree / "SOURCES"
    recorded = sources.read_text(encoding="utf-8") if sources.exists() else ""
    if release is None or release not in recorded:
        raise SystemExit(f"{tree} is not the open_pdks release SiPath locks")
    corners = [
        {
            "name": f"{process}_{rc}",
            "process": process,
            "voltage_v": volts,
            "temperature_c": celsius,
            "rc": rc,
        }
        for process, (_, volts, celsius) in PVT.items()
        for rc in RC
    ]
    return {
        "schema": "pilot.platform/v1",
        "id": "sky130a-hd",
        "version": release[:12],
        "pdk": {"name": VARIANT, "revision": f"open_pdks {release}"},
        "libraries": [
            {"name": LIBRARY, "kind": "standard_cell", "digest": sha256_files(tree, libraries)}
        ],
        "corners": corners,
        "extraction": {"rules": sha256_files(tree, rules)},
        "decks": {
            "drc": sha256_file(tree / f"libs.tech/klayout/drc/{VARIANT}_mr.drc"),
            # The standard-cell LVS deck is SiPath's own; it is part of the package.
            "lvs": sha256_file(lock["_package"] / "pdks/sky130/sky130_stdcell.lvs"),
        },
        "units": {"time": "ns", "area": "um^2", "power": "W", "energy": "pJ"},
        "knobs": KNOBS,
    }


def task(name: str, sources: dict[str, Path], workload: str | None) -> dict[str, Any]:
    checks = [{"name": check, "required": True, "min_level": "L1"} for check in REQUIRED]
    checks += [{"name": check, "required": False, "min_level": "L0"} for check in REPORTED]
    visible = {"id": "none", "digest": "sha256:" + hashlib.sha256(b"").hexdigest()}
    if workload is not None:
        checks.append({"name": "activity_coverage", "required": True, "min_level": "L1"})
        visible = {"id": workload, "digest": sha256_file(sources["testbench"])}
    return {
        "schema": "pilot.task/v1",
        "campaign": name,
        "task": f"{name}-place",
        "source": {"id": "gcd8", "digest": sha256_file(sources["rtl"]), "top": "gcd8"},
        "platform": "sky130a-hd",
        "execution_profile": "local",
        "constraints": {
            "clocks": [{"name": "clk", "port": "clk", "period_ns": 10.0}],
            "reset": {"port": "rst_n", "active": "low"},
            "modes": [MODE],
            "interface": digest(PORTS),
            "implementation_sdc": sha256_file(sources["sdc"]),
            "grading_reference": "gcd8-signoff",
        },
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


def objective(workload: str | None, tolerance: float) -> dict[str, Any]:
    timing = {"metric": "effective_period", "unit": "ns", "corner": OBJECTIVE_CORNER, "mode": MODE}
    costs = [timing, {"metric": "cell_area", "unit": "um^2"}]
    if workload is not None:
        energy = {"metric": "energy_per_cycle", "unit": "pJ", "corner": "tt_nom", "mode": MODE}
        costs.append({**energy, "workload": workload})
    return {"costs": costs, "tolerance": tolerance}


def manifest(
    name: str, fixture: str, sources: dict[str, Path], profile: dict[str, Any], tolerance: float
) -> dict[str, Any]:
    workload = FIXTURES[fixture]["workload"]
    return {
        "schema": "pilot.campaign/v1",
        "campaign": name,
        "created": "2027-01-01T00:00:00Z",
        "task": task(name, sources, workload),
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
            "resolution": {
                "effective_period": 0.001,
                "setup_slack": 0.001,
                "cell_area": 0.01,
                "energy_per_cycle": 0.001,
            },
            "timeouts": {"step_seconds": 1800, "episode_seconds": 14400},
            "verification_scope": ["development"],
            "objective": objective(workload, tolerance),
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


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("fixture", choices=sorted(FIXTURES))
    parser.add_argument("--sipath-python", required=True, help="interpreter that imports sipath")
    parser.add_argument("--threads", type=int, required=True, help="threads per job")
    parser.add_argument("--out", required=True, help="directory to write into")
    parser.add_argument("--name", help="campaign identifier (default: sky130-<fixture>)")
    parser.add_argument("--design-file", help="design file, for a fixture that is not an example")
    parser.add_argument("--pdk-root", default=os.environ.get("PDK_ROOT", "~/.ciel"))
    parser.add_argument("--calibration", help="calibration report to bind")
    parser.add_argument("--pythonpath", help="PYTHONPATH for the server, for SiPath plugins")
    args = parser.parse_args()

    fixture = FIXTURES[args.fixture]
    python = os.path.abspath(args.sipath_python)
    package, lock = sipath_package(python)
    lock["_package"] = package
    pdk_root = Path(os.path.expanduser(args.pdk_root)).resolve()
    name = args.name or f"sky130-{args.fixture.replace('_', '-')}"

    if args.design_file:
        design = os.path.abspath(args.design_file)
        where = Path(design).parent
        sources = {
            "rtl": package / "examples/rtl/gcd8.v",
            "sdc": where / "gcd8.sdc",
            "testbench": where / "tb/gcd8_power_tb.sv",
        }
    elif fixture["design"] is None:
        parser.error(f"{args.fixture} needs --design-file")
    else:
        design = fixture["design"]
        sources = {"rtl": package / "examples/rtl/gcd8.v", "sdc": package / fixture["sdc"]}

    tolerance = 0.0
    report = None
    if args.calibration:
        report = json.loads(Path(args.calibration).read_text(encoding="utf-8"))
        gating = {entry["threads"]: entry["log_gain"] for entry in report["gating"]}
        if gating.get(args.threads) is None:
            raise SystemExit(f"the report holds no calibrated profile of {args.threads} threads")
        tolerance = gating[args.threads]

    record = manifest(name, args.fixture, sources, platform(pdk_root, lock), tolerance)
    if report is not None:
        record["task"]["tolerance_report"] = digest(report)
    settings: dict[str, Any] = {
        "server": [python, "-m", "sipath", "mcp"],
        "design": design,
        "threads": args.threads,
        "mode": MODE,
        "env": {"PDK_ROOT": str(pdk_root)},
    }
    if args.pythonpath:
        settings["env"]["PYTHONPATH"] = args.pythonpath
    if fixture["workload"] is not None:
        settings.update(workload=fixture["workload"], power_corner="tt_nom")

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


if __name__ == "__main__":
    raise SystemExit(main())
