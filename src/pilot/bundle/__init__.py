# SPDX-License-Identifier: Apache-2.0
"""The offline evidence bundle of a campaign (plan section 18): its layout.

A bundle is a directory::

    bundle.json                 the index, a pilot.bundle/v1
    manifest.json               the frozen campaign manifest
    ledger.ndjson               the events of the interval, one to a line
    verdicts/<hex>.json         each verdict a final grade cites
    objects/sha256/<hex>        every other object the bundle cites and includes

The manifest, each verdict and each object is canonical JSON or the bytes as
they were kept, so the SHA-256 of the file is the digest it is cited by. The
ledger is bound by its chain, and the index by its inventory. The index lists
each object under ``artifacts`` with its role, digest and length, whether it
is included or withheld. What writes a bundle and what checks one both read
the layout from here.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from pilot.canonical import DIGEST_PREFIX

INDEX = "bundle.json"
MANIFEST = "manifest.json"
LEDGER = "ledger.ndjson"

REFERENCES = {
    "execution": "execution",
    "report": "job_report",
    "result": "result",
    "content": "read_content",
    "observation": "observation",
    "reply": "reply",
    "proposal": "proposal",
    "redaction": "redaction",
}
"""Members of an event's payload that cite a kept object, and the role it is listed under.

``verdict`` cites one too; a verdict is listed under ``verdicts``. The other
digests of a payload identify something that is not an object of its own: a
job specification, the policy command, a bundle's inventory.
"""

CITING = ("report", "result")
"""References to records that in turn name artifacts, each with its role and length."""


def object_path(name: str) -> str:
    """Where a bundle keeps the object of a digest."""
    return f"objects/sha256/{name.removeprefix(DIGEST_PREFIX)}"


def verdict_path(name: str) -> str:
    return f"verdicts/{name.removeprefix(DIGEST_PREFIX)}.json"


def lineage(events: Sequence[Mapping[str, Any]], attempt: str) -> list[int]:
    """Sequence numbers of the events of an attempt and of every attempt it descends from.

    An attempt descends from the one it was proposed against, as its
    reservation states. The nomination and each final grade name the
    nominated attempt, so they belong to its lineage.
    """
    parents = {
        event["attempt"]: event.get("parent_attempt")
        for event in events
        if event["kind"] == "reservation"
    }
    line: set[str] = set()
    current: str | None = attempt
    while current is not None and current not in line:
        line.add(current)
        current = parents.get(current)
    return [event["sequence"] for event in events if event.get("attempt") in line]
