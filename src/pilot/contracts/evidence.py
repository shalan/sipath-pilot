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

from pilot.canonical import DIGEST_PREFIX, canonical_bytes, digest, digest_to_raw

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
    A clean result shows internal consistency only. Detecting a rewritten
    chain or a dropped tail needs the external head in a review record.
    """
    expected_prev = start_prev
    expected_sequence = first_sequence
    campaign: Any = None
    for index, event in enumerate(events):
        sequence = event.get("sequence")
        if isinstance(sequence, bool) or not isinstance(sequence, int):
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
    sequence = event.get("sequence")
    name = event.get("event")
    return ChainFault(
        index,
        sequence if isinstance(sequence, int) and not isinstance(sequence, bool) else None,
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
