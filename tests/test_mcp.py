# SPDX-License-Identifier: Apache-2.0
"""The MCP client, against small servers written for each case."""

from __future__ import annotations

import os
import sys
import textwrap
import time

import pytest

from pilot.mcp import PROTOCOLS, McpClient, McpError, ToolError
from support.sipath import FAKE, Fake

SERVER = """
import json, os, sys, time
def send(message):
    sys.stdout.write(json.dumps(message) + "\\n"); sys.stdout.flush()
def result(request, value):
    send({"jsonrpc": "2.0", "id": request["id"], "result": value})
for line in sys.stdin:
    request = json.loads(line)
    method = request.get("method")
    if "id" not in request:
        continue
    if method == "initialize":
        result(request, {"protocolVersion": PROTOCOL, "capabilities": {},
                         "serverInfo": {"name": "t", "version": "1"}})
        continue
    BODY
"""


def server(tmp_path, body: str, protocol: str = PROTOCOLS[0]) -> list[str]:
    source = textwrap.dedent(SERVER).replace("PROTOCOL", repr(protocol))
    source = source.replace("    BODY", textwrap.indent(textwrap.dedent(body), "    "))
    path = tmp_path / "server.py"
    path.write_text(source)
    return [sys.executable, str(path)]


def text(value: str, error: bool = False) -> str:
    return (
        f'result(request, {{"content": [{{"type": "text", "text": {value}}}], "isError": {error}}})'
    )


def test_a_session_lists_and_calls_tools(tmp_path):
    fake = Fake(tmp_path / "fake")
    env = {"FAKE_SIPATH": str(fake.path), "PATH": os.environ["PATH"]}
    with McpClient([sys.executable, str(FAKE)], tmp_path, env) as client:
        assert client.protocol == PROTOCOLS[0]
        assert client.server["name"] == "fake-sipath"
        assert "run_step" in {tool["name"] for tool in client.tools()}
        assert "gcd8" in client.call("list_designs", {})["designs"]
        with pytest.raises(ToolError) as caught:
            client.call("describe_step", {"step": "nowhere"})
        assert caught.value.tool == "describe_step"
        assert caught.value.transient is False
        pid = client.pid
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)


def test_the_server_sees_only_the_environment_it_is_given(tmp_path, monkeypatch):
    monkeypatch.setenv("LEAKED", "yes")
    argv = server(tmp_path, text("json.dumps(sorted(os.environ))"))
    with McpClient(argv, tmp_path, {"GIVEN": "1"}) as client:
        seen = client.call("anything", {})
    assert "GIVEN" in seen
    assert "LEAKED" not in seen


def test_text_that_is_not_json_is_returned_as_text(tmp_path):
    with McpClient(server(tmp_path, text('"plain words"')), tmp_path, {}) as client:
        assert client.call("anything", {}) == "plain words"


def test_an_older_protocol_the_client_knows_is_accepted(tmp_path):
    argv = server(tmp_path, text('"ok"'), protocol=PROTOCOLS[-1])
    with McpClient(argv, tmp_path, {}) as client:
        assert client.protocol == PROTOCOLS[-1]


def test_an_unknown_protocol_is_refused(tmp_path):
    client = McpClient(server(tmp_path, "pass", protocol="1999-01-01"), tmp_path, {})
    with pytest.raises(McpError, match="protocol") as caught:
        client.start()
    assert caught.value.transient is False
    client.close()


def test_a_program_that_does_not_exist_is_a_transient_fault(tmp_path):
    client = McpClient([str(tmp_path / "missing")], tmp_path, {})
    with pytest.raises(McpError) as caught:
        client.start()
    assert caught.value.transient is True


def test_a_server_that_dies_is_a_transient_fault(tmp_path):
    with McpClient(server(tmp_path, "os._exit(3)"), tmp_path, {}) as client:
        with pytest.raises(McpError, match="closed its output") as caught:
            client.call("anything", {})
        assert caught.value.transient is True
        assert not isinstance(caught.value, ToolError)


def test_a_server_that_does_not_answer_times_out(tmp_path):
    with McpClient(server(tmp_path, "time.sleep(60)"), tmp_path, {}) as client:
        began = time.monotonic()
        with pytest.raises(McpError, match="no answer") as caught:
            client.call("anything", {}, timeout=0.3)
        assert time.monotonic() - began < 5
        assert caught.value.transient is True


def test_a_line_that_is_not_json_is_a_fault_of_the_server(tmp_path):
    body = 'sys.stdout.write("not json\\n"); sys.stdout.flush()'
    with McpClient(server(tmp_path, body), tmp_path, {}) as client:
        with pytest.raises(McpError, match="not JSON") as caught:
            client.call("anything", {})
        assert caught.value.transient is False


def test_a_protocol_error_is_not_a_tool_error(tmp_path):
    body = (
        'send({"jsonrpc": "2.0", "id": request["id"], "error": {"code": -32601, "message": "no"}})'
    )
    with McpClient(server(tmp_path, body), tmp_path, {}) as client:
        with pytest.raises(McpError, match="refused") as caught:
            client.call("anything", {})
        assert not isinstance(caught.value, ToolError)
        assert caught.value.transient is False


def test_notifications_between_answers_are_skipped(tmp_path):
    body = """
    send({"jsonrpc": "2.0", "method": "notifications/progress", "params": {}})
    """ + text('"after"')
    with McpClient(server(tmp_path, body), tmp_path, {}) as client:
        assert client.call("anything", {}) == "after"


def test_close_ends_a_server_that_ignores_its_input_closing(tmp_path):
    body = """
    import signal
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    result(request, {"content": [{"type": "text", "text": str(os.getpid())}], "isError": False})
    sys.stdin.close()
    while True:
        time.sleep(1)
    """
    client = McpClient(server(tmp_path, body), tmp_path, {})
    client.start()
    pid = client.call("anything", {})
    client.close(grace=0.3)
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            break
        time.sleep(0.05)
    else:
        raise AssertionError("the server outlived close()")


def test_close_returns_when_a_child_of_the_server_still_holds_its_pipes(tmp_path):
    """The server leaves on its own; a child it started keeps its output open."""
    body = """
    import subprocess
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(600)"])
    result(request, {"content": [{"type": "text", "text": str(child.pid)}], "isError": False})
    """
    client = McpClient(server(tmp_path, body), tmp_path, {})
    client.start()
    child = client.call("anything", {})
    began = time.monotonic()
    client.close(grace=0.5)
    assert time.monotonic() - began < 10  # it did not wait on the pipe the child holds
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        try:
            os.kill(child, 0)
        except ProcessLookupError:
            break
        time.sleep(0.05)
    else:
        raise AssertionError("a child of the server outlived close()")


def test_a_client_cannot_be_started_twice(tmp_path):
    client = McpClient(server(tmp_path, text('"ok"')), tmp_path, {})
    client.start()
    with pytest.raises(McpError, match="already started"):
        client.start()
    client.close()
