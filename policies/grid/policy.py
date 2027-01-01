#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""A grid-search policy for the pilot.policy/v1 protocol.

It uses no model, no network and nothing but the Python standard library,
and it shares no code with the controller. It reads one JSON record per line
on stdin and writes one per line on stdout.

The search is one factor at a time. For each knob the controller lists as
legal, it tries a fixed set of values, each as a single change to the current
incumbent, then stops. Numeric knobs get ``--points`` evenly spaced values
across their bounds.
"""

from __future__ import annotations

import argparse
import json
import sys

PROTOCOL = "pilot.policy/v1"
BUILD = "0.1.0"


def values_for(knob, points):
    kind = knob["type"]
    if kind == "boolean":
        return [False, True]
    if kind == "choice":
        return list(knob["values"])
    low, high = knob["min"], knob["max"]
    if points == 1 or low == high:
        grid = [(low + high) / 2]
    else:
        grid = [low + index * (high - low) / (points - 1) for index in range(points)]
    if kind == "integer":
        seen = []
        for value in grid:
            whole = round(value)
            if whole not in seen:
                seen.append(whole)
        return seen
    return [round(value, 9) for value in grid]


def send(record):
    sys.stdout.write(json.dumps(record, separators=(",", ":")) + "\n")
    sys.stdout.flush()


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--points", type=int, default=5, help="values per numeric knob")
    parser.add_argument("--name", default="grid", help="policy name to announce")
    parser.add_argument("--build", default=BUILD, help="policy build to announce")
    args = parser.parse_args()
    if args.points < 1:
        parser.error("--points must be at least 1")

    plan = None  # list of (knob name, value), fixed by the first observation
    cursor = 0
    sent = 0
    current = None

    for line in sys.stdin:
        message = json.loads(line)
        schema = message.get("schema")
        if schema == "pilot.hello/v1":
            if PROTOCOL not in message["protocols"]:
                print("no protocol in common with the controller", file=sys.stderr)
                return 3
            send(
                {
                    "schema": "pilot.ready/v1",
                    "campaign": message["campaign"],
                    "protocol": PROTOCOL,
                    "policy": {"name": args.name, "build": args.build},
                }
            )
            continue
        if schema == "pilot.close/v1":
            return 0
        if schema == "pilot.observation/v1":
            current = message
        elif schema != "pilot.correction/v1" or current is None:
            print(f"unexpected message {schema!r}", file=sys.stderr)
            return 4
        # An observation asks for the next point. A correction means the last
        # point was refused, so the search moves on to the one after it.
        legal = current["legal_actions"]
        if plan is None:
            plan = [
                (knob["name"], value)
                for knob in legal["knobs"]
                for value in values_for(knob, args.points)
            ]
        reply = {
            "schema": "pilot.proposal/v1",
            "campaign": current["campaign"],
            "request": current["request"],
            "idempotency_key": f"{current['request']}-{sent}",
            "role": current["role"],
            "parent": current["parent"],
        }
        sent += 1
        if "variant" not in legal["kinds"] or cursor >= len(plan):
            reason = "grid_exhausted" if cursor >= len(plan) else "no_variant_allowed"
            reply["action"] = {"kind": "stop", "reason": reason}
        else:
            knob, value = plan[cursor]
            cursor += 1
            reply["action"] = {"kind": "variant", "knob": knob, "value": value}
            reply["evidence"] = []
            reply["hypothesis"] = f"Grid point {cursor} of {len(plan)}."
            reply["stop_if"] = "grid_exhausted"
            reply["max_trials"] = 1
        send(reply)
    return 0


if __name__ == "__main__":
    sys.exit(main())
