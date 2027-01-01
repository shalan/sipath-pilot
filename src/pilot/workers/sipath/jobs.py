# SPDX-License-Identifier: Apache-2.0
"""The directory that holds one job of the SiPath worker.

Everything the worker knows about a job is in files, so a controller that
restarts finds the same facts an earlier one wrote::

    <root>/jobs/<lease>/
        job.json      the specification and the plan; written once, by submit
        state.json    where the job stands; created once, then replaced whole
        cancel        exists once a stop was requested
        report.json   the job report, present when the job succeeded
        reports/      filtered texts a policy may read
        calls.ndjson  every MCP call the runner made, with a digest of its answer
        run/          SiPath's own work directory

``state.json`` can be created only once. Whoever creates it owns the lease:
normally the runner, or the worker when it voids a lease whose runner never
started. That is what keeps a lease from ever running two jobs.

After that the state is read and replaced under a lock (``locked``). A runner
replaces it only while it still says that this runner is running the job, so
a state the worker has taken over is final: a runner that was wrongly given
up on finds that out at its next write and ends without changing anything.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import subprocess
import tempfile
import time
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any

JOB = "job.json"
STATE = "state.json"
REPORT = "report.json"
CANCEL = "cancel"
CALLS = "calls.ndjson"
REPORTS = "reports"
RUN = "run"
LOCK = ".lock"
PREFIX = "job-"


class Unknown(Exception):
    """Whether a process is running could not be determined."""


def job_id(lease: str) -> str:
    return PREFIX + lease


def lease_of(job: str) -> str | None:
    return job[len(PREFIX) :] if job.startswith(PREFIX) and len(job) > len(PREFIX) else None


def _temporary(path: Path, record: Mapping[str, Any]) -> str:
    handle, name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    with os.fdopen(handle, "w", encoding="utf-8") as out:
        json.dump(record, out, sort_keys=True, allow_nan=False)
        out.write("\n")
        out.flush()
        os.fsync(out.fileno())
    return name


def replace(path: Path, record: Mapping[str, Any]) -> None:
    """Replace a file with a record, so a reader sees the old one or the new one."""
    os.replace(_temporary(path, record), path)


def create(path: Path, record: Mapping[str, Any]) -> bool:
    """Create a file holding a record. False if it already exists; nothing is changed."""
    name = _temporary(path, record)
    try:
        os.link(name, path)
    except FileExistsError:
        return False
    finally:
        with contextlib.suppress(OSError):
            os.unlink(name)
    return True


@contextlib.contextmanager
def locked(directory: Path) -> Iterator[None]:
    """Hold the job's lock: one reader-then-writer of its state at a time."""
    with open(directory / LOCK, "a", encoding="utf-8") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def load(path: Path) -> dict[str, Any] | None:
    """The record in a file, or None if the file is absent.

    A file that exists and does not hold a JSON object raises ``ValueError``:
    the caller must not mistake damage for absence.
    """
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    record = json.loads(text)
    if not isinstance(record, dict):
        raise ValueError(f"{path.name} does not hold an object")
    return record


def _started_in_proc(pid: int, proc: Path) -> str | None:
    """The start time of a process from the proc filesystem, in clock ticks since boot."""
    try:
        text = (proc / str(pid) / "stat").read_text(encoding="utf-8", errors="replace")
    except (FileNotFoundError, ProcessLookupError):
        return None
    except OSError as exc:
        raise Unknown(f"the state of process {pid} cannot be read: {exc.strerror}") from None
    # The command name is in parentheses and may itself hold spaces and parentheses.
    fields = text.rpartition(")")[2].split()
    if len(fields) < 20:
        raise Unknown(f"the state of process {pid} is not in the expected form")
    if fields[0] in ("Z", "X"):
        return None  # it has exited and only waits to be collected
    return f"ticks:{fields[19]}"


def process_started(pid: int, proc: Path = Path("/proc")) -> str | None:
    """When a live process started, or None if there is no such process.

    A process identifier alone can be reused. Identifier and start time
    together name one process. The start time is read where the system keeps
    it as a fixed number: the proc filesystem where there is one, ``ps``
    elsewhere. ``Unknown`` is raised when neither gives an answer, because
    "cannot tell" must never be taken for "gone".
    """
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 1:
        return None
    if (proc / "self" / "stat").exists():
        return _started_in_proc(pid, proc)
    try:
        found = subprocess.run(
            ["ps", "-p", str(pid), "-o", "lstart="],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
            env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "LC_ALL": "C", "TZ": "UTC"},
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise Unknown(f"ps could not be run: {exc}") from None
    started = " ".join(found.stdout.split())
    if started:
        return started
    if found.returncode == 1:
        return None  # ps found no process with this identifier
    raise Unknown(f"ps ended with status {found.returncode}")


def same_process(pid: Any, started: Any, proc: Path = Path("/proc")) -> bool:
    """Whether the process recorded as ``pid`` and ``started`` is still running.

    Raises ``Unknown`` if that cannot be determined.
    """
    if not isinstance(started, str) or not started:
        return False
    return process_started(pid, proc) == started


ROUNDS = 5  # listings made before containers that are still there are given up on
SETTLE = 0.5  # seconds between two listings


def _containers(root: str) -> list[str]:
    """The running tool containers that work inside ``root``. ``Unknown`` if that cannot be told."""
    try:
        listed = subprocess.run(
            [
                "docker",
                "ps",
                "--filter",
                "label=sipath.dir",
                "--format",
                '{{.ID}}\t{{.Label "sipath.dir"}}',
            ],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
    except FileNotFoundError:
        return []  # no Docker program on this machine: nothing here started a container with it
    except (OSError, subprocess.SubprocessError) as exc:
        raise Unknown(f"the running containers could not be listed: {exc}") from None
    if listed.returncode != 0:
        raise Unknown(f"listing the running containers ended with status {listed.returncode}")
    found = []
    for line in listed.stdout.splitlines():
        identifier, _, where = line.partition("\t")
        inside = os.path.realpath(where) if where else ""
        if identifier and (inside == root or inside.startswith(root + os.sep)):
            found.append(identifier)
    return found


def end_containers(run_dir: Path) -> list[str]:
    """Stop the tool containers SiPath started for one run directory, and see that they are gone.

    SiPath labels each container with the attempt directory it works in
    (``sipath.dir``). Only containers whose directory lies inside ``run_dir``
    are touched, so another run on the same machine is never affected.

    Returns the containers that were stopped, once a listing shows none left.
    Whether a stop command succeeded is not taken from the command: the next
    listing decides. ``Unknown`` is raised when the containers cannot be
    listed, or are still listed after ``ROUNDS`` listings. The caller must
    then not say that the run's tools have ended, because it does not know.
    """
    root = os.path.realpath(run_dir)
    ended: list[str] = []
    for attempt in range(ROUNDS):
        found = _containers(root)
        if not found:
            return ended
        if attempt:
            time.sleep(SETTLE)
        for identifier in found:
            with contextlib.suppress(OSError, subprocess.SubprocessError):
                subprocess.run(
                    ["docker", "kill", identifier],
                    capture_output=True,
                    timeout=30,
                    check=False,
                )
            if identifier not in ended:
                ended.append(identifier)
        time.sleep(SETTLE if attempt else 0.1)
    if _containers(root):
        raise Unknown("the run's tool containers are still running")
    return ended
