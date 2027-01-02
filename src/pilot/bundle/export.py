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

An export writes over nothing it did not write. Where it is told to put the
bundle, the review record and the redaction record is checked before anything
is read: the review record is a file outside the bundle and is not the
redaction record, and the bundle is outside the campaign. A place that
already holds something is taken for this export's only if it holds exactly
what this export writes, file for file and byte for byte; anything else there
is refused and left as it is. The bundle is staged in a directory of a name
no other has, which the export makes and marks as its own, and only a
directory so marked by this campaign is ever cleared away.

One export or grade at a time works on a campaign (``pilot.controller.hold``):
the export holds the campaign directory from before it reads the ledger until
the review record is written, and a second command is refused at once.

A restricted export withholds the included objects of the roles it is given
and declares each as withheld. Its redaction record names the inventory of the
full bundle of the same interval, which the same campaign exports again
without ``withhold``, and is kept in the campaign's store and beside the
bundle.
"""

from __future__ import annotations

import contextlib
import os
import secrets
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
from pilot.contracts.registry import written_elsewhere
from pilot.controller.clock import stamp
from pilot.controller.hold import held
from pilot.controller.state import LedgerError, replay
from pilot.controller.store import CampaignStore, StoreError
from pilot.workers.base import WorkerError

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
    out, kept, aside = _places(store, Path(out), review)
    with held(store.root):
        return _export(store, out, kept, aside, artifact, sorted(set(withhold)), at)


def _export(
    store: CampaignStore,
    out: Path,
    kept: Path,
    aside: Path,
    artifact: Source,
    withhold: list[str],
    at: str | None,
) -> Exported:
    plan = _plan(store, artifact, withhold)
    index = plan.index
    anchor = {member: index["ledger"][member] for member in _ANCHOR}
    cited = None if plan.redaction is None else digest(plan.redaction)
    removed = None if plan.redaction is None else canonical_bytes(plan.redaction)

    # Everything that refuses does so before anything is written.
    present = _present(out, plan)
    reviewed = _review(kept, index, cited)
    beside = removed is not None and _sidecar(aside, removed)

    if not present:
        _write(out, plan.files, index, _mark(store, out))
    if removed is not None:
        store.put_record(plan.redaction)
        if not beside:
            _replace(aside, removed)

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
    if not reviewed:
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
    return Exported(out, index, kept, None if plan.redaction is None else aside, recorded, appended)


# -- where it is written -------------------------------------------------------------


def _resolved(path: Path) -> Path:
    try:
        return path.resolve()
    except (OSError, RuntimeError) as exc:
        raise ExportError(f"{path}: the path cannot be followed: {exc}", usage=True) from None


def _places(store: CampaignStore, out: Path, review: Path | str | None) -> tuple[Path, Path, Path]:
    """Where the bundle, its review record and its redaction record go.

    Refused here, before anything is read or written: a bundle with no name
    of its own, a bundle inside the campaign, a review record inside the
    bundle it anchors and one in the place of the redaction record.
    """
    if out.name in ("", ".."):
        raise ExportError(
            f"{out}: name the bundle directory; its review record is written beside it "
            "under that name",
            usage=True,
        )
    kept = review_path(out) if review is None else Path(review)
    if kept.name in ("", ".."):
        raise ExportError(f"{kept}: the review record is a file; give its name", usage=True)
    aside = redaction_path(out)
    place, record, campaign = _resolved(out), _resolved(kept), _resolved(store.root)
    if place == campaign or place.is_relative_to(campaign):
        raise ExportError(
            f"{out}: that is in the campaign directory; a bundle is written outside it",
            usage=True,
        )
    if record == place or record.is_relative_to(place):
        raise ExportError(
            f"{kept}: that is in the bundle; the review record anchors the bundle and is "
            "kept outside it",
            usage=True,
        )
    if record == _resolved(aside):
        raise ExportError(
            f"{kept}: that is where the redaction record of the bundle is written; the "
            "review record is another file",
            usage=True,
        )
    return out, kept, aside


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
    # Before the ledger is replayed and before anything is written, as the engine does:
    # an export appends an event, and a ledger is extended under its own revision only.
    elsewhere = written_elsewhere(events)
    if elsewhere is not None:
        raise ExportError(f"{elsewhere}. Nothing was written")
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

    def asked(name: str) -> bytes | None:
        """The worker's bytes of an artifact, or None if it keeps none.

        A file that could not be read is not a file that is not kept: a
        bundle that declared it withheld would say so for good.
        """
        try:
            return artifact(name)
        except (WorkerError, OSError) as exc:
            raise ExportError(
                f"an artifact could not be read, which says nothing of whether it is kept: "
                f"{exc}. Nothing was written; run the command again"
            ) from exc

    def named(item: Mapping[str, Any]) -> None:
        """An artifact a report or a verdict names with its role and length."""
        name = item["digest"]
        if name in entries:
            return
        content = asked(name)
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
                content = asked(name)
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


def _present(out: Path, plan: _Plan) -> bool:
    """Whether ``out`` already holds this bundle, whole. Anything else there is refused.

    A bundle in place is taken for this one only after it was compared with
    what this export writes: the same index, the same files with the same
    bytes, and nothing more. So a copy that was cut or changed is not
    finished, recorded or anchored as if it were the bundle.
    """
    if not os.path.lexists(out):
        return False
    if out.is_dir() and not out.is_symlink() and not any(out.iterdir()):
        return False
    wanted = {**plan.files, INDEX: canonical_bytes(plan.index)}
    try:
        held = (out / INDEX).read_bytes()
    except OSError:
        held = None
    if held != wanted[INDEX]:
        raise ExportError(f"{out} exists and does not hold this bundle", usage=True)

    def differs(name: str, how: str) -> ExportError:
        return ExportError(
            f"{out} holds the index of this bundle, but {name} {how}; it is not the bundle "
            "this export writes, and nothing was changed",
            usage=True,
        )

    found = set()
    for path in sorted(out.rglob("*")):
        name = path.relative_to(out).as_posix()
        if path.is_symlink():
            raise differs(name, "is a link")
        if path.is_dir():
            continue
        if name not in wanted:
            raise differs(name, "is not a file of it")
        try:
            same = path.is_file() and path.read_bytes() == wanted[name]
        except OSError:
            same = False
        if not same:
            raise differs(name, "does not hold the bytes the index states")
        found.add(name)
    for name in wanted:
        if name not in found:
            raise differs(name, "is not there")
    return True


def _sidecar(path: Path, content: bytes) -> bool:
    """Whether the redaction record of this bundle is already at ``path``."""
    if not os.path.lexists(path):
        return False
    try:
        held = None if path.is_symlink() else path.read_bytes()
    except OSError:
        held = None
    if held != content:
        raise ExportError(
            f"{path} exists and is not the redaction record of this bundle", usage=True
        )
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


MARK = ".pilot-export"
"""The file by which a staging directory says whose it is. No bundle holds one."""


def _staging(out: Path) -> str:
    return f".{out.name}.staging-"


def _mark(store: CampaignStore, out: Path) -> bytes:
    """What this campaign's exports of ``out`` write into a staging directory first."""
    return canonical_bytes(
        {"campaign": store.campaign, "directory": str(_resolved(store.root)), "bundle": out.name}
    )


def _sweep(out: Path, mark: bytes) -> None:
    """Clear away what an interrupted export of this campaign to ``out`` left.

    Only a directory of a staging name that holds this campaign's mark is
    removed. The campaign is held by the caller, so no export that is still
    at work wrote it. Whatever else is beside ``out`` is not touched,
    whatever its name.
    """
    try:
        beside = sorted(out.parent.iterdir())
    except OSError:
        return
    for path in beside:
        if not path.name.startswith(_staging(out)) or path.is_symlink() or not path.is_dir():
            continue
        try:
            ours = (path / MARK).read_bytes() == mark
        except OSError:
            ours = False
        if ours:
            shutil.rmtree(path, ignore_errors=True)


def _unused(parent: Path, stem: str) -> Path:
    """A name under ``parent`` that nothing has."""
    while True:
        path = parent / (stem + secrets.token_hex(4))
        if not os.path.lexists(path):
            return path


def _discard(staging: Path) -> None:
    shutil.rmtree(staging, ignore_errors=True)


def _fill(staging: Path, files: Mapping[str, bytes], index: Mapping[str, Any]) -> None:
    for path, content in files.items():
        target = staging / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
    (staging / INDEX).write_bytes(canonical_bytes(index))


def _write(out: Path, files: Mapping[str, bytes], index: Mapping[str, Any], mark: bytes) -> None:
    """Write the bundle beside its place, the index last, and move it there whole.

    The staging directory is this call's: it is made here under a name that
    nothing had and is marked before anything else is written into it. A call
    that fails removes it. One that is killed leaves it, and the next export
    of this campaign to the same place clears it by its mark. The mark comes
    off just before the move, so a call killed between the two leaves a
    whole, unmarked directory that nothing removes.
    """
    try:
        out.parent.mkdir(parents=True, exist_ok=True)
        _sweep(out, mark)
        staging = _unused(out.parent, _staging(out))
        os.mkdir(staging)  # fails on a name that was taken meanwhile: nothing is written into it
    except OSError as exc:
        raise ExportError(f"{out}: cannot write the bundle: {exc.strerror or exc}") from exc
    try:
        (staging / MARK).write_bytes(mark)
        _fill(staging, files, index)
        (staging / MARK).unlink()
        os.replace(staging, out)
    except OSError as exc:
        _discard(staging)
        raise ExportError(f"{out}: cannot write the bundle: {exc.strerror or exc}") from exc
    except BaseException:
        _discard(staging)
        raise


def _replace(path: Path, content: bytes) -> None:
    """Put a record at ``path`` whole, by way of a file of a name nothing else has."""
    fresh = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fresh = _unused(path.parent, f".{path.name}.new-")
        with open(fresh, "xb") as handle:
            handle.write(content)
        os.replace(fresh, path)
    except OSError as exc:
        if fresh is not None:
            with contextlib.suppress(OSError):
                fresh.unlink()
        raise ExportError(f"{path}: cannot write: {exc.strerror or exc}") from exc
