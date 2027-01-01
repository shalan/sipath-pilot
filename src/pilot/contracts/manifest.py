# SPDX-License-Identifier: Apache-2.0
"""Campaign manifest identity (plan section 4, A1).

A campaign is identified by the digest of its frozen manifest. Resume is
refused when the environment a worker observes differs from the one the
manifest declared; the report names the fields that differ and never their
values.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from pilot.canonical import digest
from pilot.contracts.registry import pointer


def manifest_digest(manifest: Mapping[str, Any]) -> str:
    """Identity of a frozen campaign manifest."""
    return digest(manifest)


def diff_paths(left: Any, right: Any, _path: tuple[Any, ...] = ()) -> list[str]:
    """JSON Pointers at which two values differ, sorted. Values are not returned.

    Objects are compared member by member. Arrays are compared by position, and
    arrays of different length are reported as one difference at the array.
    A number compares equal across integer and float forms, as it does in the
    canonical serialization; a boolean never equals a number.
    """
    if isinstance(left, Mapping) and isinstance(right, Mapping):
        out: list[str] = []
        for key in sorted(set(left) | set(right)):
            if key not in left or key not in right:
                out.append(pointer((*_path, key)))
            else:
                out.extend(diff_paths(left[key], right[key], (*_path, key)))
        return out
    if isinstance(left, list) and isinstance(right, list):
        if len(left) != len(right):
            return [pointer(_path)]
        out = []
        for index, (a, b) in enumerate(zip(left, right, strict=True)):
            out.extend(diff_paths(a, b, (*_path, index)))
        return out
    if isinstance(left, bool) != isinstance(right, bool) or left != right:
        return [pointer(_path)]
    return []


def execution_mismatch(declared: Mapping[str, Any], effective: Mapping[str, Any]) -> list[str]:
    """Fields in which a worker's effective environment departs from the manifest.

    The ``recorded`` member is expected to differ and is ignored. Any other
    difference, including CPU architecture, emulation, thread counts or an
    image digest, means the campaign must not resume on this worker.
    """
    return [path for path in diff_paths(declared, effective) if path != "/recorded"]
