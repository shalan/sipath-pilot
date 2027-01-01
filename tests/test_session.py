# SPDX-License-Identifier: Apache-2.0
"""The policy child process: isolation, framing, deadlines and teardown."""

from __future__ import annotations

import json
import os
import sys
import time

import pytest

from pilot.conformance import hello
from pilot.controller.session import (
    HandshakeError,
    PolicySession,
    SessionLost,
    SessionTimeout,
)

READY = (
    '{"schema":"pilot.ready/v1","campaign":"conformance",'
    '"protocol":"pilot.policy/v1","policy":{"name":"probe","build":"1"}}'
)


def child(tmp_path, body: str, limit: int = 4096) -> PolicySession:
    """A policy whose whole behaviour is the given Python source."""
    script = tmp_path / "child.py"
    script.write_text("import json, os, sys, time\n" + body, encoding="utf-8")
    session = PolicySession([sys.executable, str(script)], tmp_path / "work", limit)
    session.start()
    return session


@pytest.fixture
def run(tmp_path):
    sessions = []

    def start(body: str, limit: int = 4096) -> PolicySession:
        sessions.append(child(tmp_path, body, limit))
        return sessions[-1]

    yield start
    for session in sessions:
        session.kill()
        session.close()


ANSWER_READY = f"sys.stdin.readline(); print({READY!r}, flush=True)\n"


def test_handshake_returns_the_ready_record(run):
    session = run(ANSWER_READY)
    ready = session.handshake(hello(), 5.0, {"name": "probe", "build": "1"})
    assert ready["policy"] == {"name": "probe", "build": "1"}
    assert session.protocol == "pilot.policy/v1"


@pytest.mark.parametrize(
    ("body", "expect", "outcome"),
    [
        (ANSWER_READY, {"name": "probe", "build": "2"}, "mismatch"),
        (ANSWER_READY, {"name": "other", "build": "1"}, "mismatch"),
        (ANSWER_READY.replace("policy/v1", "policy/v2"), None, "mismatch"),
        (ANSWER_READY.replace('"campaign":"conformance"', '"campaign":"other"'), None, "mismatch"),
        ("sys.stdin.readline(); print('ready', flush=True)\n", None, "invalid"),
        (ANSWER_READY.replace('"build":"1"', '"build":"1","extra":1'), None, "invalid"),
        ("sys.stdin.readline(); sys.exit(3)\n", None, "lost"),
        ("time.sleep(30)\n", None, "timeout"),
    ],
)
def test_a_failed_handshake_says_why(run, body, expect, outcome):
    session = run(body)
    with pytest.raises(HandshakeError) as caught:
        session.handshake(hello(), 0.5 if outcome == "timeout" else 5.0, expect)
    assert caught.value.outcome == outcome


def test_a_command_that_cannot_start_is_a_lost_session(tmp_path):
    session = PolicySession([str(tmp_path / "no-such-program")], tmp_path / "work", 4096)
    with pytest.raises(SessionLost):
        session.start()
    assert session.close() is None


def test_the_policy_starts_with_nothing_but_a_minimal_environment(run, tmp_path, monkeypatch):
    monkeypatch.setenv("PILOT_TEST_SECRET", "do-not-inherit")
    session = run(
        "print(json.dumps({'env': sorted(os.environ), 'cwd': os.getcwd()}), flush=True)\n"
    )
    seen = json.loads(session.receive(5.0))
    assert "PILOT_TEST_SECRET" not in seen["env"]
    assert set(seen["env"]) <= {
        "PATH", "HOME", "TMPDIR", "LANG", "PYTHONUNBUFFERED", "PYTHONDONTWRITEBYTECODE",
        "LC_CTYPE", "__CF_USER_TEXT_ENCODING",
    }  # fmt: skip
    assert os.path.realpath(seen["cwd"]) == os.path.realpath(tmp_path / "work")
    assert os.listdir(tmp_path / "work") == ["stderr.log"]


def test_stderr_is_logged_and_never_read_as_a_reply(run, tmp_path):
    session = run(
        "print('diagnostic noise', file=sys.stderr, flush=True)\n"
        "print('the reply', flush=True)\n"
        "time.sleep(0.2)\n"
    )
    assert session.receive(5.0) == b"the reply"
    session.close()
    assert (tmp_path / "work" / "stderr.log").read_text() == "diagnostic noise\n"


def test_an_oversized_line_is_cut_and_the_next_line_still_arrives(run):
    session = run("print('x' * 100000, flush=True); print('next', flush=True)\n", limit=64)
    first = session.receive(5.0)
    assert len(first) == 65, "one byte over the limit is enough to classify it"
    assert session.receive(5.0) == b"next"


def test_a_line_of_exactly_the_limit_is_delivered_whole(run):
    session = run("print('y' * 64, flush=True)\n", limit=64)
    assert session.receive(5.0) == b"y" * 64


def test_lines_split_across_writes_are_joined(run):
    session = run(
        "sys.stdout.write('ab'); sys.stdout.flush(); time.sleep(0.1)\n"
        "sys.stdout.write('cd\\nef\\n'); sys.stdout.flush()\n"
    )
    assert [session.receive(5.0), session.receive(5.0)] == [b"abcd", b"ef"]


def test_a_flood_of_lines_is_held_back_not_buffered(run):
    from pilot.controller.session import BACKLOG

    session = run(
        "n = 0\n"
        "while True:\n"
        "    sys.stdout.write('x' * 1000 + '\\n'); n += 1\n"
        "    if n % 100 == 0:\n"
        "        open('written', 'w').write(str(n))\n",
        limit=2000,
    )
    time.sleep(0.5)
    first = int((session.workdir / "written").read_text())
    time.sleep(0.3)
    assert int((session.workdir / "written").read_text()) == first, "the policy is blocked"
    assert session._lines.qsize() <= BACKLOG
    assert first < 5000, "about a backlog and one pipe of lines, not an unbounded number"
    assert session.receive(1.0) == b"x" * 1000


def test_silence_is_a_timeout_and_exit_is_a_loss(run):
    silent = run("time.sleep(30)\n")
    started = time.monotonic()
    with pytest.raises(SessionTimeout):
        silent.receive(0.3)
    assert time.monotonic() - started < 5
    gone = run("print('last words', flush=True)\n")
    assert gone.receive(5.0) == b"last words"
    for _ in range(2):  # and it stays lost
        with pytest.raises(SessionLost):
            gone.receive(5.0)
    with pytest.raises(SessionLost):
        for _ in range(200):
            gone.send({"schema": "pilot.close/v1", "campaign": "c", "reason": "completed"})
            time.sleep(0.01)


def test_close_lets_a_policy_leave_and_kills_one_that_will_not(run):
    polite = run("sys.stdin.read()\n")
    assert polite.close(grace=5.0) == 0
    stubborn = run("import signal; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(60)\n")
    started = time.monotonic()
    assert stubborn.close(grace=0.2) < 0, "killed by a signal"
    assert time.monotonic() - started < 5


def test_kill_also_ends_what_the_policy_started(run, tmp_path):
    session = run(
        "import subprocess\n"
        "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
        "print(p.pid, flush=True); time.sleep(60)\n"
    )
    grandchild = int(session.receive(5.0))
    session.kill()
    for _ in range(100):
        try:
            os.kill(grandchild, 0)
        except ProcessLookupError:
            return
        time.sleep(0.05)
    os.kill(grandchild, 9)
    pytest.fail("a process the policy started outlived the session")
