# SPDX-License-Identifier: Apache-2.0
"""Digest rules for the ledger chain and the evidence bundle (plan section 18).

This module defines how digests are computed and compared. Storing the ledger
is the controller's job and walking a bundle on disk is the ``verify``
command's job; both build on these functions.
"""

from __future__ import annotations

import hashlib
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from pilot.canonical import DIGEST_PREFIX, canonical_bytes, digest, digest_to_raw, integral

GENESIS = DIGEST_PREFIX + "00" * 32
"""Predecessor of the first event of a campaign: 32 zero bytes."""


def event_digest(event: Mapping[str, Any]) -> str:
    """Digest of one ledger event.

    The hash input is the 32 raw bytes of ``prev`` followed by the canonical
    JSON of the event with its ``digest`` member removed. The body therefore
    includes the sequence number, the campaign and the event ID.
    """
    body = {key: value for key, value in event.items() if key != "digest"}
    hasher = hashlib.sha256()
    hasher.update(digest_to_raw(event["prev"]))
    hasher.update(canonical_bytes(body))
    return DIGEST_PREFIX + hasher.hexdigest()


def seal(event: Mapping[str, Any]) -> dict[str, Any]:
    """Return a copy of ``event`` with its ``digest`` member set."""
    sealed = {key: value for key, value in event.items() if key != "digest"}
    sealed["digest"] = event_digest(sealed)
    return sealed


@dataclass(frozen=True)
class ChainFault:
    """The first event at which a chain stops verifying."""

    index: int
    sequence: int | None
    event: str | None
    reason: str


def verify_chain(
    events: Iterable[Mapping[str, Any]],
    start_prev: str = GENESIS,
    first_sequence: int | None = None,
) -> ChainFault | None:
    """Check an ordered run of events. Return the first fault, or None.

    ``start_prev`` is the digest the first event must chain from: the genesis
    value for a full interval, or the retained predecessor for a segment.
    Reasons: ``sequence`` (gap, repeat or reordering), ``campaign``, ``prev``
    (link does not match the previous digest) and ``digest`` (content changed).
    A sequence number is read as the integer it stands for, so ``2`` and
    ``2.0`` are the same position here as they are to the schema and the hash.
    A clean result shows internal consistency only. Detecting a rewritten
    chain or a dropped tail needs the external head in a review record.
    """
    expected_prev = start_prev
    expected_sequence = integral(first_sequence) if first_sequence is not None else None
    campaign: Any = None
    for index, event in enumerate(events):
        sequence = integral(event.get("sequence"))
        if sequence is None or sequence < 0:
            return _fault(index, event, "sequence")
        if expected_sequence is not None and sequence != expected_sequence:
            return _fault(index, event, "sequence")
        if index == 0:
            campaign = event.get("campaign")
        elif event.get("campaign") != campaign:
            return _fault(index, event, "campaign")
        if event.get("prev") != expected_prev:
            return _fault(index, event, "prev")
        try:
            actual = event_digest(event)
        except (KeyError, ValueError, TypeError):
            return _fault(index, event, "digest")
        if event.get("digest") != actual:
            return _fault(index, event, "digest")
        expected_prev = actual
        expected_sequence = sequence + 1
    return None


def _fault(index: int, event: Mapping[str, Any], reason: str) -> ChainFault:
    name = event.get("event")
    return ChainFault(
        index,
        integral(event.get("sequence")),
        name if isinstance(name, str) else None,
        reason,
    )


def inventory_digest(bundle: Mapping[str, Any]) -> str:
    """Canonical digest of a bundle index with its ``inventory`` member removed."""
    return digest({key: value for key, value in bundle.items() if key != "inventory"})


_ANCHORED_LEDGER_FIELDS = ("first_sequence", "last_sequence", "count", "start_prev", "head")


def anchor_mismatch(bundle: Mapping[str, Any], review: Mapping[str, Any]) -> list[str]:
    """Pointers into the review record that the bundle index does not match."""
    out: list[str] = []
    if bundle.get("campaign") != review.get("campaign"):
        out.append("/campaign")
    if bundle.get("manifest", {}).get("digest") != review.get("manifest"):
        out.append("/manifest")
    for field in _ANCHORED_LEDGER_FIELDS:
        if bundle.get("ledger", {}).get(field) != review.get("ledger", {}).get(field):
            out.append(f"/ledger/{field}")
    if bundle.get("inventory") != review.get("inventory"):
        out.append("/inventory")
    return out


def cited_digests(verdict: Mapping[str, Any]) -> list[tuple[str, str]]:
    """Every object a verdict depends on, as (pointer into the verdict, digest).

    These are the artifacts that were graded and the evidence each check cites.
    """
    out = [
        (f"/candidate/artifacts/{index}", artifact["digest"])
        for index, artifact in enumerate(verdict["candidate"]["artifacts"])
    ]
    for index, check in enumerate(verdict["checks"]):
        out += [
            (f"/checks/{index}/evidence/{position}", item)
            for position, item in enumerate(check["evidence"])
        ]
    return out


def bundle_gaps(bundle: Mapping[str, Any], verdict: Mapping[str, Any]) -> list[str]:
    """Pointers into a verdict to the objects its bundle does not account for.

    A bundle index lists every object it cites, included or withheld. A
    verdict the bundle carries must itself be listed under ``verdicts`` (the
    empty pointer is returned if it is not), and everything the verdict cites
    must be listed under ``artifacts``. A withheld object is listed, so it is
    not a gap; it stays unverified.
    """
    out: list[str] = []
    if digest(verdict) not in {entry["digest"] for entry in bundle["verdicts"]}:
        out.append("")
    listed = {entry["digest"] for entry in bundle["artifacts"]}
    out += [where for where, item in cited_digests(verdict) if item not in listed]
    return out


def redaction_mismatch(
    redaction: Mapping[str, Any],
    original: Mapping[str, Any],
    restricted: Mapping[str, Any],
) -> list[str]:
    """Pointers into a redaction record that the two bundle indexes do not bear out.

    The record is detached: it is written after both indexes are final and
    neither index cites it. It must name both inventories, and every artifact
    it lists as removed must be listed in the original and withheld, or absent,
    in the restricted export.
    """
    out: list[str] = []
    if not redaction.get("campaign") == original.get("campaign") == restricted.get("campaign"):
        out.append("/campaign")
    if redaction.get("original_inventory") != inventory_digest(original):
        out.append("/original_inventory")
    if redaction.get("redacted_inventory") != inventory_digest(restricted):
        out.append("/redacted_inventory")
    before = {entry["digest"] for entry in original.get("artifacts", [])}
    still_included = {
        entry["digest"] for entry in restricted.get("artifacts", []) if "path" in entry
    }
    for index, entry in enumerate(redaction.get("entries", [])):
        if entry.get("target") != "artifact":
            continue
        if entry["digest"] not in before or entry["digest"] in still_included:
            out.append(f"/entries/{index}")
    return out
