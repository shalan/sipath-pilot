# SPDX-License-Identifier: Apache-2.0
"""Versioned contracts: schemas, semantic rules and digest definitions.

``check_record`` is the one entry point most callers need. It runs the schema
first and the cross-field rules only on a record that conforms.
"""

from __future__ import annotations

from typing import Any

from pilot.canonical import FormatError, check_value, strict_loads
from pilot.contracts import semantic
from pilot.contracts.qualify import qualify_verdict
from pilot.contracts.registry import Issue, record_ids, validate

__all__ = ["Issue", "check_record", "check_text", "qualify_verdict", "record_ids"]


def check_record(record: Any, expect: str | tuple[str, ...] | None = None) -> list[Issue]:
    """Validate a record. An empty list means it is acceptable.

    The record may come from ``strict_loads`` or be built in memory. Either
    way its numbers and strings are held to the rules of the parser first, so
    a record this function accepts always has a canonical form and a digest.

    This is standalone validation: it sees one record. It cannot tell whether
    a verdict covers the checks its campaign requires; ``qualify_verdict``
    does that, against the frozen manifest.
    """
    try:
        check_value(record)
    except FormatError as exc:
        return [Issue("parse", exc.code, "", exc.detail)]
    issues = validate(record, expect)
    return issues or semantic.check(record)


def check_text(data: bytes | str, expect: str | tuple[str, ...] | None = None) -> list[Issue]:
    """Parse and validate a record from its serialized form."""
    try:
        record = strict_loads(data)
    except FormatError as exc:
        return [Issue("parse", exc.code, "", exc.detail)]
    return check_record(record, expect)
