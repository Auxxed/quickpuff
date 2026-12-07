"""A helper started in its own session has to die with its children.

proc.kill() signals only that process. The lock helper, omarchy-shell and
pw-record are started with start_new_session, so a timeout has to signal the
process group or the hyprctl and jq they spawn are left behind on every poll.
"""

import asyncio
import os
import signal
from pathlib import Path

from quickpuff.desk import Desk

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src" / "quickpuff"


def test_helpers_are_reaped_with_their_children():
    """proc.reap() kills the process group. proc.kill() leaves children of a
    start_new_session helper running (the wedged lock helper)."""
    offenders = []
    for path in sorted(SRC.rglob("*.py")):
        if path.name == "proc.py":
            continue
        for n, line in enumerate(path.read_text().splitlines(), 1):
            code = line.split("#", 1)[0]
            if ".kill(" in code or "killpg(" in code:
                offenders.append(f"{path.relative_to(ROOT)}:{n}: {code.strip()}")
    assert offenders == []


def test_a_timed_out_desk_call_kills_the_whole_process_group(monkeypatch):
    killed = []

    class Hung:
        pid = 4242
        returncode = None

        async def wait(self):
            if killed:
                self.returncode = -9
                return -9
            raise asyncio.TimeoutError

        def kill(self):
            killed.append("kill")

    async def fake_exec(*args, **kwargs):
        assert kwargs.get("start_new_session") is True
        return Hung()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    monkeypatch.setattr(os, "killpg", lambda pid, sig: killed.append(("killpg", pid, sig)))

    desk = Desk({}, spawn=lambda coro: None)
    asyncio.run(desk._run("oled", ["/usr/bin/omarchy-shell", "-q", "oled", "peak", "on"]))
    assert ("killpg", 4242, signal.SIGKILL) in killed
