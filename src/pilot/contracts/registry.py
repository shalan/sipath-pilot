# SPDX-License-Identifier: Apache-2.0
"""Load the versioned JSON Schemas and validate records against them.

A record names its own contract in its ``schema`` member, for example
``pilot.proposal/v1``. Unknown names and unknown members are refused: a
reader never guesses what a newer writer meant.
"""

from __future__ import annotations

import json
import os
import re
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from functools import cache
from importlib import resources
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator
from jsonschema.exceptions import ValidationError
from referencing import Registry, Resource

from pilot.canonical import digest

RECORD_ID = re.compile(r"^pilot\.[a-z][a-z-]*/v[0-9]{1,3}$")
SCHEMA_DIR_ENV = "PILOT_SCHEMA_DIR"

# Messages for these keywords name members, never values, so they are safe to
# show. Every other message is rebuilt without the offending value.
_NAME_ONLY_KEYWORDS = frozenset({"required", "additionalProperties", "dependentRequired"})


@dataclass(frozen=True)
class Issue:
    """One reason a record was refused.

    ``stage`` is ``parse``, ``schema`` or ``semantic``. ``pointer`` is a JSON
    Pointer into the record. ``message`` never repeats a value from the
    record, so an issue can be logged for a private campaign.
    """

    stage: str
    code: str
    pointer: str
    message: str

    def as_dict(self) -> dict[str, str]:
        return {
            "stage": self.stage,
            "code": self.code,
            "pointer": self.pointer,
            "message": self.message,
        }


def schema_root() -> Path:
    """Directory that holds ``v1/*.schema.json``.

    Order: the ``PILOT_SCHEMA_DIR`` override, the copy packaged in the wheel,
    then the repository checkout this module was imported from.
    """
    override = os.environ.get(SCHEMA_DIR_ENV)
    if override:
        return Path(override)
    packaged = resources.files("pilot") / "_schemas"
    if packaged.is_dir():
        return Path(str(packaged))
    checkout = Path(__file__).resolve().parents[3] / "schemas"
    if checkout.is_dir():
        return checkout
    raise FileNotFoundError(f"no schema directory found; set {SCHEMA_DIR_ENV}")


@cache
def _load() -> tuple[dict[str, dict[str, Any]], Registry]:
    by_record: dict[str, dict[str, Any]] = {}
    pairs = []
    for path in sorted(schema_root().glob("v*/*.schema.json")):
        schema = json.loads(path.read_text(encoding="utf-8"))
        Draft202012Validator.check_schema(schema)
        pairs.append((schema["$id"], Resource.from_contents(schema)))
        title = schema.get("title", "")
        if RECORD_ID.match(title):
            if title in by_record:
                raise ValueError(f"two schema files declare {title}")
            by_record[title] = schema
    return by_record, Registry().with_resources(pairs)


def record_ids() -> tuple[str, ...]:
    """Every record contract this build understands, sorted."""
    return tuple(sorted(_load()[0]))


def load_schema(record_id: str) -> dict[str, Any]:
    return _load()[0][record_id]


# -- revision of the contract set -------------------------------------------
#
# A contract name such as ``pilot.proposal/v1`` carries only a major version.
# While v1 is provisional its schemas still change, so a persisted record also
# states the revision of the whole set it was written under.

REVISION_FILE = "revision.json"


def contract_digest(version: str = "v1") -> str:
    """Digest of every schema file of one major version, shared definitions included."""
    files = sorted((schema_root() / version).glob("*.schema.json"))
    return digest({path.name: digest(json.loads(path.read_text("utf-8"))) for path in files})


@cache
def _revisions(version: str = "v1") -> dict[str, Any]:
    return json.loads((schema_root() / version / REVISION_FILE).read_text(encoding="utf-8"))


def contract_revision(version: str = "v1") -> int:
    """The revision number recorded for the schemas of one major version."""
    return int(_revisions(version)["revision"])


def contract_identity(version: str = "v1") -> dict[str, Any]:
    """The ``contracts`` member a persisted record carries: revision and digest."""
    return {"revision": contract_revision(version), "digest": contract_digest(version)}


def written_elsewhere(events: Sequence[Mapping[str, Any]]) -> str | None:
    """Why this build does not extend a ledger, or None if it was frozen under this revision.

    A ledger is continued under the revision and the digest it was frozen
    under and no other (``docs/engine.md``). Whoever appends to one asks this
    first, before the ledger is replayed: replay holds a history to the rules
    of this build, and a ledger of another revision is to be refused for
    being that.
    """
    if not events or events[0].get("kind") != "campaign_frozen":
        return None
    ours = contract_identity()
    written = events[0].get("payload", {}).get("contracts")
    if written == ours:
        return None
    if not isinstance(written, Mapping) or not {"revision", "digest"} <= set(written):
        return (
            "the ledger does not say which contract revision it was written under; this "
            f"build implements revision {ours['revision']} and will not extend it"
        )
    return (
        f"the ledger was written under contract revision {written['revision']} "
        f"({written['digest']}); this build implements revision {ours['revision']} "
        f"({ours['digest']}) and will not extend it"
    )


def revision_fault(version: str = "v1") -> str | None:
    """Why the schemas on disk are not the recorded revision, or None if they are.

    The last entry of the history must carry the current revision number and
    the digest of the schema files as they stand. A schema edited without a
    new entry is caught here, by a test and by ``pilot schemas --revision``.
    """
    record = _revisions(version)
    history = record["history"]
    numbers = [entry["revision"] for entry in history]
    if numbers != list(range(1, len(history) + 1)):
        return "history entries are not numbered 1, 2, 3, ..."
    if record["revision"] != numbers[-1]:
        return "'revision' is not the last history entry"
    if history[-1]["digest"] != contract_digest(version):
        return "the schemas changed since the last recorded revision"
    return None


@cache
def _validator(record_id: str) -> Draft202012Validator:
    schemas, registry = _load()
    return Draft202012Validator(schemas[record_id], registry=registry)


def pointer(path: Any) -> str:
    """JSON Pointer (RFC 6901) for a path of keys and indexes."""
    return "".join("/" + str(part).replace("~", "~0").replace("/", "~1") for part in path)


def _is_discriminator_miss(error: ValidationError) -> bool:
    """True when a branch was ruled out by its tag or by the value's JSON type."""
    if error.validator == "const":
        return len(error.relative_path) == 1
    return error.validator == "type" and len(error.relative_path) == 0


def _leaves(error: ValidationError) -> list[ValidationError]:
    """Replace a ``oneOf`` failure with the errors of the branch that was meant.

    Branches of a union differ in a ``const`` tag such as ``kind`` or in JSON
    type. When exactly one branch accepts the tag and type, its errors are the
    useful ones.
    """
    if error.validator not in {"oneOf", "anyOf"} or not error.context:
        return [error]
    branches: dict[Any, list[ValidationError]] = defaultdict(list)
    for sub in error.context:
        branches[sub.relative_schema_path[0]].append(sub)
    meant = [subs for subs in branches.values() if not any(map(_is_discriminator_miss, subs))]
    if len(meant) != 1 or len(branches) == 1:
        return [error]
    out: list[ValidationError] = []
    for sub in meant[0]:
        out.extend(_leaves(sub))
    return out


def _issue(error: ValidationError) -> Issue:
    keyword = str(error.validator)
    named = keyword in _NAME_ONLY_KEYWORDS
    message = error.message if named else f"does not satisfy '{keyword}'"
    return Issue("schema", keyword, pointer(error.absolute_path), message)


def validate(record: Any, expect: str | tuple[str, ...] | None = None) -> list[Issue]:
    """Check one record against its schema. An empty list means it conforms.

    ``expect`` restricts which contracts are acceptable here, for example only
    ``pilot.proposal/v1`` as a reply to an observation.
    """
    if not isinstance(record, dict):
        return [Issue("schema", "format.not_object", "", "a record must be a JSON object")]
    record_id = record.get("schema")
    allowed = (expect,) if isinstance(expect, str) else expect
    known = isinstance(record_id, str) and record_id in _load()[0]
    if not known or (allowed is not None and record_id not in allowed):
        return [
            Issue("schema", "format.unknown_schema", "/schema", "missing or unsupported 'schema'")
        ]
    errors = sorted(
        _validator(record_id).iter_errors(record),
        key=lambda e: (pointer(e.absolute_path), str(e.validator)),
    )
    issues: list[Issue] = []
    for error in errors:
        for leaf in _leaves(error):
            issue = _issue(leaf)
            if issue not in issues:
                issues.append(issue)
    return issues
