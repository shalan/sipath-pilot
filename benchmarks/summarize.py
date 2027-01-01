#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Print what a campaign on the SiPath worker compared, as JSON.

One entry per job: the attempt, the knob settings it ran with, its outcome,
the checks that did not pass, the costs the objective compares, its log gain
against the baseline, and what was kept of it. Everything is read from the
campaign directory: the ledger, the records it cites and the worker's job
files. Nothing is recomputed except the log gain, which is the objective's
own definition applied to the stored reports.

    python benchmarks/summarize.py CAMPAIGN_DIR
"""

from __future__ import annotations

import contextlib
import json
import sys
from pathlib import Path
from typing import Any

from pilot.canonical import digest
from pilot.controller.grade import cost, log_gain
from pilot.controller.state import replay
from pilot.controller.store import CampaignStore


def main() -> int:
    if len(sys.argv) != 2:
        print(__doc__, file=sys.stderr)
        return 2
    root = Path(sys.argv[1])
    store = CampaignStore.open(root)
    try:
        events = store.events()
        manifest = store.manifest
        results = {
            record["attempt"]: record
            for record in (
                store.get_record(event["payload"]["result"])
                for event in events
                if event["payload"].get("result")
            )
            if record["costs"]["trials"]
        }
    finally:
        store.close()
    state = replay(events)
    objective = manifest["measurement"]["objective"]
    jobs: dict[str, dict[str, Any]] = {}
    for path in sorted((root / "worker" / "jobs").glob("*/job.json")):
        job = json.loads(path.read_text(encoding="utf-8"))
        try:
            held = json.loads((path.parent / "state.json").read_text(encoding="utf-8"))
        except FileNotFoundError:
            held = {"state": "not started"}
        report = None
        if (path.parent / "report.json").exists():
            report = json.loads((path.parent / "report.json").read_text(encoding="utf-8"))
        jobs.setdefault(job["record"]["attempt"], {"leases": []})["leases"].append(
            {"lease": job["lease"], "state": held["state"], "code": held.get("code")}
        )
        jobs[job["record"]["attempt"]]["config"] = job["record"]["config"]
        if report is not None:
            jobs[job["record"]["attempt"]]["report"] = report
    baseline = jobs.get(state.baseline or "", {}).get("report")
    attempts = []
    for attempt, result in results.items():
        held = jobs.get(attempt, {"leases": []})
        report = held.get("report")
        entry: dict[str, Any] = {
            "attempt": attempt,
            "config": held.get("config"),
            "outcome": result["outcome"],
            "leases": held["leases"],
            "wall_seconds": result["costs"]["wall_seconds"],
            "cpu_seconds": result["costs"]["cpu_seconds"],
        }
        if report is not None:
            entry["run"] = report["run"]
            entry["report"] = digest(report)
            required = {c["name"] for c in manifest["task"]["checks"] if c["required"]}
            stated = {c["name"]: c["status"] for c in report["checks"]}
            entry["required_not_passed"] = sorted(
                name for name in required if stated.get(name) != "pass"
            )
            entry["costs"] = [
                {**wanted, "value": cost(report, wanted)} for wanted in objective["costs"]
            ]
            entry["log_gain"] = None
            if baseline is not None:
                with contextlib.suppress(ValueError):  # a cost is missing on one side
                    entry["log_gain"] = log_gain(objective, baseline, report)
            entry["artifacts"] = [[a["role"], a["digest"]] for a in report["artifacts"]]
        attempts.append(entry)
    summary = {
        "campaign": manifest["campaign"],
        "manifest": digest(manifest),
        "tolerance_report": manifest["task"]["tolerance_report"],
        "tolerance": objective["tolerance"],
        "events": len(events),
        "head": events[-1]["digest"],
        "baseline": state.baseline,
        "incumbent": state.incumbent,
        "nomination": state.nomination,
        "attempts": attempts,
    }
    print(json.dumps(summary, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
