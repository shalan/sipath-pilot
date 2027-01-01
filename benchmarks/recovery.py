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
every expectation holds: the baseline ran once, the lost job was run again
under another lease for the same candidate, and that second run reached a
result. A campaign whose budget left no room for the retry recovered nothing
that can be shown, and the script exits 1 and says the demonstration is
incomplete.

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


def records(root: Path) -> dict[str, dict[str, Any]]:
    """What each lease was asked to run: the job's own record of its attempt."""
    out = {}
    for path in sorted((root / "worker" / "jobs").glob("*/job.json")):
        out[path.parent.name] = json.loads(path.read_text(encoding="utf-8"))["record"]
    return out


def retry_of(
    asked: dict[str, dict[str, Any]], lost_lease: str, dispatched: list[str]
) -> str | None:
    """The lease under which the lost job's candidate was run again, if it was.

    A retry is a later dispatch, under another lease, of the same candidate:
    the same parent, configuration and seed. Its attempt is named after the
    one it replaces.
    """
    lost = asked.get(lost_lease)
    if lost is None or lost_lease not in dispatched:
        return None
    same = ("parent", "config", "seed")
    for lease in dispatched[dispatched.index(lost_lease) + 1 :]:
        other = asked.get(lease)
        if (
            lease != lost_lease
            and other is not None
            and all(other[member] == lost[member] for member in same)
            and other["attempt"].startswith(lost["attempt"] + ".")
        ):
            return lease
    return None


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
    asked = records(root)
    dispatched = [event["payload"]["lease"] for event in events if event["kind"] == "dispatch"]
    lost = [r for r in results if r.get("rejection_code") == "infrastructure.worker_lost"]
    runs = {lease: state.get("run") for lease, state in held.items()}
    again = retry_of(asked, second, dispatched)
    # The retry reached a result: the ledger holds a result for its attempt,
    # naming the lost attempt as the one it replaces, whose job ran to its end.
    # Whether the candidate then improved is the campaign's business, not this script's.
    retried = asked[again]["attempt"] if again else None
    settled = [
        r
        for r in results
        if again
        and r.get("attempt") == retried
        and r.get("retry_of") == asked[second]["attempt"]
        and r["execution"]["status"] == "succeeded"
    ]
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
        "lost_attempt": asked[second]["attempt"] if second in asked else None,
        "retry_lease": again,
        "retry_attempt": retried,
        "retry_state": held[again]["state"] if again in held else None,
        "retry_reached_a_result": bool(settled),
        "retry_is_a_fresh_run": bool(again) and runs.get(again) not in (None, runs.get(second)),
        "leases": len(dispatched),
        "runs": len({run for run in runs.values() if run}),
        "resume_exit_status": status,
        "nomination": final.nomination,
        "events": len(events),
        "kinds": [event["kind"] for event in events],
    }
    recovered = (
        again is not None
        and summary["retry_state"] == "succeeded"
        and summary["retry_reached_a_result"]
        and summary["retry_is_a_fresh_run"]
    )
    expected = (
        survived
        and summary["baseline_ran_once"]
        and summary["baseline_state"] == "succeeded"
        and summary["lost_code"] == "infrastructure.worker_lost"
        and len(lost) == 1
        and not summary["lost_charged_to_engineering"]
        and recovered
        and status == 0
        and final.nomination is not None
    )
    summary["demonstration"] = "complete" if expected else "incomplete"
    if not recovered:
        summary["incomplete_because"] = (
            "the lost job was not run again to a result under another lease; "
            "a campaign needs budget for the retry (max_trials) to show a recovery"
        )
    print(json.dumps(summary, indent=2))
    return 0 if expected else 1


if __name__ == "__main__":
    raise SystemExit(main())
