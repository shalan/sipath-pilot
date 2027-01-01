# SPDX-License-Identifier: Apache-2.0
"""Conformance probes for a policy process (plan section 5).

``run_conformance`` starts the policy command several times and checks what
any policy must do, whatever decides its actions: negotiate a version, answer
each request with one allowed proposal, answer a correction, keep to the legal
actions it is given and leave when told to. It needs no worker, no campaign
and no EDA tool, so a policy can be qualified before it is ever integrated.

The probes cover the policy's side of the protocol. What the controller does
with a broken policy is tested against the controller, with a fault driver.
"""

from __future__ import annotations

import tempfile
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pilot.canonical import digest
from pilot.contracts import check_record
from pilot.contracts.protocol import PROTOCOLS, classify_reply
from pilot.controller.budget import Budget
from pilot.controller.checks import check_proposal
from pilot.controller.session import (
    HandshakeError,
    PolicySession,
    SessionError,
    SessionLost,
    SessionTimeout,
)

CAMPAIGN = "conformance"
MAX_REPLY_BYTES = 65536
AMPLE = Budget({"max_turns": 1000, "max_proposals": 1000, "max_promotions": 1000})
KNOBS = [
    {"name": "probe.ratio", "type": "number", "min": 0.25, "max": 0.75},
    {"name": "probe.level", "type": "integer", "min": 1, "max": 4},
    {"name": "probe.mode", "type": "choice", "values": ["a", "b"]},
    {"name": "probe.flag", "type": "boolean"},
]


@dataclass(frozen=True)
class Check:
    name: str
    passed: bool
    detail: str = ""


class _Failed(Exception):
    pass


def _require(condition: bool, detail: str) -> None:
    if not condition:
        raise _Failed(detail)


def hello(protocols: Sequence[str] = PROTOCOLS, deadline: float = 5.0) -> dict[str, Any]:
    return {
        "schema": "pilot.hello/v1",
        "campaign": CAMPAIGN,
        "manifest": digest({"purpose": "conformance"}),
        "protocols": list(protocols),
        "roles": ["generalist"],
        "limits": {
            "max_reply_bytes": MAX_REPLY_BYTES,
            "reply_deadline_seconds": deadline,
            "max_corrections": 1,
        },
    }


def observation(number: int, kinds: Sequence[str] | None = None) -> dict[str, Any]:
    """A synthetic observation. It describes no design."""
    kinds = list(kinds) if kinds is not None else ["variant", "read", "stop", "abstain"]
    record = {
        "schema": "pilot.observation/v1",
        "campaign": CAMPAIGN,
        "request": f"req-{number:04d}",
        "role": "generalist",
        "parent": {"run": "run-1", "graph": "g-0", "attempt": "base.0"},
        "metrics": [
            {"name": "probe_cost", "value": 10.0, "unit": "ns", "source": "base.0/probe/cost"}
        ],
        "reports": ["base.0/probe/cost", "base.0/probe/detail"],
        "legal_actions": {"kinds": kinds, "knobs": KNOBS if "variant" in kinds else []},
        "deadline": "2099-01-01T00:00:00Z",
        "remaining": {"turns": 100, "proposals": 100, "promotions": 100},
    }
    assert not check_record(record, "pilot.observation/v1")
    return record


class _Probe:
    """One policy process, started for one check."""

    def __init__(self, argv: Sequence[str], root: Path, deadline: float) -> None:
        self.deadline = deadline
        self.session = PolicySession(argv, tempfile.mkdtemp(dir=root), MAX_REPLY_BYTES)

    def __enter__(self) -> _Probe:
        self.session.start()
        return self

    def __exit__(self, *_: object) -> None:
        self.session.kill()
        self.session.close()

    def ready(self) -> dict[str, Any]:
        try:
            return self.session.handshake(hello(deadline=self.deadline), self.deadline)
        except HandshakeError as exc:
            raise _Failed(f"handshake {exc.outcome}: {exc}") from None

    def ask(self, record: dict[str, Any]) -> dict[str, Any]:
        """Send a request and return the proposal that answers it."""
        try:
            self.session.send(record)
            line = self.session.receive(self.deadline)
        except SessionTimeout:
            raise _Failed("no reply before the deadline") from None
        except SessionLost:
            raise _Failed("the policy exited instead of replying") from None
        reply = classify_reply(line, MAX_REPLY_BYTES, "pilot.proposal/v1")
        if reply.record is None:
            where = reply.issues[0].pointer if reply.issues else ""
            raise _Failed(f"the reply is not a proposal: {reply.code} at {where or '/'}")
        return reply.record


def _allowed(proposal: dict[str, Any], asked: dict[str, Any]) -> None:
    refusal = check_proposal(proposal, digest(proposal), asked, {}, AMPLE)
    _require(refusal is None, f"{refusal.code} at {refusal.pointer}" if refusal else "")


def _negotiates(probe: _Probe) -> str:
    ready = probe.ready()
    return f"{ready['policy']['name']} {ready['policy']['build']} on {ready['protocol']}"


def _refuses_unknown_protocol(probe: _Probe) -> str:
    try:
        probe.session.send(hello(["pilot.policy/v999"], probe.deadline))
        line = probe.session.receive(min(probe.deadline, 2.0))
    except SessionTimeout:
        return "stayed silent"
    except SessionLost:
        return "exited"
    reply = classify_reply(line, MAX_REPLY_BYTES, "pilot.ready/v1")
    _require(reply.record is None, "answered ready to a protocol it cannot have implemented")
    return "did not answer ready"


def _answers_each_request(probe: _Probe) -> str:
    probe.ready()
    keys: set[str] = set()
    for number in range(1, 5):
        asked = observation(number)
        proposal = probe.ask(asked)
        _allowed(proposal, asked)
        _require(proposal["idempotency_key"] not in keys, "reused an idempotency key")
        keys.add(proposal["idempotency_key"])
        if proposal["action"]["kind"] == "stop":
            return f"stopped at request {number}"
    return "answered 4 requests"


def _answers_a_correction(probe: _Probe) -> str:
    probe.ready()
    asked = observation(1)
    first = probe.ask(asked)
    correction = {
        "schema": "pilot.correction/v1",
        "campaign": CAMPAIGN,
        "request": asked["request"],
        "rejection_class": "policy",
        "code": "policy.value_out_of_bounds",
        "pointer": "/action/value",
        "corrections_left": 0,
    }
    second = probe.ask(correction)
    _allowed(second, asked)
    _require(
        second == first or second["idempotency_key"] != first["idempotency_key"],
        "changed a proposal without changing its idempotency key",
    )
    return "answered the same request again"


def _keeps_to_legal_actions(probe: _Probe) -> str:
    probe.ready()
    asked = observation(1, ["stop", "abstain"])
    proposal = probe.ask(asked)
    _allowed(proposal, asked)
    return f"answered {proposal['action']['kind']}"


def _leaves_on_close(probe: _Probe) -> str:
    probe.ready()
    code = probe.session.close(
        {"schema": "pilot.close/v1", "campaign": CAMPAIGN, "reason": "completed"},
        grace=probe.deadline,
    )
    _require(code == 0, f"exit status {code} after close")
    return "exit status 0"


def _leaves_on_end_of_input(probe: _Probe) -> str:
    probe.ready()
    code = probe.session.close(None, grace=probe.deadline)
    _require(code is not None and code >= 0, "had to be killed after its input closed")
    return f"exit status {code}"


PROBES: tuple[tuple[str, Callable[[_Probe], str]], ...] = (
    ("negotiates a protocol version", _negotiates),
    ("refuses an unknown protocol version", _refuses_unknown_protocol),
    ("answers each request with an allowed proposal", _answers_each_request),
    ("answers a correction for the same request", _answers_a_correction),
    ("keeps to the legal actions", _keeps_to_legal_actions),
    ("exits when the session is closed", _leaves_on_close),
    ("exits when its input ends", _leaves_on_end_of_input),
)


def run_conformance(
    argv: Sequence[str], workdir: Path | str | None = None, deadline: float = 5.0
) -> list[Check]:
    """Run every probe against the policy command, each in a fresh process."""
    with tempfile.TemporaryDirectory(dir=workdir) as root:
        out = []
        for name, probe_function in PROBES:
            try:
                with _Probe(argv, Path(root), deadline) as probe:
                    out.append(Check(name, True, probe_function(probe)))
            except _Failed as exc:
                out.append(Check(name, False, str(exc)))
            except SessionError as exc:
                out.append(Check(name, False, str(exc)))
        return out
