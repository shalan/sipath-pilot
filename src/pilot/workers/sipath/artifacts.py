# SPDX-License-Identifier: Apache-2.0
"""The files a job kept, by digest.

The runner copies each output a report names into
``<worker>/artifacts/sha256/<aa>/<digest>``. This is the way back: the bytes
under a digest, for the exporter that puts them in an evidence bundle.
"""

from __future__ import annotations

import re
from pathlib import Path

_DIGEST = re.compile(r"sha256:([0-9a-f]{64})")


def read(store: Path, digest: str) -> bytes | None:
    """The bytes kept under ``digest`` in the artifact store, or None if there are none."""
    match = _DIGEST.fullmatch(digest)
    if match is None:
        return None
    name = match.group(1)
    try:
        return (store / name[:2] / name).read_bytes()
    except OSError:
        return None
