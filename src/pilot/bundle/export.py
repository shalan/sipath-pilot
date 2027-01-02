# SPDX-License-Identifier: Apache-2.0
"""Write the offline evidence bundle of a graded campaign (plan section 18).

A bundle is a function of the campaign and of nothing else: its ledger from
the first event to the last one that is not itself an export, the records
those events cite, the verdicts and the artifacts. The index states as its
``created`` the time of the last event it carries, not the time the command
ran. Exporting twice therefore gives the same index and the same inventory,
which is what makes an export repeatable: a bundle the ledger already records
is recognised by its inventory, and nothing is appended a second time.

An export is three steps, each of which can be done again:

1. the bundle directory is written beside its final place and renamed into it;
2. the ``export`` event is appended to the ledger;
3. the review record is written beside the bundle.

Interrupted after the first step, the same command finds the bundle in place
and appends the event. Interrupted after the second, it finds the event and
writes the review record.

A restricted export withholds the included objects of the roles it is given
and declares each as withheld. Its redaction record names the inventory of the
full bundle of the same interval, which the same campaign exports again
without ``withhold``, and is kept in the campaign's store and beside the
bundle.
"""

from __future__ import annotations

import os
import shutil
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from pilot.bundle import (
    CITING,
    INDEX,
    LEDGER,
    MANIFEST,
    REFERENCES,
    lineage,
    object_path,
    verdict_path,
)
from pilot.canonical import FormatError, canonical_bytes, digest, digest_bytes, strict_loads
from pilot.contracts.evidence import GENESIS, anchor_mismatch, inventory_digest
from pilot.controller.clock import stamp
from pilot.controller.state import LedgerError, replay
from pilot.controller.store import CampaignStore, StoreError

Source = Callable[[str], bytes | None]
"""The bytes of an artifact by its digest, or None from a worker that keeps none."""

SCOPE = "candidate"
_ANCHOR = ("first_sequence", "last_sequence", "count", "start_prev", "head")


class ExportError(Exception):
    """The bundle cannot be written. ``usage`` says the command was asked for what it cannot do."""

    def __init__(self, message: str, usage: bool = False) -> None:
        super().__init__(message)
        self.usage = usage


@dataclass(frozen=True)
class Exported:
    """What an export left behind."""

    out: Path
    index: dict[str, Any]
    review: Path
    redaction: Path | None
    #: Sequence of the ``export`` event, and whether this call appended it.
    sequence: int
    appended: bool

    @property
    def withheld(self) -> int:
        return sum("withheld" in entry for entry in self.index["artifacts"])


def review_path(out: Path) -> Path:
    return out.with_name(out.name + ".review.json")


def redaction_path(out: Path) -> Path:
    return out.with_name(out.name + ".redaction.json")


def export(
    store: CampaignStore,
    out: Path | str,
    artifact: Source,
    *,
    withhold: Collection[str] = (),
    review: Path | str | None = None,
    at: str | None = None,
) -> Exported:
    """Write the bundle of ``store`` at ``out`` and record it in the ledger.

    ``artifact`` gives the bytes of an artifact a job report names. An
    artifact it has no bytes for is declared withheld with the reason
    ``other``. ``withhold`` names the roles a restricted export keeps back.
    ``at`` is the time recorded for the export, by default now.
    """
    out = Path(out)
    kept = review_path(out) if review is None else Path(review)
    plan = _plan(store, artifact, sorted(set(withhold)))
    index = plan.index
    anchor = {member: index["ledger"][member] for member in _ANCHOR}
    cited = None if plan.redaction is None else digest(plan.redaction)

    # Everything that refuses does so before anything is written.
    present = _present(out, index)
    held = _review(kept, index, cited)

    if not present:
        _write(out, plan.files, index)
    aside = None
    if plan.redaction is not None:
        store.put_record(plan.redaction)
        aside = redaction_path(out)
        _replace(aside, canonical_bytes(plan.redaction))

    recorded = next(
        (
            entry["sequence"]
            for entry in plan.exports
            if entry["inventory"] == index["inventory"] and entry["ledger"] == anchor
        ),
        None,
    )
    moment = stamp(datetime.now(UTC)) if at is None else at
    appended = recorded is None
    if recorded is None:
        payload = {
            "scope": index["scope"],
            "inventory": index["inventory"],
            "ledger": anchor,
            "restricted": plan.redaction is not None,
        }
        if cited is not None:
            payload["redaction"] = cited
        try:
            recorded = store.append("export", moment, payload)["sequence"]
        except StoreError as exc:
            raise ExportError(f"the export could not be recorded: {exc}") from exc
    if not held:
        record = {
            "schema": "pilot.review-record/v1",
            "campaign": index["campaign"],
            "manifest": index["manifest"]["digest"],
            "ledger": anchor,
            "inventory": index["inventory"],
            "recorded": moment,
        }
        if cited is not None:
            record["redaction"] = cited
        _replace(kept, canonical_bytes(record))
    return Exported(out, index, kept, aside, recorded, appended)


# -- what the bundle holds ---------------------------------------------------------


@dataclass
class _Plan:
    index: dict[str, Any]
    #: Every file of the bundle but the index, by its path in the bundle.
    files: dict[str, bytes]
    redaction: dict[str, Any] | None
    exports: list[dict[str, Any]]


def _plan(store: CampaignStore, artifact: Source, withhold: list[str]) -> _Plan:
    events = store.events()
    try:
        state = replay(events)
    except LedgerError as exc:
        raise ExportError(f"the ledger cannot be replayed: {exc}") from exc
    if not state.final_grades or state.nomination is None:
        raise ExportError(
            "the campaign has no final grade yet; a bundle carries a graded nomination",
            usage=True,
        )
    last = max(event["sequence"] for event in events if event["kind"] != "export")
    interval = events[: last + 1]
    nominated = state.nomination["attempt"]

    files = {
        MANIFEST: canonical_bytes(store.manifest),
        LEDGER: b"".join(canonical_bytes(event) + b"\n" for event in interval),
    }
    verdicts = []
    graded = []
    for event in interval:
        if event["kind"] != "final_grade":
            continue
        name = event["payload"]["verdict"]
        if verdict_path(name) in files:
            continue
        content = _kept(store, name, event, "verdict")
        files[verdict_path(name)] = content
        verdicts.append({"path": verdict_path(name), "digest": name})
        graded.append(_record(content, event, "verdict"))

    entries = _entries(store, interval, graded, artifact)
    for entry in entries.values():
        content = entry.pop("content", None)
        if content is not None:
            files[entry["path"]] = content

    index = {
        "schema": "pilot.bundle/v1",
        "campaign": store.campaign,
        "created": interval[-1]["at"],
        "scope": SCOPE,
        "contracts": state.contracts,
        "manifest": {"path": MANIFEST, "digest": store.manifest_digest},
        "ledger": {
            "path": LEDGER,
            "interval": "full",
            "first_sequence": 0,
            "last_sequence": last,
            "count": last + 1,
            "start_prev": GENESIS,
            "head": interval[-1]["digest"],
        },
        "candidate": {"attempt": nominated, "lineage": lineage(interval, nominated)},
        "verdicts": verdicts,
        "artifacts": list(entries.values()),
    }
    index["inventory"] = inventory_digest(index)
    if not withhold:
        return _Plan(index, files, None, state.exports)

    unmatched = [
        role
        for role in withhold
        if not any(e["role"] == role and "path" in e for e in index["artifacts"])
    ]
    if unmatched:
        raise ExportError(
            f"the bundle includes nothing of the role {unmatched[0]}; there is nothing to withhold",
            usage=True,
        )
    restricted = {**index, "artifacts": []}
    removed = []
    for entry in index["artifacts"]:
        if entry["role"] in withhold and "path" in entry:
            del files[entry["path"]]
            removed.append({"target": "artifact", "digest": entry["digest"], "reason": "private"})
            entry = {
                "role": entry["role"],
                "digest": entry["digest"],
                "bytes": entry["bytes"],
                "withheld": {"reason": "private"},
            }
        restricted["artifacts"].append(entry)
    restricted["inventory"] = inventory_digest(restricted)
    redaction = {
        "schema": "pilot.redaction/v1",
        "campaign": store.campaign,
        "original_inventory": index["inventory"],
        "redacted_inventory": restricted["inventory"],
        "entries": removed,
    }
    return _Plan(restricted, files, redaction, state.exports)


def _entries(
    store: CampaignStore,
    interval: list[dict[str, Any]],
    verdicts: list[dict[str, Any]],
    artifact: Source,
) -> dict[str, dict[str, Any]]:
    """Every object the bundle cites, by digest and in the order it is first cited.

    An object is listed once, under the role of its first citation. One that
    is included carries its bytes as ``content`` until the caller files them.
    """
    entries: dict[str, dict[str, Any]] = {}

    def include(role: str, name: str, content: bytes) -> None:
        entries[name] = {
            "role": role,
            "digest": name,
            "bytes": len(content),
            "path": object_path(name),
            "content": content,
        }

    def named(item: Mapping[str, Any]) -> None:
        """An artifact a report or a verdict names with its role and length."""
        name = item["digest"]
        if name in entries:
            return
        content = artifact(name)
        if content is None:
            entries[name] = {
                "role": item["role"],
                "digest": name,
                "bytes": item["bytes"],
                "withheld": {"reason": "other"},
            }
        elif digest_bytes(content) != name:
            raise ExportError(f"the worker's copy of {name} is not that object")
        else:
            include(item["role"], name, content)

    for event in interval:
        for member, role in REFERENCES.items():
            name = event["payload"].get(member)
            if not isinstance(name, str):
                continue
            if name not in entries:
                include(role, name, _kept(store, name, event, member))
            if member in CITING:
                content = entries[name].get("content")
                if content is not None:
                    for item in _record(content, event, member).get("artifacts", []):
                        named(item)
    for verdict in verdicts:
        for item in verdict["candidate"]["artifacts"]:
            named(item)
        for check in verdict["checks"]:
            for name in check["evidence"]:
                if name in entries:
                    continue
                if store.has_object(name):
                    include("evidence", name, store.get_bytes(name))
                    continue
                content = artifact(name)
                if content is None or digest_bytes(content) != name:
                    raise ExportError(
                        f"verdict {verdict['verdict']} cites evidence the campaign does not "
                        f"hold: {name}"
                    )
                include("evidence", name, content)
    return entries


def _kept(store: CampaignStore, name: str, event: Mapping[str, Any], member: str) -> bytes:
    try:
        return store.get_bytes(name)
    except StoreError as exc:
        raise ExportError(
            f"event {event['sequence']} cites a {member} the campaign's store cannot give: {exc}"
        ) from exc


def _record(content: bytes, event: Mapping[str, Any], member: str) -> dict[str, Any]:
    try:
        record = strict_loads(content)
    except FormatError as exc:
        raise ExportError(
            f"the {member} event {event['sequence']} cites is not a record: {exc}"
        ) from exc
    if not isinstance(record, dict):
        raise ExportError(f"the {member} event {event['sequence']} cites is not a record")
    return record


# -- what is on disk ---------------------------------------------------------------


def _present(out: Path, index: Mapping[str, Any]) -> bool:
    """Whether ``out`` already holds this bundle. Anything else there is refused."""
    if not out.exists():
        return False
    if out.is_dir() and not any(out.iterdir()):
        return False
    try:
        held = strict_loads((out / INDEX).read_bytes())
    except (OSError, FormatError):
        held = None
    if not isinstance(held, dict) or held.get("inventory") != index["inventory"]:
        raise ExportError(f"{out} exists and does not hold this bundle", usage=True)
    return True


def _review(path: Path, index: Mapping[str, Any], redaction: str | None) -> bool:
    """Whether the review record of this bundle is already at ``path``."""
    if not path.exists():
        return False
    try:
        held = strict_loads(path.read_bytes())
    except (OSError, FormatError):
        held = None
    same = isinstance(held, dict) and not anchor_mismatch(index, held)
    if not same or held.get("redaction") != redaction:
        raise ExportError(f"{path} exists and is not the review record of this bundle", usage=True)
    return True


def _write(out: Path, files: Mapping[str, bytes], index: Mapping[str, Any]) -> None:
    """Write the bundle beside its place, the index last, and move it there whole."""
    partial = out.with_name(out.name + ".partial")
    try:
        if partial.exists():
            shutil.rmtree(partial)
        for path, content in files.items():
            target = partial / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(content)
        (partial / INDEX).write_bytes(canonical_bytes(index))
        os.replace(partial, out)
    except OSError as exc:
        raise ExportError(f"{out}: cannot write the bundle: {exc.strerror or exc}") from exc


def _replace(path: Path, content: bytes) -> None:
    fresh = path.with_name(path.name + ".new")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fresh.write_bytes(content)
        os.replace(fresh, path)
    except OSError as exc:
        raise ExportError(f"{path}: cannot write: {exc.strerror or exc}") from exc
