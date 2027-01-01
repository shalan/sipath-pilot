#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""A scripted policy for the pilot.policy/v1 protocol.

It plays back a fixed list of actions, one per request, and then stops. It
uses no model, no network and nothing but the Python standard library, and it
shares no code with the controller.

The script is a JSON array of actions as they appear in a proposal, for
example::

    [
      {"kind": "read", "target": "base.0/sta/setup"},
      {"kind": "variant", "knob": "place.density", "value": 0.55},
      {"kind": "stop", "reason": "done"}
    ]

A variant may carry ``evidence`` and ``hypothesis`` beside its action
members; they are moved to the proposal. When the script runs out, or a
correction arrives after its last entry, the policy stops.
"""

from __future__ import annotations

import argparse
import json
import sys

PROTOCOL = "pilot.policy/v1"
BUILD = "0.1.0"
EXTRAS = ("evidence", "hypothesis", "stop_if", "max_trials")


def send(record):
    sys.stdout.write(json.dumps(record, separators=(",", ":")) + "\n")
    sys.stdout.flush()


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--script", required=True, help="JSON file holding the list of actions")
    parser.add_argument("--name", default="scripted", help="policy name to announce")
    parser.add_argument("--build", default=BUILD, help="policy build to announce")
    args = parser.parse_args()
    with open(args.script, encoding="utf-8") as handle:
        script = json.load(handle)
    if not isinstance(script, list):
        parser.error("the script must be a JSON array of actions")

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
        step = dict(script[cursor]) if cursor < len(script) else None
        cursor += 1
        reply = {
            "schema": "pilot.proposal/v1",
            "campaign": current["campaign"],
            "request": current["request"],
            "idempotency_key": f"{current['request']}-{sent}",
            "role": current["role"],
            "parent": current["parent"],
        }
        sent += 1
        legal = current["legal_actions"]["kinds"]
        if step is None:
            reply["action"] = {"kind": "stop", "reason": "script_exhausted"}
        elif step.get("kind") not in legal:
            # Never send what the controller has said it will refuse.
            reply["action"] = {"kind": "stop", "reason": "scripted_action_not_legal"}
        else:
            extras = {name: step.pop(name) for name in EXTRAS if name in step}
            reply["action"] = step
            if step.get("kind") == "variant":
                reply["evidence"] = extras.get("evidence", [])
                reply["hypothesis"] = extras.get("hypothesis", f"Scripted step {cursor}.")
                reply["stop_if"] = extras.get("stop_if", "script_exhausted")
                reply["max_trials"] = extras.get("max_trials", 1)
        send(reply)
    return 0


if __name__ == "__main__":
    sys.exit(main())
