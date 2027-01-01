# SPDX-License-Identifier: Apache-2.0
"""Run a policy as a child process (plan section 5).

The policy gets an empty working directory, a minimal environment and three
pipes. The controller writes one canonical JSON record per line to its stdin
and reads one line per reply from its stdout. Its stderr goes to a capped log
file and is never parsed. The process receives no path, handle or credential
for the worker, the grader or the campaign store.

What this does not do: it does not sandbox the process. A policy runs with
the operator's privileges and is not prevented from opening files or sockets
by the operating system. Phase A policies are local scripts and need neither.
Confining an untrusted or model-backed policy is the broker's job in a later
phase.
"""

from __future__ import annotations

import contextlib
import os
import queue
import signal
import subprocess
import threading
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from pilot.contracts.protocol import PROTOCOLS, classify_reply, encode_line

STDERR_LIMIT = 1 << 20
CHUNK = 1 << 16
BACKLOG = 64
"""Unread lines held for a policy. Past this the pipe fills and the policy blocks."""
_EOF = object()


class SessionError(Exception):
    """The policy process cannot be talked to any more."""


class SessionTimeout(SessionError):
    """No complete line arrived before the deadline."""


class SessionLost(SessionError):
    """The policy closed its output, exited or could not be started."""


class HandshakeError(SessionError):
    """Version negotiation failed. ``outcome`` is timeout, lost, invalid or mismatch."""

    def __init__(self, outcome: str, detail: str) -> None:
        super().__init__(detail)
        self.outcome = outcome


def minimal_environment(workdir: Path) -> dict[str, str]:
    """The environment a policy starts with. Nothing is inherited but ``PATH``."""
    return {
        "PATH": os.environ.get("PATH", os.defpath),
        "HOME": str(workdir),
        "TMPDIR": str(workdir),
        "LANG": "C.UTF-8",
        "PYTHONUNBUFFERED": "1",
        "PYTHONDONTWRITEBYTECODE": "1",
    }


class PolicySession:
    def __init__(
        self,
        argv: Sequence[str],
        workdir: Path | str,
        max_reply_bytes: int,
        environment: Mapping[str, str] | None = None,
    ) -> None:
        if not argv:
            raise ValueError("a policy needs a command")
        self.argv = list(argv)
        self.workdir = Path(workdir)
        self.max_reply_bytes = max_reply_bytes
        self._environment = environment
        self._process: subprocess.Popen[bytes] | None = None
        self._lines: queue.Queue[Any] = queue.Queue(maxsize=BACKLOG)
        self._threads: list[threading.Thread] = []
        self._ended = False
        self.policy: dict[str, Any] | None = None
        self.protocol: str | None = None

    # -- lifecycle ---------------------------------------------------------

    def start(self) -> None:
        self.workdir.mkdir(parents=True, exist_ok=True)
        env = dict(self._environment or minimal_environment(self.workdir))
        try:
            self._process = subprocess.Popen(
                self.argv,
                cwd=self.workdir,
                env=env,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                start_new_session=True,
            )
        except OSError as exc:
            raise SessionLost(f"cannot start the policy: {exc.strerror}") from None
        for target in (self._read_stdout, self._drain_stderr):
            thread = threading.Thread(target=target, daemon=True)
            thread.start()
            self._threads.append(thread)

    def handshake(
        self,
        hello: Mapping[str, Any],
        timeout: float,
        expect: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Send ``hello`` and require a conforming ``ready``.

        ``expect`` is the policy identity frozen in the manifest. A process
        that announces another name or build is not the pinned policy.
        """
        try:
            self.send(hello)
            line = self.receive(timeout)
        except SessionTimeout:
            raise HandshakeError("timeout", "the policy did not answer hello") from None
        except SessionLost as exc:
            raise HandshakeError("lost", str(exc)) from None
        reply = classify_reply(line, self.max_reply_bytes, "pilot.ready/v1")
        if reply.record is None:
            raise HandshakeError("invalid", f"the reply to hello is not ready: {reply.code}")
        ready = reply.record
        if ready["campaign"] != hello["campaign"]:
            raise HandshakeError("mismatch", "ready names another campaign")
        if ready["protocol"] not in hello["protocols"] or ready["protocol"] not in PROTOCOLS:
            raise HandshakeError("mismatch", "ready selects a protocol that was not offered")
        if expect is not None and (
            ready["policy"]["name"] != expect["name"] or ready["policy"]["build"] != expect["build"]
        ):
            raise HandshakeError("mismatch", "the policy is not the build the manifest pins")
        self.policy = ready["policy"]
        self.protocol = ready["protocol"]
        return ready

    def close(self, record: Mapping[str, Any] | None = None, grace: float = 2.0) -> int | None:
        """Send an optional last record, close stdin and make sure the process ends."""
        process = self._process
        if process is None:
            return None
        if record is not None:
            with contextlib.suppress(SessionError):
                self.send(record)
        with contextlib.suppress(OSError):
            if process.stdin:
                process.stdin.close()
        try:
            process.wait(timeout=grace)
        except subprocess.TimeoutExpired:
            self.kill()
        for thread in self._threads:
            thread.join(timeout=1.0)
        for stream in (process.stdout, process.stderr):
            with contextlib.suppress(OSError):
                if stream:
                    stream.close()
        return process.returncode

    def kill(self) -> None:
        """End the process and anything it started."""
        process = self._process
        if process is None or process.poll() is not None:
            return
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(process.pid, signal.SIGKILL)
        with contextlib.suppress(subprocess.TimeoutExpired):
            process.wait(timeout=5.0)

    @property
    def returncode(self) -> int | None:
        return None if self._process is None else self._process.poll()

    # -- exchange ----------------------------------------------------------

    def send(self, record: Mapping[str, Any]) -> None:
        process = self._process
        if process is None or process.stdin is None:
            raise SessionLost("the policy is not running")
        try:
            process.stdin.write(encode_line(record))
            process.stdin.flush()
        except (BrokenPipeError, OSError, ValueError):
            raise SessionLost("the policy closed its input") from None

    def receive(self, timeout: float) -> bytes:
        """The next line from the policy, without its newline.

        A line longer than ``max_reply_bytes`` is returned cut to one byte
        over the limit, which is enough for the caller to classify it and no
        more than the controller is prepared to hold.
        """
        if self._ended:
            raise SessionLost("the policy closed its output")
        try:
            item = self._lines.get(timeout=max(timeout, 0.0))
        except queue.Empty:
            raise SessionTimeout("no reply before the deadline") from None
        if item is _EOF:
            self._ended = True
            raise SessionLost("the policy closed its output")
        return item

    # -- reader threads ----------------------------------------------------

    def _read_stdout(self) -> None:
        assert self._process is not None and self._process.stdout is not None
        descriptor = self._process.stdout.fileno()
        limit = self.max_reply_bytes + 1
        buffer = bytearray()
        overflowed = False
        while True:
            try:
                chunk = os.read(descriptor, CHUNK)
            except OSError:
                chunk = b""
            if not chunk:
                break
            while chunk:
                head, newline, chunk = chunk.partition(b"\n")
                if not overflowed:
                    buffer += head[: limit - len(buffer)]
                    overflowed = len(buffer) >= limit
                if newline:
                    self._lines.put(bytes(buffer))
                    buffer.clear()
                    overflowed = False
        if buffer:
            self._lines.put(bytes(buffer))
        self._lines.put(_EOF)

    def _drain_stderr(self) -> None:
        """Keep the policy from blocking on a full pipe; keep at most 1 MiB."""
        assert self._process is not None and self._process.stderr is not None
        descriptor = self._process.stderr.fileno()
        written = 0
        with open(self.workdir / "stderr.log", "ab") as log:
            while True:
                try:
                    chunk = os.read(descriptor, CHUNK)
                except OSError:
                    chunk = b""
                if not chunk:
                    return
                keep = chunk[: max(STDERR_LIMIT - written, 0)]
                if keep:
                    log.write(keep)
                    log.flush()
                    written += len(keep)
