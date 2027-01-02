# SPDX-License-Identifier: Apache-2.0
"""One command at a time on a campaign directory, for the commands that follow its search.

A grade and an export each read the ledger, decide what to write from what
they read, and then write in more than one place: a verdict and its event, a
bundle, its event and its review record. Two of them at work on one campaign
would each decide from a ledger the other is about to extend. So each holds
the campaign directory from before it reads anything until it has written the
last thing, and a second command is refused at once, before it has looked at
anything, and leaves the first undisturbed.

The hold is an advisory lock (``flock``) on the directory itself, as a
calibration holds its own directory (``pilot.evaluation.calibrate.reserved``).
It is the operating system's: it ends with the process that has it, however
that ends, so nothing is left to clear after a crash, and there is no lock
file that could be removed and made again under a holder. It is not handed to
the processes a worker starts. Two threads of one process exclude each other
as two processes do. POSIX only, as the rest of the program is.
"""

from __future__ import annotations

import contextlib
import errno
import fcntl
import os
from collections.abc import Iterator
from pathlib import Path


class Unheld(Exception):
    """The campaign directory could not be held. Nothing in it was read or changed."""


class Busy(Unheld):
    """Another command holds the campaign directory."""


@contextlib.contextmanager
def held(directory: Path) -> Iterator[None]:
    """Hold a campaign directory for one command, or raise ``Busy`` if another has it."""
    try:
        handle = os.open(directory, os.O_RDONLY)
    except OSError as exc:
        raise Unheld(
            f"{directory.name}: the campaign directory cannot be held for this command "
            f"({exc.strerror or type(exc).__name__}); nothing was read or changed"
        ) from None
    try:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno in (errno.EWOULDBLOCK, errno.EAGAIN, errno.EACCES):
                raise Busy(
                    f"{directory.name}: another grade or export is at work on this campaign; "
                    "nothing in it was read or changed"
                ) from None
            raise Unheld(
                f"{directory.name}: the campaign directory cannot be held for this command "
                f"({exc.strerror or type(exc).__name__}); nothing was read or changed"
            ) from None
        yield
    finally:
        os.close(handle)
