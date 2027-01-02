# SPDX-License-Identifier: Apache-2.0
"""A small client for the Model Context Protocol over stdio.

SiPath serves its tools as an MCP server (``python -m sipath mcp``). The
harness needs four things from that protocol: start a server, negotiate a
version, list the tools and call one. This module does those and nothing
else, so the worker depends on no MCP library and on no model provider.

The transport is the protocol's stdio transport: one JSON-RPC 2.0 message per
line, UTF-8, on the server's standard input and output. The server's standard
error goes to a log file and is never parsed.

What a server returns is data. Nothing in it is interpreted as an
instruction, and a tool's text is parsed as JSON or handed back as text.
"""

from __future__ import annotations

import contextlib
import json
import os
import queue
import signal
import subprocess
import threading
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, BinaryIO

PROTOCOLS = ("2025-06-18", "2025-03-26", "2024-11-05")
MAX_LINE = 64 * 1024 * 1024
CLIENT = {"name": "sipath-pilot", "version": "1"}


class McpError(Exception):
    """The server could not be reached or broke the protocol.

    ``transient`` says whether the same call may succeed against a new
    server process.
    """

    def __init__(self, message: str, transient: bool = True) -> None:
        super().__init__(message)
        self.transient = transient


class ToolError(McpError):
    """The server answered a tool call with an error of its own.

    The tool ran and refused, so repeating the call would be refused again.
    """

    def __init__(self, tool: str, message: str) -> None:
        super().__init__(f"{tool}: {message}", transient=False)
        self.tool = tool
        self.detail = message


class McpClient:
    """One server process and the session with it."""

    def __init__(
        self,
        argv: Sequence[str],
        cwd: Path | str,
        env: Mapping[str, str] | None = None,
        stderr: Path | str | None = None,
    ) -> None:
        self.argv = list(argv)
        self.cwd = Path(cwd)
        self.env = dict(env) if env is not None else None
        self.stderr = Path(stderr) if stderr is not None else None
        self.server: dict[str, Any] = {}
        self.protocol: str | None = None
        self._process: subprocess.Popen[bytes] | None = None
        self._lines: queue.Queue[bytes | None] = queue.Queue()
        self._reader: threading.Thread | None = None
        self._log: BinaryIO | None = None
        self._next = 0

    # -- lifecycle ---------------------------------------------------------

    @property
    def pid(self) -> int | None:
        return self._process.pid if self._process is not None else None

    def start(self, timeout: float = 30.0) -> dict[str, Any]:
        """Start the server and negotiate a protocol version."""
        if self._process is not None:
            raise McpError("the server is already started", transient=False)
        self._log = open(self.stderr, "ab") if self.stderr is not None else None  # noqa: SIM115
        try:
            self._process = subprocess.Popen(
                self.argv,
                cwd=self.cwd,
                env=self.env,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=self._log if self._log is not None else subprocess.DEVNULL,
                start_new_session=True,
            )
        except OSError as exc:
            self._close_log()
            raise McpError(f"the server could not be started: {exc.strerror}") from None
        self._reader = threading.Thread(target=self._read, daemon=True)
        self._reader.start()
        answer = self._request(
            "initialize",
            {"protocolVersion": PROTOCOLS[0], "capabilities": {}, "clientInfo": CLIENT},
            timeout,
        )
        protocol = answer.get("protocolVersion")
        if protocol not in PROTOCOLS:
            self.close()
            raise McpError(f"the server speaks no supported protocol version: {protocol!r}", False)
        self.protocol = protocol
        info = answer.get("serverInfo")
        self.server = dict(info) if isinstance(info, Mapping) else {}
        self._send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        return self.server

    def close(self, grace: float = 5.0) -> int | None:
        """End the session and the server's whole process group."""
        process = self._process
        if process is None:
            return None
        with contextlib.suppress(OSError):
            if process.stdin is not None:
                process.stdin.close()
        deadline = time.monotonic() + grace
        while process.poll() is None and time.monotonic() < deadline:
            time.sleep(0.05)
        if process.poll() is None:
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(process.pid, signal.SIGTERM)
            with contextlib.suppress(subprocess.TimeoutExpired):
                process.wait(timeout=grace)
        # The server may have gone and left children in its group that still
        # hold its pipes. Nothing of the group is to survive the session.
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(process.pid, signal.SIGKILL)
        with contextlib.suppress(subprocess.TimeoutExpired):
            process.wait(timeout=grace)
        if self._reader is not None:
            self._reader.join(timeout=grace)
        if self._reader is None or not self._reader.is_alive():
            # Closing a pipe another thread is blocked reading would block here too.
            with contextlib.suppress(OSError):
                if process.stdout is not None:
                    process.stdout.close()
        self._close_log()
        self._process = None
        return process.returncode

    def __enter__(self) -> McpClient:
        self.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    # -- calls -------------------------------------------------------------

    def tools(self, timeout: float = 30.0) -> list[dict[str, Any]]:
        """Every tool the server offers, following its pages."""
        found: list[dict[str, Any]] = []
        cursor: str | None = None
        for _ in range(100):
            answer = self._request("tools/list", {"cursor": cursor} if cursor else {}, timeout)
            page = answer.get("tools")
            if not isinstance(page, list):
                raise McpError("tools/list returned no list of tools", transient=False)
            found.extend(tool for tool in page if isinstance(tool, dict))
            cursor = answer.get("nextCursor")
            if not cursor:
                return found
        raise McpError("tools/list never ended", transient=False)

    def call(self, tool: str, arguments: Mapping[str, Any], timeout: float = 60.0) -> Any:
        """Call one tool. Return its text parsed as JSON, or the text itself."""
        answer = self._request("tools/call", {"name": tool, "arguments": dict(arguments)}, timeout)
        content = answer.get("content")
        parts = content if isinstance(content, list) else []
        text = "".join(
            part["text"]
            for part in parts
            if isinstance(part, Mapping)
            and part.get("type") == "text"
            and isinstance(part.get("text"), str)
        )
        if answer.get("isError"):
            raise ToolError(tool, text[:2000] or "the tool reported an error")
        try:
            return json.loads(text)
        except ValueError:
            return text

    # -- transport ---------------------------------------------------------

    def _request(self, method: str, params: Mapping[str, Any], timeout: float) -> dict[str, Any]:
        self._next += 1
        wanted = self._next
        self._send({"jsonrpc": "2.0", "id": wanted, "method": method, "params": dict(params)})
        deadline = time.monotonic() + timeout
        while True:
            left = deadline - time.monotonic()
            if left <= 0:
                raise McpError(f"no answer to {method} within {timeout:g} s")
            try:
                line = self._lines.get(timeout=min(left, 0.5))
            except queue.Empty:
                continue
            if line is None:
                raise McpError(f"the server closed its output before answering {method}")
            try:
                message = json.loads(line)
            except ValueError:
                raise McpError("the server sent a line that is not JSON", False) from None
            if not isinstance(message, dict) or message.get("id") != wanted:
                continue  # a notification, or the answer to a request given up on
            if "error" in message:
                error = message["error"]
                detail = error.get("message") if isinstance(error, Mapping) else None
                raise McpError(f"{method} was refused: {str(detail)[:500]}", transient=False)
            result = message.get("result")
            if not isinstance(result, dict):
                raise McpError(f"{method} returned no result object", transient=False)
            return result

    def _send(self, message: Mapping[str, Any]) -> None:
        process = self._process
        if process is None or process.stdin is None:
            raise McpError("the server is not started")
        data = json.dumps(message, separators=(",", ":"), allow_nan=False).encode() + b"\n"
        try:
            process.stdin.write(data)
            process.stdin.flush()
        except (OSError, ValueError):
            raise McpError("the server closed its input") from None

    def _read(self) -> None:
        process = self._process
        assert process is not None and process.stdout is not None
        try:
            while True:
                line = process.stdout.readline(MAX_LINE + 1)
                if not line:
                    break
                if len(line) > MAX_LINE:
                    break  # an unbounded line: stop reading; the caller sees a closed server
                self._lines.put(line)
        except (OSError, ValueError):
            pass
        finally:
            self._lines.put(None)

    def _close_log(self) -> None:
        if self._log is not None:
            with contextlib.suppress(OSError):
                self._log.close()
            self._log = None
