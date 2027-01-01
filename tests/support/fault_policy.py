#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""A fault-injection driver that speaks, and deliberately breaks, pilot.policy/v1.

It plays a script of steps, one per message that asks for a reply (an
observation or a correction). A step is an object with any of:

    action     the action of a well-formed proposal
    override   members merged over the proposal, to make it stale, reuse a
               key, add an unknown member and so on; a value of null removes
    raw        a line written as is, in place of a proposal
    size       a line of this many bytes, in place of a proposal
    repeat     write the previous line again, byte for byte
    then       a list of further steps written at once, without waiting
    stderr     text written to stderr first
    hang       never answer
    exit       exit with this status without answering

When the script runs out it stops the episode. It uses only the standard
library and shares no code with the controller.
"""

from __future__ import annotations

import argparse
import json
import sys
import time

PROTOCOL = "pilot.policy/v1"


def write(text):
    sys.stdout.write(text + "\n")
    sys.stdout.flush()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--script", required=True)
    parser.add_argument("--name", default="fault")
    parser.add_argument("--build", default="0")
    parser.add_argument("--ready", default="ok", help="ok, silent, garbage, exit or a protocol")
    args = parser.parse_args()
    with open(args.script, encoding="utf-8") as handle:
        script = json.load(handle)

    state = {"sent": 0, "last": None, "current": None}

    def emit(step):
        current = state["current"]
        if "stderr" in step:
            print(step["stderr"], file=sys.stderr, flush=True)
        if step.get("hang"):
            time.sleep(3600)
        if "exit" in step:
            sys.exit(step["exit"])
        if step.get("repeat"):
            line = state["last"]
        elif "raw" in step:
            line = step["raw"]
        elif "size" in step:
            line = "x" * step["size"]
        else:
            action = step.get("action", {"kind": "stop", "reason": "script_exhausted"})
            reply = {
                "schema": "pilot.proposal/v1",
                "campaign": current["campaign"],
                "request": current["request"],
                "idempotency_key": f"{current['request']}-{state['sent']}",
                "role": current["role"],
                "parent": current["parent"],
                "action": action,
            }
            if action.get("kind") == "variant":
                reply.update(evidence=[], hypothesis="Fault driver.", stop_if="never", max_trials=1)
            for key, value in step.get("override", {}).items():
                if value is None:
                    reply.pop(key, None)
                else:
                    reply[key] = value
            line = json.dumps(reply, separators=(",", ":"))
        state["sent"] += 1
        state["last"] = line
        write(line)
        for more in step.get("then", []):
            emit(more)

    cursor = 0
    for raw in sys.stdin:
        message = json.loads(raw)
        schema = message.get("schema")
        if schema == "pilot.hello/v1":
            if args.ready == "silent":
                time.sleep(3600)
            if args.ready == "exit":
                return 7
            if args.ready == "garbage":
                write("not json")
                continue
            protocol = PROTOCOL if args.ready == "ok" else args.ready
            write(
                json.dumps(
                    {
                        "schema": "pilot.ready/v1",
                        "campaign": message["campaign"],
                        "protocol": protocol,
                        "policy": {"name": args.name, "build": args.build},
                    }
                )
            )
            continue
        if schema == "pilot.close/v1":
            return 0
        if schema == "pilot.observation/v1":
            state["current"] = message
        step = script[cursor] if cursor < len(script) else {}
        cursor += 1
        emit(step)
    return 0


if __name__ == "__main__":
    sys.exit(main())
