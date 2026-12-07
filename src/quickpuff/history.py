"""Dab-count history, kept per Peak.

Each Peak's history lives in its own file keyed by serial number, so a Peak
brings its usage along to any computer (rebuilt from its own audit log) and a
friend's Peak shows its own stats rather than mixing into yours.

Two sources: heat sessions read from the Peak's own audit log (see
audit.py), and cycles QuickPuff watched locally while connected. The device log
is authoritative for the period it covers; local events fill in before it
and still supply per-session temperature, duration and color.
"""

from __future__ import annotations

import logging
import math
import os
import re
import statistics
import time
from bisect import bisect_left, bisect_right
from collections import Counter
from datetime import datetime, timedelta
from itertools import pairwise
from pathlib import Path
from typing import Any

from . import wear
from .paths import (
    RefusedFile,
    data_dir,
    device_file_stem,
    read_json_bounded,
    report_readable,
    report_unusable,
    write_json_atomic,
)

log = logging.getLogger("quickpuff.history")

RETENTION_DAYS = 730
# Two years of heavy use with notes is a few MiB. A file past this isn't a
# history QuickPuff wrote, so it is refused rather than read into memory.
MAX_HISTORY_BYTES = 16 * 1024 * 1024

_device_serial: str | None = None


def use_device(serial: str | None) -> None:
    """Point history at one Peak's file; None falls back to the shared file."""
    global _device_serial
    _device_serial = (serial or "").strip() or None
    if _device_serial:
        _adopt_legacy(_device_serial)


def _legacy_path() -> Path:
    return data_dir() / "dabs.json"


def history_path() -> Path:
    if _device_serial:
        # The serial comes from the Peak: made safe for a file name.
        return data_dir() / "devices" / f"{device_file_stem(_device_serial)}.json"
    return _legacy_path()


def _adopt_legacy(serial: str) -> None:
    """Move history from before it was kept per Peak onto the Peak it came from."""
    target = history_path()
    legacy = _legacy_path()
    # lexists: a link already at the target counts as taken, not as free.
    if os.path.lexists(target):
        return
    try:
        data = read_json_bounded(legacy, MAX_HISTORY_BYTES)
    except (OSError, ValueError) as exc:
        report_unusable(legacy, exc)
        return
    if not isinstance(data, dict) or data.get("device_log_serial") not in (None, serial):
        return
    try:
        write_json_atomic(target, data, max_bytes=MAX_HISTORY_BYTES)
        # Renamed rather than deleted, and so a second Peak can't adopt it too.
        legacy.rename(legacy.with_name("dabs.json.migrated"))
    except OSError as exc:
        log.warning("Couldn't move the shared dab history onto this Peak: %s", exc)


def _empty() -> dict[str, Any]:
    return {
        "last_total": None,
        "events": [],
        "first_seen": None,
        "device_total_seen": False,
    }


def _load() -> dict[str, Any]:
    """This Peak's history, or an empty one.

    A file that is refused (a link, a FIFO, another account's, oversized)
    reads as empty and is logged; _save can't replace it either, because
    write_json_atomic refuses whatever its reader would have refused, so
    the refusal is never written over with a fresh history. A damaged file
    reads as empty too and is replaced on the next save, as it always was.
    """
    path = history_path()
    try:
        data = read_json_bounded(path, MAX_HISTORY_BYTES)
    except (OSError, ValueError) as exc:
        report_unusable(path, exc)
        return _empty()
    report_readable(path)
    if not isinstance(data, dict):
        return _empty()
    data.setdefault("last_total", None)
    data.setdefault("events", [])
    data.setdefault("first_seen", None)
    data.setdefault("device_total_seen", False)
    return data


def _save(data: dict[str, Any]) -> bool:
    """Save the history. Used as dabs happen, so a file that is refused is
    logged and left alone rather than stopping the poll that got here;
    False when nothing was saved."""
    path = history_path()
    try:
        write_json_atomic(path, data, max_bytes=MAX_HISTORY_BYTES)
    except RefusedFile as exc:
        report_unusable(path, exc)
        return False
    return True


def record_total(total_dabs: int | None) -> dict[str, Any] | None:
    """Log an increase in the device's lifetime dab counter, if any.

    Call this every time a fresh `total_dabs` reading comes back from the
    device. Returns the logged event, or None if nothing changed.
    """
    if total_dabs is None or isinstance(total_dabs, bool):
        return None
    try:
        total_dabs = int(total_dabs)
    except (TypeError, ValueError, OverflowError):
        return None
    if total_dabs < 0:
        return None

    data = _load()
    last = data.get("last_total")
    seen = bool(data.get("device_total_seen"))
    if last is not None and int(last) > 0 and not seen:
        # History written before this flag existed still counts as a real
        # device total; a last_total of 0 with no events does not — that
        # was the failed-read poison.
        seen = True
        data["device_total_seen"] = True

    if last is None or not seen:
        # First real observation: set a baseline, don't invent history for
        # dabs taken before QuickPuff was installed / first connected. A zero
        # does not count as "seen" — that's also the shape of a failed
        # read that used to get stored as last_total.
        data["last_total"] = total_dabs
        data["device_total_seen"] = total_dabs > 0
        if data.get("first_seen") is None:
            data["first_seen"] = time.time()
        _save(data)
        return None

    delta = total_dabs - int(last)
    if delta == 0:
        return None
    if total_dabs == 0 and int(last) > 0:
        # A real Peak with history never reports zero; this is the failed
        # Lorax read we used to store as last_total.
        return None
    if delta < 0:
        # Counter went backwards: factory reset, or a different device.
        data["last_total"] = total_dabs
        _save(data)
        return None

    event = {"ts": time.time(), "delta": delta, "total": total_dabs}
    events = data.get("events", [])
    events.append(event)
    cutoff = time.time() - RETENTION_DAYS * 86400
    data["events"] = [e for e in events if e.get("ts", 0) >= cutoff]
    data["last_total"] = total_dabs
    data["device_total_seen"] = True
    _save(data)
    return event


def has_device_total() -> bool:
    """True once we've successfully read the Peak's lifetime counter."""
    data = _load()
    if data.get("device_total_seen"):
        return True
    last = data.get("last_total")
    return last is not None and int(last) > 0


def record_cycle(
    *,
    temp_f: float | None = None,
    time_s: float | None = None,
    color: str | None = None,
    battery_start: Any = None,
) -> dict[str, Any]:
    """Log one heat cycle QuickPuff actually watched reach temperature.

    `battery_start` is the charge just before it began heating; with the
    reading `record_battery` adds once it's over, that's what the dab cost.
    """
    data = _load()
    now = time.time()
    last = data.get("last_total")
    # Don't promote a failed-read zero into a fake lifetime total.
    usable = last is not None and (int(last) > 0 or data.get("device_total_seen"))
    new_total = int(last) + 1 if usable else None
    event: dict[str, Any] = {"ts": now, "delta": 1, "total": new_total}
    if temp_f is not None:
        event["temp_f"] = float(temp_f)
    if time_s is not None:
        event["time_s"] = float(time_s)
    if color:
        event["color"] = str(color)
    pct = _battery_pct(battery_start)
    if pct is not None:
        event["battery_start"] = pct
    events = data.get("events", [])
    events.append(event)
    cutoff = now - RETENTION_DAYS * 86400
    data["events"] = [e for e in events if e.get("ts", 0) >= cutoff]
    if new_total is not None:
        data["last_total"] = new_total
    if data.get("first_seen") is None:
        data["first_seen"] = now
    _save(data)
    return event


def _battery_pct(battery: Any) -> int | None:
    if isinstance(battery, bool):
        return None
    try:
        pct = int(battery)
    except (TypeError, ValueError, OverflowError):
        return None
    # A Peak won't heat near 5%, so 0 is a reading that was never taken.
    return pct if 1 <= pct <= 100 else None


def record_battery(cycle_ts: float, battery: Any) -> bool:
    """Note the charge left once the cycle logged at `cycle_ts` is over."""
    pct = _battery_pct(battery)
    if pct is None:
        return False
    data = _load()
    for event in reversed(data.get("events", [])):
        if event.get("ts") == cycle_ts:
            event["battery"] = pct
            _save(data)
            return True
    return False


def device_log_state() -> dict[str, Any]:
    data = _load()
    return {"index": data.get("device_log_index"), "serial": data.get("device_log_serial")}


def record_device_sessions(sessions: list[dict], *, last_index: int, serial: str) -> int:
    """Merge sessions read from the Peak's audit log. Returns how many were new."""
    data = _load()
    known = data.get("device_sessions") or []
    if data.get("device_log_serial") not in (None, serial):
        known = []
    by_index = {int(s["index"]): s for s in known}
    added = 0
    for s in sessions:
        index = int(s["index"])
        timing = {k: float(s[k]) for k in PREHEAT_KEYS if s.get(k)}
        timing.update({k: s[k] for k in PROFILE_KEYS if s.get(k) is not None})
        if index in by_index:
            # A re-read fills in timing and profile on sessions stored before they were kept.
            by_index[index].update(timing)
        else:
            by_index[index] = {"index": index, "ts": float(s["ts"]), **timing}
            added += 1
    cutoff = time.time() - RETENTION_DAYS * 86400
    data["device_sessions"] = sorted(
        (s for s in by_index.values() if s["ts"] >= cutoff), key=lambda s: s["index"]
    )
    data["device_log_index"] = int(last_index)
    data["device_log_serial"] = serial
    _save(data)
    return added


PREHEAT_KEYS = ("preheat_s", "preheat_estimate_s")
PROFILE_KEYS = ("profile", "temp_c")
PROFILE_WINDOW_DAYS = 30
# A profile's temperature gets changed over time; its latest sessions say how
# it runs now, where a month-long median still reports the old setting.
RECENT_TEMP_SESSIONS = 10


def needs_profile_backfill() -> bool:
    """Sessions stored before profiles were kept need one full re-read of the log."""
    data = _load()
    sessions = data.get("device_sessions") or []
    if data.get("profile_backfilled") or not sessions:
        return False
    return not any("profile" in s for s in sessions)


def mark_profile_backfilled() -> None:
    data = _load()
    data["profile_backfilled"] = True
    _save(data)


COULOMBS_PER_MAH = 3.6
DEFAULT_RATED_MAH = 1700  # stock Peak Pro battery


def battery_capacity_fields(raw_capacity: Any, rated_mah: Any, family: str = "peak") -> dict[str, Any]:
    """Pack capacity the device's fuel gauge has learned, against the battery's size.

    /p/bat/cap is in coulombs, the unit the Puffco app converts its charge
    counters from at 3.6 C per mAh (5216 C is 1449 mAh, not 5216 mAh). The
    rated size is the Peak Pro's stock 1700 mAh unless the user set their
    own. The Proxy's isn't published, so its health waits for the user's.
    """
    default = DEFAULT_RATED_MAH if family != "proxy" else None
    if isinstance(rated_mah, bool):
        rated = default
    else:
        try:
            rated = int(rated_mah)
        except (TypeError, ValueError, OverflowError):
            rated = default
    if rated is not None and not 500 <= rated <= 10000:
        rated = default
    mah = None
    if raw_capacity is not None and not isinstance(raw_capacity, bool):
        try:
            value = float(raw_capacity) / COULOMBS_PER_MAH
        except (TypeError, ValueError, OverflowError):
            value = 0.0
        if math.isfinite(value) and 100 <= value <= 20000:
            mah = round(value)
    return {
        "battery_capacity_mah": mah,
        "battery_rated_mah": rated,
        "battery_health_pct": None if mah is None or rated is None else min(100, round(mah / rated * 100)),
    }


def _profile_usage(sessions: list[dict], now: float) -> list[dict[str, Any]]:
    cutoff = now - PROFILE_WINDOW_DAYS * 86400
    by_profile: dict[int, list[float]] = {}
    for s in sorted(sessions, key=lambda s: float(s.get("ts", 0))):
        if s.get("profile") is None or float(s.get("ts", 0)) < cutoff:
            continue
        by_profile.setdefault(int(s["profile"]), []).append(float(s.get("temp_c") or 0))
    total = sum(len(v) for v in by_profile.values())
    usage = []
    for index, temps in sorted(by_profile.items(), key=lambda item: (-len(item[1]), item[0])):
        known = [t for t in temps if t][-RECENT_TEMP_SESSIONS:]
        usual = statistics.median(known) if known else None
        usage.append(
            {
                "index": index,
                "count": len(temps),
                "share": round(len(temps) / total, 3),
                "temp_c": None if usual is None else round(usual),
                "temp_f": None if usual is None else round(usual * 9 / 5 + 32),
            }
        )
    return usage


def preheat_scale(samples: int = 20) -> float | None:
    """How much longer real preheats run than the Peak's own estimate.

    The live preheat length the Peak reports is that estimate, which on AW
    firmware is roughly half the real time; the median over recent sessions
    corrects it for this particular Peak.
    """
    ratios = [
        s["preheat_s"] / s["preheat_estimate_s"]
        for s in (_load().get("device_sessions") or [])
        if s.get("preheat_s") and s.get("preheat_estimate_s")
    ]
    if not ratios:
        return None
    return float(statistics.median(ratios[-samples:]))


def _counted_events(data: dict[str, Any]) -> list[dict]:
    events = data.get("events", [])
    device = data.get("device_sessions") or []
    if not device:
        return events
    since = min(float(s["ts"]) for s in device)
    local = [e for e in events if e.get("ts", 0) < since]
    return local + [{"ts": float(s["ts"]), "delta": 1} for s in device]


def _sum_since(events: list[dict], since_ts: float) -> int:
    return sum(int(e.get("delta", 0)) for e in events if e.get("ts", 0) >= since_ts)


def _day_key(value: datetime) -> str:
    return value.strftime("%Y-%m-%d")


def _current_streak(daily: dict[str, int], today: datetime) -> int:
    n = 0
    day = today
    while daily.get(_day_key(day), 0) > 0:
        n += 1
        day -= timedelta(days=1)
        if n > RETENTION_DAYS:
            break
    return n


def _best_streak(daily: dict[str, int]) -> int:
    fromisoformat = datetime.fromisoformat
    ords = sorted(
        fromisoformat(key).toordinal() for key, count in daily.items() if count > 0
    )
    if not ords:
        return 0
    best = run = 1
    for prev, nxt in pairwise(ords):
        if nxt - prev == 1:
            run += 1
            if run > best:
                best = run
        else:
            run = 1
    return best


def _mean(values: list[float]) -> float | None:
    if not values:
        return None
    return sum(values) / len(values)


def get_stats(days: int = 14) -> dict[str, Any]:
    """Locally tracked telemetry: today / this week / this month / this year,
    plus a day-by-day series for the last `days` days."""
    data = _load()
    events = data.get("events", [])
    counted = _counted_events(data)
    now = datetime.now()
    today = datetime(now.year, now.month, now.day)
    week_start = today - timedelta(days=today.weekday())
    month_start = today.replace(day=1)
    year_start = today.replace(month=1, day=1)

    today_ts = today.timestamp()
    week_ts = week_start.timestamp()
    month_ts = month_start.timestamp()
    year_ts = year_start.timestamp()
    n_today = n_week = n_month = n_year = tracked = 0

    daily: dict[str, int] = {}
    hours = [0] * 24
    temp_sum = 0.0
    temp_n = 0
    time_sum = 0.0
    time_n = 0
    color_counts: dict[str, int] = {}
    fromtimestamp = datetime.fromtimestamp
    for e in counted:
        delta = int(e.get("delta", 0))
        ts = e.get("ts", 0)
        tracked += delta
        if ts >= year_ts:
            n_year += delta
        if ts >= month_ts:
            n_month += delta
        if ts >= week_ts:
            n_week += delta
        if ts >= today_ts:
            n_today += delta
        stamp = fromtimestamp(ts)
        day = f"{stamp.year:04d}-{stamp.month:02d}-{stamp.day:02d}"
        daily[day] = daily.get(day, 0) + delta
        hours[stamp.hour] += delta
    for e in events:
        delta = int(e.get("delta", 0))
        weight = max(1, delta)
        tf = e.get("temp_f")
        if tf is not None and not isinstance(tf, bool):
            try:
                val = float(tf)
                if math.isfinite(val):
                    temp_sum += val * weight
                    temp_n += weight
            except (TypeError, ValueError):
                pass
        ts_val = e.get("time_s")
        if ts_val is not None and not isinstance(ts_val, bool):
            try:
                val = float(ts_val)
                if math.isfinite(val):
                    time_sum += val * weight
                    time_n += weight
            except (TypeError, ValueError):
                pass
        color = e.get("color")
        if isinstance(color, str) and len(color) == 7 and color[0] == "#":
            lc = color.lower()
            color_counts[lc] = color_counts.get(lc, 0) + delta

    series = []
    for i in range(days - 1, -1, -1):
        day = today - timedelta(days=i)
        key = _day_key(day)
        series.append({"date": key, "count": daily.get(key, 0), "day": day.day})

    sunday = today - timedelta(days=(today.weekday() + 1) % 7)
    weekdays = []
    for i in range(7):
        day = sunday + timedelta(days=i)
        key = _day_key(day)
        weekdays.append(
            {
                "date": key,
                "count": daily.get(key, 0),
                "today": day == today,
            }
        )

    first = data.get("first_seen")
    if first:
        span = max(1, (today - fromtimestamp(first).replace(
            hour=0, minute=0, second=0, microsecond=0
        )).days + 1)
    else:
        span = 1
    hour_total = sum(hours)
    top_hour = max(range(24), key=hours.__getitem__) if hour_total else None
    colors = [
        hex_color
        for hex_color, _count in sorted(
            color_counts.items(), key=lambda item: item[1], reverse=True
        )[:8]
    ]
    avg_temp = temp_sum / temp_n if temp_n else None
    avg_time = time_sum / time_n if time_n else None

    return {
        "today": n_today,
        "this_week": n_week,
        "this_month": n_month,
        "this_year": n_year,
        "source": "device" if data.get("device_sessions") else "local",
        "tracked_total": tracked,
        "tracking_since": first,
        "daily": series,
        "avg_per_day": round(tracked / span, 1) if tracked else 0,
        "streak": _current_streak(daily, today),
        "streak_best": _best_streak(daily),
        "weekdays": weekdays,
        "hours": hours,
        "top_hour": top_hour,
        "top_hour_share": round(hours[top_hour] / hour_total, 3) if top_hour is not None and hour_total else 0,
        "avg_temp_f": None if avg_temp is None else round(avg_temp),
        "avg_time_s": None if avg_time is None else round(avg_time),
        "colors": colors,
        "profiles": _profile_usage(data.get("device_sessions") or [], time.time()),
        "profile_days": PROFILE_WINDOW_DAYS,
        "wear": wear.trends(data),
    }


# ---- sessions and notes ------------------------------------------------------

NOTE_MAX_CHARS = 500
_NOTE_KEY = re.compile(r"^[dt]\d+$")


def _session_rows(data: dict[str, Any]) -> list[dict[str, Any]]:
    """One row per dab: sessions from the Peak's log, and before the log
    begins, the cycles QuickPuff saw while connected (same split as the stats).

    Keys are stable so notes stick: d<log index> for logged sessions, t<unix
    time> for locally seen ones.
    """
    device = data.get("device_sessions") or []
    since = min((float(s["ts"]) for s in device), default=float("inf"))
    rows = []
    for e in data.get("events", []):
        ts = float(e.get("ts", 0))
        if ts >= since or int(e.get("delta", 0)) < 1:
            continue
        temp_f = e.get("temp_f")
        rows.append(
            {
                "key": f"t{int(ts)}",
                "ts": ts,
                "profile": None,
                "temp_f": None if temp_f is None else round(float(temp_f)),
                "temp_c": None if temp_f is None else round((float(temp_f) - 32) * 5 / 9),
                "preheat_s": None,
                "battery": e.get("battery"),
            }
        )
    readings = sorted((float(e["ts"]), e["battery"]) for e in data.get("events", []) if e.get("battery"))
    reading_ts = [at for at, _ in readings]
    for s in device:
        temp_c = s.get("temp_c")
        s_ts = float(s["ts"])
        rows.append(
            {
                "key": f"d{int(s['index'])}",
                "ts": s_ts,
                "profile": s.get("profile"),
                "temp_c": temp_c,
                "temp_f": None if temp_c is None else round(float(temp_c) * 9 / 5 + 32),
                "preheat_s": s.get("preheat_s"),
                "battery": _battery_near(readings, s_ts, reading_ts),
            }
        )
    return rows


# The Peak logs reaching temperature within a poll of QuickPuff seeing it.
BATTERY_MATCH_S = 120


def _battery_near(
    readings: list[tuple[float, int]],
    ts: float,
    reading_ts: list[float] | None = None,
) -> int | None:
    """Battery QuickPuff read after the cycle it watched at the same moment."""
    if not readings:
        return None
    if reading_ts is None:
        reading_ts = [at for at, _ in readings]
    lo = bisect_left(reading_ts, ts - BATTERY_MATCH_S)
    hi = bisect_right(reading_ts, ts + BATTERY_MATCH_S)
    if lo >= hi:
        return None
    best_dist = float("inf")
    best_pct = None
    for i in range(lo, hi):
        at, pct = readings[i]
        dist = abs(at - ts)
        if dist < best_dist or (dist == best_dist and (best_pct is None or pct < best_pct)):
            best_dist = dist
            best_pct = pct
    return best_pct


def list_sessions(limit: int = 50, offset: int = 0) -> dict[str, Any]:
    """Dabs newest first, each with its note."""
    data = _load()
    notes = data.get("notes") or {}
    rows = sorted(_session_rows(data), key=lambda row: row["ts"], reverse=True)
    limit = max(1, min(500, int(limit)))
    offset = max(0, int(offset))
    page = rows[offset : offset + limit]
    for row in page:
        note = notes.get(row["key"]) or {}
        row["note"] = note.get("text", "")
        row["note_updated"] = note.get("updated")
    return {"sessions": page, "total": len(rows)}


def set_note(key: Any, text: Any) -> dict[str, Any]:
    """Add, replace or (with empty text) remove the note on one dab."""
    key = str(key or "").strip()
    if not _NOTE_KEY.match(key):
        raise ValueError(f"Not a session key: {key!r}")
    clean = " ".join(str(text or "").split())[:NOTE_MAX_CHARS]
    data = _load()
    notes = data.setdefault("notes", {})
    if clean:
        notes[key] = {"text": clean, "updated": time.time()}
    else:
        notes.pop(key, None)
    # Someone is waiting on this one: a refused file is an error they see,
    # not a note that quietly went nowhere.
    write_json_atomic(history_path(), data, max_bytes=MAX_HISTORY_BYTES)
    return {"key": key, "note": clean}


def week_summary(week_start: datetime) -> dict[str, Any]:
    """Dabs in the week starting at `week_start`, the week before, and the
    profile used most."""
    data = _load()
    counted = _counted_events(data)
    start = week_start.timestamp()
    end = (week_start + timedelta(days=7)).timestamp()
    before = (week_start - timedelta(days=7)).timestamp()

    def total(lo: float, hi: float) -> int:
        return sum(int(e.get("delta", 0)) for e in counted if lo <= float(e.get("ts", 0)) < hi)

    profiles = Counter(
        int(s["profile"])
        for s in data.get("device_sessions") or []
        if s.get("profile") is not None and start <= float(s["ts"]) < end
    )
    top = max(sorted(profiles), key=profiles.__getitem__) if profiles else None
    return {"start": start, "count": total(start, end), "previous": total(before, start), "top_profile": top}


# ------------------------------------------------------------------ wrapped

WRAPPED_PERIODS = ("month", "year", "all")
WEEKDAY_NAMES = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")


def _period_bounds(period: str, now: datetime) -> tuple[datetime, datetime | None, str]:
    """The period's start, the start of the one before it (None for all
    time), and how to name it."""
    if period == "month":
        start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        return start, (start - timedelta(days=1)).replace(day=1), start.strftime("%B %Y")
    if period == "year":
        start = now.replace(month=1, day=1, hour=0, minute=0, second=0, microsecond=0)
        return start, start.replace(year=start.year - 1), str(start.year)
    return datetime.fromtimestamp(0), None, "All time"


def _personality_from_counts(
    n: int, late_n: int, early_n: int, weekend_n: int, top_share: float | None, avg_temp_f: float | None
) -> dict[str, str]:
    late = late_n / n
    early = early_n / n
    weekend = weekend_n / n
    if late >= 0.35:
        return {"title": "Night Owl", "line": "Your best sessions happen after dark."}
    if early >= 0.35:
        return {"title": "Early Bird", "line": "You start the day with a dab."}
    if avg_temp_f is not None and avg_temp_f >= 560:
        return {"title": "Cloud Chaser", "line": "Hot and heavy: you go for the big clouds."}
    if avg_temp_f is not None and avg_temp_f <= 500:
        return {"title": "Flavor Hunter", "line": "Low and slow: you're here for the taste."}
    if weekend >= 0.45:
        return {"title": "Weekend Warrior", "line": "Saturdays and Sundays are your sessions."}
    if top_share is not None and top_share >= 0.7:
        return {"title": "Creature of Habit", "line": "You know exactly what you like."}
    return {"title": "Steady Sesher", "line": "Consistent, balanced, always ready."}


def _personality(rows: list[dict[str, Any]], top_share: float | None, avg_temp_f: float | None) -> dict[str, str]:
    """A fun title for how you dab, from the strongest pattern in the rows."""
    n = len(rows)
    late_n = early_n = weekend_n = 0
    fromtimestamp = datetime.fromtimestamp
    for r in rows:
        dt = fromtimestamp(r["ts"])
        h = dt.hour
        if h >= 22 or h < 5:
            late_n += 1
        elif 5 <= h < 11:
            early_n += 1
        if dt.weekday() >= 5:
            weekend_n += 1
    return _personality_from_counts(n, late_n, early_n, weekend_n, top_share, avg_temp_f)


def wrapped(period: str = "month", now: datetime | None = None, profiles: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """Your period in sessions, Spotify Wrapped style: how many (and against
    the period before), days active and the longest run of days, the busiest
    day, your favourite profile, hour and weekday, the hottest session, the
    average heat-up, and a title for how you dab. `profiles` names them."""
    if period not in WRAPPED_PERIODS:
        raise ValueError(f"Pick one of: {', '.join(WRAPPED_PERIODS)}")
    now = now or datetime.now()
    start, before, label = _period_bounds(period, now)
    lo, hi = start.timestamp(), now.timestamp()
    every = _session_rows(_load())
    rows = sorted((r for r in every if lo <= r["ts"] <= hi), key=lambda r: r["ts"])
    # Against the same stretch of the period before: the first 9 days of last
    # month for the first 9 of this one, not all of it.
    previous = None
    if before is not None:
        b_ts = before.timestamp()
        until = min(lo, b_ts + (hi - lo))
        previous = sum(b_ts <= r["ts"] < until for r in every)
    out: dict[str, Any] = {"period": period, "label": label, "sessions": len(rows), "previous": previous}
    if not rows:
        return out
    daily: dict[str, int] = {}
    hour_counts = [0] * 24
    wd_counts = [0] * 7
    profile_counts: Counter[int] = Counter()
    used_n = 0
    temp_sum = 0.0
    temp_n = 0
    hottest = None
    hottest_temp = -float("inf")
    preheat_sum = 0.0
    preheat_n = 0
    late_n = early_n = weekend_n = 0
    fromtimestamp = datetime.fromtimestamp
    for r in rows:
        dt = fromtimestamp(r["ts"])
        key = f"{dt.year:04d}-{dt.month:02d}-{dt.day:02d}"
        daily[key] = daily.get(key, 0) + 1
        h = dt.hour
        hour_counts[h] += 1
        if h >= 22 or h < 5:
            late_n += 1
        elif 5 <= h < 11:
            early_n += 1
        wd = dt.weekday()
        wd_counts[wd] += 1
        if wd >= 5:
            weekend_n += 1
        prof = r.get("profile")
        if prof is not None:
            profile_counts[int(prof)] += 1
            used_n += 1
        tf = r.get("temp_f")
        if tf is not None:
            ftf = float(tf)
            temp_sum += ftf
            temp_n += 1
            if ftf > hottest_temp:
                hottest_temp = ftf
                hottest = r
        ph = r.get("preheat_s")
        if ph:
            preheat_sum += float(ph)
            preheat_n += 1
    busiest = max(sorted(daily), key=daily.__getitem__)
    names = {int(p["index"]): p for p in (profiles or []) if isinstance(p, dict) and isinstance(p.get("index"), int)}
    top = None
    if used_n:
        index = max(sorted(profile_counts), key=profile_counts.__getitem__)
        cnt = profile_counts[index]
        meta = names.get(index, {})
        top = {"index": index, "name": str(meta.get("name") or f"Profile {index + 1}")[:40],
               "color": meta.get("color") if isinstance(meta.get("color"), str) else None,
               "count": cnt, "share": round(cnt / used_n, 3)}
    avg_temp = temp_sum / temp_n if temp_n else None
    out.update({
        "first_ts": rows[0]["ts"],
        "days_active": len(daily),
        "best_streak": _best_streak(daily),
        "busiest_day": {"date": busiest, "count": daily[busiest]},
        "top_profile": top,
        "top_hour": max(range(24), key=hour_counts.__getitem__),
        "top_weekday": WEEKDAY_NAMES[max(range(7), key=wd_counts.__getitem__)],
        "hottest": None if hottest is None else {"temp_f": round(hottest["temp_f"]), "ts": hottest["ts"]},
        "avg_temp_f": None if avg_temp is None else round(avg_temp),
        "avg_heatup_s": None if not preheat_n else round(preheat_sum / preheat_n),
        "personality": _personality_from_counts(len(rows), late_n, early_n, weekend_n, top["share"] if top else None, avg_temp),
    })
    return out
