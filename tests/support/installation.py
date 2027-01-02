# SPDX-License-Identifier: Apache-2.0
"""A pretend installation for the benchmark builders: PDK trees and a SiPath package.

The builders under ``benchmarks/`` read file digests from an installed PDK
tree and from the SiPath package an interpreter imports, and ask SiPath for
the execution environment. None of that exists on a test machine. This
module writes:

* the PDK files a builder reads, each with a fixed text;
* a package named ``sipath`` with the toolchain lock, the example sources and
  an entry point that runs the stand-in server;
* an "interpreter": a script that runs this Python with that package on its
  path and the stand-in's scenario in its environment.

A design's source files hold the text ``content()`` of the stand-in hashes, so
a task frozen from them is the task the stand-in's runs record.
"""

from __future__ import annotations

import json
import shlex
import sys
from pathlib import Path

from support.sipath import FAKE, Fake

SKY130_RELEASE = "0123456789abcdef0123456789abcdef01234567"
IHP_RELEASE = "89abcdef0123456789abcdef0123456789abcdef"
LOCK = {"pdks": {"sky130": {"version": SKY130_RELEASE}, "ihp-sg13g2": {"version": IHP_RELEASE}}}
IHP_FLOW = [
    "floorplan",
    "physical",
    "place",
    "cts",
    "route_analog",
    "route_digital",
    "route_repair",
    "fill",
    "extract",
    "signoff",
]
# What SiPath's signoff states beside the stand-in's own checks.
SIGNOFF = {"density": "passed", "drv": "passed", "annotation": "passed", "unconstrained": "passed"}
# The stand-in as SiPath's ihp_add8: another PDK, its corners, a flow without
# synthesis and a signoff without an equivalence check.
IHP_SCENARIO = {
    "designs": {"ihp_add8": "ihp_add8: a stand-in netlist"},
    "pdk": "ihp-sg13g2",
    "corners": ["tt_nom", "ss_nom", "ff_nom"],
    "flow": IHP_FLOW,
    "checks": {**SIGNOFF, "equivalence": None},
}


# The stand-in as the power fixture: the design file's own constraints and
# testbench, which are the files ``package`` writes beside it.
POWER_SCENARIO = {"power": {"coverage": 1.0}, "edit": {"sdc": "_power", "testbench": "_power"}}


def put(root: Path, name: str, text: str | None = None) -> Path:
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"synthetic {name}\n" if text is None else text, encoding="utf-8")
    return path


def sky130_tree(root: Path) -> Path:
    """An open_pdks tree under ``root``, which is returned as the PDK root."""
    lib, tree = "sky130_fd_sc_hd", "sky130A"
    names = [
        f"libs.ref/{lib}/lib/{lib}__{pvt}.lib"
        for pvt in ("tt_025C_1v80", "ss_100C_1v60", "ff_n40C_1v95")
    ]
    names += [f"libs.ref/{lib}/lef/{lib}.lef", f"libs.ref/{lib}/lef/sky130_ef_sc_hd.lef"]
    for rc in ("nom", "min", "max"):
        names.append(f"libs.ref/{lib}/techlef/{lib}__{rc}.tlef")
        names.append(f"libs.tech/openlane/rules.openrcx.{tree}.{rc}.calibre")
    names.append(f"libs.tech/klayout/drc/{tree}_mr.drc")
    for name in names:
        put(root, f"{tree}/{name}")
    put(root, f"{tree}/SOURCES", f"open_pdks {SKY130_RELEASE}\n")
    return root


def ihp_tree(root: Path, release: str = IHP_RELEASE) -> Path:
    """An IHP tree as ciel installs it: under its release, linked from the PDK root."""
    lib, tree = "sg13g2_stdcell", "ihp-sg13g2"
    installed = root / "ciel" / tree / "versions" / release
    names = [
        f"libs.ref/{lib}/lib/{lib}_{pvt}.lib"
        for pvt in ("typ_1p20V_25C", "slow_1p08V_125C", "fast_1p32V_m40C")
    ]
    names += [f"libs.ref/{lib}/lef/sg13g2_tech.lef", f"libs.ref/{lib}/lef/{lib}.lef"]
    names += ["libs.tech/librelane/openrcx/IHP_rcx_patterns.rules"]
    names += [f"libs.tech/klayout/tech/drc/{tree}.drc", "libs.tech/klayout/tech/lvs/sg13g2.lvs"]
    for name in names:
        put(installed, f"{tree}/{name}")
    (root / tree).symlink_to(installed / tree, target_is_directory=True)
    return root


def package(root: Path) -> Path:
    """The files a builder reads from the SiPath package, under ``root/sipath``."""
    where = root / "sipath"
    put(where, "__init__.py", "")
    entry = f"import runpy\n\nrunpy.run_path({str(FAKE)!r}, run_name='__main__')\n"
    put(where, "__main__.py", entry)
    put(where, "toolchain.json", json.dumps(LOCK))
    put(where, "pdks/sky130/sky130_stdcell.lvs")
    put(where, "examples/rtl/gcd8.v", "rtl of gcd8")
    put(where, "examples/rtl/gcd8.sdc", "sdc of gcd8")
    put(where, "examples/inputs/ihp_add8.v", "rtl of ihp_add8")
    put(where, "examples/inputs/ihp_add8.sdc", "sdc of ihp_add8")
    # A design file of the power fixture, with its constraints and testbench beside it.
    put(where, "power/gcd8.yaml", "name: gcd8\n")
    put(where, "power/gcd8.sdc", "sdc of gcd8_power")
    put(where, "power/tb/gcd8_power_tb.sv", "testbench of gcd8_power")
    return where


def interpreter(root: Path, fake: Fake) -> Path:
    """A script that runs this Python with the pretend package and the stand-in's scenario."""
    # The stand-in reads the installed trees as SiPath does: the decks the
    # package keeps, and each PDK at the release the lock names.
    fake.defaults.update(
        package=str(root / "sipath"),
        releases={"sky130A": SKY130_RELEASE, "ihp-sg13g2": IHP_RELEASE},
    )
    fake.set(**{k: v for k, v in fake.scenario.items() if k != "log" and k not in fake.defaults})
    path = root / "python"
    settings = f"PYTHONPATH={shlex.quote(str(root))} FAKE_SIPATH={shlex.quote(str(fake.path))}"
    path.write_text(f'#!/bin/sh\n{settings} exec {shlex.quote(sys.executable)} "$@"\n')
    path.chmod(0o755)
    return path
