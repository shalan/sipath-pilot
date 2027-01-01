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
import select
import signal
import subprocess
import threading
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from pilot.contracts.protocol import PROTOCOLS, classify_reply, encode_line

STDERR_LIMIT = 1 << 20
CHUNK = 1 << 16
BACKLOG = 64
"""Unread lines held for a policy. Past this the pipe fills and the policy blocks."""
TICK = 0.05
"""How often a reader thread looks up from its pipe to see whether to stop."""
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
        self._closing = threading.Event()
        self._group_ended = False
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
        """Send an optional last record, close stdin and leave nothing running.

        When this returns, the policy process has been collected, every
        process left in its group has been killed, both reader threads have
        ended and the pipes are closed. The return value is the exit status
        of the policy process itself.
        """
        process = self._process
        if process is None:
            return None
        if record is not None:
            with contextlib.suppress(SessionError):
                self.send(record)
        with contextlib.suppress(OSError):
            if process.stdin:
                process.stdin.close()
        self._wait_leader(grace)
        self._end_group()
        with contextlib.suppress(subprocess.TimeoutExpired):
            process.wait(timeout=5.0)
        # Nothing reads the queue any more. Let a reader blocked on it go, and
        # stop both readers even if a process outside the group holds a pipe.
        self._closing.set()
        self._drain()
        for thread in self._threads:
            thread.join(timeout=2.0)
        self._threads = [thread for thread in self._threads if thread.is_alive()]
        for stream in (process.stdout, process.stderr):
            with contextlib.suppress(OSError):
                if stream:
                    stream.close()
        return process.returncode

    def kill(self) -> None:
        """End the process and anything it started in its group."""
        process = self._process
        if process is None:
            return
        self._end_group()
        with contextlib.suppress(subprocess.TimeoutExpired):
            process.wait(timeout=5.0)

    @property
    def alive(self) -> bool:
        """Whether a reader thread of this session is still running."""
        return any(thread.is_alive() for thread in self._threads)

    @property
    def returncode(self) -> int | None:
        process = self._process
        if process is None:
            return None
        if process.returncode is None and self._wait_leader(0.0):
            # The policy is gone. Whatever it left behind goes with it.
            self._end_group()
            process.poll()
        return process.returncode

    def _wait_leader(self, timeout: float) -> bool:
        """Whether the policy process has exited, waiting up to ``timeout``.

        Where the platform allows, the process is not collected here: while
        it is uncollected its id cannot be given to another process, so the
        id still names this session's process group when the group is
        signalled. Elsewhere the process is collected and the group is
        signalled immediately after.
        """
        process = self._process
        assert process is not None
        if process.returncode is not None:
            return True
        if not hasattr(os, "waitid"):
            with contextlib.suppress(subprocess.TimeoutExpired):
                process.wait(timeout=max(timeout, 0.0))
            return process.returncode is not None
        deadline = time.monotonic() + max(timeout, 0.0)
        while True:
            try:
                flags = os.WEXITED | os.WNOWAIT | os.WNOHANG
                if os.waitid(os.P_PID, process.pid, flags) is not None:
                    return True
            except ChildProcessError:
                return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.01)

    def _end_group(self) -> None:
        """Kill every process in the policy's group, once.

        The policy started its own session, so the group holds the policy and
        what it started, and nothing of the controller. The policy exiting by
        itself does not empty the group: a helper it left running would keep
        the output pipe open.
        """
        process = self._process
        if process is None or self._group_ended:
            return
        self._group_ended = True
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(process.pid, signal.SIGKILL)

    def _drain(self) -> None:
        with contextlib.suppress(queue.Empty):
            while True:
                self._lines.get_nowait()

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

    def _next_chunk(self, descriptor: int) -> bytes:
        """Bytes from a pipe, or nothing once it ends or the session closes."""
        while not self._closing.is_set():
            try:
                ready, _, _ = select.select([descriptor], [], [], TICK)
                if ready:
                    return os.read(descriptor, CHUNK)
            except (OSError, ValueError):
                return b""
        return b""

    def _offer(self, item: Any) -> None:
        """Queue a line for the controller, giving up once the session closes."""
        while not self._closing.is_set():
            try:
                self._lines.put(item, timeout=TICK)
                return
            except queue.Full:
                continue

    def _read_stdout(self) -> None:
        assert self._process is not None and self._process.stdout is not None
        descriptor = self._process.stdout.fileno()
        limit = self.max_reply_bytes + 1
        buffer = bytearray()
        overflowed = False
        while True:
            chunk = self._next_chunk(descriptor)
            if not chunk:
                break
            while chunk:
                head, newline, chunk = chunk.partition(b"\n")
                if not overflowed:
                    buffer += head[: limit - len(buffer)]
                    overflowed = len(buffer) >= limit
                if newline:
                    self._offer(bytes(buffer))
                    buffer.clear()
                    overflowed = False
        if buffer:
            self._offer(bytes(buffer))
        self._offer(_EOF)

    def _drain_stderr(self) -> None:
        """Keep the policy from blocking on a full pipe; keep at most 1 MiB."""
        assert self._process is not None and self._process.stderr is not None
        descriptor = self._process.stderr.fileno()
        written = 0
        with open(self.workdir / "stderr.log", "ab") as log:
            while True:
                chunk = self._next_chunk(descriptor)
                if not chunk:
                    return
                keep = chunk[: max(STDERR_LIMIT - written, 0)]
                if keep:
                    log.write(keep)
                    log.flush()
                    written += len(keep)
