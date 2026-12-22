"""Session daemon: owns the BLE link and serves a Unix-socket JSON API."""

from __future__ import annotations

import argparse
import asyncio
import copy
import json
import logging
import math
import os
import random
import re
import signal
import socket
import stat
import struct
import subprocess
import time
import traceback
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from . import __version__, ambient, audit, beat, bluez, demo, desk, faults, history, ramps
from .ble import LoraxError, PuffcoBLE
from .constants import PROFILE_COUNT, OperatingState
from .paths import (
    RefusedFile,
    RuntimeDirMissing,
    load_config,
    loads_json,
    open_private_dir,
    save_config,
    socket_path,
    ui_settings,
    wrapped_dir,
)
from .heat_trace import HeatTrace
from .lights import normalize_color
from .moods import MAX_COLORS as MAX_CYCLE_COLORS
from .moods import normalize_style, surprise_pick
from . import saved_lights
from .presence import SeatPresence
from .proc import reap
from .tasks import spawn
from .product_info import FAMILY_NAMES, family_of
from .utils import PuffcoUtils, clamp_byte
from .vapor import snap as snap_vapor
from .vapor import value_for as vapor_value

log = logging.getLogger("quickpuff.daemon")

# Notify once when the battery falls to this, and again only after it
# recovers past the re-arm level (or the Peak is plugged in).
LOW_BATTERY_WARN = 15
LOW_BATTERY_REARM = 20

# The weekly recap goes out Sunday evening, or the next time the daemon runs.
RECAP_WEEKDAY = 6
RECAP_HOUR = 19
DAILY_LIMIT_MAX = 50


def clamp_daily_limit(value: Any) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return 0
    return max(0, min(DAILY_LIMIT_MAX, number))


def recap_week_start(now: datetime) -> datetime:
    """Monday 00:00 of the week whose recap is due at `now`."""
    monday = (now - timedelta(days=now.weekday())).replace(hour=0, minute=0, second=0, microsecond=0)
    if now.weekday() == RECAP_WEEKDAY and now.hour >= RECAP_HOUR:
        return monday
    return monday - timedelta(days=7)


def recap_message(summary: dict[str, Any], profile_name, this_week: bool) -> tuple[str, str]:
    count = int(summary.get("count") or 0)
    previous = int(summary.get("previous") or 0)
    body = f"{count} session{'s' if count != 1 else ''} {'this week' if this_week else 'last week'}"
    if summary.get("top_profile") is not None:
        body += f", mostly {profile_name(int(summary['top_profile']))}"
    diff = count - previous
    if diff > 0:
        body += f". {diff} more than the week before."
    elif diff < 0:
        body += f". {-diff} fewer than the week before."
    else:
        body += ". Same as the week before."
    return "Weekly recap", body

HEAT_STATES = {
    int(OperatingState.HEAT_CYCLE_PREHEAT),
    int(OperatingState.HEAT_CYCLE_ACTIVE),
}
CYCLE_STATES = HEAT_STATES | {int(OperatingState.HEAT_CYCLE_FADE)}
# A Peak in one of these is being used, so a rest check-in leaves it connected.
# Anything else (idle, the Peak's own sleep, a battery or version display) is
# fair to rest again: a check-in holding on until the 10-minute idle timer
# kept the link up 11 minutes of every 26.
IN_USE_STATES = CYCLE_STATES | {
    int(OperatingState.TEMP_SELECT),
    int(OperatingState.BLE_BONDING),
    int(OperatingState.FACTORY_TEST),
}
# After a cycle returns to idle, wait so a second dab isn't cut off.
BATTERY_SAVER_SLEEP_S = 30.0
# The Q-tip reminder waits this long after a session ends.
QTIP_REMINDER_DELAY_S = 12.0
# Surprise me changes the light once the heater has let go after a session,
# well before battery saver rests the Peak.
SURPRISE_DELAY_S = 4.0
# Theme and music lights: how often the desktop is checked for a new theme or
# track, and how long to wait before trying the session bus again.
AMBIENT_POLL_S = 3.0
AMBIENT_BUS_RETRY_S = 30.0
# A new link's lantern is unknown: settled once (theme, music or its own light back).
AMBIENT_UNSETTLED = ("?",)
# The visualiser listens to the desktop's output through PipeWire.
PW_RECORD = "/usr/bin/pw-record"
VISUALIZER_RETRY_S = 10.0
VISUALIZER_COLORS = ["#ff4fa3", "#8a5cff", "#2ad4ff"]

# Polling: quick while heating, steady while the panel is open, and slow the
# rest of the time so the Peak's radio isn't kept busy all day.
HEATING_POLL_S = 0.7
IDLE_POLL_S = 20.0
# With the panel open and nothing heating: the chamber temperature moves
# slowly, and a command still triggers a poll at once.
WATCHED_POLL_S = 3.0
WATCH_WINDOW_S = 10.0  # the open panel asks for status every 1.5 s
# Everything but the heat profiles: once a minute with the panel open, every
# five minutes otherwise, and right after a session ends.
WATCHED_COUNTERS_S = 60.0
FULL_SNAPSHOT_EVERY_S = 300.0
# Battery saver also sleeps a Peak left idle this long.
IDLE_SLEEP_S = 600.0
# Peak Pro firmware (AW) accepts the sleep command but stays idle, and a held
# Bluetooth link keeps its radio busy. So battery saver rests the Peak by
# letting go of it, and checks in this often for the battery and new dabs.
REST_CHECK_S = 900.0
# Handoff: the Peak keeps one Bluetooth link, so a second computer running
# QuickPuff can only have it by taking it. A link that dies sooner than this
# was almost certainly taken rather than lost.
CONTENTION_LINK_S = 45.0
# Held this long with nobody taking it: this machine plainly has the Peak to
# itself, so forget the whole argument.
SETTLED_LINK_S = 300.0
# How far to stand off after each strike, so two machines stop trading the
# Peak back and forth every couple of seconds.
CONTENTION_BACKOFF_S = (5.0, 15.0, 40.0)
# Once this machine has given best, it only looks in this often — enough to
# notice the other computer going away, rare enough to stop interrupting it.
CONCEDED_BACKOFF_S = 300.0

# How far the uncontended reconnect wait climbs after repeated failures.
# A Peak that is powered off or out of range is not coming back by itself, and
# each try holds its radio awake: measured at ~9.6 mA against ~0.5 mA for one
# left alone. The old 20s ceiling meant a try roughly every 70s forever — one
# spell in the wild ran 120 attempts over 68 minutes — which also kept
# knocking battery saver out of rest.
RECONNECT_BACKOFF_GROWTH = 1.6
RECONNECT_BACKOFF_CEILING_S = 60.0
# A Peak BlueZ cannot even find (not advertising: off, flat, or in another
# room) gains nothing from a try every minute: each round is three ~45 s
# connects. Seen live: 387 rounds in one day with the Peak away, ~11k journal
# lines in 4 days. After this many not-found rounds in a row, look in only
# every ABSENT_BACKOFF_S. Pressing Connect still tries at once.
ABSENT_AFTER_MISSES = 5
ABSENT_BACKOFF_S = 600.0
# With Bluetooth switched off no try can work (seen live: 2900 failed rounds
# in a week), so wait for the adapter instead, asking BlueZ this often.
RADIO_CHECK_S = 5.0
# Running a QuickPuff command claims the Peak for this machine: strikes clear,
# and a seat logind calls away still counts as in use for this long.
CLAIM_WINDOW_S = 120.0
# Losing this far ahead of winning means the other computer wants the Peak
# more, and every further try takes a working link off whoever is using it.
CONCEDE_AFTER_STRIKES = 4

# Edits to a heat profile re-read just the profiles once taps stop for this long.
PROFILE_REFRESH_SETTLE_S = 0.8
# The socket: the bar widget, an open panel and a few CLI commands are a
# handful of clients, so more than this at once is refused rather than
# queued. One request is a short JSON line; asyncio's reader stops a longer
# one at this many bytes, and the client that sent it is let go.
MAX_CLIENTS = 32
MAX_REQUEST_BYTES = 64 * 1024
# Raw Lorax reads and writes for poking at firmware. They can write anything
# anywhere on the Peak, so only a daemon started with --debug takes them.
DEBUG_COMMANDS = frozenset({"peek", "poke"})
# A scan holds the command queue while it runs.
MIN_SCAN_S, MAX_SCAN_S = 1.0, 60.0
# Desktop notifications. The summary and body are rendered as markup by the
# notification server and carry the Peak's own name and its profile names,
# so they are made plain and kept short (see notify_text).
NOTIFY_SEND = "/usr/bin/notify-send"
NOTIFY_TITLE_MAX = 80
NOTIFY_BODY_MAX = 240
NOTIFY_URGENCIES = frozenset({"low", "normal", "critical"})
# Bidi controls (ALM, LRM, RLM, the embeddings, overrides and isolates): they
# can make a notification read differently from what it says.
BIDI_CONTROLS = frozenset({0x061C, 0x200E, 0x200F, *range(0x202A, 0x202F), *range(0x2066, 0x206A)})

# Answered from what the daemon already knows, so they never queue behind a
# slow Bluetooth command. A demo never touches the Peak either, and should
# start the moment it's asked for.
LOCK_FREE_COMMANDS = frozenset({"ping", "status", "demo", "demo_stop"})
# Commands that never touch the Peak, so they leave a resting one alone.
LOCAL_COMMANDS = frozenset(
    {
        "ping",
        "scan",
        "connect",
        "disconnect",
        "status",
        "demo",
        "demo_stop",
        "sessions",
        "set_note",
        "set_daily_limit",
        "set_weekly_recap",
        "recap",
        "set_qtip_reminder",
        "set_surprise",
        "set_desk",
        "set_theme_light",
        "set_ramp",
        "set_music_light",
        "set_visualizer",
        "set_battery_saver",
        "set_handoff",
        "claim",
        "set_clean_every",
        "mark_cleaned",
        "stats",
        "wrapped",
        "rename_saved_light",
        "delete_saved_light",
        "devices",
        "forget_device",
    }
)

# Settings that belong to one device rather than to QuickPuff: a ramp tuned on
# the Peak's second profile means nothing on the Proxy's, and the lantern
# light to give back is the one that device had. The connected device's sit at
# the top level of the config, where the code reads them; the others wait
# under "device_settings", keyed by serial, until that device connects again.
DEVICE_SETTINGS = ("ramps", "ramp_method", "ramp_probed", "lantern_before", "surprise_last", "battery_rated_mah")
# Devices remembered for the switcher, most recently connected first.
MAX_KNOWN_DEVICES = 8


def swap_device_settings(cfg: dict[str, Any], old_serial: str, new_serial: str) -> dict[str, Any]:
    """The config with old_serial's own settings put away and new_serial's
    brought back. The same dict when there's nothing to swap, including the
    first connect ever, whose settings then belong to that device."""
    if not old_serial or not new_serial or old_serial == new_serial:
        return cfg
    cfg = dict(cfg)
    stash = cfg.get("device_settings")
    stash = dict(stash) if isinstance(stash, dict) else {}
    stash[old_serial] = {k: cfg.pop(k) for k in DEVICE_SETTINGS if k in cfg}
    mine = stash.pop(new_serial, None)
    if isinstance(mine, dict):
        cfg.update({k: v for k, v in mine.items() if k in DEVICE_SETTINGS})
    cfg["device_settings"] = stash
    return cfg


def remember_device(devices: Any, snap: dict[str, Any], now: float) -> list[dict[str, Any]]:
    """The known-devices list with the one in `snap` moved to the front."""
    serial = str(snap.get("serial") or "")
    mac = str(snap.get("device_mac") or "")
    product = snap.get("product") if isinstance(snap.get("product"), dict) else {}
    entry = {
        "serial": serial,
        "mac": mac,
        "name": str(snap.get("device_name") or ""),
        "family": family_of(product),
        "label": str(product.get("label") or ""),
        "colorway": str(product.get("marketing_name") or ""),
        "last_seen": int(now),
    }
    others = [
        d
        for d in (devices if isinstance(devices, list) else [])
        if isinstance(d, dict)
        and str(d.get("serial") or "") != serial
        and not (mac and str(d.get("mac") or "").lower() == mac.lower())
    ]
    return [entry, *others][:MAX_KNOWN_DEVICES]


def notify_text(text: Any, limit: int) -> str:
    """Text fit for a notification summary or body: <, > and & dropped,
    control characters (C0 and C1) turned to spaces and runs of whitespace
    closed up, bidi controls dropped, and the whole capped at `limit`
    characters."""
    kept = []
    for ch in str(text):
        code = ord(ch)
        if ch in "<>&" or code in BIDI_CONTROLS:
            continue
        kept.append(" " if code < 0x20 or 0x7F <= code <= 0x9F else ch)
    plain = " ".join("".join(kept).split())
    if len(plain) > limit:
        plain = plain[: limit - 1].rstrip() + "…"
    return plain


def peer_uid(writer: Any) -> int | None:
    """The uid of the process at the other end of a Unix socket connection,
    as the kernel reports it (SO_PEERCRED); None when it can't be had."""
    sock = writer.get_extra_info("socket")
    if sock is None:
        return None
    try:
        creds = sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
        _pid, uid, _gid = struct.unpack("iII", creds)
    except (OSError, struct.error):
        return None
    return uid


def poll_delay(state_id: Any, watching: bool, watched_interval: float) -> float:
    if state_id in CYCLE_STATES:
        return HEATING_POLL_S
    return watched_interval if watching else IDLE_POLL_S


def snapshot_kind(
    watching: bool, was_watching: bool, in_cycle: bool, since_full: float, since_counters: float
) -> str | None:
    """Which snapshot this poll takes: "full" re-reads the heat profiles (the
    costly part), "counters" refreshes everything else, None is a quick poll.

    A session needs only the quick polls; the counters catch up once it ends.
    Profiles only change when someone edits them, so they're re-read when the
    panel opens and every few minutes while it stays open.
    """
    if in_cycle:
        return None
    if watching and (not was_watching or since_full >= FULL_SNAPSHOT_EVERY_S):
        return "full"
    if since_counters >= (WATCHED_COUNTERS_S if watching else FULL_SNAPSHOT_EVERY_S):
        return "counters"
    return None


def idle_sleep_due(idle_since: float | None, now: float, last_user_cmd: float, watching: bool) -> bool:
    if idle_since is None or watching:
        return False
    return now - idle_since >= IDLE_SLEEP_S and now - last_user_cmd >= IDLE_SLEEP_S


def strikes_after_drop(strikes: int, held: float) -> int:
    """A running score of how badly this machine is losing the Peak.

    Anything it barely held was taken; anything it kept for a while it won.
    Winning takes one off rather than wiping the slate, because two machines
    trading the Peak a minute at a time reset each other forever and neither
    ever gives way — which is exactly what they were seen doing. Scoring it
    this way, the machine that loses more often than it wins still climbs.
    """
    if held < CONTENTION_LINK_S:
        return strikes + 1
    if held >= SETTLED_LINK_S:
        return 0
    return max(0, strikes - 1)


def reconnect_delay(strikes: int, base: float) -> float:
    """How long to wait before reaching for the Peak again.

    With nothing contending this is the caller's own backoff. Short-lived
    links mean another computer wants the same Peak, so press more gently the
    longer this one keeps losing, and barely at all once it has given best.

    An empty seat is not handled here: that machine lets the Peak go outright
    rather than waiting longer between tries.
    """
    if strikes <= 0:
        return base
    if strikes >= CONCEDE_AFTER_STRIKES:
        return max(base, CONCEDED_BACKOFF_S)
    return max(base, CONTENTION_BACKOFF_S[min(strikes, len(CONTENTION_BACKOFF_S)) - 1])


def next_backoff(base: float) -> float:
    """Grow the uncontended reconnect wait after a try that failed."""
    return min(base * RECONNECT_BACKOFF_GROWTH, RECONNECT_BACKOFF_CEILING_S)


def peak_not_found(exc: BaseException) -> bool:
    """Did the try fail because BlueZ could not see the Peak at all?

    Only that case counts toward the long wait: a timeout or a refused link
    means the Peak is right there and worth the normal backoff.
    """
    # Only the device itself: Bleak's "Characteristic ... was not found!" means
    # the Peak answered and its services didn't resolve.
    text = f"{exc.__class__.__name__}: {exc}"
    return "BleakDeviceNotFoundError" in text or bool(re.search(r"Device with address \S+ was not found", text))


def absent_delay(misses: int, delay: float) -> float:
    """Stretch the wait once the Peak has been missing for several rounds."""
    if misses >= ABSENT_AFTER_MISSES:
        return max(delay, ABSENT_BACKOFF_S)
    return delay


def conceded(handoff: bool, strikes: int) -> bool:
    """Has this machine given best to the other one?

    Worth saying out loud in the bar rather than showing a Peak that looks
    broken: it is working, it just belongs to the other computer right now.
    """
    return handoff and strikes >= CONCEDE_AFTER_STRIKES


def should_hold_peak(handoff: bool, seat_occupied: bool, since_user_cmd: float) -> bool:
    """Whether this machine should be holding the Peak at all.

    Handoff gives it to whichever computer someone is using, so a locked or
    switched-away seat lets go — unless a command was just run on it, which
    is how a machine driven over ssh keeps its claim.
    """
    if not handoff or seat_occupied:
        return True
    return since_user_cmd < CLAIM_WINDOW_S


def _as_bool(value: Any) -> bool:
    # A hand-edited config or raw RPC can carry "false", which bool() calls true.
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "on", "yes"}
    return bool(value)


def cycle_just_ended(prev_state: Any, new_state: Any) -> bool:
    """True when a heat cycle (preheat / ready / cool) lands back on idle."""
    try:
        prev = int(prev_state)
        new = int(new_state)
    except (TypeError, ValueError):
        return False
    return prev in CYCLE_STATES and new == int(OperatingState.IDLE)


# Peak Pro's own firmware/app range. Enforced here so no client (CLI or a
# raw RPC call) can push the heater past what the hardware is rated for —
# this is the one chokepoint every profile write passes through.
MIN_TEMP_F, MAX_TEMP_F = 400.0, 620.0
MIN_TIME_S, MAX_TIME_S = 5.0, 180.0
# Connect Boost Mode: extra heat and extra seconds on a double-click.
MIN_BOOST_TEMP_F, MAX_BOOST_TEMP_F = 0.0, 36.0
MIN_BOOST_TIME_S, MAX_BOOST_TIME_S = 0.0, 60.0
# Lantern auto-off. Firmware default on this Peak is 7200s (2h).
MIN_LANTERN_S, MAX_LANTERN_S = 60.0, 28800.0
# Chamber-clean reminder. Steps of 10, default one charge (~30 dabs).
CLEAN_EVERY_MIN, CLEAN_EVERY_MAX, CLEAN_EVERY_STEP = 10, 100, 10
DEFAULT_CLEAN_EVERY = 30
# Demo mode. The bar polls every 5 s until it sees a preheat, so a shorter
# preheat could fall between two polls and the ready animation never play.
# The session keeps to a real profile's limits.
MIN_DEMO_PREHEAT_S, MAX_DEMO_PREHEAT_S = 6.0, 120.0
MIN_DEMO_COOLDOWN_S, MAX_DEMO_COOLDOWN_S = 0.0, 60.0
# Streaming clients get a fresh demo frame this often: smooth, not busy.
DEMO_TICK_S = 0.25


def snap_clean_every(value: Any) -> int:
    try:
        n = int(round(float(value)))
    except (TypeError, ValueError):
        n = DEFAULT_CLEAN_EVERY
    # Half-up, like the panel's stepper (Python's round() sends 25 to 20).
    n = (n + CLEAN_EVERY_STEP // 2) // CLEAN_EVERY_STEP * CLEAN_EVERY_STEP
    return max(CLEAN_EVERY_MIN, min(CLEAN_EVERY_MAX, n))


def clean_remaining(total: Any, last: Any, every: int) -> int:
    """Dabs left until the reminder. Full interval until a baseline exists."""
    try:
        every_n = int(every)
    except (TypeError, ValueError):
        every_n = DEFAULT_CLEAN_EVERY
    try:
        used = max(0, int(total) - int(last))
    except (TypeError, ValueError):
        return every_n
    return max(0, every_n - used)


def _clamp(value: float, lo: float, hi: float) -> float:
    # NaN compares false with everything, so min/max would turn it into the
    # top of the range: a NaN temperature became the hottest one allowed.
    if not math.isfinite(value):
        raise ValueError(f"{value!r} isn't a number QuickPuff can use")
    return max(lo, min(hi, value))


def _validate_index(args: dict) -> int:
    index = int(args["index"])
    if not 0 <= index < PROFILE_COUNT:
        raise ValueError(f"Profile index must be 0-{PROFILE_COUNT - 1}")
    return index


def _seconds_arg(args: dict, key: str, default: float, lo: float, hi: float) -> float:
    raw = args.get(key)
    value = default if raw is None else float(raw)
    if not math.isfinite(value):
        raise ValueError(f"{key} must be a number of seconds")
    return _clamp(value, lo, hi)


def _profile_at(profiles: Any, index: int) -> dict[str, Any] | None:
    for profile in profiles or []:
        try:
            if int(profile.get("index")) == index:
                return profile
        except (TypeError, ValueError):
            continue
    return None


@dataclass
class DemoShow:
    """A demo heat cycle in progress; demo.py does the maths."""

    run: demo.DemoRun
    started: float
    profile: int
    name: str
    # Laid over every frame: the stock Peak, or the real profiles as they
    # stood when the demo began (so a dropped link can't empty the tiles).
    device: dict[str, Any]
    battery: int
    badge: bool = True
    notify: bool = False
    notified: bool = False


class QuickPuffDaemon:
    def __init__(self, sock: Path, debug: bool = False):
        self.socket_path = sock
        self.debug = debug
        # Usage belongs to a Peak, not this computer: show the last Peak's
        # stats until another one connects.
        history.use_device(load_config().get("last_serial"))
        self.device: PuffcoBLE | None = None
        self.status: dict[str, Any] = self._empty_status()
        self.clients: set[asyncio.StreamWriter] = set()
        # Connections being served, for MAX_CLIENTS.
        self._connections = 0
        # (st_dev, st_ino) of the socket this daemon bound, so close() only
        # ever removes that one.
        self._socket_id: tuple[int, int] | None = None
        self._cmd_lock = asyncio.Lock()
        self._sync_lock = asyncio.Lock()
        self._connect_lock = asyncio.Lock()
        self._tasks: set[asyncio.Task] = set()
        self._fault_lock = asyncio.Lock()
        self.preheat_scale = history.preheat_scale()
        self._preheat_backfilled = False
        self._fault_cache: dict[str, Any] = {}
        self._poll_task: asyncio.Task | None = None
        self._reconnect_task: asyncio.Task | None = None
        # The reconnect task while it sits in its wait (not mid-connect).
        self._reconnect_waiting: asyncio.Task | None = None
        self._auto_reconnect = True
        self._want_connected = False
        self._connect_name: str | None = None
        self._connect_mac: str | None = None
        self.lantern = False
        # The Peak can't report the lantern, so it's followed on the Peak's own timer.
        self._lantern_started: float | None = None
        self.brightness = {"base": 80, "mid": 80, "glass": 80, "logo": 80}
        # How often the Peak is polled while the panel is open.
        self.poll_interval = WATCHED_POLL_S
        self.battery_saver = _as_bool(load_config().get("battery_saver"))
        self._last_user_cmd = float("-inf")
        self._last_watch = float("-inf")
        self._poll_wake = asyncio.Event()
        self._idle_since: float | None = None
        self._battery_raw: Any = None
        self._low_battery_warned = False
        self.qtip_reminder = _as_bool(load_config().get("qtip_reminder", True))
        self.surprise_light = _as_bool(load_config().get("surprise_light"))
        self._surprise_rng = random.Random()
        self.theme_light = _as_bool(load_config().get("theme_light"))
        self.music_light = _as_bool(load_config().get("music_light"))
        self.visualizer = _as_bool(load_config().get("visualizer"))
        # The keyboard OLED, the room lights and the TV, as other plugins.
        self.desk = desk.Desk(load_config().get("desk"), self._spawn)
        self._beats = beat.BeatTracker()
        self._tempo_lock = beat.TempoLock()
        self._tempo_track = ""
        self._listen_task: asyncio.Task | None = None
        self._ambient_task: asyncio.Task | None = None
        # What the lantern was last given, and on which link (a new link starts over).
        self._ambient_applied: tuple[str, ...] | None = AMBIENT_UNSETTLED
        self._ambient_link: Any = None
        self._ambient: dict[str, Any] | None = None
        self._poll_ambient_now = False
        self._session_bus: Any = None
        self._bus_retry_at = 0.0
        self._art_seen: tuple[str, list[str] | None] = ("", None)
        self._ramp_task: asyncio.Task | None = None
        self._ramp_running: dict[str, Any] | None = None
        self._session_reached_temp = False
        self._cycle_ts: float | None = None
        self._battery_at_start: Any = None
        self.heat_trace = HeatTrace()
        self.daily_limit = clamp_daily_limit(load_config().get("daily_limit"))
        self.weekly_recap = _as_bool(load_config().get("weekly_recap", True))
        self._recap_task: asyncio.Task | None = None
        self._saver_sleep_task: asyncio.Task | None = None
        self._resting = False
        self._handoff = _as_bool(load_config().get("handoff", True))
        self._presence: SeatPresence | None = None
        # BlueZ's account of why each link ended, and what the Peak was doing
        # just before: the evidence for whether heating disturbs the link.
        self._disconnect_watch = None
        self._state_before_drop: tuple[Any, Any] = (None, None)
        # Consecutive short-lived links: the other computer taking the Peak.
        self._strikes = 0
        # When a link is live, the moment it became usable. None once its drop
        # has been scored, so the same disconnection cannot be scored twice.
        self._link_started: float | None = None
        # Let go for another computer, as opposed to resting or disconnected.
        self._yielded = False
        self._checking_in = False
        self._rest_task: asyncio.Task | None = None
        self._wake_task: asyncio.Task | None = None
        self._profiles_dirty_at = 0.0
        self._profile_refresh_task: asyncio.Task | None = None
        # `quickpuff demo`: shown to clients, never written into self.status.
        self._demo: DemoShow | None = None
        # The last Peak seen connected, so a demo while it rests (or has
        # handed over) still shows this Peak rather than a stock one.
        self._known_peak: dict[str, Any] | None = None
        self._demo_task: asyncio.Task | None = None
        self._clean_serial: str | None = None
        self._load_clean(load_config().get("last_serial"))
        self._server: asyncio.AbstractServer | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self.status["battery_saver"] = self.battery_saver
        self.status["handoff"] = self._handoff
        self.status["qtip_reminder"] = self.qtip_reminder
        self.status["surprise_light"] = self.surprise_light
        self.status.update(self._ambient_fields())
        self.status.update(self._ramp_fields())
        self.status.update(self.desk.fields())
        self.status["daily_limit"] = self.daily_limit
        self.status["weekly_recap"] = self.weekly_recap
        self._refresh_device_fields()
        self.status.update(self._clean_fields())

    @staticmethod
    def _empty_status() -> dict[str, Any]:
        return {
            "connected": False,
            "device_name": "",
            "device_mac": "",
            "family": "peak",
            "devices": [],
            "product": {},
            "serial": "",
            "firmware": "",
            "bootloader": "",
            "uptime_seconds": 0,
            "uptime": "",
            "battery": 0,
            "charge_state": "",
            "charge_state_id": -1,
            "charge_source": "",
            "charge_source_id": -1,
            "chamber": "",
            "chamber_id": -1,
            "operating_state": "Disconnected",
            "operating_state_id": -1,
            "handed_off": False,
            "bluetooth_off": False,
            "heater_temp_c": None,
            "heater_temp_f": None,
            "state_elapsed_s": None,
            "state_total_s": None,
            "stealth": False,
            "lantern": False,
            "lantern_timeout": None,
            "battery_saver": False,
            "resting": False,
            "last_seen": None,
            "qtip_reminder": True,
            "daily_limit": 0,
            "weekly_recap": True,
            "clean_every": DEFAULT_CLEAN_EVERY,
            "clean_remaining": DEFAULT_CLEAN_EVERY,
            "clean_due": False,
            "usage_syncing": False,
            "charge_eta_s": None,
            "battery_capacity_mah": None,
            "battery_rated_mah": history.DEFAULT_RATED_MAH,
            "battery_health_pct": None,
            "max_charge": None,
            "birthday": None,
            "birthday_label": "",
            "dabs_remaining": 0,
            "dabs_per_day": 0,
            "total_dabs": 0,
            "current_profile": 0,
            "profiles": [],
            "brightness": {"base": 80, "mid": 80, "glass": 80, "logo": 80},
            "telemetry": history.get_stats(),
        }

    def _cycle_meta(self) -> dict[str, Any]:
        """Temp / time / color of the profile that just hit ready."""
        try:
            index = int(self.status.get("current_profile") or 0)
        except (TypeError, ValueError):
            index = 0
        meta: dict[str, Any] = {}
        for profile in self.status.get("profiles") or []:
            try:
                if int(profile.get("index")) != index:
                    continue
            except (TypeError, ValueError):
                continue
            if profile.get("temp_f") is not None:
                meta["temp_f"] = profile["temp_f"]
            if profile.get("time") is not None:
                meta["time_s"] = profile["time"]
            color = profile.get("color")
            if isinstance(color, str) and color.startswith("#"):
                meta["color"] = color
            break
        return meta

    def _set_lantern(self, on: bool) -> None:
        self.lantern = bool(on)
        self._lantern_started = time.monotonic() if self.lantern else None
        self.status["lantern"] = self.lantern

    def _expire_lantern(self) -> None:
        """The Peak turns the lantern off by itself after lantern_timeout and
        can't be asked whether it's on, so follow the same clock."""
        if not self.lantern or self._lantern_started is None:
            return
        try:
            timeout = float(self.status.get("lantern_timeout") or 0)
        except (TypeError, ValueError):
            return
        if timeout > 0 and time.monotonic() - self._lantern_started >= timeout:
            self._set_lantern(False)

    def _take_brightness(self, snap: dict[str, Any]) -> None:
        """Keep the brightness the Peak reported, so the slider starts where the Peak is."""
        reported = snap.get("brightness")
        if isinstance(reported, dict) and all(isinstance(reported.get(k), int) for k in self.brightness):
            self.brightness = {k: clamp_byte(reported[k]) for k in self.brightness}

    def _stamp_local(self, snap: dict[str, Any]) -> dict[str, Any]:
        self._expire_lantern()
        snap["lantern"] = self.lantern
        snap["brightness"] = dict(self.brightness)
        snap["battery_saver"] = self.battery_saver
        snap["qtip_reminder"] = self.qtip_reminder
        snap["surprise_light"] = self.surprise_light
        snap.update(self._ambient_fields())
        snap.update(self._ramp_fields())
        snap.update(self.desk.fields())
        snap["daily_limit"] = self.daily_limit
        snap["weekly_recap"] = self.weekly_recap
        snap["saved_lights"] = saved_lights.listing(self._family())
        snap.update(self._clean_fields(snap.get("total_dabs", self.status.get("total_dabs"))))
        if (
            snap.get("operating_state_id") == int(OperatingState.HEAT_CYCLE_PREHEAT)
            and snap.get("state_total_s")
            and self.preheat_scale
        ):
            # The Peak reports its own preheat estimate, which runs short.
            snap["state_total_s"] = float(snap["state_total_s"]) * self.preheat_scale
        return snap

    def _apply_snapshot(self, snap: dict[str, Any]) -> None:
        """Merge a full device snapshot into status and refresh telemetry."""
        self._take_brightness(snap)
        self._stamp_local(snap)
        if "battery_capacity_raw" in snap:
            self._battery_raw = snap.pop("battery_capacity_raw")
            snap.update(
                history.battery_capacity_fields(
                    self._battery_raw, load_config().get("battery_rated_mah"), snap.get("family") or self._family()
                )
            )
        total = snap.get("total_dabs")
        history.record_total(total)
        if total is None:
            snap["total_dabs"] = self.status.get("total_dabs") or 0
        self._baseline_clean(snap.get("total_dabs"))
        self.status.update(snap)
        self.status["telemetry"] = history.get_stats()
        self.status.update(self._clean_fields())
        self._remember_peak()

    def _remember_peak(self) -> None:
        if self.status.get("connected") and self.status.get("profiles"):
            fields = demo.stock_peak().keys()
            self._known_peak = copy.deepcopy({k: self.status.get(k) for k in fields if k in self.status})

    def _on_ble_drop(self) -> None:
        if self._resting or self._yielded:
            # Battery saver, or handoff, let go of the Peak on purpose.
            return
        # One disconnection arrives here twice: BlueZ calls back, and the poll
        # then fails and finds the link gone. The second arrival is not a
        # second lost link, and with the clock cleared it cannot be scored as
        # one. Only a link that came up sets the clock again. The rest of this
        # runs on every arrival, because the reconnect is scheduled from here.
        if self._link_started is not None:
            held = time.monotonic() - self._link_started
            # connect() retries internally, so a drop ends this link's clock:
            # the next try sets its own, or a third try would be measured from
            # the first and a short link would read as a long one.
            self._link_started = None
            was, self._strikes = self._strikes, strikes_after_drop(self._strikes, held)
            if self._strikes > was:
                log.warning(
                    "BLE link dropped after %.0fs — something else may want this Peak (strike %d)",
                    held,
                    self._strikes,
                )
            elif self._strikes < was:
                log.warning("BLE link dropped after %.0fs — held it (strike %d)", held, self._strikes)
            else:
                log.warning("BLE link dropped after %.0fs", held)
        if self.status.get("operating_state") != "Disconnected":
            self._state_before_drop = (self.status.get("operating_state"), self.status.get("heater_temp_f"))
        self.status["connected"] = False
        self.status["operating_state"] = "Disconnected"
        self.status["operating_state_id"] = -1
        loop = self._loop
        if not loop:
            return

        def _after_drop():
            self._spawn(self._broadcast_event("status", self.status))
            if self._want_connected and self._auto_reconnect:
                self._schedule_reconnect()

        loop.call_soon_threadsafe(_after_drop)

    def _schedule_reconnect(self) -> None:
        task = self._reconnect_task
        if task and not task.done():
            if self._reconnect_waiting is not task:
                return  # mid-connect: let that try finish
            # Still waiting from before a link that has since come and gone
            # (Connect pressed while it waited): its long wait and miss count
            # are stale, so start over.
            task.cancel()

        async def _retry():
            base = 2.0
            misses = 0
            while self._want_connected and not (self.device and self.device.is_connected):
                if not self._hold_allowed():
                    log.info("Handoff: nobody at this computer, leaving the Peak alone")
                    await self._yield_peak()
                    return
                # Reaching here means holding is allowed, so a locked seat is
                # someone driving this machine over ssh: press on as normal.
                delay = reconnect_delay(self._strikes, base)
                # A Peak another computer holds stops advertising too, so it
                # reads as "not found": keep handoff's own waits for that.
                if self._strikes <= 0:
                    delay = absent_delay(misses, delay)
                if self._strikes <= 0 and misses == ABSENT_AFTER_MISSES:
                    log.info(
                        "The Peak has not been seen for %d tries; looking every %.0f min "
                        "until it is back (Connect in the panel tries now)",
                        misses,
                        ABSENT_BACKOFF_S / 60,
                    )
                if conceded(self._handoff, self._strikes) and not self.status.get("handed_off"):
                    self.status["handed_off"] = True
                    log.info(
                        "Handoff: the other computer is winning after %d lost links, "
                        "leaving it alone for %.0fs at a time",
                        self._strikes,
                        delay,
                    )
                    await self._broadcast_event("status", self.status)
                log.info("Reconnect in %.1fs", delay)
                me = asyncio.current_task()
                self._reconnect_waiting = me
                try:
                    await asyncio.sleep(delay)
                finally:
                    if self._reconnect_waiting is me:
                        self._reconnect_waiting = None
                # A long wait outlives what it was waiting for: Connect may
                # have linked the Peak, battery saver rested it, or handoff
                # gave it away. Reaching for it now would undo that.
                if (
                    not self._want_connected
                    or self._resting
                    or self._yielded
                    or (self.device and self.device.is_connected)
                ):
                    return
                try:
                    await self._connect(self._connect_name, self._connect_mac)
                    return
                except bluez.RadioOff as exc:
                    log.info("Reconnect waiting: %s", exc)
                    await self._wait_for_radio()
                    # Back on: try promptly, with nothing held against the Peak.
                    base = 2.0
                    misses = 0
                except Exception as exc:
                    log.warning("Reconnect failed: %s", exc)
                    base = next_backoff(base)
                    misses = misses + 1 if peak_not_found(exc) else 0

        self._reconnect_task = spawn(_retry())

    async def _wait_for_radio(self) -> None:
        """Sit out a switched-off adapter, from inside the reconnect task."""
        me = asyncio.current_task()
        # Counts as waiting, not mid-connect: a drop may start the task over.
        self._reconnect_waiting = me
        self.status["bluetooth_off"] = True
        try:
            await self._broadcast_event("status", self.status)
            while (
                self._want_connected
                and not self._resting
                and not self._yielded
                and not (self.device and self.device.is_connected)
            ):
                await asyncio.sleep(RADIO_CHECK_S)
                if not await bluez.radio_problem():
                    log.info("Bluetooth is back; reconnecting")
                    break
        finally:
            if self._reconnect_waiting is me:
                self._reconnect_waiting = None
            self.status["bluetooth_off"] = False
        await self._broadcast_event("status", self.status)

    async def _broadcast(self, payload: dict) -> None:
        blob = (json.dumps(payload, default=str) + "\n").encode("utf-8")
        dead = []
        for writer in list(self.clients):
            try:
                writer.write(blob)
                await writer.drain()
            except Exception:
                dead.append(writer)
        for writer in dead:
            self.clients.discard(writer)
            try:
                writer.close()
            except Exception:
                pass

    async def _broadcast_event(self, event: str, data: Any) -> None:
        if event == "status" and self._demo is not None:
            # Whatever changed, a demo is playing: send its frame instead.
            data = self._status_out()
        if event == "status" and isinstance(data, dict):
            self.desk.observe(data)
        await self._broadcast({"event": event, "data": data})

    async def _connect(self, device_name: str | None, device_mac: str | None, **options: bool) -> dict:
        # One connect at a time: the reconnect after a restart and a Connect
        # click racing each other both reached for the same Peak.
        async with self._connect_lock:
            return await self._connect_unlocked(device_name, device_mac, **options)

    async def _connect_unlocked(
        self,
        device_name: str | None,
        device_mac: str | None,
        *,
        profiles: bool = True,
        sync: bool = True,
    ) -> dict:
        """Connect and take a snapshot. A rest check-in skips the heat
        profiles (the costly read) and runs the usage sync itself."""
        wanted = (device_mac or "").strip().lower()
        if self.device and self.device.is_connected:
            current = str(self.device.address or self.device.device_mac or "").lower()
            if not wanted or wanted == current:
                return self.status
            # A different Peak was picked from Find nearby Peaks.
            await self._disconnect(forget=False)

        self._stop_poll()
        if self.device:
            # Replacing the link on purpose; its drop is not one to score.
            self._link_started = None
            try:
                await self.device.disconnect()
            except Exception:
                pass
            self.device = None

        cfg = load_config()
        name = (device_name or cfg.get("device_name") or "").strip() or None
        mac = (device_mac or cfg.get("device_mac") or "").strip() or None
        self._connect_name = name
        self._connect_mac = mac
        ble = PuffcoBLE(
            device_name=name,
            device_mac=mac,
            debug=self.debug,
            disconnected_callback=self._on_ble_drop,
            on_attempt=self._mark_attempt,
        )
        await ble.connect()
        # The link is usable now, so restart the clock: setting up can take
        # tens of seconds on a busy radio, and that time was never time spent
        # holding the Peak. Counting it made a short link look like a long one.
        self._link_started = time.monotonic()
        try:
            await ble.require_supported()
        except Exception:
            try:
                await ble.disconnect()
            except Exception:
                pass
            raise
        self.device = ble
        self._want_connected = True
        self.status["powered_off"] = False
        snap = await ble.snapshot(include_profiles=profiles)
        if not profiles:
            # Keep the profiles already shown; this read skipped them.
            snap.pop("profiles", None)
        serial = str(snap.get("serial") or "")
        # Each device keeps its own usage, cleaning countdown, ramps and
        # lantern light, so pick this one's before the snapshot records anything.
        self._switch_device_settings(serial)
        history.use_device(serial)
        self._load_clean(serial or None)
        self.preheat_scale = history.preheat_scale()
        self._preheat_backfilled = False
        self._apply_snapshot(snap)
        # Re-read: the snapshot above may have just saved a cleaning baseline,
        # which the config loaded before it would overwrite.
        latest = load_config()
        self._save_quietly(
            {
                **latest,
                "device_mac": snap.get("device_mac") or mac or "",
                "device_name": snap.get("device_name") or name or "",
                "last_serial": serial or latest.get("last_serial") or "",
                # Connected on purpose: come back to this device after a restart.
                "auto_connect": True,
                "devices": remember_device(latest.get("devices"), {**snap, "device_mac": snap.get("device_mac") or mac or ""}, time.time()),
            }
        )
        self._refresh_device_fields()
        self._end_rest()
        self._yielded = False
        self.status["handed_off"] = False
        self.status["bluetooth_off"] = False
        # A start charge from the last link may belong to a session that went
        # on without us, or to another Peak; better none than a wrong one.
        self._battery_at_start = None
        if self.status.get("operating_state_id") not in CYCLE_STATES:
            # Whatever session the last link saw begin ended out of sight; its
            # end must not land on the next session, aborted preheat or not.
            self._session_reached_temp = False
            self._cycle_ts = None
        self._start_poll()
        await self._refresh_clean(self.status.get("total_dabs"), notify=True)
        if sync:
            self._spawn(self._sync_usage_safe())
        return self.status

    async def _sync_usage(self) -> dict:
        """Pull new heat sessions from the Peak's audit log into history."""
        async with self._sync_lock:
            dev = self._require_device()
            serial = str(self.status.get("serial") or "")
            begin, end = await dev.get_log_bounds()
            state = history.device_log_state()
            start = begin + 1
            # A stored index at or past the ring's end means the log was cleared.
            # Re-read the whole ring once when no stored session has preheat
            # timing or a heat profile yet.
            backfill = (
                self.preheat_scale is None or history.needs_profile_backfill()
            ) and not self._preheat_backfilled
            if (
                not backfill
                and state.get("serial") == serial
                and state.get("index") is not None
                and int(state["index"]) < end
            ):
                start = max(start, int(state["index"]) + 1)
            # A first read on a new computer walks the whole ring; tell the panel.
            self.status["usage_syncing"] = end - start > 50
            if self.status["usage_syncing"]:
                await self._broadcast_event("status", self.status)
            # The Proxy keeps its log in the newer "log-2" layout.
            version = 2 if getattr(dev, "family", None) == "proxy" else 1
            try:
                entries = [
                    audit.parse_entry(i, await dev.read_log_entry(i), version) for i in range(start, end)
                ]
            finally:
                self.status["usage_syncing"] = False
            clock = await dev.get_device_clock()
            found = audit.sessions(entries, clock, time.time(), version)
            added = history.record_device_sessions(found, last_index=max(end - 1, start - 1), serial=serial)
            self._preheat_backfilled = True
            if backfill:
                history.mark_profile_backfilled()
            self.preheat_scale = history.preheat_scale()
            self.status["telemetry"] = history.get_stats()
            await self._broadcast_event("status", self.status)
            log.info("Usage sync: read %d log entries, %d new sessions", len(entries), added)
            await self._check_daily_limit(self.status["telemetry"].get("today"))
            return {"read": len(entries), "added": added}

    async def _read_faults(self) -> dict:
        """The Peak's fault log, read incrementally and cached for this session."""
        async with self._fault_lock:
            dev = self._require_device()
            if getattr(dev, "family", None) == "proxy":
                # faults.py reads the Peak's fault records; the Proxy's are
                # laid out differently and aren't decoded yet.
                return {"faults": [], "read": 0, "unsupported": True}
            serial = str(self.status.get("serial") or "")
            begin, end = await dev.get_log_bounds("flt")
            cache = self._fault_cache
            if cache.get("serial") != serial:
                # Saved per Peak, so a daemon restart doesn't walk the ring again.
                cache = faults.load_cache(serial) if serial else faults.empty_cache(serial)
            if int(cache.get("end", 0)) > end:
                # The Peak's log was cleared.
                cache = faults.empty_cache(serial)
            start = max(begin + 1, int(cache["end"]))
            for i in range(start, end):
                cache["entries"][i] = audit.parse_entry(i, await dev.read_log_entry(i, "flt"))
                cache["end"] = i + 1
                if serial and (i - start) % 50 == 49:
                    faults.save_cache(cache)
            cache["end"] = max(int(cache["end"]), end)
            self._fault_cache = cache
            clock = await dev.get_device_clock()
            found = faults.decode(list(cache["entries"].values()), clock, time.time())
            faults.remember_times(found, cache["placed"])
            if serial:
                faults.save_cache(cache)
            return {"faults": found, "read": max(0, end - start)}

    def _spawn(self, coro) -> asyncio.Task:
        task = spawn(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    async def _sync_usage_safe(self, delay: float = 0.0) -> None:
        if delay:
            await asyncio.sleep(delay)
        try:
            await self._sync_usage()
        except Exception as exc:
            log.warning("Usage sync failed: %s", exc, exc_info=True)

    async def _disconnect(self, forget: bool = False) -> dict:
        self._end_rest()
        if forget:
            self._want_connected = False
            # Stay away after a restart too, until Connect is pressed again.
            cfg = load_config()
            cfg["auto_connect"] = False
            self._save_quietly(cfg)
            # A reconnect already mid-attempt would otherwise grab the Peak back.
            if self._reconnect_task and not self._reconnect_task.done():
                self._reconnect_task.cancel()
            self._reconnect_task = None
        self._cancel_saver_sleep()
        self._stop_poll()
        if self.device:
            # Disconnect was asked for; the drop it causes is not a lost link.
            self._link_started = None
            try:
                await self.device.disconnect()
            except Exception:
                pass
            self.device = None
        self.status = self._empty_status()
        self.status["battery_saver"] = self.battery_saver
        self.status["handoff"] = self._handoff
        self.status["qtip_reminder"] = self.qtip_reminder
        self.status["surprise_light"] = self.surprise_light
        self.status.update(self._ambient_fields())
        self.status.update(self._ramp_fields())
        self.status.update(self.desk.fields())
        self.status["daily_limit"] = self.daily_limit
        self.status["weekly_recap"] = self.weekly_recap
        self._refresh_device_fields()
        self.status.update(self._clean_fields())
        await self._broadcast_event("status", self.status)
        return self.status

    def _reconcile_connected(self) -> None:
        """Never report a link that isn't there.

        A connect writes its snapshot after talking to the Peak, and if the
        link died in between, the drop has already been and gone: nothing is
        left to clear the flag. The bar then shows a temperature and a battery
        for a Peak another computer is holding, which reads as "still mine"
        when the daemon's own log says it gave way.
        """
        if not self.status.get("connected"):
            return
        if self.device and self.device.is_connected:
            return
        self.status["connected"] = False
        self.status["heater_temp_c"] = None
        self.status["heater_temp_f"] = None
        if self.status.get("handed_off"):
            self.status["operating_state"] = "Handed off"
        elif self.status.get("resting"):
            self.status["operating_state"] = "Resting"
        else:
            self.status["operating_state"] = "Disconnected"
        self.status["operating_state_id"] = -1

    def _require_device(self) -> PuffcoBLE:
        if not self.device or not self.device.is_connected:
            raise RuntimeError("Not connected")
        return self.device

    def _start_poll(self) -> None:
        self._stop_poll()

        # The loop polls the link it was started for, and stops once that link
        # is replaced or let go. It sleeps between polls, and a reconnect clears
        # self.device meanwhile; reaching for it blind crashed on None, and the
        # crash was then scored as a lost link — a strike for a link that was
        # still being set up.
        dev = self.device

        async def _loop():
            last_full = last_counters = time.monotonic()
            was_watching = False
            while dev is not None and self.device is dev and dev.is_connected:
                try:
                    await self._poll_wait(
                        poll_delay(self.status.get("operating_state_id"), self._watching(), self.poll_interval)
                    )
                    if self.device is not dev:
                        return
                    prev_state = self.status.get("operating_state_id")
                    prev_battery = self.status.get("battery")
                    watching = self._watching()
                    now = time.monotonic()
                    kind = snapshot_kind(
                        watching, was_watching, prev_state in CYCLE_STATES, now - last_full, now - last_counters
                    )
                    if kind is not None:
                        last_counters = now
                        if kind == "full":
                            last_full = now
                        snap = await dev.snapshot(include_profiles=kind == "full")
                        if kind != "full":
                            # Keep the profiles already shown; this read skipped them.
                            snap.pop("profiles", None)
                        self._apply_snapshot(snap)
                        # Catches an odometer bump that lands only when a cycle ends.
                        await self._refresh_clean(self.status.get("total_dabs"), notify=True)
                    else:
                        snap = await dev.poll_fast()
                        self._stamp_local(snap)
                        self.status.update(snap)
                    self.heat_trace.update(
                        prev_state,
                        self.status.get("operating_state_id"),
                        self.status.get("heater_temp_f"),
                        time.monotonic(),
                        self._cycle_meta().get("temp_f"),
                    )
                    self.status["heat_trace"] = self.heat_trace.as_status()
                    await self._broadcast_event("status", self.status)
                    new_state = self.status.get("operating_state_id")
                    if prev_state not in CYCLE_STATES and new_state in CYCLE_STATES:
                        # The charge before the heater drew anything, for battery per dab.
                        self._battery_at_start = prev_battery
                    if cycle_just_ended(prev_state, new_state):
                        # The odometer and counters move as a session ends; read them next poll.
                        last_counters = float("-inf")
                    if self.battery_saver:
                        if new_state in CYCLE_STATES:
                            self._cancel_saver_sleep()
                        elif cycle_just_ended(prev_state, new_state):
                            self._schedule_saver_sleep()
                    if prev_state != new_state and new_state == int(OperatingState.HEAT_CYCLE_ACTIVE):
                        # Taken once: a dab started from the fade of the last one
                        # has no clean start of its own, and must not borrow that one's.
                        battery_start, self._battery_at_start = self._battery_at_start, None
                        self._cycle_ts = history.record_cycle(
                            **self._cycle_meta(), battery_start=battery_start
                        )["ts"]
                        self.status["telemetry"] = history.get_stats()
                        await self._count_session()
                        self._spawn(self._sync_usage_safe(delay=5.0))
                        await self._notify_ready()
                        self._maybe_start_ramp()
                    await self._check_low_battery()
                    await self._track_session_end(prev_state, new_state)
                    was_watching = watching
                    await self._maybe_idle_sleep(new_state, watching)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    if self.device is not dev:
                        # Not this loop's link any more; whoever swapped it
                        # owns what happens next.
                        return
                    log.warning("poll failed: %s", exc)
                    if not dev.is_connected:
                        self._on_ble_drop()
                        return

        self._poll_task = spawn(_loop())

    def _stop_poll(self) -> None:
        if self._poll_task:
            self._poll_task.cancel()
            self._poll_task = None

    def _watching(self) -> bool:
        return time.monotonic() - self._last_watch < WATCH_WINDOW_S

    async def _poll_wait(self, delay: float) -> None:
        """Wait for the next poll, cut short when the panel opens or a command arrives."""
        try:
            await asyncio.wait_for(self._poll_wake.wait(), timeout=delay)
        except asyncio.TimeoutError:
            pass
        finally:
            self._poll_wake.clear()

    async def _maybe_idle_sleep(self, state_id: Any, watching: bool) -> None:
        """Battery saver: sleep a Peak nobody has used for IDLE_SLEEP_S."""
        if state_id != int(OperatingState.IDLE) or not self.battery_saver or watching:
            self._idle_since = None
            return
        now = time.monotonic()
        if self._idle_since is None:
            self._idle_since = now
            return
        if idle_sleep_due(self._idle_since, now, self._last_user_cmd, watching):
            self._idle_since = None
            self._schedule_saver_sleep()

    def _cancel_saver_sleep(self) -> None:
        task = self._saver_sleep_task
        self._saver_sleep_task = None
        if task and not task.done():
            task.cancel()

    def _schedule_saver_sleep(self) -> None:
        if self._saver_sleep_task and not self._saver_sleep_task.done():
            return
        self._saver_sleep_task = self._spawn(self._run_saver_sleep())

    async def _run_saver_sleep(self) -> None:
        try:
            await asyncio.sleep(BATTERY_SAVER_SLEEP_S)
            async with self._cmd_lock:
                if not self.battery_saver:
                    return
                # Someone is using the Peak from the panel or CLI; don't sleep it under them.
                if time.monotonic() - self._last_user_cmd < BATTERY_SAVER_SLEEP_S or self._watching():
                    return
                dev = self.device
                if not dev or not dev.is_connected:
                    return
                # A connect still finishing (it reads profiles after the link
                # is up) would end the rest it never saw begin.
                if self._connect_lock.locked():
                    return
                # The last poll can be seconds old, and a press of the Peak's
                # own button may have started a cycle since.
                state = int(await dev.get_operating_state())
                self.status["operating_state_id"] = state
                if state != int(OperatingState.IDLE):
                    return
                if self.lantern:
                    try:
                        await dev.stop_lantern()
                        self._set_lantern(False)
                    except Exception:
                        log.debug("battery saver: lantern off failed", exc_info=True)
                # Letting go is what quiets the Peak's radio; it ignores the
                # sleep command.
                await self._rest()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.warning("Battery saver sleep failed: %s", exc)

    async def _rest(self) -> None:
        """Battery saver: let go of the Peak so its radio can idle.

        The last reading stays on show, marked resting. Opening the panel or a
        command that needs the Peak reconnects; meanwhile a check-in every
        REST_CHECK_S refreshes the battery and syncs new dabs.
        """
        self._resting = True
        self._stop_poll()
        self._idle_since = None
        dev, self.device = self.device, None
        if dev:
            try:
                await dev.disconnect()
            except Exception:
                log.debug("rest: disconnect failed", exc_info=True)
        # Something that ran during the disconnect may have ended the rest,
        # such as a connect finishing. The link is gone either way, so the
        # flag, the status and the check-in loop must all say resting: with
        # the flag off and the status on, nothing ever woke the Peak again.
        self._resting = True
        self._stop_poll()
        self.status.update(
            {
                "connected": False,
                "resting": True,
                "last_seen": time.time(),
                "operating_state": "Resting",
                "operating_state_id": -1,
                "heater_temp_c": None,
                "heater_temp_f": None,
            }
        )
        log.info("Battery saver: resting the Peak at %s%% battery", self.status.get("battery"))
        if not self._rest_task or self._rest_task.done():
            self._rest_task = spawn(self._rest_loop())
        await self._broadcast_event("status", self.status)

    def _end_rest(self) -> None:
        self._resting = False
        self.status["resting"] = False
        self.status["powered_off"] = False
        task = self._rest_task
        # A check-in in progress finishes on its own and sees the rest is over.
        if task and not task.done() and not self._checking_in and task is not asyncio.current_task():
            task.cancel()
            self._rest_task = None

    def _mark_attempt(self) -> None:
        """A fresh try at the link starts the clock that decides whether the
        next drop was the other computer taking it. connect() retries inside
        itself, and a try that fails outright never reaches _on_ble_drop, so
        timing from the call would read a short link as a long one.

        A drop before the link is usable lands a strike, which is what we
        want: losing it mid-handshake is the clearest sign of the other
        computer. Once it is usable the clock restarts, so an established
        link is judged on how long it actually lasted.
        """
        self._link_started = time.monotonic()

    def _seat_occupied(self) -> bool:
        """Handoff switched off, or no logind to ask, means this seat always
        counts as in use — the behaviour QuickPuff had before handoff."""
        if not self._handoff or not self._presence or not self._presence.available:
            return True
        return self._presence.active

    def _hold_allowed(self) -> bool:
        return should_hold_peak(
            self._handoff, self._seat_occupied(), time.monotonic() - self._last_user_cmd
        )

    async def _yield_peak(self) -> None:
        """Hand the Peak to the other computer: let go without forgetting it,
        so coming back to this one picks it up again. Unlike Disconnect this
        leaves auto_connect alone."""
        if self._yielded:
            return
        self._yielded = True
        # A Peak let go for another computer is no longer resting to save its
        # battery, whatever it was doing a moment ago. Leaving both set makes
        # the bar say "Resting to save battery" about a Peak someone else has.
        self._end_rest()
        self._cancel_saver_sleep()
        self._stop_poll()
        dev, self.device = self.device, None
        if dev:
            try:
                await dev.disconnect()
            except Exception:
                log.debug("handoff: disconnect failed", exc_info=True)
        self.status.update(
            {
                "connected": False,
                "handed_off": True,
                "last_seen": time.time(),
                "operating_state": "Handed off",
                "operating_state_id": -1,
                "heater_temp_c": None,
                "heater_temp_f": None,
            }
        )
        log.info("Handoff: let go of the Peak for another computer")
        await self._broadcast_event("status", self.status)

    async def _claim_peak(self, reason: str) -> dict:
        """Someone is using this computer: take the Peak back now, dropping
        the standoff that was letting the other machine keep it."""
        self._strikes = 0
        self._yielded = False
        self.status["handed_off"] = False
        if self.device and self.device.is_connected:
            return self.status
        if not self._want_connected:
            return self.status
        if self._reconnect_task and not self._reconnect_task.done():
            self._reconnect_task.cancel()
        self._reconnect_task = None
        log.info("Handoff: %s — claiming the Peak", reason)
        self._schedule_reconnect()
        return self.status

    def _on_seat_change(self, active: bool) -> None:
        """logind says the session locked, unlocked or was switched away."""
        if not self._handoff or not self._loop:
            return
        if active:
            self._spawn(self._claim_peak("back at this computer"))
        else:
            self._spawn(self._release_for_handoff())

    async def _release_for_handoff(self) -> None:
        if self._hold_allowed():
            return
        if self._reconnect_task and not self._reconnect_task.done():
            self._reconnect_task.cancel()
            self._reconnect_task = None
        await self._yield_peak()

    async def _set_handoff(self, enable: bool) -> dict:
        # Saved first: a settings file that won't take it changes nothing.
        cfg = load_config()
        cfg["handoff"] = bool(enable)
        save_config(cfg)
        self._handoff = bool(enable)
        self.status["handoff"] = self._handoff
        if enable:
            if not self._presence:
                self._presence = SeatPresence(on_change=self._on_seat_change)
                await self._presence.start()
            await self._release_for_handoff()
        else:
            if self._presence:
                await self._presence.stop()
                self._presence = None
            # Back to holding the Peak whatever the other computer is doing.
            await self._claim_peak("handoff switched off")
        await self._broadcast_event("status", self.status)
        return self.status

    def _rest_allowed(self) -> bool:
        return (
            self.battery_saver
            and bool(self.device and self.device.is_connected)
            and not self._watching()
            and self.status.get("operating_state_id") not in IN_USE_STATES
            and time.monotonic() - self._last_user_cmd >= BATTERY_SAVER_SLEEP_S
        )

    async def _rest_loop(self) -> None:
        while self._resting:
            await asyncio.sleep(REST_CHECK_S)
            if not self._resting:
                return
            self._checking_in = True
            try:
                await self._check_in()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("rest check-in failed")
            finally:
                self._checking_in = False

    async def _check_in(self) -> None:
        """Reconnect briefly while resting: fresh battery and synced dabs, then
        rest again unless someone is using the Peak."""
        if not self._hold_allowed():
            # Nobody is at this computer. A check-in would take the Peak off
            # whoever is using the other one, and resting hides the drop from
            # the strike count, so this is the only place that can say no.
            # A fresh battery reading isn't worth that; the next check-in can
            # have it once someone is back.
            log.info("Rest check-in skipped: the Peak belongs to another computer for now")
            return
        try:
            await self._connect(self._connect_name, self._connect_mac, profiles=False, sync=False)
        except Exception as exc:
            await self._drop_half_connected()
            log.info("Rest check-in: couldn't reach the Peak (%s); trying again later", exc)
            return
        await self._sync_usage_safe()
        async with self._cmd_lock:
            if self._rest_allowed():
                await self._rest()
            else:
                log.info(
                    "Rest check-in: staying connected (%s, panel open %s)",
                    self.status.get("operating_state"),
                    self._watching(),
                )
                self._end_rest()

    async def _drop_half_connected(self) -> None:
        """A connect that failed after the link came up leaves a device behind."""
        dev, self.device = self.device, None
        self._stop_poll()
        if dev:
            try:
                await dev.disconnect()
            except Exception:
                pass

    async def _wake(self) -> None:
        """Reconnect a resting Peak because someone wants it now."""
        if not self._resting:
            return
        log.info("Waking the Peak from rest")
        try:
            await self._connect(self._connect_name, self._connect_mac)
        except Exception:
            if self._resting:
                await self._drop_half_connected()
                # Fall back to the usual retries, so it comes back once it's in range.
                self._end_rest()
                self._on_ble_drop()
            raise
        if self.device and self.device.is_connected:
            self._end_rest()

    def _wake_soon(self) -> None:
        if self._wake_task and not self._wake_task.done():
            return
        self._wake_task = spawn(self._wake_quietly())

    async def _wake_quietly(self) -> None:
        try:
            await self._wake()
        except Exception as exc:
            log.warning("Couldn't wake the Peak: %s", exc)

    def _patch_profile(self, index: Any, **fields: Any) -> None:
        """Show an edit straight away; the profile re-read that follows confirms it."""
        if index is None:
            index = self.status.get("current_profile")
        for profile in self.status.get("profiles") or []:
            try:
                if int(profile.get("index")) == int(index):
                    profile.update(fields)
                    return
            except (TypeError, ValueError):
                continue

    def _refresh_profiles_soon(self) -> dict[str, Any]:
        """Re-read only the heat profiles, once a run of edits settles and off the
        command queue. Re-reading the whole Peak after every tap held the queue
        for seconds, and the panel's status checks timed out behind it."""
        self._profiles_dirty_at = time.monotonic()
        if not self._profile_refresh_task or self._profile_refresh_task.done():
            self._profile_refresh_task = spawn(self._refresh_profiles_when_settled())
        return self.status

    async def _refresh_profiles_when_settled(self) -> None:
        while True:
            wait = PROFILE_REFRESH_SETTLE_S - (time.monotonic() - self._profiles_dirty_at)
            if wait > 0:
                await asyncio.sleep(wait)
                continue
            dev = self.device
            if not dev or not dev.is_connected:
                return
            started = self._profiles_dirty_at
            try:
                profiles = [await dev.snapshot_profile(i) for i in range(PROFILE_COUNT)]
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.warning("Profile refresh failed: %s", exc)
                return
            if self._profiles_dirty_at != started:
                continue  # more edits landed mid-read; read again once they settle
            self.status["profiles"] = profiles
            self._remember_peak()
            await self._broadcast_event("status", self.status)
            return

    def _clean_fields(self, total: Any = None) -> dict[str, Any]:
        if total is None:
            total = self.status.get("total_dabs")
        remaining = clean_remaining(total, self.clean_at_total, self.clean_every)
        return {
            "clean_every": self.clean_every,
            "clean_remaining": remaining,
            "clean_due": remaining <= 0,
        }

    def _load_clean(self, serial: str | None) -> None:
        """This Peak's cleaning baseline; the interval is one preference for all."""
        cfg = load_config()
        self.clean_every = snap_clean_every(cfg.get("clean_every"))
        entry = (cfg.get("clean_by_serial") or {}).get(serial) if serial else None
        if entry is None and (serial is None or cfg.get("last_serial") in (None, "", serial)):
            # Saved before the countdown was kept per Peak: it belongs to the last one used.
            entry = {"at_total": cfg.get("clean_at_total"), "notified": cfg.get("clean_notified")}
        entry = entry or {}
        self.clean_at_total = entry.get("at_total")
        self.clean_notified = _as_bool(entry.get("notified"))
        self._clean_serial = serial

    def _save_clean(self, *, quiet: bool = True) -> None:
        """Save the cleaning countdown. Quietly by default, as it moves with
        every dab; a change someone asked for passes quiet=False, so a
        settings file that won't take it is an error they see."""
        cfg = load_config()
        cfg["clean_every"] = self.clean_every
        if self._clean_serial:
            by_serial = dict(cfg.get("clean_by_serial") or {})
            by_serial[self._clean_serial] = {"at_total": self.clean_at_total, "notified": self.clean_notified}
            cfg["clean_by_serial"] = by_serial
            # The single copy from before the countdown was per Peak is migrated by now.
            cfg.pop("clean_at_total", None)
            cfg.pop("clean_notified", None)
        else:
            cfg["clean_at_total"] = self.clean_at_total
            cfg["clean_notified"] = self.clean_notified
        if quiet:
            self._save_quietly(cfg)
        else:
            save_config(cfg)

    def _save_quietly(self, cfg: dict[str, Any]) -> bool:
        """Save settings the daemon keeps for itself as things happen (the
        Peak it last used, the cleaning countdown, which reminders went
        out). A config.json that was refused is left alone and logged, and
        the daemon carries on with what it has in memory rather than fail
        the connect or poll that got here. False when nothing was saved."""
        try:
            save_config(cfg)
        except RefusedFile as exc:
            log.warning("Settings not saved: %s", exc)
            return False
        return True

    def _baseline_clean(self, total: Any) -> None:
        if self.clean_at_total is not None:
            return
        try:
            n = int(total)
        except (TypeError, ValueError):
            return
        if n < 0:
            return
        self.clean_at_total = n
        self.clean_notified = False
        self._save_clean()

    async def _refresh_clean(self, total: Any, *, notify: bool = False) -> dict[str, Any]:
        self._baseline_clean(total)
        fields = self._clean_fields(total)
        self.status.update(fields)
        if fields["clean_remaining"] > 0 and self.clean_notified:
            self.clean_notified = False
            self._save_clean()
        if notify and fields["clean_due"] and not self.clean_notified:
            self.clean_notified = True
            self._save_clean()
            await self._notify_clean()
        await self._broadcast_event("status", self.status)
        return fields

    def _desktop_notify(self, title: str, body: str, urgency: str = "normal") -> None:
        # The Peak's name and its profile names end up in these, and the
        # notification server reads both as markup: plain and short only.
        title = notify_text(title, NOTIFY_TITLE_MAX)
        body = notify_text(body, NOTIFY_BODY_MAX)
        if urgency not in NOTIFY_URGENCIES:
            urgency = "normal"
        log.info("Notification: %s — %s", title, body)
        try:
            subprocess.Popen(
                # `--` so a title that starts with "-" is text, not an option.
                [NOTIFY_SEND, "-a", "QuickPuff", "-u", urgency, "--", title, body],
                start_new_session=True,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except OSError:
            pass

    def _peak_name(self) -> str:
        return str(self.status.get("device_name") or FAMILY_NAMES[self._family()])

    def _family(self) -> str:
        """"peak" or "proxy": the connected device, else the last one seen."""
        dev = self.device
        if dev is not None and getattr(dev, "family", None):
            return dev.family
        return "proxy" if self.status.get("family") == "proxy" else "peak"

    def _kind(self) -> str:
        """What to call the device in a sentence: "Peak" or "Proxy"."""
        return "Proxy" if self._family() == "proxy" else "Peak"

    def _switch_device_settings(self, serial: str) -> None:
        cfg = load_config()
        swapped = swap_device_settings(cfg, str(cfg.get("last_serial") or ""), serial)
        if swapped is not cfg:
            self._save_quietly(swapped)
            log.info("Using %s's own ramps, lantern light and Surprise memory", serial)

    def _refresh_device_fields(self) -> None:
        """Status that depends on which device is connected."""
        cfg = load_config()
        current = str(self.status.get("serial") or "")
        known = cfg.get("devices") if isinstance(cfg.get("devices"), list) else []
        self.status["devices"] = [
            {**d, "current": bool(current) and d.get("serial") == current} for d in known if isinstance(d, dict)
        ]
        self.status["saved_lights"] = saved_lights.listing(self._family())
        self.status.update(self._ramp_fields())

    async def _forget_device(self, serial: str, mac: str) -> dict[str, Any]:
        """Drop a device from the switcher, with the settings it kept."""
        serial, mac = serial.strip(), mac.strip().lower()
        if not serial and not mac:
            raise ValueError("Say which device to forget")
        current = str(self.status.get("serial") or "")
        if self.device and self.device.is_connected and serial and serial == current:
            raise ValueError("That's the connected device; switch to another one first")
        cfg = load_config()
        devices = cfg.get("devices") if isinstance(cfg.get("devices"), list) else []
        gone = [
            d for d in devices
            if isinstance(d, dict)
            and ((serial and d.get("serial") == serial) or (mac and str(d.get("mac") or "").lower() == mac))
        ]
        if not gone:
            raise ValueError("QuickPuff doesn't know that device")
        cfg["devices"] = [d for d in devices if d not in gone]
        stash = cfg.get("device_settings") if isinstance(cfg.get("device_settings"), dict) else {}
        cfg["device_settings"] = {k: v for k, v in stash.items() if k not in {d.get("serial") for d in gone}}
        save_config(cfg)
        self._refresh_device_fields()
        await self._broadcast_event("status", self.status)
        return {"devices": self.status["devices"]}

    async def _notify_clean(self) -> None:
        title = f"{self._peak_name()} needs a clean"
        body = "Swab the chamber, then mark it cleaned in the panel."
        await self._broadcast_event("notify", {"title": title, "body": body})
        self._desktop_notify(title, body)

    async def _notify_ready(self, name: str | None = None, temp_f: Any = None) -> None:
        """A demo passes its own Peak and target; a real cycle reads them here."""
        title = f"{name or self._peak_name()} is ready"
        body = "At temperature. Your session has started."
        toast = title
        if temp_f is None:
            temp_f = self._cycle_meta().get("temp_f")
        if temp_f is not None:
            cfg = load_config()
            temp = (
                f"{round((float(temp_f) - 32) * 5 / 9)}°C"
                if str(cfg.get("units") or "F").upper() == "C"
                else f"{round(float(temp_f))}°F"
            )
            body = f"At {temp}. Your session has started."
            toast = f"{title} · {temp}"
        self.desk.ready(toast, desk.profile_color(self._status_out()))
        await self._broadcast_event("notify", {"title": title, "body": body})
        if load_config().get("notify_ready", True):
            self._desktop_notify(title, body)

    async def _track_session_end(self, prev_state: Any, new_state: Any) -> None:
        """Q-tip reminder and the battery left once a session that reached
        temperature is over.

        An aborted preheat never got the chamber dirty, so it doesn't count.
        """
        if new_state == int(OperatingState.HEAT_CYCLE_ACTIVE):
            self._session_reached_temp = True
            return
        if prev_state in CYCLE_STATES and new_state not in CYCLE_STATES:
            reached, self._session_reached_temp = self._session_reached_temp, False
            cycle_ts, self._cycle_ts = self._cycle_ts, None
            # An aborted preheat's start charge isn't the next session's.
            self._battery_at_start = None
            if reached:
                if cycle_ts is not None:
                    # This poll just read the battery, after the heater let go.
                    history.record_battery(cycle_ts, self.status.get("battery"))
                self._spawn(self._notify_qtip())
                if self.surprise_light:
                    self._spawn(self._surprise_next())

    async def _notify_qtip(self) -> None:
        await asyncio.sleep(QTIP_REMINDER_DELAY_S)
        title = "Q-tip time"
        body = f"Swab the {self._peak_name()} chamber while it's still warm."
        await self._broadcast_event("notify", {"title": title, "body": body})
        if self.qtip_reminder:
            self._desktop_notify(title, body)

    async def _surprise_next(self) -> None:
        """Surprise me: give the profile just used a new light for next time.

        A light Surprise didn't put there (one you made, or an exclusive mood
        from the app) is saved to My lights first, so it's never lost.
        """
        await asyncio.sleep(SURPRISE_DELAY_S)
        try:
            async with self._cmd_lock:
                dev = self.device
                if not self.surprise_light or not dev or not dev.is_connected:
                    return
                index = int(await dev.get_current_profile())
                if not 0 <= index < PROFILE_COUNT:
                    return  # custom temperatures: no profile to carry a light
                if await dev.get_led_api() == 2:
                    return  # firmware this old takes one colour, never a cycle or a saved light
                cfg = load_config()
                ours = cfg.get("surprise_last") or {}
                raw = await dev.get_profile_colour_raw(index)
                family = getattr(dev, "family", None) or "peak"
                ident = saved_lights.light_id(raw)
                known = {x["id"] for x in saved_lights.listing()}
                if ident != ours.get(str(index)) and ident not in known:
                    name = f"{self._profile_name(index)} before Surprise"
                    try:
                        saved_lights.save(name, raw, family)
                        log.info("Surprise: saved %s's light as %r", self._profile_name(index), name)
                    except ValueError as exc:
                        log.warning("Surprise: left the light alone, it couldn't be saved first: %s", exc)
                        return
                # Firmware revisions are the Peak's; every Proxy takes Dynamic
                # Inhale, and its Lava Lamp and Confetti aren't built yet.
                api = await dev.get_api_version() if family == "peak" else 0
                inhale_ok = family == "proxy" or api >= PuffcoUtils.revision_string_to_number("AG")
                look = surprise_pick(
                    self._surprise_rng,
                    advanced=family == "peak" and api >= PuffcoUtils.revision_string_to_number("AF"),
                    # Never "change" to the light it's already wearing.
                    saved_ids=[x["id"] for x in saved_lights.listing(family) if x["id"] != ident],
                    last=cfg.get("surprise_key"),
                )
                if "saved" in look:
                    new_raw = saved_lights.get_raw(look["saved"], family)
                    await dev.set_profile_light_raw(index, new_raw)
                    new_id = look["saved"]
                    shown = saved_lights.describe(new_raw)
                    self._patch_profile(
                        index,
                        light_id=new_id,
                        color=(shown["colors"] or [None])[0],
                        cycle=None if shown["style"] == "solid" else {"style": shown["style"], "colors": shown["colors"], "tempo": 0.5, "inhale": False},
                    )
                else:
                    # A light that followed your inhale keeps doing so (the Peak drops it before AG).
                    inhale = saved_lights.reacts_to_inhale(raw) and inhale_ok
                    await dev.set_profile_cycle(index, look["style"], look["colors"], look["tempo"], inhale=inhale)
                    new_id = saved_lights.light_id(await dev.get_profile_colour_raw(index))
                    self._patch_profile(
                        index,
                        color=look["colors"][0],
                        light_id=None,
                        cycle={"style": look["style"], "colors": look["colors"], "tempo": look["tempo"], "inhale": inhale},
                    )
                cfg = load_config()
                cfg["surprise_last"] = {**(cfg.get("surprise_last") or {}), str(index): new_id}
                cfg["surprise_key"] = look["key"]
                self._save_quietly(cfg)
                self.status["saved_lights"] = saved_lights.listing(family)
                log.info("Surprise: %s gets %s next", self._profile_name(index), look["key"])
            await self._broadcast_event("status", self.status)
        except Exception as exc:
            # A link that drops mid-way, or a light that won't decode: try again next session.
            log.warning("Surprise: couldn't change the light: %s", exc)

    async def _set_surprise(self, enable: bool) -> dict[str, Any]:
        # Saved first: a settings file that won't take it changes nothing.
        cfg = load_config()
        cfg["surprise_light"] = bool(enable)
        save_config(cfg)
        self.surprise_light = bool(enable)
        self.status["surprise_light"] = self.surprise_light
        await self._broadcast_event("status", self.status)
        return {"surprise_light": self.surprise_light}

    # ---------------------------------------------------------- heat ramps

    def _ramp_fields(self) -> dict[str, Any]:
        cfg = load_config()
        stored = cfg.get("ramps") if isinstance(cfg.get("ramps"), dict) else {}
        shown = {}
        lengths = {p.get("index"): p.get("time") for p in self.status.get("profiles") or [] if isinstance(p, dict)}
        for key, choice in stored.items():
            described = ramps.describe(choice, lengths.get(int(key)) if str(key).isdigit() else None)
            if described and str(key).isdigit() and 0 <= int(key) < PROFILE_COUNT:
                shown[str(key)] = described
        method = cfg.get("ramp_method") if cfg.get("ramp_method") in ramps.METHODS else "boost"
        return {"ramps": shown, "ramp_method": method, "ramp_probed": bool(cfg.get("ramp_probed")),
                "ramp_running": self._ramp_running}

    async def _set_ramp(self, args: dict[str, Any]) -> dict[str, Any]:
        """Flavour first on (or off) for a profile."""
        index = _validate_index(args)
        cfg = load_config()
        stored = dict(cfg.get("ramps") or {}) if isinstance(cfg.get("ramps"), dict) else {}
        if _as_bool(args.get("on")):
            stored[str(index)] = "flavor"
        else:
            stored.pop(str(index), None)
        cfg["ramps"] = stored
        save_config(cfg)
        self.status.update(self._ramp_fields())
        await self._broadcast_event("status", self.status)
        return {**self._ramp_fields(), "profiles": self.status.get("profiles") or []}

    def _cancel_ramp(self) -> None:
        task, self._ramp_task = self._ramp_task, None
        if task and not task.done():
            task.cancel()

    def _maybe_start_ramp(self) -> None:
        """At Ready: play the current profile's ramp, if it has one."""
        self._cancel_ramp()
        index = self.status.get("current_profile")
        cfg = load_config()
        stored = cfg.get("ramps") if isinstance(cfg.get("ramps"), dict) else {}
        profile = next((p for p in self.status.get("profiles") or [] if p.get("index") == index), None)
        steps = ramps.steps_for(stored.get(str(index)), (profile or {}).get("time")) if isinstance(index, int) else None
        if not steps or not profile or not profile.get("temp_f"):
            return
        method = cfg.get("ramp_method") if cfg.get("ramp_method") in ramps.METHODS else "boost"
        actions = ramps.plan(steps, float(profile["temp_f"]), method, profile.get("time"))
        if actions:
            self._ramp_task = spawn(self._run_ramp(index, profile, method, actions))

    async def _run_ramp(self, index: int, profile: dict[str, Any], method: str, actions: list[dict[str, Any]]) -> None:
        dev = self.device
        started = time.monotonic()
        label = (ramps.describe((load_config().get("ramps") or {}).get(str(index))) or {}).get("label", "Ramp")
        try:
            for step, action in enumerate(actions):
                await asyncio.sleep(max(0.0, started + action["at"] - time.monotonic()))
                if self.device is not dev or not dev or not dev.is_connected:
                    return
                if self.status.get("operating_state_id") != int(OperatingState.HEAT_CYCLE_ACTIVE):
                    return
                async with self._cmd_lock:
                    if method == "live":
                        await dev.set_live_target_f(action["target_f"])
                    else:
                        await dev.live_boost(action["boost_f"], action["boost_s"])
                self._ramp_running = {"label": label, "step": step + 1, "steps": len(actions), "target_f": action["target_f"]}
                self.status.update(self._ramp_fields())
                await self._broadcast_event("status", self.status)
                log.info("Ramp %s: step %d/%d, %s°F (%s)", label, step + 1, len(actions), action["target_f"], method)
            # Let the last step play out, then put things back once the session
            # is over (not on a timer: the next session may be another profile's).
            for _ in range(int((float(profile.get("time") or 60) + 60) * 2)):
                if self.status.get("operating_state_id") != int(OperatingState.HEAT_CYCLE_ACTIVE):
                    break
                await asyncio.sleep(0.5)
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            log.warning("Ramp stopped: %s", exc)
        finally:
            self._ramp_running = None
            self.status.update(self._ramp_fields())
            # The running cycle's settings back to the profile's, for whatever comes next.
            if dev and dev.is_connected and self.device is dev:
                try:
                    async with self._cmd_lock:
                        if method == "live":
                            await dev.set_live_target_f(float(profile["temp_f"]))
                        elif profile.get("boost_temp_f") is not None and profile.get("boost_time") is not None:
                            await dev.set_live_boost(float(profile["boost_temp_f"]), float(profile["boost_time"]))
                except Exception as exc:
                    log.debug("Ramp: couldn't put the cycle's settings back: %s", exc)

    async def _ramp_probe(self, args: dict[str, Any]) -> dict[str, Any]:
        """One short test cycle to learn whether this Peak takes a new target
        mid-session ("live") or only Boost. Only with confirm, from idle; the
        cycle is always stopped at the end."""
        if not _as_bool(args.get("confirm")):
            raise ValueError("This heats the Peak for about a minute. Run it with --yes when you're next to it.")
        dev = self._require_device()
        if self.status.get("operating_state_id") in CYCLE_STATES:
            raise ValueError("Wait for the current session to finish first")
        self._cancel_ramp()
        report: dict[str, Any] = {}
        try:
            async with self._cmd_lock:
                await dev.start_heat_cycle()
            deadline = time.monotonic() + 120
            while self.status.get("operating_state_id") != int(OperatingState.HEAT_CYCLE_ACTIVE):
                if time.monotonic() > deadline:
                    raise RuntimeError("The Peak didn't reach temperature within two minutes")
                await asyncio.sleep(0.5)
            await asyncio.sleep(3)
            before = self.status.get("heater_temp_f")
            async with self._cmd_lock:
                base = await dev.get_live_target_f()
                await dev.set_live_target_f(base + 25)
                readback = await dev.get_live_target_f()
            temps = []
            for _ in range(14):
                await asyncio.sleep(1)
                temp = self.status.get("heater_temp_f")
                if isinstance(temp, (int, float)):
                    temps.append(float(temp))
            if not temps or not isinstance(before, (int, float)):
                raise RuntimeError("No heater temperature came in during the test, so it couldn't tell; try again")
            rise = max(temps[-5:]) - float(before)
            report = {"base_f": round(base, 1), "before_f": round(float(before), 1), "asked_f": round(base + 25, 1), "readback_f": round(readback, 1),
                      "heater_rise_f": round(rise, 1), "temps": [round(t) for t in temps]}
            # It settles near the new target, well past the old one (the
            # heater can still be climbing to the old one when we write).
            live = abs(readback - (base + 25)) < 2 and max(temps[-5:]) >= base + 15
            report["method"] = "live" if live else "boost"
        finally:
            try:
                async with self._cmd_lock:
                    await dev.stop_heat_cycle()
                    if "base_f" in report:
                        await dev.set_live_target_f(report["base_f"])
            except Exception as exc:
                log.warning("Ramp probe: couldn't stop the test cycle cleanly: %s", exc)
        cfg = load_config()
        cfg["ramp_method"] = report["method"]
        cfg["ramp_probed"] = True
        save_config(cfg)
        self.status.update(self._ramp_fields())
        await self._broadcast_event("status", self.status)
        log.info("Ramp probe: %s", report)
        return report

    # ---------------------------------------------------------- theme and music lights

    def _ambient_fields(self) -> dict[str, Any]:
        return {"theme_light": self.theme_light, "music_light": self.music_light, "visualizer": self.visualizer, "ambient": self._ambient}

    async def _set_ambient(self, key: str, enable: bool) -> dict[str, Any]:
        """Turn the theme or music light on or off. The lantern follows within
        a poll; with both off it gets back the light it had before."""
        cfg = load_config()
        cfg[key] = bool(enable)
        save_config(cfg)
        setattr(self, key, bool(enable))
        self._poll_ambient_now = True
        self.status.update(self._ambient_fields())
        await self._broadcast_event("status", self.status)
        return self._ambient_fields()

    async def _music_palette(self) -> tuple[list[str] | None, str]:
        """The playing track's art palette and name, or (None, "")."""
        now = time.monotonic()
        if self._session_bus is None:
            if now < self._bus_retry_at:
                return None, ""
            try:
                from dbus_fast import BusType

                self._session_bus = await bluez.open_bus(BusType.SESSION)
            except Exception as exc:
                self._bus_retry_at = now + AMBIENT_BUS_RETRY_S
                log.debug("Music light: no session bus: %s", exc)
                return None, ""
        try:
            playing = await asyncio.wait_for(ambient.now_playing(self._session_bus), 5.0)
        except Exception as exc:
            log.debug("Music light: couldn't ask the media players: %s", exc)
            bluez.close_bus(self._session_bus)
            self._session_bus = None
            return None, ""
        if not playing or not playing["art"]:
            return None, ""
        url = playing["art"]
        if url != self._art_seen[0]:
            image = await asyncio.to_thread(ambient.fetch_art, url)
            thumb = (
                await asyncio.to_thread(ambient.thumbnail, image)
                if image and ambient.image_format(image) is not None
                else None
            )
            self._art_seen = (url, ambient.art_palette(thumb) if thumb else None)
        return self._art_seen[1], playing["track"]

    async def _ambient_loop(self) -> None:
        """Keep the lantern on the music's colours while something plays (music
        light), else on the theme's (theme light)."""
        while True:
            try:
                await self._ambient_step()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.warning("Theme/music light: %s", exc)
            for _ in range(int(AMBIENT_POLL_S * 10)):
                if self._poll_ambient_now:
                    break
                await asyncio.sleep(0.1)
            self._poll_ambient_now = False

    async def _listen(self) -> None:
        """Feed the desktop's audio to the beat tracker while the visualiser is
        on: 8 kHz mono from the output's monitor, analysed as it comes and
        never kept."""
        while self.visualizer:
            try:
                proc = await asyncio.create_subprocess_exec(
                    PW_RECORD, "--raw", "-P", "{ stream.capture.sink = true }", "--rate", str(beat.RATE),
                    "--channels", "1", "--format", "s16", "-",
                    stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.DEVNULL, start_new_session=True,
                )
            except OSError as exc:
                log.warning("Visualiser: can't listen with %s: %s", PW_RECORD, exc)
                await asyncio.sleep(VISUALIZER_RETRY_S)
                continue
            try:
                while self.visualizer:
                    chunk = await proc.stdout.read(1600)
                    if not chunk:
                        break
                    self._beats.feed(chunk)
            finally:
                await reap(proc)
            if self.visualizer:
                await asyncio.sleep(VISUALIZER_RETRY_S)
        self._beats = beat.BeatTracker()

    def _keep_listening(self) -> None:
        running = self._listen_task is not None and not self._listen_task.done()
        if self.visualizer and not running:
            self._listen_task = spawn(self._listen())

    async def _ambient_step(self) -> None:
        self._keep_listening()
        source, colors, track = None, None, ""
        style, tempo, bpm = "fade", 0.3, None
        if self.music_light or self.visualizer:
            colors, track = await self._music_palette()
            source = "music" if colors else None
        if not colors and self.theme_light:
            colors = await asyncio.to_thread(ambient.theme_palette)
            source = "theme" if colors else None
        if track != self._tempo_track:
            self._tempo_track = track
            self._tempo_lock.reset()
        heard = self._beats.tempo(self._tempo_lock.bpm) if self.visualizer else None
        locked = self._tempo_lock.update(heard[0] if heard else None)
        if heard and locked:
            bpm = locked
            style, tempo = beat.dance(bpm)
            colors = colors or await asyncio.to_thread(ambient.theme_palette) or VISUALIZER_COLORS
            if len(colors) == 1:
                colors = colors + [ambient.led_color(c) for c in VISUALIZER_COLORS[1:2]]
            source = "visualizer"
        shown = {"source": source, "colors": colors, "track": track} if colors else None
        if shown and bpm:
            shown["bpm"] = round(bpm)
        if shown != self._ambient:
            self._ambient = shown
            self.status.update(self._ambient_fields())
            await self._broadcast_event("status", self.status)
        dev = self.device
        if not dev or not dev.is_connected or self._resting or self._yielded:
            self._ambient_applied, self._ambient_link = AMBIENT_UNSETTLED, None
            return
        if dev is not self._ambient_link:
            self._ambient_applied, self._ambient_link = AMBIENT_UNSETTLED, dev
        # The tempo moves in steps of 4 BPM, so a wobbling estimate doesn't
        # rewrite the lantern every few seconds.
        wanted = (style, str(round((bpm or 0) / 4) * 4), *colors) if colors else None
        if wanted == self._ambient_applied:
            return
        async with self._cmd_lock:
            self._expire_lantern()
            if wanted:
                cfg = load_config()
                if not cfg.get("lantern_before"):
                    # The light the lantern had, so turning these off gives it back.
                    try:
                        cfg["lantern_before"] = (await dev.get_lantern_light_raw()).hex()
                        self._save_quietly(cfg)
                    except Exception as exc:
                        log.debug("Theme/music light: couldn't keep the lantern's own light: %s", exc)
                dancing = source == "visualizer"
                await dev.set_lantern_light(list(colors), style=style, tempo=tempo, show=self.lantern or dancing)
                if dancing:
                    self._set_lantern(True)
                log.info("Lantern now follows the %s: %s%s", source, ", ".join(colors), f" ({style} at {bpm:g} BPM)" if bpm else "")
            else:
                cfg = load_config()
                before = cfg.pop("lantern_before", None)
                if before:
                    await dev.set_lantern_light_raw(bytes.fromhex(before), show=self.lantern)
                    self._save_quietly(cfg)
                    log.info("Lantern has its own light back")
        self._ambient_applied = wanted

    async def _set_desk(self, target: str, enable: bool) -> dict[str, Any]:
        self.desk.set(target, enable)
        cfg = load_config()
        cfg["desk"] = self.desk.settings()
        save_config(cfg)
        self.status.update(self.desk.fields())
        await self._broadcast_event("status", self.status)
        return self.desk.fields()

    async def _set_qtip_reminder(self, enable: bool) -> dict[str, Any]:
        cfg = load_config()
        cfg["qtip_reminder"] = bool(enable)
        save_config(cfg)
        self.qtip_reminder = bool(enable)
        self.status["qtip_reminder"] = self.qtip_reminder
        self.status["surprise_light"] = self.surprise_light
        self.status.update(self._ambient_fields())
        self.status.update(self._ramp_fields())
        self.status.update(self.desk.fields())
        self.status["daily_limit"] = self.daily_limit
        self.status["weekly_recap"] = self.weekly_recap
        await self._broadcast_event("status", self.status)
        return {"qtip_reminder": self.qtip_reminder}

    async def _check_daily_limit(self, today: Any = None) -> bool:
        """Notify once a day when today's dabs reach the limit the user set."""
        if self.daily_limit <= 0:
            return False
        try:
            count = int(today if today is not None else history.get_stats().get("today") or 0)
        except (TypeError, ValueError):
            return False
        date = datetime.now().strftime("%Y-%m-%d")
        cfg = load_config()
        if count < self.daily_limit or cfg.get("daily_limit_notified") == date:
            return False
        cfg["daily_limit_notified"] = date
        if not self._save_quietly(cfg):
            # Without a note that today's went out, every sync would send it again.
            return False
        title = f"{count} dab{'s' if count != 1 else ''} today"
        body = (
            f"That's your daily limit of {self.daily_limit}."
            if count == self.daily_limit
            else f"That's past your daily limit of {self.daily_limit}."
        )
        await self._broadcast_event("notify", {"title": title, "body": body})
        self._desktop_notify(title, body)
        return True

    async def _set_daily_limit(self, value: Any) -> dict[str, Any]:
        limit = clamp_daily_limit(value)
        cfg = load_config()
        cfg["daily_limit"] = limit
        save_config(cfg)
        self.daily_limit = limit
        self.status["daily_limit"] = self.daily_limit
        await self._broadcast_event("status", self.status)
        return {"daily_limit": self.daily_limit}

    async def _set_weekly_recap(self, enable: bool) -> dict[str, Any]:
        cfg = load_config()
        cfg["weekly_recap"] = bool(enable)
        save_config(cfg)
        self.weekly_recap = bool(enable)
        self.status["weekly_recap"] = self.weekly_recap
        await self._broadcast_event("status", self.status)
        return {"weekly_recap": self.weekly_recap}

    def _profile_name(self, index: int) -> str:
        if index < 0:
            return "custom temperatures"
        for profile in self.status.get("profiles") or []:
            try:
                if int(profile.get("index")) == index and profile.get("name"):
                    return str(profile["name"])
            except (TypeError, ValueError):
                continue
        return f"Profile {index + 1}"

    async def _maybe_send_recap(self, now: datetime | None = None) -> bool:
        if not self.weekly_recap:
            return False
        now = now or datetime.now()
        start = recap_week_start(now)
        key = start.strftime("%G-W%V")
        cfg = load_config()
        sent = cfg.get("weekly_recap_sent")
        if sent == key:
            return False
        cfg["weekly_recap_sent"] = key
        if not self._save_quietly(cfg):
            # Unrecorded, it would go out again every ten minutes.
            return False
        if not sent:
            # First run: wait for the next Sunday instead of a surprise recap now.
            return False
        summary = history.week_summary(start)
        if not summary["count"] and not summary["previous"]:
            return False
        this_week = start.date() == (now - timedelta(days=now.weekday())).date()
        title, body = recap_message(summary, self._profile_name, this_week)
        await self._broadcast_event("notify", {"title": title, "body": body})
        self._desktop_notify(title, body)
        return True

    async def _recap_loop(self) -> None:
        while True:
            try:
                await self._maybe_send_recap()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("weekly recap failed")
            await asyncio.sleep(600)

    def _recap_preview(self) -> dict[str, Any]:
        now = datetime.now()
        start = (now - timedelta(days=now.weekday())).replace(hour=0, minute=0, second=0, microsecond=0)
        summary = history.week_summary(start)
        title, body = recap_message(summary, self._profile_name, True)
        return {"title": title, "body": body, **summary}

    async def _check_low_battery(self) -> None:
        try:
            battery = int(self.status.get("battery"))
        except (TypeError, ValueError):
            return
        plugged = str(self.status.get("charge_source") or "Unplugged") != "Unplugged"
        if plugged or battery >= LOW_BATTERY_REARM:
            self._low_battery_warned = False
            return
        if battery > LOW_BATTERY_WARN or self._low_battery_warned:
            return
        self._low_battery_warned = True
        title = f"{self._peak_name()} battery low"
        body = f"{battery}% left. Charge it soon: near 5% it refuses to heat."
        await self._broadcast_event("notify", {"title": title, "body": body})
        if load_config().get("notify_low_battery", True):
            self._desktop_notify(title, body)

    async def _count_session(self) -> None:
        """Refresh the cleaning countdown from the Peak's own lifetime counter.

        Adding one locally double-counted whenever the Peak had already bumped
        its odometer for the session.
        """
        dev = self.device
        if not dev or not dev.is_connected:
            return
        try:
            total = await dev.get_total_dabs()
        except Exception:
            log.debug("session total read failed", exc_info=True)
            return
        self.status["total_dabs"] = total
        await self._refresh_clean(total, notify=True)

    async def _set_clean_every(self, dabs: Any) -> dict[str, Any]:
        previous, self.clean_every = self.clean_every, snap_clean_every(dabs)
        try:
            self._save_clean(quiet=False)
        except RefusedFile:
            self.clean_every = previous
            raise
        return await self._refresh_clean(self.status.get("total_dabs"))

    async def _mark_cleaned(self) -> dict[str, Any]:
        try:
            total = int(self.status.get("total_dabs") or 0)
        except (TypeError, ValueError):
            total = 0
        # Disconnected, the count reads 0, and a 0 baseline would make every
        # lifetime dab count as used on the next connect.
        if not (self.device and self.device.is_connected) or total <= 0:
            raise RuntimeError("Connect the Peak first so the countdown starts from its real dab count.")
        previous = (self.clean_at_total, self.clean_notified)
        self.clean_at_total = total
        self.clean_notified = False
        try:
            self._save_clean(quiet=False)
        except RefusedFile:
            self.clean_at_total, self.clean_notified = previous
            raise
        return await self._refresh_clean(total)

    async def _set_battery_saver(self, enable: bool) -> dict[str, Any]:
        # Saved first: a settings file that won't take it changes nothing.
        cfg = load_config()
        cfg["battery_saver"] = bool(enable)
        save_config(cfg)
        self.battery_saver = bool(enable)
        if not self.battery_saver:
            self._cancel_saver_sleep()
            if self._resting:
                self._wake_soon()
        self.status["battery_saver"] = self.battery_saver
        if self.battery_saver and self.device and self.device.is_connected and self.lantern:
            try:
                await self.device.stop_lantern()
                self._set_lantern(False)
            except Exception:
                log.debug("battery saver: lantern off failed", exc_info=True)
        await self._broadcast_event("status", self.status)
        return {"battery_saver": self.battery_saver}

    async def _start_demo(self, args: dict) -> dict[str, Any]:
        """Play a pretend heat cycle that every client sees as a real one.

        Nothing is sent to the Peak. The demo is laid over a copy of the
        status on its way out (the `status` answer and status broadcasts) and
        never written into self.status, so the poll loop and all it sets off
        (history, the Q-tip reminder, Surprise me, the daily limit, battery
        saver, the cleaning countdown) only ever see the real Peak.
        """
        if self.status.get("operating_state_id") in CYCLE_STATES:
            raise RuntimeError("The Peak is heating for real. Run the demo once it's done.")
        connected = bool(self.status.get("connected") and self.status.get("profiles"))
        stock = not connected and not self._known_peak
        if stock:
            # No Peak to borrow, or no profiles read yet: show a stock one.
            device = demo.stock_peak()
            battery, current = device["battery"], device["current_profile"]
        elif not connected:
            # Resting or handed over: play it on this Peak as last seen.
            device = {**demo.stock_peak(), **copy.deepcopy(self._known_peak), "connected": True}
            battery, current = device.get("battery"), device.get("current_profile")
        else:
            device = {"profiles": copy.deepcopy(self.status["profiles"])}
            battery, current = self.status.get("battery"), self.status.get("current_profile")
        if args.get("profile") is not None:
            index = _validate_index({"index": args["profile"]})
        elif isinstance(current, int) and 0 <= current < PROFILE_COUNT:
            index = current
        else:
            index = demo.STOCK_PROFILE
        profile = _profile_at(device["profiles"], index)
        if profile is None:
            profile = demo.stock_profile(index)
            device["profiles"].append(profile)
        try:
            target = float(profile.get("temp_f"))
        except (TypeError, ValueError):
            target = 0.0
        if not MIN_TEMP_F <= target <= MAX_TEMP_F:
            # A profile that failed to read comes back as 0°F; heat to the
            # stock temperature, and show it on the tile (this is a copy).
            target = float(demo.STOCK_PROFILES[index][1])
            profile.update(temp_f=int(target), temp_c=round(PuffcoUtils.f_to_c(target), 1))
        defaults = demo.DemoRun()
        run = demo.DemoRun(
            preheat_s=_seconds_arg(args, "preheat", defaults.preheat_s, MIN_DEMO_PREHEAT_S, MAX_DEMO_PREHEAT_S),
            session_s=_seconds_arg(args, "session", defaults.session_s, MIN_TIME_S, MAX_TIME_S),
            cooldown_s=_seconds_arg(args, "cooldown", defaults.cooldown_s, MIN_DEMO_COOLDOWN_S, MAX_DEMO_COOLDOWN_S),
            target_f=target,
        )
        try:
            battery = int(battery)
        except (TypeError, ValueError):
            battery = 0
        show = DemoShow(
            run=run,
            started=time.monotonic(),
            profile=index,
            name=str(profile.get("name") or f"Profile {index + 1}"),
            device=device,
            battery=battery if 1 <= battery <= 100 else demo.STOCK_BATTERY,
            badge=_as_bool(args.get("badge", True)),
            notify=_as_bool(args.get("notify", False)),
        )
        # Asking again while one plays starts over: another take.
        self._cancel_demo_task()
        self._demo = show
        self._demo_task = spawn(self._run_demo(show))
        log.info(
            "Demo: %s at %.0f°F, %.0fs preheat and %.0fs session; nothing is sent to the Peak",
            show.name,
            target,
            run.preheat_s,
            run.session_s,
        )
        return {
            "profile": index,
            "name": show.name,
            "temp_f": target,
            "preheat": run.preheat_s,
            "session": run.session_s,
            "cooldown": run.cooldown_s,
            "notify": show.notify,
            "badge": show.badge,
            "stock_peak": stock,
        }

    async def _run_demo(self, show: DemoShow) -> None:
        """Send the demo out a few times a second, then hand back to the Peak."""
        try:
            while self._demo is show:
                if self.status.get("operating_state_id") in CYCLE_STATES:
                    # The Peak's own button started a real cycle: that one wins.
                    log.info("Demo: the Peak started heating for real, so the demo stops")
                    break
                moment = demo.sample(show.run, time.monotonic() - show.started)
                if moment is None:
                    break
                await self._broadcast_event("status", self.status)
                if show.notify and not show.notified and moment["phase"] == "session":
                    show.notified = True
                    await self._notify_ready(self._demo_peak_name(show), show.run.target_f)
                await asyncio.sleep(DEMO_TICK_S)
        except Exception:
            log.exception("Demo failed")
        if self._demo is show:
            self._demo = None
            self._demo_task = None
            log.info("Demo over")
            await self._broadcast_event("status", self.status)

    async def _stop_demo(self) -> dict[str, Any]:
        show, self._demo = self._demo, None
        self._cancel_demo_task()
        if show is not None:
            log.info("Demo stopped")
            await self._broadcast_event("status", self.status)
        return {"stopped": show is not None}

    def _cancel_demo_task(self) -> None:
        task, self._demo_task = self._demo_task, None
        if task and not task.done() and task is not asyncio.current_task():
            task.cancel()

    def _demo_peak_name(self, show: DemoShow) -> str:
        return str(show.device.get("device_name") or self._peak_name())

    def _demo_status(self, show: DemoShow) -> dict[str, Any] | None:
        """A copy of the real status with the demo's moment laid over it;
        None once the demo has run its course."""
        elapsed = time.monotonic() - show.started
        moment = demo.sample(show.run, elapsed)
        if moment is None:
            return None
        shown = copy.deepcopy(self.status)
        shown.update(copy.deepcopy(show.device))
        profile = _profile_at(shown.get("profiles"), show.profile)
        if profile is not None:
            # At temperature a real cycle runs for the profile's own time, so
            # the tile and the countdown agree.
            profile["time"] = int(round(show.run.session_s))
        heater_c = round(PuffcoUtils.f_to_c(moment["heater_temp_f"]), 1)
        shown.update(
            {
                "connected": True,
                "resting": False,
                "handed_off": False,
                "powered_off": False,
                "operating_state": moment["operating_state"],
                "operating_state_id": moment["operating_state_id"],
                "heater_temp_c": heater_c,
                "heater_temp_f": PuffcoUtils.c_to_f(heater_c),
                "state_elapsed_s": moment["state_elapsed_s"],
                "state_total_s": moment["state_total_s"],
                "current_profile": show.profile,
                "battery": demo.battery_at(show.run, show.battery, elapsed),
                "heat_trace": demo.heat_trace(show.run, elapsed),
                "demo": {"active": True, "badge": show.badge, "phase": moment["phase"]},
            }
        )
        return shown

    def _status_out(self) -> dict[str, Any]:
        """The status clients are shown: the Peak's own, or a demo playing over it."""
        show = self._demo
        shown = self._demo_status(show) if show is not None else None
        return shown if shown is not None else self.status

    async def handle(self, cmd: str, args: dict) -> Any:
        args = args or {}
        if cmd in DEBUG_COMMANDS and not self.debug:
            # Before anything else, so a refused one doesn't wake the Peak either.
            raise PermissionError(
                f"{cmd} is a debug command: it only works when the daemon was started with --debug"
            )
        if cmd == "stop_heat" and self._demo is not None:
            # Stop pressed on a demo's pretend cycle ends the demo. The stop
            # still goes to a connected Peak in case its own button started a
            # real cycle the next poll hasn't seen; with no Peak, that's all.
            await self._stop_demo()
            if not (self.device and self.device.is_connected):
                return {"ok": True}
        if self._resting and cmd not in LOCAL_COMMANDS:
            await self._wake()
        if cmd == "ping":
            return {"version": __version__, "pid": os.getpid()}
        if cmd == "scan":
            timeout = _clamp(float(args.get("timeout", 6)), MIN_SCAN_S, MAX_SCAN_S)
            scanner = PuffcoBLE(
                device_name=args.get("device_name") or self._connect_name,
                device_mac=args.get("device_mac") or self._connect_mac,
                debug=self.debug,
            )
            devices = await scanner.scan(timeout=timeout)
            return {"devices": devices}
        if cmd == "connect":
            self._auto_reconnect = bool(args.get("auto_reconnect", True))
            # Pressing Connect is as deliberate as it gets: drop any handoff
            # standoff so this computer wins the Peak back.
            self._strikes = 0
            self._yielded = False
            self._last_user_cmd = time.monotonic()
            return await self._connect(args.get("device_name"), args.get("device_mac"))
        if cmd == "disconnect":
            return await self._disconnect(forget=True)
        if cmd == "devices":
            self._refresh_device_fields()
            return {"devices": self.status["devices"]}
        if cmd == "forget_device":
            return await self._forget_device(str(args.get("serial") or ""), str(args.get("mac") or ""))
        if cmd == "status":
            if args.get("watch"):
                # The panel is open: poll at full speed while it keeps asking.
                was_watching = self._watching()
                self._last_watch = time.monotonic()
                # Someone has the panel open here, which with the screen never
                # locking is the only sign left of which computer is in use.
                # Take it as this machine's claim, so the one being looked at
                # isn't the one that gives way.
                self._strikes = 0
                if not was_watching:
                    self._poll_wake.set()
                if self._resting:
                    self._wake_soon()
            self._expire_lantern()
            self._reconcile_connected()
            self.status["telemetry"] = history.get_stats()
            # The shell's own settings, read fresh (and bounded, and checked)
            # on every ask, so it never has to open config.json itself.
            return {**self._status_out(), "ui": ui_settings(load_config())}
        if cmd == "demo":
            return await self._start_demo(args)
        if cmd == "demo_stop":
            return await self._stop_demo()
        if cmd == "refresh":
            dev = self._require_device()
            snap = await dev.snapshot(include_profiles=True)
            self._apply_snapshot(snap)
            await self._broadcast_event("status", self.status)
            return self.status
        if cmd == "set_max_charge":
            # Puffco's Battery Preservation: stop charging at 80%, or charge to 100%.
            dev = self._require_device()
            await dev.set_max_charge(80.0 if _as_bool(args.get("preserve")) else 100.0)
            self.status["max_charge"] = await dev.get_max_charge()
            await self._broadcast_event("status", self.status)
            return {"max_charge": self.status["max_charge"]}
        if cmd == "sessions":
            return history.list_sessions(limit=int(args.get("limit", 50)), offset=int(args.get("offset", 0)))
        if cmd == "set_note":
            return history.set_note(args.get("key"), args.get("text", ""))
        if cmd == "set_daily_limit":
            return await self._set_daily_limit(args.get("limit"))
        if cmd == "set_weekly_recap":
            return await self._set_weekly_recap(_as_bool(args.get("enable")))
        if cmd == "recap":
            return self._recap_preview()
        if cmd == "set_qtip_reminder":
            return await self._set_qtip_reminder(_as_bool(args.get("enable")))
        if cmd == "set_surprise":
            return await self._set_surprise(_as_bool(args.get("enable")))
        if cmd == "set_desk":
            return await self._set_desk(str(args.get("target") or ""), _as_bool(args.get("enable")))
        if cmd == "wrapped":
            period = str(args.get("period") or "month")
            peak = self.status if self.status.get("profiles") else (self._known_peak or {})
            data = await asyncio.to_thread(history.wrapped, period, None, peak.get("profiles") or [])
            data["peak_name"] = notify_text(self._peak_name(), 40)
            if _as_bool(args.get("show")):
                # The overlay can't make folders, so the card's folder is made here.
                try:
                    wrapped_dir().mkdir(parents=True, exist_ok=True)
                except OSError as exc:
                    log.warning("Can't make %s for the Wrapped card: %s", wrapped_dir(), exc)
                await self._broadcast_event("wrapped", data)
            return data
        if cmd == "set_ramp":
            return await self._set_ramp(args)
        if cmd == "set_theme_light":
            return await self._set_ambient("theme_light", _as_bool(args.get("enable")))
        if cmd == "set_music_light":
            return await self._set_ambient("music_light", _as_bool(args.get("enable")))
        if cmd == "set_visualizer":
            return await self._set_ambient("visualizer", _as_bool(args.get("enable")))
        if cmd == "set_battery_saver":
            return await self._set_battery_saver(_as_bool(args.get("enable")))
        if cmd == "set_handoff":
            return await self._set_handoff(_as_bool(args.get("enable")))
        if cmd == "claim":
            self._last_user_cmd = time.monotonic()
            return await self._claim_peak("claimed by hand")
        if cmd == "set_clean_every":
            return await self._set_clean_every(args.get("dabs"))
        if cmd == "mark_cleaned":
            return await self._mark_cleaned()
        if cmd == "peek":
            path = str(args["path"])
            size = int(args.get("size") or 12)
            try:
                raw = await self._require_device().read_short(path, 0, size)
            except LoraxError as exc:
                return {"path": path, "ok": False, "status": exc.status, "error": str(exc)}
            except Exception as exc:
                return {"path": path, "ok": False, "error": str(exc)}
            return {
                "path": path,
                "ok": True,
                "hex": raw.hex(),
                "n": len(raw),
            }
        if cmd == "poke":
            path = str(args["path"])
            raw = bytes.fromhex(str(args["hex"]))
            await self._require_device().write_short(path, 0, 0, raw)
            return {"path": path, "ok": True, "n": len(raw)}
        if cmd == "stats":
            # One row per day is built, so the span is bounded by what history keeps.
            days = max(1, min(history.RETENTION_DAYS, int(args.get("days", 14))))
            stats = history.get_stats(days=days)
            stats["total_dabs"] = self.status.get("total_dabs", 0)
            stats["dabs_remaining"] = self.status.get("dabs_remaining", 0)
            stats["dabs_per_day"] = self.status.get("dabs_per_day", 0)
            return stats

        dev = self._require_device()
        self._last_user_cmd = time.monotonic()
        # Using QuickPuff here settles any tug of war in this machine's favour.
        self._strikes = 0
        self._poll_wake.set()

        if cmd in ("start_heat", "stop_heat", "boost_heat"):
            # Your hand on the heater: a ramp stops where it is.
            self._cancel_ramp()
        if cmd == "start_heat":
            self._cancel_saver_sleep()
            await dev.start_heat_cycle()
            # A real cycle is on its way: no demo may stand in front of it.
            await self._stop_demo()
            return {"ok": True}
        if cmd == "stop_heat":
            await dev.stop_heat_cycle()
            return {"ok": True}
        if cmd == "boost_heat":
            await dev.boost_heat_cycle()
            return {"ok": True}
        if cmd == "start_lantern":
            await dev.start_lantern()
            self._set_lantern(True)
            await self._broadcast_event("status", self.status)
            return {"lantern": True}
        if cmd == "stop_lantern":
            await dev.stop_lantern()
            self._set_lantern(False)
            await self._broadcast_event("status", self.status)
            return {"lantern": False}
        if cmd == "set_lantern_timeout":
            seconds = _clamp(float(args["seconds"]), MIN_LANTERN_S, MAX_LANTERN_S)
            await dev.set_lantern_timeout(seconds)
            self.status["lantern_timeout"] = seconds
            await self._broadcast_event("status", self.status)
            return {"lantern_timeout": seconds}
        if cmd == "set_brightness":
            if "level" in args and not any(k in args for k in ("base", "mid", "glass", "logo")):
                level = int(args["level"])
                args = {"base": level, "mid": level, "glass": level, "logo": level}
            self.brightness = {
                "base": int(args.get("base", self.brightness["base"])),
                "mid": int(args.get("mid", self.brightness["mid"])),
                "glass": int(args.get("glass", self.brightness["glass"])),
                "logo": int(args.get("logo", self.brightness["logo"])),
            }
            await dev.set_led_brightness(
                self.brightness["base"],
                self.brightness["mid"],
                self.brightness["glass"],
                self.brightness["logo"],
            )
            self.status["brightness"] = dict(self.brightness)
            await self._broadcast_event("status", self.status)
            return self.brightness
        if cmd == "set_profile":
            index = _validate_index(args)
            await dev.set_current_profile(index)
            self.status["current_profile"] = index
            await self._broadcast_event("status", self.status)
            return {"current_profile": index}
        if cmd == "step_profile":
            # Next or previous heat profile, wrapping; the bar's scroll wheel.
            # Left alone mid-session so a stray scroll can't change the heat.
            if self.status.get("operating_state_id") in CYCLE_STATES:
                raise ValueError("Can't switch profiles while the Peak is heating")
            count = len(self.status.get("profiles") or []) or PROFILE_COUNT
            try:
                current = int(self.status.get("current_profile"))
            except (TypeError, ValueError):
                current = 0
            step = 1 if int(args.get("delta", 1)) >= 0 else -1
            index = (current + step) % count
            await dev.set_current_profile(index)
            self.status["current_profile"] = index
            await self._broadcast_event("status", self.status)
            name = next(
                (p.get("name") for p in self.status.get("profiles") or [] if p.get("index") == index),
                f"Profile {index + 1}",
            )
            return {"current_profile": index, "name": name}
        if cmd == "set_profile_name":
            index = _validate_index(args)
            await dev.set_profile_name(index, str(args["name"]))
            self._patch_profile(index, name=str(args["name"]))
            return self._refresh_profiles_soon()
        if cmd == "set_profile_temp":
            index = _validate_index(args)
            if "celsius" in args:
                fahrenheit = PuffcoUtils.c_to_f(float(args["celsius"]))
            else:
                fahrenheit = float(args["fahrenheit"])
            fahrenheit = _clamp(fahrenheit, MIN_TEMP_F, MAX_TEMP_F)
            celsius = PuffcoUtils.f_to_c(fahrenheit)
            await dev.set_profile_temp_c(index, celsius)
            self._patch_profile(index, temp_c=round(celsius, 1), temp_f=PuffcoUtils.c_to_f(celsius))
            return self._refresh_profiles_soon()
        if cmd == "set_profile_time":
            index = _validate_index(args)
            seconds = _clamp(float(args["seconds"]), MIN_TIME_S, MAX_TIME_S)
            await dev.set_profile_time(index, seconds)
            self._patch_profile(index, time=int(round(seconds)))
            return self._refresh_profiles_soon()
        if cmd == "set_profile_vapor":
            index = _validate_index(args)
            if "name" in args:
                level = vapor_value(str(args["name"]))
            else:
                level = snap_vapor(float(args["level"]))
            await dev.set_profile_vapor(index, level)
            fields: dict[str, Any] = {"vapor_level": level}
            if "name" in args:
                fields["vapor"] = str(args["name"]).lower()
            self._patch_profile(index, **fields)
            return self._refresh_profiles_soon()
        if cmd == "set_profile_boost":
            index = _validate_index(args)
            if "temp_f" in args:
                boost_temp = _clamp(float(args["temp_f"]), MIN_BOOST_TEMP_F, MAX_BOOST_TEMP_F)
                await dev.set_profile_boost_temp_f(index, boost_temp)
                self._patch_profile(index, boost_temp_f=round(boost_temp, 1))
            if "seconds" in args:
                boost_time = _clamp(float(args["seconds"]), MIN_BOOST_TIME_S, MAX_BOOST_TIME_S)
                await dev.set_profile_boost_time(index, boost_time)
                self._patch_profile(index, boost_time=round(boost_time, 1))
            return self._refresh_profiles_soon()
        if cmd == "set_profile_color":
            index = args.get("index")
            if index is not None:
                index = _validate_index({"index": index})
            hex_color = str(args["hex"])
            await dev.set_profile_solid_color(index, hex_color)
            # The colour preview lights the lantern.
            self._set_lantern(True)
            self._patch_profile(index, color=("#" + hex_color.lstrip("#")).lower(), cycle=None, light_id=None)
            return self._refresh_profiles_soon()
        if cmd == "set_profile_cycle":
            index = args.get("index")
            if index is not None:
                index = _validate_index({"index": index})
            style = normalize_style(str(args.get("style") or "fade"))
            colors = [normalize_color(c) for c in (args.get("colors") or [])][:MAX_CYCLE_COLORS]
            if not colors:
                raise ValueError("A colour cycle needs at least one colour")
            tempo = _clamp(float(args.get("tempo", 0.5)), 0.1, 1.0)
            inhale = bool(args.get("inhale"))
            await dev.set_profile_cycle(index, style, colors, tempo, inhale=inhale)
            self._set_lantern(True)
            self._patch_profile(
                index,
                color=colors[0],
                light_id=None,
                cycle={"style": style, "colors": colors, "tempo": round(tempo, 2), "inhale": inhale},
            )
            return self._refresh_profiles_soon()
        if cmd == "save_light":
            # Copy a profile's light off the Peak, exactly, under a name.
            index = args.get("index")
            if index is not None:
                index = _validate_index({"index": index})
            raw = await dev.get_profile_colour_raw(index)
            entry = saved_lights.save(args.get("name"), raw, self._family())
            self.status["saved_lights"] = saved_lights.listing(self._family())
            self._patch_profile(index, light_id=entry["id"])
            await self._broadcast_event("status", self.status)
            return entry
        if cmd == "apply_saved_light":
            index = args.get("index")
            if index is not None:
                index = _validate_index({"index": index})
            ident = str(args.get("id") or "")
            raw = saved_lights.get_raw(ident, self._family())
            await dev.set_profile_light_raw(index, raw)
            self._set_lantern(True)
            look = saved_lights.describe(raw)
            self._patch_profile(
                index,
                light_id=ident,
                color=(look["colors"] or [None])[0],
                cycle=None if look["style"] == "solid" else {"style": look["style"], "colors": look["colors"], "tempo": 0.5, "inhale": False},
            )
            return self._refresh_profiles_soon()
        if cmd == "rename_saved_light":
            saved_lights.rename(str(args.get("id") or ""), args.get("name"))
            self.status["saved_lights"] = saved_lights.listing(self._family())
            await self._broadcast_event("status", self.status)
            return {"saved_lights": self.status["saved_lights"]}
        if cmd == "delete_saved_light":
            saved_lights.delete(str(args.get("id") or ""))
            self.status["saved_lights"] = saved_lights.listing(self._family())
            await self._broadcast_event("status", self.status)
            return {"saved_lights": self.status["saved_lights"]}
        if cmd == "set_stealth":
            enable = bool(args.get("enable"))
            await dev.set_stealth_mode(enable)
            self.status["stealth"] = enable
            await self._broadcast_event("status", self.status)
            return {"stealth": enable}
        if cmd == "show_battery":
            await dev.show_battery_level()
            return {"ok": True}
        if cmd == "power_off":
            self._cancel_saver_sleep()
            # Switching the Peak off takes the link down before its reply can
            # arrive, so the command's own success looked like a failure: the
            # CLI reported an error, the drop was scored as a lost link, and
            # the daemon began reconnecting to a Peak that was now off.
            # Letting go first, the way battery saver does, means the drop is
            # expected; the rest's check-ins notice it being switched back on.
            self._resting = True
            try:
                await dev.power_off()
            except (LoraxError, asyncio.TimeoutError):
                if dev.is_connected:
                    self._resting = False
                    raise
            await self._rest()
            self.status["powered_off"] = True
            await self._broadcast_event("status", self.status)
            return {"ok": True}
        if cmd == "factory_reset":
            await dev.factory_reset()
            return {"ok": True}
        if cmd == "set_device_name":
            name = str(args["name"])
            await dev.set_device_name(name)
            # The Peak keeps the first 32 bytes.
            self.status["device_name"] = name.encode("utf-8")[:32].decode("utf-8", "ignore")
            await self._broadcast_event("status", self.status)
            return self.status

        raise ValueError(f"Unknown command: {cmd}")

    async def _accept(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        """Every connection to the socket starts here. Only this user's own
        processes get in, as the kernel vouches for them (the socket is 0600
        in a 0700 directory as well), and only MAX_CLIENTS at once."""
        uid = peer_uid(writer)
        if uid != os.geteuid():
            log.warning("Refused a connection from uid %s", uid)
            await self._drop(writer)
            return
        if self._connections >= MAX_CLIENTS:
            log.warning("Refused a connection: %d clients connected already", self._connections)
            await self._drop(writer)
            return
        self._connections += 1
        try:
            await self._client(reader, writer)
        finally:
            self._connections -= 1

    @staticmethod
    async def _drop(writer: asyncio.StreamWriter) -> None:
        try:
            writer.close()
            await writer.wait_closed()
        except Exception:
            pass

    async def _client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self.clients.add(writer)
        try:
            await self._broadcast_event("status", self.status)
            while True:
                try:
                    line = await reader.readline()
                except ValueError:
                    # A line past MAX_REQUEST_BYTES with no newline: nothing
                    # QuickPuff sends, so let the client go rather than guess.
                    log.warning("Dropped a client that sent over %d bytes without a newline", MAX_REQUEST_BYTES)
                    break
                if not line:
                    break
                try:
                    msg = loads_json(line.decode("utf-8"))
                except ValueError as exc:
                    await self._send(writer, {"ok": False, "error": f"bad json: {exc}"})
                    continue
                if not isinstance(msg, dict) or not isinstance(msg.get("args") or {}, dict):
                    req_id = msg.get("id") if isinstance(msg, dict) else None
                    await self._send(writer, {"id": req_id, "ok": False, "error": 'bad request: send {"cmd": ..., "args": {...}}'})
                    continue
                req_id = msg.get("id")
                cmd = msg.get("cmd")
                args = msg.get("args") or {}
                try:
                    # A full log read takes minutes; holding the command lock
                    # for it would leave Heat/Stop unresponsive meanwhile.
                    if cmd in ("sync_usage", "faults") and self._resting:
                        await self._wake()
                    if cmd == "sync_usage":
                        result = await self._sync_usage()
                    elif cmd == "faults":
                        result = await self._read_faults()
                    elif cmd == "ramp_probe":
                        # It waits on the poll for Ready, so it can't hold the lock
                        # while it does; it takes it for each write instead.
                        result = await self._ramp_probe(args)
                    elif cmd in LOCK_FREE_COMMANDS:
                        # The bar and panel ask every few seconds; they must not
                        # wait behind a Bluetooth command.
                        result = await self.handle(str(cmd), args)
                    else:
                        async with self._cmd_lock:
                            result = await self.handle(str(cmd), args)
                except Exception as exc:
                    if isinstance(exc, (ConnectionError, PermissionError, RefusedFile)):
                        # The Peak is asleep, off or out of range, a debug
                        # command without --debug, or a settings file that
                        # was refused: expected, and the message already
                        # says what to do about it.
                        log.warning("command %s failed: %s", cmd, exc)
                    else:
                        log.exception("command %s failed", cmd)
                    err = str(exc) or exc.__class__.__name__
                    await self._send(
                        writer,
                        {
                            "id": req_id,
                            "ok": False,
                            "error": err,
                            "trace": traceback.format_exc() if self.debug else None,
                        },
                    )
                    continue
                # Outside the try: a client that stopped waiting (a killed
                # `quickpuff waybar`, the panel's stall timer) isn't a failed
                # command, and its ConnectionError ends this client quietly below.
                await self._send(writer, {"id": req_id, "ok": True, "result": result})
        except (ConnectionError, asyncio.IncompleteReadError):
            # The client went away mid-reply, e.g. a stalled `quickpuff waybar` that got killed.
            pass
        finally:
            self.clients.discard(writer)
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:
                pass

    @staticmethod
    async def _send(writer: asyncio.StreamWriter, payload: dict) -> None:
        writer.write((json.dumps(payload, default=str) + "\n").encode("utf-8"))
        await writer.drain()

    async def start(self) -> None:
        # The socket's directory is checked on a held descriptor (this user's
        # own, kept 0700), and everything below works relative to it.
        dir_fd = open_private_dir(self.socket_path.parent)
        try:
            self._clear_stale_socket(dir_fd)
            self._loop = asyncio.get_running_loop()
            # Belt-and-suspenders against another local user connecting in the
            # instant between bind() and the chmod below: bind() creates the
            # socket file with umask-derived permissions, so tighten the umask
            # first (the parent dir being 0700 already blocks other users, but
            # this also covers XDG_RUNTIME_DIR overrides with looser modes).
            old_umask = os.umask(0o077)
            try:
                self._server = await asyncio.start_unix_server(
                    self._accept, path=str(self.socket_path), limit=MAX_REQUEST_BYTES
                )
            finally:
                os.umask(old_umask)
            os.chmod(self.socket_path.name, 0o600, dir_fd=dir_fd)
            bound = os.stat(self.socket_path.name, dir_fd=dir_fd, follow_symlinks=False)
            self._socket_id = (bound.st_dev, bound.st_ino)
        finally:
            os.close(dir_fd)
        log.info("Listening on %s", self.socket_path)
        # Before resuming: the first reconnect should already know whether
        # anyone is sitting here.
        if self._handoff:
            self._presence = SeatPresence(on_change=self._on_seat_change)
            await self._presence.start()
        try:
            self._disconnect_watch = await bluez.watch_disconnects(self._on_link_ended)
        except Exception as exc:
            log.debug("BlueZ disconnect reasons unavailable: %s", exc)
        self._resume_last_device()
        self._recap_task = spawn(self._recap_loop())
        self._ambient_task = spawn(self._ambient_loop())

    def _clear_stale_socket(self, dir_fd: int) -> None:
        """A daemon that was killed leaves its socket behind: remove that, and
        only that. Anything else at the path (a file, a link, another
        account's socket, or a daemon still answering on it) isn't this
        daemon's to delete, so it won't start over it."""
        name = self.socket_path.name
        try:
            info = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
        except FileNotFoundError:
            return
        if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.geteuid():
            raise RefusedFile(f"{self.socket_path} is in the way and isn't a QuickPuff socket; leaving it alone")
        probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        probe.settimeout(0.5)
        try:
            probe.connect(str(self.socket_path))
        except OSError:
            pass  # nothing listening: a dead daemon's socket
        else:
            # Taking the socket from a live daemon leaves two of them fighting
            # over the Peak's one link.
            raise RefusedFile(
                f"another QuickPuff daemon is already listening on {self.socket_path}; "
                "stop it first: systemctl --user stop quickpuff-daemon"
            )
        finally:
            probe.close()
        os.unlink(name, dir_fd=dir_fd)

    def _remove_socket(self) -> None:
        """Remove the socket this daemon bound, if that is still what's there:
        asyncio may have removed it already, and anything else at the path
        now isn't this daemon's to delete."""
        if self._socket_id is None:
            return
        try:
            info = os.stat(self.socket_path, follow_symlinks=False)
            if (info.st_dev, info.st_ino) == self._socket_id:
                os.unlink(self.socket_path)
        except OSError:
            pass
        self._socket_id = None

    def _on_link_ended(self, address: str, reason: str, message: str) -> None:
        """Log why BlueZ says the Peak's link ended, beside what it was doing."""
        mine = {(m or "").lower() for m in (self._connect_mac, self.status.get("device_mac")) if m}
        if address.lower() not in mine:
            return
        state, temp = self._state_before_drop
        if self.status.get("operating_state") not in (None, "Disconnected"):
            state, temp = self.status.get("operating_state"), self.status.get("heater_temp_f")
        doing = f"{state or 'unknown'}" + (f", {int(temp)}°F" if temp else "")
        log.info(
            "Bluetooth link ended: %s (%s) while %s",
            bluez.DISCONNECT_REASONS.get(reason, reason or "unknown"),
            message or "no detail",
            doing,
        )

    def _resume_last_device(self) -> bool:
        """Reconnect to the last Peak after a restart or reboot, unless the
        user disconnected it on purpose."""
        cfg = load_config()
        name = (cfg.get("device_name") or "").strip() or None
        mac = (cfg.get("device_mac") or "").strip() or None
        if not cfg.get("auto_connect", True) or not (mac or name):
            return False
        self._connect_name = name
        self._connect_mac = mac
        self._want_connected = True
        self._schedule_reconnect()
        log.info("Reconnecting to %s", name or mac)
        return True

    async def close(self) -> None:
        self._want_connected = False
        self._resting = False
        self._demo = None
        self._cancel_demo_task()
        # The lantern and audio loops and a ramp: stopped and waited for (the
        # listener kills its pw-record on the way out), so shutdown doesn't
        # hang behind them.
        loops = [t for t in (self._ambient_task, self._listen_task, self._ramp_task) if t and not t.done()]
        self.visualizer = False
        for task in loops:
            task.cancel()
        if loops:
            await asyncio.wait(loops, timeout=3)
        self._ambient_task = self._listen_task = self._ramp_task = None
        if self._session_bus is not None:
            bluez.close_bus(self._session_bus)
            self._session_bus = None
        for task in (self._rest_task, self._wake_task, self._profile_refresh_task):
            if task:
                task.cancel()
        if self._recap_task:
            self._recap_task.cancel()
        if self._presence:
            await self._presence.stop()
            self._presence = None
        if self._disconnect_watch:
            self._disconnect_watch.disconnect()
            self._disconnect_watch = None
        self._stop_poll()
        if self.device:
            try:
                await self.device.disconnect()
            except Exception:
                pass
        if self._server:
            self._server.close()
            # wait_closed() waits for every client to hang up, and the bar and
            # panel keep an event feed open for good: close them from this end.
            for writer in list(self.clients):
                try:
                    writer.close()
                except Exception:
                    pass
            self.clients.clear()
            try:
                await asyncio.wait_for(self._server.wait_closed(), 2)
            except asyncio.TimeoutError:
                log.warning("Some clients didn't hang up; stopping anyway")
        self._remove_socket()


async def amain(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="QuickPuff Peak Pro BLE daemon")
    parser.add_argument("--socket", type=Path, default=None, help="Socket path (default: $XDG_RUNTIME_DIR/quickpuff.sock)")
    parser.add_argument(
        "--debug",
        action="store_true",
        help="Log in detail, and take the raw peek and poke commands (off otherwise)",
    )
    args = parser.parse_args(argv)
    try:
        sock = args.socket or socket_path()
    except RuntimeDirMissing as exc:
        raise SystemExit(f"quickpuff daemon: {exc}") from exc

    logging.basicConfig(
        level=logging.DEBUG if args.debug else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    daemon = QuickPuffDaemon(sock, debug=args.debug)
    try:
        await daemon.start()
    except RefusedFile as exc:
        raise SystemExit(f"quickpuff daemon: {exc}") from exc

    stop = asyncio.Event()

    def _stop(*_):
        stop.set()

    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, _stop)
        except NotImplementedError:
            pass

    await stop.wait()
    await daemon.close()
    return 0


def main(argv: list[str] | None = None) -> None:
    raise SystemExit(asyncio.run(amain(argv)))


if __name__ == "__main__":
    main()
