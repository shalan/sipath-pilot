# SPDX-License-Identifier: Apache-2.0
"""The policy wire protocol (plan section 5).

A policy is a child process. The controller and the policy exchange one JSON
record per line, in UTF-8, on the policy's stdin and stdout. Nothing else
crosses the boundary. This module defines the framing, version negotiation
and the classification of a reply; running the process is the controller's
job.

Exchange under ``pilot.policy/v1``::

    controller -> policy   pilot.hello/v1
    policy -> controller   pilot.ready/v1
    repeat:
        controller -> policy   pilot.observation/v1
        policy -> controller   pilot.proposal/v1
        controller -> policy   pilot.correction/v1   (only after a rejected reply)
    controller -> policy   pilot.close/v1
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from pilot.canonical import FormatError, canonical_bytes, strict_loads
from pilot.contracts.registry import Issue, validate

PROTOCOLS: tuple[str, ...] = ("pilot.policy/v1",)
"""Protocol versions this build speaks, most preferred first."""

CONTROLLER_MESSAGES: Mapping[str, tuple[str, ...]] = {
    "pilot.policy/v1": (
        "pilot.hello/v1",
        "pilot.observation/v1",
        "pilot.correction/v1",
        "pilot.close/v1",
    ),
}
POLICY_MESSAGES: Mapping[str, tuple[str, ...]] = {
    "pilot.policy/v1": ("pilot.ready/v1", "pilot.proposal/v1"),
}


def negotiate(offered: Iterable[str], supported: Iterable[str] = PROTOCOLS) -> str | None:
    """Pick the protocol version for a session.

    ``offered`` is the controller's list from ``pilot.hello/v1``, most
    preferred first. The result is the first offered version the policy
    supports, or None when there is none and the session must not start.
    """
    known = set(supported)
    for name in offered:
        if name in known:
            return name
    return None


def encode_line(record: Mapping[str, Any]) -> bytes:
    """One record as one line. Canonical JSON never contains a raw newline."""
    return canonical_bytes(record) + b"\n"


def decode_line(line: bytes, max_bytes: int) -> dict[str, Any]:
    """Parse one line from a policy. Raise ``FormatError`` with a ``format.*`` code."""
    body = line[:-1] if line.endswith(b"\n") else line
    if body.endswith(b"\r"):
        body = body[:-1]
    if len(body) > max_bytes:
        raise FormatError("format.too_large", "reply exceeds max_reply_bytes")
    if b"\n" in body:
        raise FormatError("format.not_json", "a reply must be a single line")
    value = strict_loads(body)
    if not isinstance(value, dict):
        raise FormatError("format.not_object", "a reply must be a JSON object")
    return value


@dataclass(frozen=True)
class Reply:
    """A classified reply. ``record`` is set only when the reply conforms."""

    record: dict[str, Any] | None
    code: str | None
    issues: tuple[Issue, ...]

    @property
    def accepted(self) -> bool:
        return self.code is None


def classify_reply(line: bytes, max_bytes: int, expect: str | tuple[str, ...]) -> Reply:
    """Decide whether a reply is well formed, before any policy check.

    A reply that fails here is a ``format`` rejection (plan section 14, G4).
    Whether a well-formed proposal is allowed is decided later, against the
    observation it answers and the frozen manifest.
    """
    try:
        record = decode_line(line, max_bytes)
    except FormatError as exc:
        return Reply(None, exc.code, (Issue("parse", exc.code, "", exc.detail),))
    issues = validate(record, expect)
    if not issues:
        return Reply(record, None, ())
    unknown = any(issue.code == "format.unknown_schema" for issue in issues)
    code = "format.unknown_schema" if unknown else "format.schema_violation"
    return Reply(None, code, tuple(issues))
