#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Interrupt a real campaign twice and show that it recovers both times.

1. The controller is killed while a job is past placement. The job must go
   on without it, and ``pilot resume`` must take the job over instead of
   starting it again.
2. The runner of a later job is killed. That job is lost, which is nobody's
   engineering failure: the controller must say so and run it again under a
   new lease.

The script drives ``pilot`` as an operator would, from outside, and reads
only the campaign directory. It prints a summary as JSON and exits 0 only if
every expectation holds.

    python benchmarks/recovery.py --manifest DIR/campaign.json \
        --worker-config DIR/worker.json [--calibration FILE] --dir OUT
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from pilot.controller.state import replay
from pilot.controller.store import CampaignStore

GRID = Path(__file__).resolve().parents[1] / "policies" / "grid" / "policy.py"
PILOT = [sys.executable, "-m", "pilot"]


def states(root: Path) -> dict[str, dict[str, Any]]:
    out = {}
    for path in sorted((root / "worker" / "jobs").glob("*/state.json")):
        try:
            out[path.parent.name] = json.loads(path.read_text(encoding="utf-8"))
        except ValueError:
            continue  # being replaced at this moment
    return out


def wait_for(
    root: Path, wanted, what: str, controller: subprocess.Popen, timeout: float = 1800.0
) -> tuple[str, dict[str, Any]]:
    """Wait for a job in a wanted state. Gives up if the controller ends first."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        for lease, state in states(root).items():
            if wanted(lease, state):
                return lease, state
        if controller.poll() is not None:
            raise SystemExit(f"the controller ended (status {controller.returncode}) before {what}")
        time.sleep(0.2)
    controller.terminate()  # the job it started is the worker's; 'pilot resume' collects it
    controller.wait()
    raise SystemExit(f"never saw {what}")


def alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--manifest", required=True)
    parser.add_argument("--worker-config", required=True)
    parser.add_argument("--calibration")
    parser.add_argument("--dir", required=True, help="campaign directory to create")
    parser.add_argument("--points", type=int, default=2, help="grid points per knob")
    parser.add_argument("--kill-controller-at", default="route_digital", metavar="STEP")
    parser.add_argument("--kill-runner-at", default="cts", metavar="STEP")
    args = parser.parse_args()
    root = Path(args.dir)
    policy = [sys.executable, str(GRID), "--points", str(args.points)]
    policy += ["--name", "grid-density", "--build", "0.1.0a1"]
    start = [*PILOT, "run", args.manifest, "--dir", str(root), "--worker", "sipath"]
    start += ["--worker-config", args.worker_config, "--poll-interval", "1"]
    if args.calibration:
        start += ["--calibration", args.calibration]
    log = open(root.with_suffix(".log"), "ab")  # noqa: SIM115

    # 1. Kill the controller while the baseline job is past placement.
    controller = subprocess.Popen([*start, "--", *policy], stdout=log, stderr=log)
    first, state = wait_for(
        root,
        lambda _, s: s.get("state") == "running" and s.get("step") == args.kill_controller_at,
        f"the baseline reached {args.kill_controller_at}",
        controller,
    )
    controller.send_signal(signal.SIGKILL)
    controller.wait()
    runner = state["pid"]
    time.sleep(2)
    survived = alive(runner) and states(root)[first]["state"] == "running"

    # 2. Resume, and kill the runner of the next job that reaches the chosen step.
    resumed = subprocess.Popen([*PILOT, "resume", str(root)], stdout=log, stderr=log)
    second, state = wait_for(
        root,
        lambda lease, s: (
            lease != first and s.get("state") == "running" and s.get("step") == args.kill_runner_at
        ),
        f"a later job reached {args.kill_runner_at}",
        resumed,
    )
    with contextlib.suppress(ProcessLookupError):
        os.kill(state["pid"], signal.SIGKILL)
    status = resumed.wait()
    log.close()

    store = CampaignStore.open(root)
    try:
        events = store.events()
        final = replay(events)
        results = [
            store.get_record(event["payload"]["result"])
            for event in events
            if event["payload"].get("result")
        ]
    finally:
        store.close()
    held = states(root)
    dispatched = [event["payload"]["lease"] for event in events if event["kind"] == "dispatch"]
    lost = [r for r in results if r.get("rejection_code") == "infrastructure.worker_lost"]
    runs = {lease: state.get("run") for lease, state in held.items()}
    summary = {
        "controller_killed_at": args.kill_controller_at,
        "job_survived_the_controller": survived,
        "baseline_lease": first,
        "baseline_ran_once": dispatched.count(first) == 1 and held[first]["pid"] == runner,
        "baseline_state": held[first]["state"],
        "runner_killed_at": args.kill_runner_at,
        "lost_lease": second,
        "lost_state": held[second]["state"],
        "lost_code": held[second].get("code"),
        "lost_results": len(lost),
        "lost_charged_to_engineering": any(
            r.get("rejection_class") != "infrastructure" for r in lost
        ),
        "leases": len(dispatched),
        "runs": len({run for run in runs.values() if run}),
        "resume_exit_status": status,
        "nomination": final.nomination,
        "events": len(events),
        "kinds": [event["kind"] for event in events],
    }
    print(json.dumps(summary, indent=2))
    expected = (
        survived
        and summary["baseline_ran_once"]
        and summary["baseline_state"] == "succeeded"
        and summary["lost_code"] == "infrastructure.worker_lost"
        and len(lost) == 1
        and not summary["lost_charged_to_engineering"]
        and status == 0
        and final.nomination is not None
    )
    return 0 if expected else 1


if __name__ == "__main__":
    raise SystemExit(main())
