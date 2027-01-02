#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Build the campaign manifest of the IHP SG13G2 fixture from what is installed here.

The identities a manifest freezes are read from the SiPath package the given
interpreter imports, from the installed IHP-Open-PDK tree and from SiPath
itself; ``manifests.py`` says how. This file holds what is IHP's and the
fixture's.

The fixture is SiPath's ``ihp_add8``: a gate-level netlist of an 8-bit adder
with two analog nets, placed on a fixed floorplan. It has no RTL and no
synthesis, so SiPath reports no clock period for it, and it has no workload.
Its objective is the cell area and the half-perimeter wirelength. Neither a
period nor an energy is ranked on this platform.

It writes ``campaign.json`` and ``worker.json`` into ``--out``. The second
holds paths of this machine and is not meant to be shared.

    python benchmarks/ihp.py add8 --sipath-python PY --threads 12 --out DIR

``--calibration FILE`` binds a calibration report, as for a SKY130 fixture.
"""

from __future__ import annotations

from manifests import KNOBS, main

VARIANT = "ihp-sg13g2"
LIBRARY = "sg13g2_stdcell"
PVT = {
    "tt": ("typ_1p20V_25C", 1.20, 25),
    "ss": ("slow_1p08V_125C", 1.08, 125),
    "ff": ("fast_1p32V_m40C", 1.32, -40),
}
REF = f"libs.ref/{LIBRARY}"
PLATFORM = {
    "id": "ihp-sg13g2-stdcell",
    "family": "ihp-sg13g2",
    "variant": VARIANT,
    "source": "IHP-Open-PDK",
    "library": LIBRARY,
    "libraries": [
        *(f"{REF}/lib/{LIBRARY}_{name}.lib" for name, _, _ in PVT.values()),
        f"{REF}/lef/sg13g2_tech.lef",
        f"{REF}/lef/{LIBRARY}.lef",
    ],
    # The PDK ships one extraction rule set, so the three process corners share it.
    "corners": [
        {
            "name": f"{process}_nom",
            "process": process,
            "voltage_v": volts,
            "temperature_c": celsius,
            "rc": "nom",
        }
        for process, (_, volts, celsius) in PVT.items()
    ],
    "rules": ["libs.tech/librelane/openrcx/IHP_rcx_patterns.rules"],
    # Both decks are the PDK's own.
    "decks": {
        "drc": ("pdk", f"libs.tech/klayout/tech/drc/{VARIANT}.drc"),
        "lvs": ("pdk", "libs.tech/klayout/tech/lvs/sg13g2.lvs"),
    },
    "knobs": KNOBS,
}

PORTS = [  # the interface of ihp_add8, as its netlist declares it
    {"name": "clk", "direction": "input", "width": 1},
    {"name": "a", "direction": "input", "width": 8},
    {"name": "b", "direction": "input", "width": 8},
    {"name": "ana_in", "direction": "inout", "width": 2},
    {"name": "ana_out", "direction": "inout", "width": 2},
    {"name": "sum", "direction": "output", "width": 9},
]
# The worker's own "flow" and "applied", then SiPath's signoff checks on this fixture.
# There is no "equivalence": the source is the netlist, and nothing is synthesized
# from it. SiPath's "harness" check does not apply to a macro and is not listed.
REQUIRED = ("flow", "applied", "drc", "density", "lvs", "antenna", "setup", "hold", "drv")
REPORTED = ("annotation", "unconstrained")
FIXTURES = {
    "add8": {
        "design": "ihp_add8",
        "sources": {"rtl": "examples/inputs/ihp_add8.v", "sdc": "examples/inputs/ihp_add8.sdc"},
        "source": {"id": "ihp_add8", "top": "ihp_add8"},
        "ports": PORTS,
        "clock": {"name": "clk", "port": "clk", "period_ns": 10.0},
        "reset": None,
        "reference": "ihp-add8-signoff",
        "required": REQUIRED,
        "reported": REPORTED,
        "workload": None,
        "costs": [
            {"metric": "cell_area", "unit": "um^2"},
            {"metric": "wirelength_hpwl", "unit": "um"},
        ],
        "resolution": {"setup_slack": 0.001, "cell_area": 0.01, "wirelength_hpwl": 0.1},
    }
}

if __name__ == "__main__":
    raise SystemExit(main(PLATFORM, FIXTURES, "ihp", __doc__))
