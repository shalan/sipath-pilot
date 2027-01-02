# SPDX-License-Identifier: Apache-2.0
"""Build a SiPath worker that talks to the stand-in server, and a campaign for it."""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path
from typing import Any

from conftest import ROOT
from pilot.workers.base import JobSpec, JobStatus
from pilot.workers.sipath import SiPathWorker
from support.fake_sipath import content
from support.harness import manifest as example_manifest

FAKE = ROOT / "tests" / "support" / "fake_sipath.py"
CORNERS = [
    {"name": "tt_nom", "process": "tt", "voltage_v": 1.8, "temperature_c": 25, "rc": "nom"},
    {"name": "ss_max", "process": "ss", "voltage_v": 1.6, "temperature_c": 100, "rc": "max"},
    {"name": "ff_min", "process": "ff", "voltage_v": 1.95, "temperature_c": -40, "rc": "min"},
]
KNOBS = [
    {"name": "place.density", "type": "number", "min": 0.3, "max": 0.9},
    {"name": "place.timing_driven", "type": "boolean"},
    {"name": "place.strategy", "type": "choice", "values": ["area", "delay"]},
]
CHECKS = ("flow", "equivalence", "drc", "lvs", "antenna", "setup", "hold")
THREADS = 2
WORKLOAD = "wl-1"


class Fake:
    """The stand-in server's scenario file, and the settings that point a worker at it."""

    def __init__(self, folder: Path) -> None:
        folder.mkdir(parents=True, exist_ok=True)
        self.path = folder / "scenario.json"
        self.log = folder / "calls.ndjson"
        self.scenario: dict[str, Any] = {}
        self.set()

    def set(self, **scenario: Any) -> None:
        self.scenario = {"log": str(self.log), **scenario}
        # The server reads this file on every call, possibly right now: replace it whole.
        fresh = self.path.with_name(self.path.name + ".new")
        fresh.write_text(json.dumps(self.scenario), encoding="utf-8")
        os.replace(fresh, self.path)

    def update(self, **scenario: Any) -> None:
        self.set(**{k: v for k, v in {**self.scenario, **scenario}.items() if k != "log"})

    def job_runs(self) -> list[str]:
        """The run directories opened for jobs (and not for a preflight probe)."""
        opened = [call["arguments"]["workdir"] for call in self.calls("open_run")]
        return [workdir for workdir in opened if "/jobs/" in workdir]

    def calls(self, tool: str | None = None) -> list[dict[str, Any]]:
        if not self.log.exists():
            return []
        entries = [json.loads(line) for line in self.log.read_text().splitlines()]
        return [entry for entry in entries if tool is None or entry["tool"] == tool]

    def settings(self, **changes: Any) -> dict[str, Any]:
        settings: dict[str, Any] = {
            "server": [sys.executable, str(FAKE)],
            "design": "gcd8",
            "threads": THREADS,
            "mode": "func",
            "env": {"FAKE_SIPATH": str(self.path)},
            "poll_seconds": 0.02,
            "timeouts": {"start": 20, "call": 20, "cancel": 0.5, "probe": 20, "handover": 20},
        }
        settings.update(changes)
        return settings


def manifest(**changes: Any) -> dict[str, Any]:
    """The example campaign with a platform the stand-in server can run."""
    objective = {
        "costs": [
            {"metric": "effective_period", "unit": "ns", "corner": "ss_max", "mode": "func"},
            {"metric": "cell_area", "unit": "um^2"},
        ],
        "tolerance": 0.002,
    }
    base = {
        "platform/corners": CORNERS,
        "platform/knobs": KNOBS,
        "task/checks": [{"name": c, "required": True, "min_level": "L1"} for c in CHECKS],
        "measurement/objective": objective,
        # What the task freezes is what the stand-in's design "gcd8" is made of.
        "task/source/digest": "sha256:" + content("rtl", "gcd8"),
        "task/constraints/implementation_sdc": "sha256:" + content("sdc", "gcd8"),
        "task/workloads/visible": {
            "id": WORKLOAD,
            "digest": "sha256:" + content("testbench", "gcd8"),
        },
    }
    base.update(changes)
    return example_manifest(**base)


def declared(record: dict[str, Any], fake: Fake, root: Path, **settings: Any) -> dict[str, Any]:
    """Declare the environment the worker reports, as ``benchmarks/sky130.py`` does."""
    effective = SiPathWorker(root / "declare", record, fake.settings(**settings)).environment()
    record["execution"] = {**effective, "recorded": "declared"}
    return record


def spec(record: dict[str, Any], attempt: str = "base.0", **config: Any) -> JobSpec:
    from pilot.canonical import digest

    return JobSpec(
        campaign=record["campaign"],
        manifest=digest(record),
        attempt=attempt,
        purpose="baseline" if attempt.startswith("base") else "trial",
        parent=None,
        config=dict(config),
        seed=1,
    )


def finish(worker: SiPathWorker, job: str, timeout: float = 30.0) -> JobStatus:
    """Poll until the job leaves the running state."""
    deadline = time.monotonic() + timeout
    while True:
        status = worker.poll(job)
        if status.state != "running":
            return status
        if time.monotonic() > deadline:
            raise AssertionError(f"{job} is still running after {timeout} s")
        time.sleep(0.02)


def wait_for(condition, timeout: float = 20.0) -> None:
    deadline = time.monotonic() + timeout
    while not condition():
        if time.monotonic() > deadline:
            raise AssertionError("the condition never held")
        time.sleep(0.02)
