# SPDX-License-Identifier: Apache-2.0
"""Phase A from end to end, once for each kind of worker (plan sections 4, 5 and 18).

The exit test of the phase: a campaign is interrupted and recovered, graded,
exported, and its bundle is verified where the campaign no longer exists.
Every step is the command, in a process of its own. The controller is killed
while a job is running; the verification runs in a directory that holds the
bundle and its review record and nothing else.

Each step has tests of its own that go further: ``test_recovery`` for the
interruption, ``test_grader`` and ``test_regrade`` for the grade,
``test_export`` and ``test_verify`` for the bundle, ``test_platform_binding``
for an installation that is not the manifest's. ``test_sipath_live`` runs the
same chain on the real tools.
"""

from __future__ import annotations

import json
import os
import shutil
import signal
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

from pilot.bundle import INDEX
from pilot.bundle.export import review_path
from pilot.canonical import canonical_bytes, strict_loads
from pilot.controller.state import replay
from pilot.controller.store import CampaignStore
from support.harness import GRID
from support.harness import manifest as sim_manifest
from support.sipath import Fake, declared
from support.sipath import manifest as sipath_manifest

ROOT = Path(__file__).resolve().parent.parent
ENV = {**os.environ, "PYTHONPATH": str(ROOT / "src")}
PILOT = [sys.executable, "-m", "pilot"]


def pilot(*argv: str, cwd: Path | None = None) -> subprocess.CompletedProcess:
    """The command in a process of its own."""
    return subprocess.run(
        [*PILOT, *argv], capture_output=True, text=True, check=False, timeout=300, env=ENV, cwd=cwd
    )


def wait_for(predicate, seconds: float = 60.0):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(0.05)
    raise AssertionError("condition not reached in time")


def events_on_disk(root: Path) -> list[dict]:
    try:
        connection = sqlite3.connect(f"file:{root / 'ledger.sqlite'}?mode=ro", uri=True)
        rows = connection.execute("SELECT body FROM events ORDER BY sequence").fetchall()
        connection.close()
    except sqlite3.Error:
        return []
    return [json.loads(bytes(body)) for (body,) in rows]


def kinds_on_disk(root: Path) -> list[str]:
    return [event["kind"] for event in events_on_disk(root)]


def dispatched(root: Path) -> list[str]:
    return [event["attempt"] for event in events_on_disk(root) if event["kind"] == "dispatch"]


def killed_while(command: list[str], reached) -> None:
    """Start the controller, wait for ``reached``, and kill it with what it started."""
    controller = subprocess.Popen(
        [*PILOT, *command],
        env=ENV,
        start_new_session=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        wait_for(reached)
        os.killpg(controller.pid, signal.SIGKILL)
    finally:
        controller.wait(timeout=10)
    assert controller.returncode == -signal.SIGKILL


def graded_exported_and_verified_alone(tmp_path: Path, root: Path, level: str, eligible: bool):
    """Grade, export, remove the campaign, and verify what is left. Returns the grade's output."""
    graded = pilot("grade", str(root))
    assert graded.returncode == 0, graded.stdout + graded.stderr

    store = CampaignStore.open(root)
    try:
        state = replay(store.events())
        verdicts = {
            scope: store.get_record(payload["verdict"])
            for scope, payload in state.final_grades.items()
        }
    finally:
        store.close()
    assert state.closed and state.nomination["attempt"] is not None
    assert verdicts, "the campaign permits no grading scope"
    development = verdicts["development"]
    assert (development["level"], development["eligible"]) == (level, eligible)

    out = tmp_path / "bundle"
    exported = pilot("export", "--dir", str(root), "--out", str(out))
    assert exported.returncode == 0, exported.stdout + exported.stderr

    # What a reviewer is handed: the bundle and the record that anchors it.
    alone = tmp_path / "handed-over"
    alone.mkdir()
    shutil.move(out, alone / "bundle")
    shutil.move(review_path(out), alone / "bundle.review.json")
    shutil.rmtree(root)
    assert sorted(p.name for p in alone.iterdir()) == ["bundle", "bundle.review.json"]

    index = strict_loads((alone / "bundle" / INDEX).read_bytes())
    assert len(index["verdicts"]) == len(verdicts)
    for entry in index["verdicts"]:
        qualified = pilot(
            "qualify", f"bundle/{entry['path']}", "--campaign", "bundle/manifest.json", cwd=alone
        )
        assert qualified.returncode == 0, qualified.stdout + qualified.stderr
    checked = pilot(
        "verify", "bundle", "--review", "bundle.review.json", "--format", "json", cwd=alone
    )
    assert checked.returncode == 0, checked.stdout + checked.stderr
    report = json.loads(checked.stdout)
    assert {report[part]["status"] for part in ("integrity", "anchor", "evidence")} == {"ok"}
    return graded.stdout, report, index


def test_the_simulated_worker_from_an_interrupted_run_to_a_verified_bundle(tmp_path):
    root = tmp_path / "campaign"
    (tmp_path / "manifest.json").write_bytes(canonical_bytes(sim_manifest()))
    slow = {"optimum": {"place.density": 0.6}, "duration_polls": 40}
    (tmp_path / "sim.json").write_text(json.dumps(slow))
    policy = [sys.executable, str(GRID), "--points", "2"]
    killed_while(
        [
            "run",
            str(tmp_path / "manifest.json"),
            "--dir",
            str(root),
            "--worker-config",
            str(tmp_path / "sim.json"),
            "--poll-interval",
            "0.05",
            "--",
            *policy,
        ],
        lambda: kinds_on_disk(root).count("dispatch") == 2,
    )
    interrupted = kinds_on_disk(root)
    assert interrupted[-1] == "dispatch" and "nomination" not in interrupted

    binding = json.loads((root / "run.json").read_text())
    binding["worker"]["config"]["duration_polls"] = 2  # let the simulated jobs end sooner
    (root / "run.json").write_text(json.dumps(binding))
    resumed = pilot("resume", str(root))
    assert resumed.returncode == 0, resumed.stdout + resumed.stderr
    recovered = kinds_on_disk(root)
    assert recovered[: len(interrupted)] == interrupted  # the same ledger went on
    assert "reconciliation" in recovered and "nomination" in recovered
    # The job that was running when the controller died was not started a second time.
    assert dispatched(root).count("var.1") == 1

    # The simulation keeps no file, so its candidate is graded and is never eligible,
    # and its bundle says that its artifacts are withheld: consistent, and no full audit.
    said, report, index = graded_exported_and_verified_alone(tmp_path, root, None, False)
    assert "not eligible" in said
    assert index["ledger"]["last_sequence"] >= len(recovered)
    assert report["withheld"] > 0 and not report["full_audit"]


def test_the_sipath_worker_from_an_interrupted_run_to_a_verified_bundle(tmp_path):
    fake = Fake(tmp_path / "fake")
    record = sipath_manifest()
    record["task"]["tolerance_report"] = None
    record = declared(record, fake, tmp_path)
    (tmp_path / "campaign.json").write_text(json.dumps(record))
    (tmp_path / "worker.json").write_text(json.dumps(fake.settings()))
    root = tmp_path / "campaign"
    policy = [sys.executable, str(GRID), "--points", "3", "--name", "grid", "--build", "0.1.0"]

    fake.update(hang=["place"])
    jobs = root / "worker" / "jobs"
    killed_while(
        [
            "run",
            str(tmp_path / "campaign.json"),
            "--dir",
            str(root),
            "--worker",
            "sipath",
            "--worker-config",
            str(tmp_path / "worker.json"),
            "--poll-interval",
            "0.02",
            "--",
            *policy,
        ],
        lambda: any(
            json.loads(p.read_text()).get("step") == "place" for p in jobs.glob("*/state.json")
        ),
    )
    interrupted = kinds_on_disk(root)
    assert "nomination" not in interrupted
    fake.update(hang=[])

    resumed = pilot("resume", str(root))
    assert resumed.returncode == 0, resumed.stdout + resumed.stderr
    recovered = kinds_on_disk(root)
    assert recovered[: len(interrupted)] == interrupted and "nomination" in recovered
    # One flow per attempt: what the killed controller had started was not started again.
    assert len(set(dispatched(root))) == len(dispatched(root)) == len(fake.job_runs())

    # The stand-in server can run the checks again, as SiPath does on SKY130: level L1.
    said, report, index = graded_exported_and_verified_alone(tmp_path, root, "L1", True)
    assert "asked at L1, reached L1, eligible" in said
    assert report["withheld"] == 0 and report["full_audit"]
    roles = {entry["role"] for entry in index["artifacts"]}
    assert {"job_report", "evidence"} <= roles
