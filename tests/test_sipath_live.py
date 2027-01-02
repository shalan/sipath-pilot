# SPDX-License-Identifier: Apache-2.0
"""The SiPath worker against real SiPath. Skipped unless a SiPath interpreter is named.

    PILOT_SIPATH_PYTHON=/path/to/venv/bin/python pytest tests/test_sipath_live.py

It needs what SiPath needs: Docker, the pinned tool image and the locked
SKY130 PDK. It runs about seven real jobs on GCD8, most of them only as far as
placement, and takes a few minutes. ``PILOT_SIPATH_THREADS`` sets the thread
count (default 4).

The last test is the IHP SG13G2 fixture: one job through signoff, under a
minute, which needs the locked IHP-Open-PDK tree as well. ``-rP`` shows the
line it prints: the wall time and what was measured.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from conftest import ROOT
from pilot.canonical import digest
from pilot.contracts import check_record
from pilot.controller.grade import cost
from pilot.workers.base import JobSpec, report_problem
from pilot.workers.sipath import SiPathWorker, jobs

PYTHON = os.environ.get("PILOT_SIPATH_PYTHON")
THREADS = int(os.environ.get("PILOT_SIPATH_THREADS", "4"))
pytestmark = pytest.mark.skipif(not PYTHON, reason="set PILOT_SIPATH_PYTHON to run against SiPath")


@pytest.fixture(scope="module")
def built(tmp_path_factory):
    out = tmp_path_factory.mktemp("gcd8")
    command = [sys.executable, str(ROOT / "benchmarks" / "sky130.py"), "gcd8"]
    command += ["--sipath-python", PYTHON, "--threads", str(THREADS), "--out", str(out)]
    subprocess.run(command, check=True, timeout=1800)
    manifest = json.loads((out / "campaign.json").read_text())
    settings = json.loads((out / "worker.json").read_text())
    return manifest, settings


def worker(tmp_path: Path, built, **changes) -> SiPathWorker:
    manifest, settings = built
    return SiPathWorker(tmp_path / "worker", manifest, {**settings, **changes})


def spec(built, attempt: str = "base.0", **config) -> JobSpec:
    manifest = built[0]
    return JobSpec(manifest["campaign"], digest(manifest), attempt, "baseline", None, config, 1)


def finish(w: SiPathWorker, job: str, timeout: float = 1800.0):
    deadline = time.monotonic() + timeout
    while True:
        status = w.poll(job)
        if status.state != "running":
            return status
        assert time.monotonic() < deadline, "the job did not end"
        time.sleep(1)


def state_of(tmp_path: Path, lease: str) -> dict:
    return json.loads((tmp_path / "worker" / "jobs" / lease / "state.json").read_text())


def wait_for_step(tmp_path: Path, lease: str, step: str) -> dict:
    deadline = time.monotonic() + 600
    while time.monotonic() < deadline:
        state = state_of(tmp_path, lease)
        if state.get("step") == step:
            return state
        assert state["state"] == "running", state
        time.sleep(0.2)
    raise AssertionError(f"never reached {step}")


def containers(run_dir: Path) -> list[str]:
    """Tool containers still working inside one run directory."""
    listed = subprocess.run(
        ["docker", "ps", "--filter", "label=sipath.dir", "--format", '{{.Label "sipath.dir"}}'],
        capture_output=True,
        text=True,
        check=True,
        timeout=60,
    )
    root = os.path.realpath(run_dir)
    return [line for line in listed.stdout.splitlines() if os.path.realpath(line).startswith(root)]


def test_the_manifest_declares_what_sipath_runs_under(tmp_path, built):
    manifest, _ = built
    assert check_record(manifest, "pilot.campaign/v1") == []
    effective = worker(tmp_path, built).environment()
    assert check_record(effective, "pilot.execution/v1") == []
    assert {**effective, "recorded": "declared"} == manifest["execution"]
    assert effective["threads_per_trial"] == THREADS
    assert effective["images"][0]["digest"].startswith("sha256:")


def test_a_full_job_passes_signoff_and_is_measured(tmp_path, built):
    w = worker(tmp_path, built)
    done = finish(w, w.submit("lease-full", spec(built)).job)
    assert done.state == "succeeded", state_of(tmp_path, "lease-full")
    report = done.report
    assert report_problem(report) is None
    stated = {check["name"]: check["status"] for check in report["checks"]}
    for check in built[0]["task"]["checks"]:
        if check["required"]:
            assert stated[check["name"]] == "pass", check["name"]
    assert report["promoted"] is True
    by_name = {(m["name"], m.get("corner")): m for m in report["measurements"]}
    period = by_name[("effective_period", "ss_max")]
    assert period["unit"] == "ns" and 0 < period["value"] < 10.0
    assert by_name[("cell_area", None)]["value"] > 0
    assert {a["role"] for a in report["artifacts"]} >= {"gds", "def", "netlist", "spef", "graph"}
    for name in report["reports"]:
        text = w.read("base.0", name)
        assert str(tmp_path) not in text and os.path.expanduser("~") not in text
    assert w.details(done.job)["threads"] == THREADS
    assert set(done.costs) == {"wall_seconds"}


def test_a_density_sipath_raises_is_not_measured_as_asked(tmp_path, built):
    w = worker(tmp_path, built, through="place")
    done = finish(w, w.submit("lease-low", spec(built, **{"place.density": 0.3})).job)
    assert done.state == "succeeded"
    assert {"name": "applied", "status": "fail"} in done.report["checks"]
    assert done.report["measurements"] == []
    summary = json.loads(w.read("base.0", "base.0/flow/summary"))
    assert summary["not_applied"][0].startswith("place.density: asked 0.3, SiPath used")


def test_a_step_that_fails_is_the_candidates_failure(tmp_path, built):
    w = worker(tmp_path, built, through="cts")
    outside = [{"box": [0, 0, 100000, 100000], "max_density": 1}]
    done = finish(w, w.submit("lease-bad", spec(built, **{"place.blockages": outside})).job)
    assert done.state == "succeeded"  # the job ran; the design did not get through
    assert done.report["checks"][0] == {"name": "flow", "status": "fail"}
    assert done.report["promoted"] is False
    assert done.report["graph"] == "physical.0"
    summary = json.loads(w.read("base.0", "base.0/flow/summary"))
    assert summary["failed_step"] == "place"
    assert str(tmp_path) not in json.dumps(summary)


def test_cancel_stops_the_tools(tmp_path, built):
    w = worker(tmp_path, built)
    status = w.submit("lease-stop", spec(built))
    wait_for_step(tmp_path, "lease-stop", "synth")
    time.sleep(3)  # let the synthesis container come up
    w.cancel(status.job)
    done = finish(w, status.job, timeout=300)
    assert done.state == "cancelled"
    assert done.report is None
    assert containers(tmp_path / "worker" / "jobs" / "lease-stop" / "run") == []


def test_a_job_outlives_its_controller_and_is_collected(tmp_path, built):
    first = worker(tmp_path, built, through="place")
    status = first.submit("lease-keep", spec(built))
    del first
    second = worker(tmp_path, built, through="place")
    found = second.lookup("lease-keep")
    assert found.job == status.job
    done = finish(second, status.job)
    assert done.state == "succeeded"
    assert done.report["graph"] == "place.0"


def test_a_killed_runner_leaves_nothing_running(tmp_path, built):
    w = worker(tmp_path, built)
    status = w.submit("lease-lost", spec(built))
    state = wait_for_step(tmp_path, "lease-lost", "synth")
    time.sleep(3)
    os.kill(state["pid"], signal.SIGKILL)
    deadline = time.monotonic() + 30
    while jobs.same_process(state["pid"], state["started"]):
        assert time.monotonic() < deadline
        time.sleep(0.2)
    lost = w.poll(status.job)
    assert (lost.state, lost.code, lost.transient) == (
        "failed",
        "infrastructure.worker_lost",
        True,
    )
    deadline = time.monotonic() + 60
    run_dir = tmp_path / "worker" / "jobs" / "lease-lost" / "run"
    while containers(run_dir):
        assert time.monotonic() < deadline, "a tool container outlived the lost job"
        time.sleep(1)
    assert not jobs.same_process(state["server"]["pid"], state["server"]["started"])


# -- IHP SG13G2 ----------------------------------------------------------------


def test_the_ihp_fixture_is_built_and_its_baseline_passes_signoff(tmp_path):
    out = tmp_path / "add8"
    command = [sys.executable, str(ROOT / "benchmarks" / "ihp.py"), "add8"]
    command += ["--sipath-python", PYTHON, "--threads", str(THREADS), "--out", str(out)]
    subprocess.run(command, check=True, timeout=1800)
    manifest = json.loads((out / "campaign.json").read_text())
    ihp = manifest, json.loads((out / "worker.json").read_text())
    assert check_record(manifest, "pilot.campaign/v1") == []
    assert manifest["platform"]["pdk"]["name"] == "ihp-sg13g2"
    assert manifest["execution"]["runtimes"]["pdk"].startswith("ihp-sg13g2@")

    w = worker(tmp_path, ihp)
    assert {**w.environment(), "recorded": "declared"} == manifest["execution"]
    started = time.monotonic()
    done = finish(w, w.submit("lease-ihp", spec(ihp)).job)
    wall = time.monotonic() - started
    assert done.state == "succeeded", state_of(tmp_path, "lease-ihp")
    report = done.report
    assert report_problem(report) is None and report["promoted"] is True

    stated = {check["name"]: check["status"] for check in report["checks"]}
    for check in manifest["task"]["checks"]:
        if check["required"]:
            assert stated[check["name"]] == "pass", check["name"]
    assert "equivalence" not in stated, "nothing is synthesized from a netlist"
    names = {measurement["name"] for measurement in report["measurements"]}
    assert not names & {"effective_period", "clock_period"}, "SiPath reports no period here"
    objective = manifest["measurement"]["objective"]["costs"]
    costs = {wanted["metric"]: cost(report, wanted) for wanted in objective}
    assert all(value is not None and value > 0 for value in costs.values()), costs
    slack = {
        m["corner"]: round(m["value"], 3)
        for m in report["measurements"]
        if m["name"] == "setup_slack"
    }
    assert set(slack) == {"tt_nom", "ss_nom", "ff_nom"} and min(slack.values()) > 0
    assert {a["role"] for a in report["artifacts"]} >= {"gds", "def", "netlist", "spef", "graph"}
    tool = next(m["value"] for m in report["measurements"] if m["name"] == "tool_seconds")
    print(
        f"ihp add8 baseline: wall {wall:.1f} s, tool {tool:.1f} s, threads {THREADS}, "
        f"costs {costs}, setup slack {slack}, checks {stated}"
    )
