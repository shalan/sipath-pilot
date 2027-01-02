# SPDX-License-Identifier: Apache-2.0
"""The SiPath worker against real SiPath. Skipped unless a SiPath interpreter is named.

    PILOT_SIPATH_PYTHON=/path/to/venv/bin/python pytest tests/test_sipath_live.py

It needs what SiPath needs: Docker, the pinned tool image and the locked
SKY130 PDK. It runs about seven real jobs on GCD8, most of them only as far as
placement, and takes a few minutes. ``PILOT_SIPATH_THREADS`` sets the thread
count (default 4).

One test runs a whole campaign on GCD8 with each command in a process of its
own: three jobs through signoff, the final grade at level L1, which runs the
nominated attempt's checks again, the export and the verification of the
bundle. It takes about as long as the rest together.

The last test is the IHP SG13G2 fixture: one job through signoff, under a
minute, which needs the locked IHP-Open-PDK tree as well, and the refusal to
run that job's checks again. ``-rP`` shows the lines the two print: the wall
times, the peak memory where SiPath reports it, and what was measured.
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
from pilot.bundle import INDEX
from pilot.bundle.export import review_path
from pilot.canonical import digest, strict_loads
from pilot.contracts import check_record, qualify_verdict
from pilot.controller.grade import cost
from pilot.controller.state import replay
from pilot.controller.store import CampaignStore
from pilot.workers.base import JobSpec, WorkerError, report_problem
from pilot.workers.sipath import SiPathWorker, jobs
from support.harness import GRID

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


# -- the final grade at level L1 ------------------------------------------------


def pilot(*argv: str, timeout: float = 3600.0) -> tuple[subprocess.CompletedProcess, float]:
    """The command in a process of its own, and how long it took."""
    env = {**os.environ, "PYTHONPATH": str(ROOT / "src")}
    started = time.monotonic()
    done = subprocess.run(
        [sys.executable, "-m", "pilot", *argv],
        capture_output=True,
        text=True,
        check=False,
        timeout=timeout,
        env=env,
    )
    return done, time.monotonic() - started


def files(folder: Path) -> dict[str, tuple[int, int]]:
    """Every file below a directory with its length and the time it was last written."""
    return {
        str(path.relative_to(folder)): (path.stat().st_size, path.stat().st_mtime_ns)
        for path in sorted(folder.rglob("*"))
        if path.is_file()
    }


def test_a_campaign_is_graded_at_l1_exported_and_verified(tmp_path, built):
    manifest, settings = built
    (tmp_path / "campaign.json").write_text(json.dumps(manifest))
    (tmp_path / "worker.json").write_text(json.dumps(settings))
    root, out = tmp_path / "campaign", tmp_path / "bundle"
    # The policy is the one the manifest declares, on its smallest grid.
    declared = manifest["policy"]
    policy = [sys.executable, str(GRID), "--name", declared["name"], "--points", "2"]
    policy += ["--build", declared["build"]]
    ran, run_seconds = pilot(
        "run",
        str(tmp_path / "campaign.json"),
        "--dir",
        str(root),
        "--worker",
        "sipath",
        "--worker-config",
        str(tmp_path / "worker.json"),
        "--",
        *policy,
    )
    assert ran.returncode == 0, ran.stdout + ran.stderr

    kept = files(root / "worker" / "jobs")
    graded, grade_seconds = pilot("grade", str(root), "--level", "L1")
    assert graded.returncode == 0, graded.stdout + graded.stderr
    assert "asked at L1, reached L1, eligible" in graded.stdout, graded.stdout
    # The run the checks were made on again was only read, and nothing of the rerun stays.
    assert files(root / "worker" / "jobs") == kept
    assert list((root / "worker" / "regrades").iterdir()) == []

    store = CampaignStore.open(root)
    try:
        state = replay(store.events())
        nominated = state.nomination["attempt"]
        stored = store.get_record(state.attempts[nominated].report)
        payload = state.final_grades["development"]
        verdict = store.get_record(payload["verdict"])
        rerun = store.get_record(verdict["checks"][0]["evidence"][0])
        signoff = json.loads(
            store.get_bytes(next(c for c in verdict["checks"] if c["name"] == "drc")["evidence"][1])
        )
    finally:
        store.close()
    assert qualify_verdict(verdict, manifest) == []
    assert (verdict["level"], verdict["eligible"], verdict["score"]) == ("L1", True, None)
    assert [check["name"] for check in verdict["checks"]] == [
        check["name"] for check in manifest["task"]["checks"]
    ]
    for check in verdict["checks"]:
        assert (check["requested"], check["achieved"], check["status"]) == ("L1", "L1", "pass")
    engines = {check["name"]: check.get("engine") for check in verdict["checks"]}
    assert engines["drc"] == engines["lvs"] == engines["density"] == "KLayout"
    assert engines["setup"] == engines["hold"] == "OpenSTA"
    assert signoff["verification_scope"]["drc"]["engine"] == "KLayout"
    # The rerun was made on the candidate's own layout and netlist.
    assert check_record(rerun, "pilot.job-report/v1") == []
    ours = {item["role"]: item["digest"] for item in stored["artifacts"]}
    theirs = {item["role"]: item["digest"] for item in rerun["artifacts"]}
    assert (theirs["def"], theirs["netlist"]) == (ours["def"], ours["netlist"])
    # What it measured again is what the search measured: the tools are deterministic here.
    objective = manifest["measurement"]["objective"]["costs"]
    assert [cost(rerun, wanted) for wanted in objective] == [
        cost(stored, wanted) for wanted in objective
    ]
    assert [entry["candidate"] for entry in payload["costs"]] == [
        cost(rerun, wanted) for wanted in objective
    ]
    home = str(Path.home())
    assert str(tmp_path) not in json.dumps(signoff) and home not in json.dumps(signoff)

    exported, _ = pilot("export", "--dir", str(root), "--out", str(out))
    assert exported.returncode == 0, exported.stdout + exported.stderr
    index = strict_loads((out / INDEX).read_bytes())
    (entry,) = index["verdicts"]
    qualified, _ = pilot(
        "qualify", str(out / entry["path"]), "--campaign", str(out / "manifest.json")
    )
    assert qualified.returncode == 0, qualified.stdout + qualified.stderr
    checked, verify_seconds = pilot(
        "verify", str(out), "--review", str(review_path(out)), "--format", "json"
    )
    assert checked.returncode == 0, checked.stdout + checked.stderr
    report = json.loads(checked.stdout)
    assert {report[part]["status"] for part in ("integrity", "anchor", "evidence")} == {"ok"}

    # Asked again at another level, the scope keeps the grade it has.
    again, _ = pilot("grade", str(root), "--level", "L0")
    assert again.returncode == 2 and "a scope is graded once" in again.stderr
    rerun_line = next(line for line in graded.stdout.splitlines() if line.startswith("rerun"))
    print(
        f"gcd8 campaign at {THREADS} threads: run {run_seconds:.1f} s (3 jobs), grade at L1 "
        f"{grade_seconds:.1f} s, verify {verify_seconds:.1f} s, nominated {nominated}; "
        f"{rerun_line}"
    )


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

    # The checks of a run on this PDK cannot be run again on its stored layout: SiPath
    # records rule deck files as inputs it could not verify and forks no such run. The
    # worker says so without running anything, and a regrade that is asked for all the
    # same is refused and leaves nothing.
    refusal = w.regrade_refusal("base.0", report, "L1")
    assert refusal is not None and "rule deck file" in refusal and "not verified" in refusal
    assert str(tmp_path) not in refusal and str(Path.home()) not in refusal
    with pytest.raises(WorkerError, match="not verified"):
        w.regrade("base.0", report, "L1")
    assert not (tmp_path / "worker" / "regrades").exists()
    print(
        f"ihp add8 baseline: wall {wall:.1f} s, tool {tool:.1f} s, threads {THREADS}, "
        f"costs {costs}, setup slack {slack}, checks {stated}; no regrade: {refusal}"
    )
