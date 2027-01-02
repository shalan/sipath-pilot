#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Build the campaign manifest of a SKY130 fixture from what is installed here.

The identities a manifest freezes are read from the SiPath package the given
interpreter imports, from the installed open_pdks tree and from SiPath
itself; ``manifests.py`` says how. This file holds what is SKY130's and the
GCD8 fixtures'.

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

from manifests import KNOBS, MODE, main

VARIANT = "sky130A"
LIBRARY = "sky130_fd_sc_hd"
PVT = {
    "tt": ("tt_025C_1v80", 1.80, 25),
    "ss": ("ss_100C_1v60", 1.60, 100),
    "ff": ("ff_n40C_1v95", 1.95, -40),
}
RC = ("nom", "min", "max")
OBJECTIVE_CORNER = "ss_max"  # the slowest signoff corner for setup
REF = f"libs.ref/{LIBRARY}"
PLATFORM = {
    "id": "sky130a-hd",
    "family": "sky130",
    "variant": VARIANT,
    "source": "open_pdks",
    "library": LIBRARY,
    "libraries": [
        *(f"{REF}/lib/{LIBRARY}__{name}.lib" for name, _, _ in PVT.values()),
        f"{REF}/lef/{LIBRARY}.lef",
        f"{REF}/lef/sky130_ef_sc_hd.lef",
        *(f"{REF}/techlef/{LIBRARY}__{rc}.tlef" for rc in RC),
    ],
    "corners": [
        {
            "name": f"{process}_{rc}",
            "process": process,
            "voltage_v": volts,
            "temperature_c": celsius,
            "rc": rc,
        }
        for process, (_, volts, celsius) in PVT.items()
        for rc in RC
    ],
    "rules": [f"libs.tech/openlane/rules.openrcx.{VARIANT}.{rc}.calibre" for rc in RC],
    "decks": {
        "drc": ("pdk", f"libs.tech/klayout/drc/{VARIANT}_mr.drc"),
        # The standard-cell LVS deck is SiPath's own; it is part of the package.
        "lvs": ("sipath", "pdks/sky130/sky130_stdcell.lvs"),
    },
    "knobs": KNOBS,
}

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
TIMING = {"metric": "effective_period", "unit": "ns", "corner": OBJECTIVE_CORNER, "mode": MODE}
AREA = {"metric": "cell_area", "unit": "um^2"}
ENERGY = {"metric": "energy_per_cycle", "unit": "pJ", "corner": "tt_nom", "mode": MODE}
GCD8 = {
    "design": "gcd8",
    "sources": {"rtl": "examples/rtl/gcd8.v", "sdc": "examples/rtl/gcd8.sdc"},
    # A design file of GCD8 keeps its constraints and its testbench beside it.
    "beside": {"sdc": "gcd8.sdc", "testbench": "tb/gcd8_power_tb.sv"},
    "source": {"id": "gcd8", "top": "gcd8"},
    "ports": PORTS,
    "clock": {"name": "clk", "port": "clk", "period_ns": 10.0},
    "reset": {"port": "rst_n", "active": "low"},
    "reference": "gcd8-signoff",
    "required": REQUIRED,
    "reported": REPORTED,
    "workload": None,
    "costs": [TIMING, AREA],
    "resolution": {
        "effective_period": 0.001,
        "setup_slack": 0.001,
        "cell_area": 0.01,
        "energy_per_cycle": 0.001,
    },
}
FIXTURES = {
    "gcd8": GCD8,
    "gcd8_power": {
        **GCD8,
        "design": None,
        "sources": {"rtl": "examples/rtl/gcd8.v"},
        "workload": "gcd8-power-tb",
        "power_corner": "tt_nom",
        "costs": [TIMING, AREA, {**ENERGY, "workload": "gcd8-power-tb"}],
    },
}

if __name__ == "__main__":
    raise SystemExit(main(PLATFORM, FIXTURES, "sky130", __doc__))
