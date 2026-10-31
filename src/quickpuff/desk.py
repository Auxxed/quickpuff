"""The rest of the desk: other Omarchy plugins showing what the Peak is doing.

While the Peak heats, the keyboard's OLED counts it down; when it's ready the
room lights flash the profile's colour and the TV, if it's on, says so. Each
is another plugin's IPC reached through omarchy-shell, and each only once the
user turns it on. A plugin that isn't installed is left out of the panel and
never called; `omarchy-shell -q` makes a call that can't land (the shell
restarting, the plugin disabled) a quiet no-op rather than an error.

Nothing here talks to the Peak.
"""

from __future__ import annotations

import asyncio
import logging
import os
import subprocess
from collections.abc import Callable, Coroutine
from pathlib import Path
from typing import Any

from .constants import OperatingState
from .lights import normalize_color

log = logging.getLogger("quickpuff.desk")

# A fixed path rather than whatever PATH finds first.
OMARCHY_SHELL = "/usr/bin/omarchy-shell"
# omarchy-shell refuses to run without it, and a daemon started outside the
# session (by hand over ssh, say) may not have it.
OMARCHY_PATH = "/usr/share/omarchy"
# omarchy-shell gives up on the shell after 2 s by itself; this only guards
# against one that wedges anyway.
CALL_TIMEOUT_S = 8.0
TOAST_MAX = 200
FLASHES = 3

# What each switch drives: (plugin id, IPC target).
TARGETS: dict[str, tuple[str, str]] = {
    "oled": ("io.github.auxxed.steelseries-oled", "io.github.auxxed.steelseries-oled"),
    "lights": ("auxxed.lights", "lights"),
    "tv": ("auxxed.tvremote", "tv"),
}

HEATING = frozenset({int(OperatingState.HEAT_CYCLE_PREHEAT), int(OperatingState.HEAT_CYCLE_ACTIVE)})
CYCLE = HEATING | {int(OperatingState.HEAT_CYCLE_FADE)}


def plugins_dir() -> Path:
    raw = os.environ.get("XDG_CONFIG_HOME") or ""
    base = Path(raw) if raw.startswith("/") else Path.home() / ".config"
    return base / "omarchy/plugins"


def installed(key: str) -> bool:
    plugin_id, _target = TARGETS[key]
    return (plugins_dir() / plugin_id / "manifest.json").is_file()


def state_of(status: dict[str, Any]) -> int | None:
    if not status.get("connected"):
        return None
    try:
        return int(status.get("operating_state_id"))
    except (TypeError, ValueError):
        return None


def profile_color(status: dict[str, Any]) -> str | None:
    """The colour of the profile heating, for the room lights; None without one."""
    profiles = status.get("profiles")
    current = status.get("current_profile")
    if not isinstance(profiles, list) or not isinstance(current, int):
        return None
    for profile in profiles:
        if isinstance(profile, dict) and profile.get("index") == current:
            try:
                return normalize_color(str(profile.get("color") or ""))
            except ValueError:
                return None
    return None


def toast_text(text: str) -> str:
    # The TV takes printable text only, up to 200 characters.
    plain = "".join(ch if ch.isprintable() else " " for ch in text).strip()
    return plain[:TOAST_MAX]


class Desk:
    """Follows the status the daemon sends out and calls the plugins the user
    switched on. The OLED follows the cycle; the lights and the TV go off
    once, on the ready notification, so a demo with --notify shows them too."""

    def __init__(
        self,
        settings: Any,
        spawn: Callable[[Coroutine[Any, Any, Any]], Any],
    ):
        settings = settings if isinstance(settings, dict) else {}
        self.enabled = {key: settings.get(key) is True for key in TARGETS}
        self._spawn = spawn
        self._oled_shown = False
        self._locks: dict[str, asyncio.Lock] = {}

    def fields(self) -> dict[str, Any]:
        return {"desk": {key: {"installed": installed(key), "on": self.enabled[key]} for key in TARGETS}}

    def settings(self) -> dict[str, bool]:
        return dict(self.enabled)

    def set(self, key: str, enable: bool) -> None:
        if key not in TARGETS:
            raise ValueError(f"desk takes one of {', '.join(TARGETS)}")
        self.enabled[key] = bool(enable)
        if key == "oled" and not enable and self._oled_shown:
            # Switched off mid-session: hand the keyboard back now.
            self._oled_shown = False
            self._call("oled", "peak", "off")

    def observe(self, status: dict[str, Any]) -> None:
        """Every status that goes out passes through here, demo frames too."""
        state = state_of(status)
        if state in HEATING and not self._oled_shown and self._wanted("oled"):
            self._oled_shown = True
            self._call("oled", "peak", "on")
        elif state not in CYCLE and self._oled_shown:
            self._oled_shown = False
            self._call("oled", "peak", "off")

    def ready(self, text: str, color: str | None) -> None:
        if color and self._wanted("lights"):
            self._call("lights", "flash", color, str(FLASHES))
        toast = toast_text(text)
        if toast and self._wanted("tv"):
            self._call("tv", "toast", toast)

    def _wanted(self, key: str) -> bool:
        return self.enabled[key] and installed(key)

    def _call(self, key: str, method: str, *args: str) -> None:
        self._spawn(self._run(key, [OMARCHY_SHELL, "-q", TARGETS[key][1], method, *args]))

    async def _run(self, key: str, argv: list[str]) -> None:
        # One call at a time per plugin, in order: an "on" and the "off" right
        # after it must land in that order.
        lock = self._locks.setdefault(key, asyncio.Lock())
        async with lock:
            env = dict(os.environ)
            env.setdefault("OMARCHY_PATH", OMARCHY_PATH)
            try:
                proc = await asyncio.create_subprocess_exec(
                    *argv,
                    env=env,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    start_new_session=True,
                )
            except OSError as exc:
                log.info("Desk: couldn't run %s (%s)", argv[0], exc)
                return
            try:
                await asyncio.wait_for(proc.wait(), CALL_TIMEOUT_S)
            except asyncio.TimeoutError:
                proc.kill()
                await proc.wait()
                log.warning("Desk: %s %s timed out", argv[3], argv[4])
            except asyncio.CancelledError:
                proc.kill()
                raise
