# SPDX-License-Identifier: Apache-2.0
"""The files a job kept, by digest.

The runner copies each output a report names into
``<worker>/artifacts/sha256/<aa>/<digest>``. This is the way back: the bytes
under a digest, for the exporter that puts them in an evidence bundle.
"""

from __future__ import annotations

import re
from pathlib import Path

from pilot.workers.base import WorkerError

_DIGEST = re.compile(r"sha256:([0-9a-f]{64})")


def read(store: Path, digest: str) -> bytes | None:
    """The bytes kept under ``digest`` in the artifact store, or None if there are none.

    None says that no file is kept under the digest, and only that. A file
    that is there and could not be read is another matter: the next read may
    give its bytes, so it is a fault of this moment (``WorkerError``,
    transient), and whoever asked must not conclude from it that the artifact
    is gone.
    """
    match = _DIGEST.fullmatch(digest)
    if match is None:
        return None
    name = match.group(1)
    try:
        return (store / name[:2] / name).read_bytes()
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise WorkerError(
            f"the artifact {digest} is kept and could not be read "
            f"({exc.strerror or type(exc).__name__})",
            transient=True,
        ) from None
