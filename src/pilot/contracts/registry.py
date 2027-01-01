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
from dataclasses import dataclass
from functools import cache
from importlib import resources
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator
from jsonschema.exceptions import ValidationError
from referencing import Registry, Resource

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
