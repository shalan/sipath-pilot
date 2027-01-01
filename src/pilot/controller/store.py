# SPDX-License-Identifier: Apache-2.0
"""The campaign store: a hash-chained ledger and a digest-addressed object store.

One directory holds one campaign::

    ledger.sqlite    frozen manifest, ordered events and the ledger head
    objects/         every record and reply the ledger cites, named by digest

The ledger is the only source of truth. Nothing else is written that could
disagree with it: the controller's state is recomputed from the events each
time the store is opened (see ``pilot.controller.state``).

An event and the new head are committed in one SQLite transaction (plan
section 18). A writer that finds the head moved under it fails rather than
forking the chain, so two controllers cannot both extend one campaign.
"""

from __future__ import annotations

import contextlib
import os
import sqlite3
import tempfile
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any

from pilot.canonical import (
    DIGEST_PREFIX,
    canonical_bytes,
    digest,
    digest_bytes,
    strict_loads,
)
from pilot.contracts import check_record
from pilot.contracts.evidence import GENESIS, ChainFault, seal, verify_chain

LEDGER_FILE = "ledger.sqlite"
OBJECT_DIR = "objects"
STORE_VERSION = "1"

_TABLES = f"""
CREATE TABLE meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
) WITHOUT ROWID;
CREATE TABLE events (
    sequence INTEGER PRIMARY KEY,
    event    TEXT NOT NULL UNIQUE,
    digest   TEXT NOT NULL,
    body     BLOB NOT NULL
);
CREATE TABLE head (
    id     INTEGER PRIMARY KEY CHECK (id = 0),
    count  INTEGER NOT NULL,
    digest TEXT NOT NULL
);
INSERT INTO head (id, count, digest) VALUES (0, 0, '{GENESIS}');
"""


class StoreError(Exception):
    """The store cannot be used as asked."""


class LedgerConflict(StoreError):
    """Another writer extended the ledger; this one must stop."""


class LedgerCorrupt(StoreError):
    """The stored ledger does not verify. ``fault`` names the first bad event."""

    def __init__(self, message: str, fault: ChainFault | None = None) -> None:
        super().__init__(message)
        self.fault = fault


class ObjectMissing(StoreError):
    """The ledger cites an object the store does not hold."""


class ObjectCorrupt(StoreError):
    """A stored object no longer matches its digest."""


class CampaignStore:
    """Ledger and objects of one campaign. Single writer."""

    def __init__(self, root: Path, connection: sqlite3.Connection) -> None:
        self.root = root
        self._db = connection
        self.manifest: dict[str, Any] = strict_loads(self._meta("manifest"))
        self.manifest_digest: str = self._meta("manifest_digest")
        self.campaign: str = self.manifest["campaign"]
        if digest(self.manifest) != self.manifest_digest:
            raise LedgerCorrupt("the stored manifest does not match its digest")
        self._count, self._head = self._read_head()

    # -- opening -----------------------------------------------------------

    @classmethod
    def create(cls, root: Path | str, manifest: Mapping[str, Any]) -> CampaignStore:
        """Start a campaign directory from a validated manifest. Writes no event."""
        issues = check_record(dict(manifest), "pilot.campaign/v1")
        if issues:
            first = issues[0]
            raise StoreError(f"manifest is not valid: {first.code} at {first.pointer or '/'}")
        root = Path(root)
        path = root / LEDGER_FILE
        if path.exists():
            raise StoreError(f"{path} already exists")
        root.mkdir(parents=True, exist_ok=True)
        (root / OBJECT_DIR).mkdir(exist_ok=True)
        connection = _connect(path)
        with _transaction(connection):
            for statement in _TABLES.strip().split(";\n"):
                if statement.strip():
                    connection.execute(statement)
            rows = {
                "store_version": STORE_VERSION,
                "manifest": canonical_bytes(manifest).decode("utf-8"),
                "manifest_digest": digest(manifest),
            }
            connection.executemany("INSERT INTO meta (key, value) VALUES (?, ?)", rows.items())
        return cls(root, connection)

    @classmethod
    def open(cls, root: Path | str) -> CampaignStore:
        root = Path(root)
        path = root / LEDGER_FILE
        if not path.is_file():
            raise StoreError(f"{path} does not exist")
        store = cls(root, _connect(path))
        if store._meta("store_version") != STORE_VERSION:
            raise StoreError("the store was written by an incompatible version")
        fault = store.verify()
        if fault is not None:
            where = f"event {fault.event}" if fault.event else f"index {fault.index}"
            raise LedgerCorrupt(f"the ledger does not verify at {where}: {fault.reason}", fault)
        return store

    def close(self) -> None:
        self._db.close()

    # -- ledger ------------------------------------------------------------

    @property
    def count(self) -> int:
        return self._count

    @property
    def head(self) -> str:
        return self._head

    def events(self, start: int = 0) -> list[dict[str, Any]]:
        rows = self._db.execute(
            "SELECT body FROM events WHERE sequence >= ? ORDER BY sequence", (start,)
        )
        return [strict_loads(bytes(body)) for (body,) in rows]

    def append(self, kind: str, at: str, payload: Mapping[str, Any], **members: Any) -> dict:
        """Seal one event and commit it with the new head, or change nothing.

        ``members`` are the optional top-level members of an event, such as
        ``attempt`` or ``charge``. A member given as None is left out.
        """
        event = {
            "schema": "pilot.ledger-event/v1",
            "campaign": self.campaign,
            "manifest": self.manifest_digest,
            "sequence": self._count,
            "event": f"ev-{self._count:06d}",
            "kind": kind,
            "at": at,
            "prev": self._head,
            "payload": dict(payload),
            **{key: value for key, value in members.items() if value is not None},
        }
        sealed = seal(event)
        issues = check_record(sealed, "pilot.ledger-event/v1")
        if issues:
            first = issues[0]
            raise StoreError(
                f"refusing to write an invalid {kind} event: {first.code} at {first.pointer or '/'}"
            )
        with _transaction(self._db):
            if self._read_head() != (self._count, self._head):
                raise LedgerConflict("the ledger was extended by another writer")
            self._db.execute(
                "INSERT INTO events (sequence, event, digest, body) VALUES (?, ?, ?, ?)",
                (sealed["sequence"], sealed["event"], sealed["digest"], canonical_bytes(sealed)),
            )
            self._db.execute(
                "UPDATE head SET count = ?, digest = ? WHERE id = 0",
                (self._count + 1, sealed["digest"]),
            )
        self._count += 1
        self._head = sealed["digest"]
        return sealed

    def verify(self) -> ChainFault | None:
        """Check the stored chain from genesis and against the stored head."""
        events = self.events()
        fault = verify_chain(events, GENESIS, 0)
        if fault is not None:
            return fault
        count, head = self._read_head()
        last = events[-1]["digest"] if events else GENESIS
        if count != len(events) or head != last:
            return ChainFault(len(events), None, None, "head")
        for index, event in enumerate(events):
            if event["manifest"] != self.manifest_digest or event["campaign"] != self.campaign:
                return ChainFault(index, event["sequence"], event["event"], "manifest")
        return None

    # -- objects -----------------------------------------------------------

    def put_bytes(self, data: bytes) -> str:
        """Store bytes under their digest. Storing the same bytes twice is a no-op."""
        name = digest_bytes(data)
        path = self._object_path(name)
        if path.exists():
            return name
        path.parent.mkdir(parents=True, exist_ok=True)
        handle, temporary = tempfile.mkstemp(dir=path.parent, prefix=".tmp-")
        try:
            with os.fdopen(handle, "wb") as out:
                out.write(data)
                out.flush()
                os.fsync(out.fileno())
            os.replace(temporary, path)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(temporary)
            raise
        return name

    def put_record(self, record: Mapping[str, Any]) -> str:
        """Store a record in canonical form. The result is the record's digest."""
        return self.put_bytes(canonical_bytes(record))

    def get_bytes(self, name: str) -> bytes:
        path = self._object_path(name)
        try:
            data = path.read_bytes()
        except FileNotFoundError:
            raise ObjectMissing(name) from None
        if digest_bytes(data) != name:
            raise ObjectCorrupt(name)
        return data

    def get_record(self, name: str) -> dict[str, Any]:
        return strict_loads(self.get_bytes(name))

    def has_object(self, name: str) -> bool:
        return self._object_path(name).is_file()

    # -- internals ---------------------------------------------------------

    def _object_path(self, name: str) -> Path:
        if not name.startswith(DIGEST_PREFIX) or len(name) != len(DIGEST_PREFIX) + 64:
            raise ValueError("not a digest")
        hexed = name[len(DIGEST_PREFIX) :]
        int(hexed, 16)
        return self.root / OBJECT_DIR / "sha256" / hexed[:2] / hexed[2:]

    def _meta(self, key: str) -> str:
        row = self._db.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        if row is None:
            raise StoreError(f"the store has no '{key}' entry")
        return row[0]

    def _read_head(self) -> tuple[int, str]:
        count, head = self._db.execute("SELECT count, digest FROM head WHERE id = 0").fetchone()
        return count, head


def _connect(path: Path) -> sqlite3.Connection:
    connection = sqlite3.connect(path, isolation_level=None, timeout=5.0)
    connection.execute("PRAGMA journal_mode = WAL")
    connection.execute("PRAGMA synchronous = FULL")
    return connection


@contextlib.contextmanager
def _transaction(connection: sqlite3.Connection) -> Iterator[None]:
    """A write transaction that takes the write lock before it reads."""
    try:
        connection.execute("BEGIN IMMEDIATE")
    except sqlite3.OperationalError as exc:
        raise LedgerConflict("the ledger is locked by another writer") from exc
    try:
        yield
    except BaseException:
        connection.execute("ROLLBACK")
        raise
    connection.execute("COMMIT")
