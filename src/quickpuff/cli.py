"""quickpuff — Peak Pro and Proxy companion CLI. No args prints usage."""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path
from typing import Any

from . import __version__
from .constants import MOTION_MODES, READY_ANIMATIONS, SHOWTIME_MODES
from .paths import DEFAULTS, MONITOR_NAME, clamp_volume, load_config, save_config, ui_settings
from .paths import switched_on as _switched_on
from .rpc import DaemonNotRunning, rpc
from .service import ensure_daemon


def _ensure() -> None:
    try:
        ensure_daemon()
    except RuntimeError as exc:
        # RuntimeDirMissing included: it says what to do about it.
        raise SystemExit(str(exc)) from exc
    except OSError as exc:
        raise SystemExit(f"Couldn't start the QuickPuff daemon: {exc}") from exc


def _save_settings(cfg: dict[str, Any]) -> None:
    """save_config, with a refusal (config.json is a link, someone else's,
    oversized...) said plainly instead of as a traceback."""
    try:
        save_config(cfg)
    except OSError as exc:
        raise SystemExit(f"Settings not saved: {exc}") from exc


# Off with --no-start: talk to a daemon that is already running and never
# start one. The bar widget and panel pass it on every call, so polling them
# can't bring back a daemon someone stopped or disabled on purpose.
_start_daemon = True


async def call(cmd: str, args: dict | None = None, timeout: float = 30.0) -> Any:
    if _start_daemon:
        _ensure()
    try:
        return await rpc(cmd, args, timeout=timeout)
    except DaemonNotRunning as exc:
        if not _start_daemon:
            raise SystemExit(f"{exc}. Start it with: systemctl --user start quickpuff-daemon") from exc
        raise SystemExit(str(exc)) from exc
    except RuntimeError as exc:
        # A command the daemon refused (not connected, bad value): say why, no traceback.
        raise SystemExit(str(exc)) from exc
    except TimeoutError as exc:
        raise SystemExit(
            "Timed out talking to the QuickPuff daemon. If a connect is already running, wait for it to finish."
        ) from exc


DESK_LABELS = {
    "oled": ("Keyboard OLED", "counts down the heat-up", "SteelSeries OLED"),
    "lights": ("Room lights", "flash the profile's colour when it's ready", "Lights"),
    "tv": ("TV", "says when it's ready, if it's on", "TV Remote"),
}


def print_desk(desk: dict) -> None:
    for key, (name, does, plugin) in DESK_LABELS.items():
        entry = desk.get(key) if isinstance(desk.get(key), dict) else {}
        if not entry.get("installed"):
            state = f"needs the {plugin} plugin"
        else:
            state = "on " if entry.get("on") else "off"
        print(f"{key:<7} {state:<3}  {name} {does}" if entry.get("installed") else f"{key:<7} {state}")


async def watch_command(waybar: bool) -> int:
    """One line per change until interrupted. Waybar reads a module's lines
    as they come, so it follows the Peak with no polling of its own."""
    from .watch import statuses

    if _start_daemon:
        try:
            _ensure()
        except SystemExit as exc:
            # Keep going: the feed shows the daemon as gone and retries.
            print(exc, file=sys.stderr)
    last = None
    async for data in statuses():
        data = data or {"connected": False}
        line = waybar_json(data) if waybar else json.dumps(data, default=str)
        if line != last:
            print(line, flush=True)
            last = line
    return 0


def print_sessions(result: dict, units: str = "F") -> None:
    from datetime import datetime

    rows = result.get("sessions") or []
    if not rows:
        print("No sessions yet.")
        return
    for row in rows:
        bits = [datetime.fromtimestamp(row["ts"]).strftime("%b %d %H:%M"), f"{row['key']:<7}"]
        if row.get("profile") is not None:
            bits.append("custom" if row["profile"] < 0 else f"P{row['profile']}")
        temp = row.get("temp_c") if units == "C" else row.get("temp_f")
        if temp is not None:
            bits.append(f"{temp}°{units}")
        if row.get("preheat_s"):
            bits.append(f"heated in {round(row['preheat_s'])}s")
        if row.get("battery") is not None:
            bits.append(f"{row['battery']}% after")
        line = "  ".join(bits)
        if row.get("note"):
            line += f"  — {row['note']}"
        print(line)


LOW_HEAT_BATTERY = 10


def low_battery_heat_warning(data: dict) -> str | None:
    """The Peak refuses to heat near 5%; say so before it silently does."""
    if not data.get("connected"):
        return None
    try:
        battery = int(data.get("battery"))
    except (TypeError, ValueError):
        return None
    plugged = (data.get("charge_source") or "Unplugged") != "Unplugged"
    if plugged or battery > LOW_HEAT_BATTERY:
        return None
    return f"Battery {battery}%: the {_kind(data)} may refuse to heat. Plug it in first."


def format_eta(seconds: Any) -> str:
    try:
        minutes = max(1, int(round(float(seconds) / 60)))
    except (TypeError, ValueError):
        return ""
    if minutes < 60:
        return f"{minutes} min"
    hours, rest = divmod(minutes, 60)
    return f"{hours} h {rest} min" if rest else f"{hours} h"


def _profile_temp(data: dict, units: str) -> str:
    current = data.get("current_profile", 0)
    for p in data.get("profiles") or []:
        if p.get("index") == current:
            if units == "C":
                return f"{p.get('temp_c')}°C"
            return f"{p.get('temp_f')}°F"
    return ""


def _kind(data: dict) -> str:
    """What to call the device in a sentence: "Peak" or "Proxy"."""
    return "Proxy" if data.get("family") == "proxy" else "Peak"


def pick_device(devices: list[dict[str, Any]], target: str | None) -> dict[str, Any]:
    """The known device `target` names: "peak", "proxy", part of its name,
    its MAC or serial. No target means the most recent one not connected,
    so `quickpuff switch` flips between two devices."""
    if not devices:
        raise SystemExit("No devices yet. Connect one first (quickpuff scan, then quickpuff connect --mac ...).")
    if not target:
        others = [d for d in devices if not d.get("current")]
        if not others:
            raise SystemExit("Only one device is known. Connect another one first.")
        return others[0]
    wanted = target.strip().lower()
    for test in (
        lambda d: wanted in (str(d.get("mac") or "").lower(), str(d.get("serial") or "").lower()),
        lambda d: wanted == str(d.get("family") or ""),
        lambda d: wanted in str(d.get("name") or "").lower() or wanted in str(d.get("label") or "").lower(),
    ):
        found = [d for d in devices if test(d)]
        if len(found) == 1:
            return found[0]
        if len(found) > 1:
            raise SystemExit(f"{target!r} matches more than one device: " + ", ".join(d.get("name") or d.get("mac") for d in found))
    raise SystemExit(f"No known device matches {target!r}. See quickpuff devices.")


def print_devices(devices: list[dict[str, Any]]) -> None:
    if not devices:
        print("No devices yet. Connect one first.")
        return
    for d in devices:
        mark = "*" if d.get("current") else " "
        label = f"  ({d['label']})" if d.get("label") else ""
        print(f"{mark} {d.get('name') or '?':<20} {d.get('mac') or '':<18}{label}")


def print_status(data: dict, as_json: bool, units: str | None = None) -> None:
    if as_json:
        # The shell's settings from this process's own read of config.json,
        # over any the daemon sent: one still running older code sends none.
        print(json.dumps({**data, "ui": ui_settings()}, indent=2, default=str))
        return
    units = units or load_config().get("units") or "F"
    if not data.get("connected"):
        if data.get("resting") and data.get("powered_off"):
            print(f"Switched off ({data.get('battery')}% at the last check); switch it on to reconnect")
        elif data.get("resting"):
            print(f"Resting to save battery ({data.get('battery')}% at the last check); reconnecting now")
        elif data.get("bluetooth_off"):
            print("Disconnected: Bluetooth is off on this computer")
        else:
            print("Disconnected")
        return
    product = (data.get("product") or {}).get("label") or ("Proxy" if data.get("family") == "proxy" else "Peak Pro")
    # A demo looks like the real thing everywhere; say so here at least.
    demo = "  ·  demo" if (data.get("demo") or {}).get("badge") else ""
    print(f"{data.get('device_name')}  ·  {product}{demo}")
    print(f"  {data.get('device_mac')}")
    heat = ""
    if data.get("heater_temp_f") is not None:
        if units == "C":
            heat = f"   chamber {data.get('heater_temp_c')}°C"
        else:
            heat = f"   chamber {data.get('heater_temp_f')}°F"
    source = data.get("charge_source") or ""
    charge = data.get("charge_state") or ""
    if source and source != "Unplugged" and source not in charge:
        charge = f"{charge} {source}".strip()
    if data.get("charge_eta_s"):
        charge = f"{charge}, full in {format_eta(data['charge_eta_s'])}"
    health = ""
    if data.get("battery_health_pct") is not None:
        health = (
            f"   health {data['battery_health_pct']}%"
            f" ({data.get('battery_capacity_mah')} of {data.get('battery_rated_mah')} mAh)"
        )
    if data.get("max_charge") is not None and float(data["max_charge"]) < 100:
        health += f"   max charge {round(float(data['max_charge']))}%"
    print(
        f"  {data.get('operating_state')}   battery {data.get('battery')}%"
        f"  {charge}{heat}{health}"
    )
    timeout = data.get("lantern_timeout")
    lantern = data.get("lantern")
    if timeout:
        try:
            seconds = int(round(float(timeout)))
            if seconds >= 3600 and seconds % 3600 == 0:
                pretty = f"{seconds // 3600}h"
            elif seconds >= 60 and seconds % 60 == 0:
                pretty = f"{seconds // 60}m"
            else:
                pretty = f"{seconds}s"
            lantern = f"{lantern}  off after {pretty}"
        except (TypeError, ValueError):
            pass
    print(
        f"  chamber {data.get('chamber')}   stealth {data.get('stealth')}"
        f"   lantern {lantern}   saver {data.get('battery_saver')}   qtip {data.get('qtip_reminder')}"
    )
    extra = ""
    if data.get("birthday_label"):
        extra = f"   since {data.get('birthday_label')}"
    print(
        f"  firmware {data.get('firmware')}   serial {data.get('serial')}"
        f"   uptime {data.get('uptime')}{extra}"
    )
    telemetry = data.get("telemetry") or {}
    clean = ""
    if data.get("clean_every"):
        clean = "   clean due" if data.get("clean_due") else f"   clean {data.get('clean_remaining')} left"
    tracked = ""
    if telemetry:
        tracked = f"   ({telemetry.get('today', 0)} today, {telemetry.get('this_month', 0)} this month)"
    print(
        f"  dabs {data.get('total_dabs')} total   ~{data.get('dabs_remaining')} left on charge"
        f"   {data.get('dabs_per_day')}/day{clean}{tracked}"
    )
    current = data.get("current_profile", 0)
    for p in data.get("profiles") or []:
        mark = "*" if p.get("index") == current else " "
        if units == "C":
            temp = f"{p.get('temp_c')}°C"
        else:
            temp = f"{p.get('temp_f')}°F"
        vapor = p.get("vapor") or ""
        boost_t = p.get("boost_temp_f")
        boost_s = p.get("boost_time")
        boost = ""
        if boost_t is not None or boost_s is not None:
            try:
                bt = int(round(float(boost_t or 0)))
                bs = int(round(float(boost_s or 0)))
                boost = f"+{bt}°/+{bs}s"
            except (TypeError, ValueError):
                boost = ""
        print(
            f" {mark} P{p.get('index')}: {p.get('name') or ''!s:<16} "
            f"{temp}  {p.get('time')}s  {vapor:<8}  {boost:<10}  {p.get('color') or ''}"
        )


SPARK_BLOCKS = " ▁▂▃▄▅▆▇█"


def print_stats(data: dict, as_json: bool) -> None:
    if as_json:
        print(json.dumps(data, indent=2, default=str))
        return
    print(f"Total dabs      {data.get('total_dabs', 0)}  (lifetime, reported by device)")
    print(f"Dabs remaining  ~{data.get('dabs_remaining', 0)} (approx. left on this charge)")
    print(f"Dabs / day      {data.get('dabs_per_day', 0)} (device running average)")
    print()
    print(f"Today           {data.get('today', 0)}")
    print(f"This week       {data.get('this_week', 0)}")
    print(f"This month      {data.get('this_month', 0)}")
    print(f"This year       {data.get('this_year', 0)}")
    daily = data.get("daily") or []
    if daily:
        counts = [d.get("count", 0) for d in daily]
        peak = max(counts) or 1
        spark = "".join(
            SPARK_BLOCKS[min(len(SPARK_BLOCKS) - 1, int(c / peak * (len(SPARK_BLOCKS) - 1)))]
            for c in counts
        )
        print(f"\nLast {len(daily)} days   {spark}")
    since = data.get("tracking_since")
    if since:
        import datetime as _dt

        print(f"\nTracking since {_dt.datetime.fromtimestamp(since):%Y-%m-%d}")
    else:
        print("\nNo local dab history yet — connect and take a dab to start tracking.")


def _seconds_left(data: dict) -> int | None:
    elapsed, total = data.get("state_elapsed_s"), data.get("state_total_s")
    if elapsed is None or total is None:
        return None
    return max(0, int(round(float(total) - float(elapsed))))


def _battery_glyph(percent: int, plugged: bool) -> str:
    """A bolt on the charger, otherwise a battery filled to the nearest quarter."""
    if plugged:
        return "\uf0e7"
    for floor, glyph in ((88, "\uf240"), (63, "\uf241"), (38, "\uf242"), (13, "\uf243")):
        if percent >= floor:
            return glyph
    return "\uf244"


def print_waybar(data: dict) -> None:
    print(waybar_json(data))


def waybar_json(data: dict) -> str:
    # Read here rather than taken from the daemon, for the same reason as in
    # print_status; waybar ignores the extra key.
    ui = ui_settings()
    units = ui["units"]
    connected = bool(data.get("connected"))
    state = data.get("operating_state") or "Disconnected"
    state_id = int(data.get("operating_state_id") or -1)
    battery = data.get("battery") or 0
    plugged = (data.get("charge_source") or "Unplugged") != "Unplugged"
    # A bare "65%" beside the bar's other percentages (storage, volume) says
    # nothing about what it measures; the glyph does.
    battery_text = f"{_battery_glyph(int(battery), plugged)} {battery}%"
    if units == "C" and data.get("heater_temp_c") is not None:
        temp = f"{int(round(float(data['heater_temp_c'])))}°C"
    elif data.get("heater_temp_f") is not None:
        temp = f"{int(data['heater_temp_f'])}°F"
    else:
        temp = _profile_temp(data, units)
    css = "disconnected"
    resting = not connected and bool(data.get("resting"))
    # Handed to another computer: the Peak is fine, it just isn't ours right
    # now, so show the last reading rather than a dead-looking bar. It borrows
    # the resting style, which already means "let go, last reading shown".
    handed_off = not connected and not resting and bool(data.get("handed_off"))
    if resting or handed_off:
        css, text = "resting", battery_text if battery else _kind(data)
    elif not connected:
        text = _kind(data)
    elif state_id == 7:
        css, text = "preheat", f"{temp or 'heat'} ↑"
        if (left := _seconds_left(data)) is not None:
            text += f" {left}s"
    elif state_id == 8:
        css, text = "ready", f"{temp or 'ready'} ●"
        if (left := _seconds_left(data)) is not None:
            text += f" {left}s"
    elif state_id == 9:
        css, text = "cool", f"{temp or 'cool'} ↓"
    else:
        css, text = "idle", battery_text
        if temp:
            text = f"{temp}  {battery_text}"
    tooltip = state if not connected else f"{state} · {battery_text} · {temp}".strip(" ·")
    if not connected and data.get("bluetooth_off"):
        tooltip = "Bluetooth is off"
    if resting:
        tooltip = f"Resting to save battery · {battery_text} at the last check"
        if data.get("powered_off"):
            tooltip = f"Switched off · {battery_text} at the last check"
    if handed_off:
        # A daemon started while the other computer holds the Peak has never
        # read a battery, so don't report 0% as though it had.
        tooltip = "Another computer has the Peak"
        if battery:
            tooltip += f" · {battery_text} at the last check"
    if connected and data.get("charge_eta_s"):
        tooltip = f"{tooltip} · full in {format_eta(data['charge_eta_s'])}"
    if connected and data.get("clean_due"):
        tooltip = f"{tooltip} · chamber due for a clean".strip(" ·")
        if css == "idle":
            # A wrench, not the word: "clean 65%" reads as "65% clean".
            css, text = "clean", f"{battery_text} \uf0ad"
    return json.dumps(
        {
            "text": text,
            "tooltip": tooltip,
            "class": css,
            "alt": state,
            "percentage": battery,
            "ui": ui,
        }
    )


def _seconds(value: Any) -> str:
    return f"{float(value):g}"


def demo_summary(result: dict) -> str:
    line = (
        f"Demo heat cycle on {result.get('name')}: {_seconds(result['preheat'])} s preheat, "
        f"{_seconds(result['session'])} s session (nothing is sent to the Peak)."
    )
    if result.get("stock_peak"):
        line += "\nNo Peak connected, so it plays on a stock Peak Pro."
    return line


def overlay_screen_value(raw: str) -> str:
    value = str(raw or "").strip()
    if value.lower() == "focused":
        return "focused"
    if not MONITOR_NAME.fullmatch(value):
        raise SystemExit("Give focused, or a monitor name like DP-2 (`hyprctl monitors` lists them)")
    return value


def find_light(saved: list[dict[str, Any]], target: str | None) -> dict[str, Any]:
    """A saved light by id, or by name when exactly one has it."""
    key = str(target or "").strip()
    if not key:
        raise SystemExit("Name the saved light (see `quickpuff light list`)")
    for light in saved:
        if light.get("id") == key:
            return light
    matches = [x for x in saved if str(x.get("name", "")).lower() == key.lower()]
    if len(matches) == 1:
        return matches[0]
    raise SystemExit(f"No saved light called {key!r} (see `quickpuff light list`)")


async def light_command(args: argparse.Namespace, raw: bool) -> int:
    if args.action == "save":
        if not args.target:
            raise SystemExit('Give it a name: quickpuff light save "Puffcon 2026"')
        entry = await call("save_light", {"index": args.index, "name": args.target})
        print(json.dumps(entry, indent=2) if raw else f"Saved {entry['name']} ({entry['id']})")
        return 0
    saved = (await call("status")).get("saved_lights") or []
    if args.action == "list":
        if raw:
            print(json.dumps(saved, indent=2))
        elif not saved:
            print("No saved lights yet. Put a mood on a profile, then: quickpuff light save NAME")
        for light in saved if not raw else []:
            colors = " ".join(light.get("colors") or [])
            print(f"{light['id']}  {light['name']:<24} {light.get('style', ''):<9} {colors}")
        return 0
    light = find_light(saved, args.target)
    if args.action == "apply":
        await call("apply_saved_light", {"id": light["id"], "index": args.index})
        print_status(await call("status"), raw)
    elif args.action == "rename":
        if not args.name:
            raise SystemExit("Give the new name: quickpuff light rename OLD NEW")
        await call("rename_saved_light", {"id": light["id"], "name": args.name})
        print(f"Renamed to {args.name}")
    elif args.action == "delete":
        await call("delete_saved_light", {"id": light["id"]})
        print(f"Deleted {light['name']}")
    return 0


async def async_main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="quickpuff",
        description="QuickPuff — Peak Pro and Proxy companion for Linux",
    )
    parser.add_argument("--json", action="store_true", help="Print raw JSON")
    parser.add_argument(
        "--no-start",
        action="store_true",
        help="Never start the daemon: if it isn't running, say so and fail (waybar still prints its disconnected JSON)",
    )
    parser.add_argument("--version", action="version", version=f"quickpuff {__version__}")
    sub = parser.add_subparsers(dest="cmd")

    daemon = sub.add_parser("daemon", help="Run the BLE daemon in the foreground")
    daemon.add_argument("--socket", type=Path, help="Socket path (default: $XDG_RUNTIME_DIR/quickpuff.sock)")
    daemon.add_argument(
        "--debug", action="store_true", help="Log in detail, and take the raw peek and poke commands (off otherwise)"
    )
    sub.add_parser("ping")
    scan = sub.add_parser("scan")
    scan.add_argument("--timeout", type=float, default=6)
    conn = sub.add_parser("connect")
    conn.add_argument("--name", default="")
    conn.add_argument("--mac", default="")
    sub.add_parser("disconnect")
    sub.add_parser("devices", help="The Peaks and Proxies QuickPuff knows; * is the connected one")
    switch = sub.add_parser("switch", help="Connect to another known device (no name: the last other one)")
    switch.add_argument("target", nargs="?", help="peak, proxy, part of its name, or its MAC")
    forget = sub.add_parser("forget", help="Drop a device from the list, with the settings it kept")
    forget.add_argument("target", help="peak, proxy, part of its name, or its MAC")
    sub.add_parser("status")
    sub.add_parser("refresh")
    sub.add_parser("waybar", help="One-shot status JSON for the bar widget")
    watch = sub.add_parser("watch", help="Stay connected and print the status as JSON each time it changes")
    watch.add_argument("--waybar", action="store_true", help="Print Waybar custom-module lines instead (see the README)")
    sub.add_parser("stats", help="Dab telemetry: today/week/month/year + lifetime")
    sub.add_parser("sync", help="Pull usage history from the Peak's own log")
    sub.add_parser("faults", help="Heater, battery and pairing faults the Peak recorded")
    sub.add_parser("doctor", help="Check Bluetooth, the daemon, the widget and your Peak, with fixes")

    heat = sub.add_parser("heat")
    heat.add_argument("action", choices=["start", "stop", "boost"])

    lantern = sub.add_parser("lantern")
    lantern.add_argument("action", choices=["on", "off"], nargs="?")
    lantern.add_argument("--timeout", type=float, help="Lantern auto-off in seconds (60–28800)")

    bright = sub.add_parser("brightness")
    bright.add_argument("level", type=int, nargs="?", help="0-255 applied to all zones")
    bright.add_argument("--base", type=int)
    bright.add_argument("--mid", type=int)
    bright.add_argument("--glass", type=int)
    bright.add_argument("--logo", type=int)

    prof = sub.add_parser("profile")
    prof.add_argument("index", type=int, nargs="?")
    step = prof.add_mutually_exclusive_group()
    step.add_argument("--next", action="store_true", help="Switch to the next heat profile")
    step.add_argument("--prev", action="store_true", help="Switch to the previous heat profile")
    prof.add_argument("--name")
    prof.add_argument("--temp-f", type=float)
    prof.add_argument("--temp-c", type=float)
    prof.add_argument("--time", type=float)
    prof.add_argument("--color")
    prof.add_argument("--vapor", help="smooth, bold, intense, extreme")
    prof.add_argument("--boost-temp", type=float, help="Boost Δ temperature in °F (0–36)")
    prof.add_argument("--boost-time", type=float, help="Boost extra seconds (0–60)")

    color = sub.add_parser("color", help="Set a heat profile's LED color")
    color.add_argument("hex", help="#rrggbb")
    color.add_argument("--index", type=int, help="Profile 0-3 (default: the selected one)")

    cycle = sub.add_parser("cycle", help="Have a heat profile's LED cycle through colors (the Peak animates it)")
    cycle.add_argument("style", help="fade, spin, breathe, disco, split, fill, lava, confetti")
    cycle.add_argument("colors", nargs="+", metavar="HEX", help="1-6 #rrggbb colors")
    cycle.add_argument("--speed", type=float, default=50, help="0-100 (default 50)")
    cycle.add_argument("--index", type=int, help="Profile 0-3 (default: the selected one)")
    cycle.add_argument("--inhale", action="store_true", help="Lights react while you inhale (firmware AG+)")

    light = sub.add_parser(
        "light",
        help="Save a profile's light off the Peak (e.g. an exclusive mood set in the Puffco app) and put it back later",
    )
    light.add_argument("action", choices=["list", "save", "apply", "rename", "delete"])
    light.add_argument("target", nargs="?", help="save: a name · apply/rename/delete: a saved light's id or name")
    light.add_argument("name", nargs="?", help="rename: the new name")
    light.add_argument("--index", type=int, help="Profile 0-3 (default: the selected one)")

    debug_only = "only with a daemon started with --debug (quickpuff daemon --debug)"
    peek = sub.add_parser("peek", help=f"Read a Lorax path; {debug_only}")
    peek.add_argument("path")
    peek.add_argument("--size", type=int, default=12)
    poke = sub.add_parser("poke", help=f"Write hex bytes to a Lorax path; {debug_only}")
    poke.add_argument("path")
    poke.add_argument("hex")

    stealth = sub.add_parser("stealth")
    stealth.add_argument("action", choices=["on", "off"])

    saver = sub.add_parser("saver", help="Rest the Peak 30 s after each session or 10 min idle: lantern off, Bluetooth let go until needed")
    saver.add_argument("action", choices=["on", "off"])

    handoff = sub.add_parser("handoff", help="Share the Peak with another computer: let go when this one locks, take it back when you return")
    handoff.add_argument("action", choices=["on", "off"])

    sub.add_parser("claim", help="Take the Peak from whichever computer has it")

    preserve = sub.add_parser("preserve", help="Battery Preservation: charge to 80%% only (on) or to 100%% (off)")
    preserve.add_argument("action", choices=["on", "off"])

    sessions = sub.add_parser("sessions", help="Recent dabs with their notes")
    sessions.add_argument("--limit", type=int, default=20)

    note = sub.add_parser("note", help="Add or edit the note on a dab (no text clears it)")
    note.add_argument("key", help="Session key from `quickpuff sessions`, like d1473")
    note.add_argument("text", nargs="*")

    limit = sub.add_parser("limit", help="Notify after N dabs in a day (0 turns it off)")
    limit.add_argument("count", type=int)

    recap = sub.add_parser("recap", help="This week so far, or turn the Sunday recap on or off")
    recap.add_argument("action", choices=["on", "off"], nargs="?")

    qtip = sub.add_parser("qtip", help="Q-tip reminder notification after each dab")
    qtip.add_argument("action", choices=["on", "off"])
    desk = sub.add_parser(
        "desk",
        help="The rest of the desk: the keyboard OLED counts down the heat-up, the room lights flash and the TV says when it's ready",
    )
    desk.add_argument("target", nargs="?", choices=["oled", "lights", "tv"])
    desk.add_argument("action", nargs="?", choices=["on", "off"])
    surprise = sub.add_parser("surprise", help="Give the profile you used a new light after each session")
    surprise.add_argument("action", choices=["on", "off"])

    ramp = sub.add_parser("ramp", help="Flavour first: a session that starts 40 °F low and finishes 20 °F hot")
    ramp_sub = ramp.add_subparsers(dest="ramp_cmd")
    for word in ("on", "off"):
        sw = ramp_sub.add_parser(word, help=f"Flavour first {word} for a heat profile")
        sw.add_argument("index", type=int, help="Heat profile, 0-3")
    ramp_probe = ramp_sub.add_parser("probe", help="One short test cycle to learn how this Peak takes a ramp")
    ramp_probe.add_argument("--yes", action="store_true", help="Yes, heat the Peak now (I'm next to it)")

    wrapped = sub.add_parser("wrapped", help="Your month, year or all time in sessions, Wrapped style")
    wrapped.add_argument("period", choices=["month", "year", "all"], nargs="?", default="month")
    wrapped.add_argument("--show", action="store_true", help="Play it on screen as an animated recap (saves the card to ~/Pictures/Puffco Wrapped)")

    theme_light = sub.add_parser("theme-light", help="Light the lantern in your desktop theme's colours (Omarchy, or pywal), and follow theme changes")
    theme_light.add_argument("action", choices=["on", "off"])

    visualizer = sub.add_parser("visualizer", help="The lantern dances to what's playing: the Peak's own animation at the music's tempo")
    visualizer.add_argument("action", choices=["on", "off"])

    music_light = sub.add_parser("music-light", help="Light the lantern in the colours of the album art playing (overrides the theme light)")
    music_light.add_argument("action", choices=["on", "off"])

    clean = sub.add_parser("clean", help="Chamber-clean reminder after N dabs")
    clean.add_argument("action", choices=["done"], nargs="?", help="Reset the countdown after you clean")
    clean.add_argument("--every", type=int, help="Remind every N dabs (10–100, steps of 10)")

    name = sub.add_parser("name", help="Rename the Peak")
    name.add_argument("value", nargs="?", help="New device name")

    ready_anim = sub.add_parser("ready-anim", help="What plays on screen when the Peak is ready")
    ready_anim.add_argument("value", nargs="?", choices=list(READY_ANIMATIONS))

    showtime = sub.add_parser("showtime", help="The heat-up overlay: off, a card in the corner, or the full stage")
    showtime.add_argument("value", nargs="?", choices=list(SHOWTIME_MODES))

    motion = sub.add_parser("motion", help="How much the panel and bar animate: full, or calm (no flourishes)")
    motion.add_argument("value", nargs="?", choices=list(MOTION_MODES))

    sounds = sub.add_parser("sounds", help="The overlays' sounds on or off, and how loud")
    sounds.add_argument("value", nargs="?", choices=["on", "off"])
    sounds.add_argument("--volume", type=int, metavar="0-100", help="How loud (default 70)")

    overlay_screen = sub.add_parser("overlay-screen", help="Which monitor the overlays play on")
    overlay_screen.add_argument("value", nargs="?", metavar="focused|NAME", help="focused (the default), or a monitor name like DP-2")

    demo = sub.add_parser("demo", help="Play a pretend heat cycle on the bar and panel; nothing is sent to the Peak")
    demo.add_argument("action", nargs="?", choices=["stop"], metavar="stop", help="End a demo early")
    demo.add_argument("--profile", type=int, metavar="N", help="Profile 0-3 (default: the selected one)")
    demo.add_argument("--preheat", type=float, metavar="S", help="Seconds of preheat (default 12, at least 6)")
    demo.add_argument("--session", type=float, metavar="S", help="Seconds at temperature (default 20)")
    demo.add_argument("--cooldown", type=float, metavar="S", help="Seconds of cooling down (default 6)")
    demo.add_argument("--notify", action="store_true", help="Send the ready notification too")
    demo.add_argument("--no-badge", action="store_true", help="Leave off the DEMO badge, for filming")

    units = sub.add_parser("units")
    units.add_argument("value", choices=["F", "C", "f", "c"])

    sub.add_parser("battery", help="Flash battery level on the Peak")
    sub.add_parser("off")
    reset = sub.add_parser("factory-reset")
    reset.add_argument("--yes", action="store_true")

    args = parser.parse_args(argv)
    raw = args.json
    cmd = args.cmd
    global _start_daemon
    _start_daemon = not args.no_start

    if cmd is None:
        parser.print_help()
        return 0
    if cmd == "doctor":
        # Runs without starting the daemon: it's for when things are broken.
        from .doctor import format_report, gather

        checks = await gather()
        if raw:
            print(json.dumps([check.__dict__ for check in checks], indent=2))
        else:
            print(format_report(checks))
        return 1 if any(check.ok is False for check in checks) else 0
    if cmd == "daemon":
        # Reached only when an option came before it (`quickpuff --json
        # daemon`); main() hands a leading `daemon` straight over.
        from .daemon import amain as daemon_amain

        daemon_argv = ["--debug"] if args.debug else []
        if args.socket:
            daemon_argv += ["--socket", str(args.socket)]
        return await daemon_amain(daemon_argv)

    if cmd == "ping":
        print_status_raw = await call("ping")
        print(json.dumps(print_status_raw, indent=2) if raw else f"quickpuff daemon pid {print_status_raw.get('pid')}")
    elif cmd == "scan":
        result = await call("scan", {"timeout": args.timeout}, timeout=max(45, args.timeout + 25))
        if raw:
            print(json.dumps(result, indent=2))
        else:
            devices = result.get("devices") or []
            if not devices:
                print("No Peak Pro or Proxy found. Wake it and keep it near the PC.")
                return 0
            for d in devices:
                rssi = f"  rssi {d['rssi']}" if d.get("rssi") else ""
                print(f"{d.get('name') or 'Puffco':<20} {d.get('address')}{rssi}")
    elif cmd == "connect":
        print_status(
            await call(
                "connect",
                {"device_name": args.name, "device_mac": args.mac},
                timeout=90,
            ),
            raw,
        )
    elif cmd == "disconnect":
        print_status(await call("disconnect"), raw)
    elif cmd == "devices":
        result = await call("devices")
        if raw:
            print(json.dumps(result, indent=2))
        else:
            print_devices(result.get("devices") or [])
    elif cmd == "switch":
        target = pick_device((await call("devices")).get("devices") or [], args.target)
        if target.get("current"):
            print(f"Already on {target.get('name') or target.get('mac')}")
            return 0
        print_status(
            await call("connect", {"device_mac": target.get("mac") or "", "device_name": target.get("name") or ""}, timeout=90),
            raw,
        )
    elif cmd == "forget":
        target = pick_device((await call("devices")).get("devices") or [], args.target)
        result = await call("forget_device", {"serial": target.get("serial") or "", "mac": target.get("mac") or ""})
        if raw:
            print(json.dumps(result, indent=2))
        else:
            print(f"Forgot {target.get('name') or target.get('mac')}")
    elif cmd == "status":
        # Marks someone as watching, so the daemon polls the Peak at full speed.
        print_status(await call("status", {"watch": True}), raw)
    elif cmd == "refresh":
        print_status(await call("refresh", timeout=20), raw)
    elif cmd == "waybar":
        try:
            data = await call("status", timeout=5)
        except (Exception, SystemExit):
            # call() says "not running" by exiting; the bar still wants its JSON.
            data = {"connected": False}
        print_waybar(data)
    elif cmd == "watch":
        return await watch_command(args.waybar)
    elif cmd == "stats":
        print_stats(await call("stats", timeout=10), raw)
    elif cmd == "sync":
        result = await call("sync_usage", None, 1800.0)
        print(f"Read {result['read']} log entries from the Peak, {result['added']} new sessions.")
    elif cmd == "faults":
        result = await call("faults", None, 900.0)
        if raw:
            print(json.dumps(result, indent=2))
        elif not result["faults"]:
            print("No faults recorded.")
        else:
            from datetime import datetime

            for fault in result["faults"]:
                ts = fault.get("ts")
                when = datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M") if ts else "before last restart"
                print(f"  {when:<20} {fault['label']}")
    elif cmd == "heat":
        if args.action == "start":
            warning = low_battery_heat_warning(await call("status"))
            if warning:
                print(warning, file=sys.stderr)
        await call(f"{args.action}_heat")
        print_status(await call("status"), raw)
    elif cmd == "lantern":
        if args.timeout is not None:
            await call("set_lantern_timeout", {"seconds": args.timeout})
        if args.action == "on":
            await call("start_lantern")
        elif args.action == "off":
            await call("stop_lantern")
        elif args.timeout is None:
            raise SystemExit("Give on, off, or --timeout SECONDS")
        print_status(await call("status"), raw)
    elif cmd == "brightness":
        payload = {}
        if args.level is not None:
            payload["level"] = args.level
        for key in ("base", "mid", "glass", "logo"):
            value = getattr(args, key)
            if value is not None:
                payload[key] = value
        if not payload:
            raise SystemExit("Give a level or --base/--mid/--glass/--logo")
        print(json.dumps(await call("set_brightness", payload), indent=2 if raw else None, default=str))
    elif cmd == "profile":
        if args.next or args.prev:
            result = await call("step_profile", {"delta": 1 if args.next else -1})
            print(json.dumps(result) if raw else result.get("name", ""))
            return 0
        if args.index is None:
            print_status(await call("status"), raw)
            return 0
        editing = any(
            [
                args.name,
                args.temp_c is not None,
                args.temp_f is not None,
                args.time is not None,
                args.color,
                args.vapor,
                args.boost_temp is not None,
                args.boost_time is not None,
            ]
        )
        # Selecting first flashes the stock profile colour (medium = green)
        # over the paint we haven't written yet. Paint, then select.
        if not editing:
            await call("set_profile", {"index": args.index})
        if args.name:
            await call("set_profile_name", {"index": args.index, "name": args.name})
        if args.temp_c is not None:
            await call("set_profile_temp", {"index": args.index, "celsius": args.temp_c})
        if args.temp_f is not None:
            await call("set_profile_temp", {"index": args.index, "fahrenheit": args.temp_f})
        if args.time is not None:
            await call("set_profile_time", {"index": args.index, "seconds": args.time})
        if args.color:
            await call("set_profile_color", {"index": args.index, "hex": args.color})
        if args.vapor:
            await call("set_profile_vapor", {"index": args.index, "name": args.vapor})
        if args.boost_temp is not None or args.boost_time is not None:
            payload: dict[str, Any] = {"index": args.index}
            if args.boost_temp is not None:
                payload["temp_f"] = args.boost_temp
            if args.boost_time is not None:
                payload["seconds"] = args.boost_time
            await call("set_profile_boost", payload)
        if editing:
            await call("set_profile", {"index": args.index})
        print_status(await call("status"), raw)
    elif cmd == "color":
        await call("set_profile_color", {"index": args.index, "hex": args.hex})
        print_status(await call("status"), raw)
    elif cmd == "cycle":
        await call("set_profile_cycle", {
            "index": args.index,
            "style": args.style,
            "colors": args.colors,
            "tempo": max(0.0, min(100.0, args.speed)) / 100,
            "inhale": args.inhale,
        })
        print_status(await call("status"), raw)
    elif cmd == "light":
        return await light_command(args, raw)
    elif cmd == "peek":
        print(json.dumps(await call("peek", {"path": args.path, "size": args.size}), indent=2 if raw else None, default=str))
    elif cmd == "poke":
        print(json.dumps(await call("poke", {"path": args.path, "hex": args.hex}), indent=2 if raw else None, default=str))
    elif cmd == "stealth":
        await call("set_stealth", {"enable": args.action == "on"})
        print_status(await call("status"), raw)
    elif cmd == "saver":
        await call("set_battery_saver", {"enable": args.action == "on"})
        print_status(await call("status"), raw)
    elif cmd == "handoff":
        await call("set_handoff", {"enable": args.action == "on"})
        print_status(await call("status"), raw)
    elif cmd == "claim":
        print_status(await call("claim"), raw)
    elif cmd == "preserve":
        result = await call("set_max_charge", {"preserve": args.action == "on"})
        limit = result.get("max_charge")
        if raw:
            print(json.dumps(result))
        else:
            print(f"Charging stops at {round(limit)}%." if limit is not None else "Couldn't read the charge limit back.")
    elif cmd == "sessions":
        result = await call("sessions", {"limit": args.limit})
        if raw:
            print(json.dumps(result, indent=2))
        else:
            print_sessions(result, str(load_config().get("units") or "F").upper())
    elif cmd == "note":
        result = await call("set_note", {"key": args.key, "text": " ".join(args.text)})
        if raw:
            print(json.dumps(result, indent=2))
        else:
            print("Note saved." if result.get("note") else "Note cleared.")
    elif cmd == "limit":
        result = await call("set_daily_limit", {"limit": args.count})
        if raw:
            print(json.dumps(result))
        else:
            print(f"Daily limit: {result['daily_limit']} dabs." if result["daily_limit"] else "Daily limit off.")
    elif cmd == "recap":
        if args.action:
            result = await call("set_weekly_recap", {"enable": args.action == "on"})
            print(json.dumps(result) if raw else f"Weekly recap {'on' if result['weekly_recap'] else 'off'}.")
        else:
            result = await call("recap")
            print(json.dumps(result, indent=2) if raw else result["body"])
    elif cmd == "qtip":
        await call("set_qtip_reminder", {"enable": args.action == "on"})
        print_status(await call("status"), raw)
    elif cmd == "desk":
        if args.target and args.action:
            result = await call("set_desk", {"target": args.target, "enable": args.action == "on"})
        elif args.target:
            raise SystemExit(f"Say on or off: quickpuff desk {args.target} on")
        else:
            result = {"desk": (await call("status")).get("desk") or {}}
        if raw:
            print(json.dumps(result, indent=2))
        else:
            print_desk(result["desk"])
    elif cmd == "surprise":
        result = await call("set_surprise", {"enable": args.action == "on"})
        print(json.dumps(result) if raw else f"Surprise me: {args.action}")
    elif cmd == "ramp":
        if args.ramp_cmd in ("on", "off"):
            result = await call("set_ramp", {"index": args.index, "on": args.ramp_cmd == "on"})
        elif args.ramp_cmd == "probe":
            if not args.yes:
                raise SystemExit("This heats the Peak for about a minute. Run `quickpuff ramp probe --yes` when you're next to it.")
            result = await call("ramp_probe", {"confirm": True}, timeout=240)
            print(json.dumps(result) if raw else (
                f"Probe done: this Peak takes temperature changes by {result['method']} "
                f"(asked {result['asked_f']}°F, it read back {result['readback_f']}°F, heater rose {result['heater_rise_f']}°F)"))
            return
        else:
            result = await call("status", {})
        if raw:
            print(json.dumps({k: result.get(k) for k in ("ramps", "ramp_method", "ramp_probed")}))
        else:
            print(ramp_text(result))
    elif cmd == "wrapped":
        result = await call("wrapped", {"period": args.period, "show": args.show})
        print(json.dumps(result) if raw else wrapped_text(result))
    elif cmd == "visualizer":
        result = await call("set_visualizer", {"enable": args.action == "on"})
        print(json.dumps(result) if raw else f"Visualiser: {args.action} (it listens to your desktop's sound, never kept, and lights the lantern while music plays)")
    elif cmd in ("theme-light", "music-light"):
        key = cmd.replace("-", "_")
        result = await call(f"set_{key}", {"enable": args.action == "on"})
        label = "Theme light" if cmd == "theme-light" else "Music light"
        print(json.dumps(result) if raw else f"{label}: {args.action} (the lantern follows within a few seconds)")
    elif cmd == "clean":
        if args.every is not None:
            await call("set_clean_every", {"dabs": args.every})
        if args.action == "done":
            await call("mark_cleaned")
        if args.every is None and args.action is None:
            data = await call("status")
            if raw:
                print(json.dumps(data, indent=2, default=str))
            elif data.get("clean_due"):
                print(f"Clean due  (every {data.get('clean_every')} dabs)")
            else:
                print(f"{data.get('clean_remaining')} dabs left  (every {data.get('clean_every')})")
            return 0
        print_status(await call("status"), raw)
    elif cmd == "name":
        if not args.value:
            print_status(await call("status"), raw)
            return 0
        print_status(await call("set_device_name", {"name": args.value}), raw)
    elif cmd == "ready-anim":
        cfg = load_config()
        if args.value is None:
            print(cfg.get("ready_animation", "rocket"))
            return 0
        cfg["ready_animation"] = args.value
        _save_settings(cfg)
        print(f"Ready animation: {args.value}")
    elif cmd == "showtime":
        cfg = load_config()
        if args.value is None:
            print(cfg.get("showtime") or DEFAULTS["showtime"])
            return 0
        cfg["showtime"] = args.value
        _save_settings(cfg)
        print(f"Showtime: {args.value}")
    elif cmd == "motion":
        cfg = load_config()
        if args.value is None:
            print(cfg.get("motion") if cfg.get("motion") in MOTION_MODES else DEFAULTS["motion"])
            return 0
        cfg["motion"] = args.value
        _save_settings(cfg)
        print(f"Motion: {args.value}")
    elif cmd == "sounds":
        cfg = load_config()
        if args.value is None and args.volume is None:
            print(f"{'on' if _switched_on(cfg.get('sounds')) else 'off'}, volume {clamp_volume(cfg.get('sound_volume'))}")
            return 0
        if args.value is not None:
            cfg["sounds"] = args.value == "on"
        if args.volume is not None:
            cfg["sound_volume"] = clamp_volume(args.volume)
        _save_settings(cfg)
        print(f"Sounds {'on' if _switched_on(cfg.get('sounds')) else 'off'}, volume {clamp_volume(cfg.get('sound_volume'))}")
    elif cmd == "overlay-screen":
        cfg = load_config()
        if args.value is None:
            print(cfg.get("overlay_screen") or DEFAULTS["overlay_screen"])
            return 0
        cfg["overlay_screen"] = overlay_screen_value(args.value)
        _save_settings(cfg)
        where = "the focused monitor" if cfg["overlay_screen"] == "focused" else cfg["overlay_screen"]
        print(f"Overlays play on {where}")
    elif cmd == "demo":
        if args.action == "stop":
            result = await call("demo_stop")
            print(json.dumps(result) if raw else ("Demo stopped." if result.get("stopped") else "No demo is playing."))
            return 0
        payload = {"notify": args.notify, "badge": not args.no_badge}
        for key in ("profile", "preheat", "session", "cooldown"):
            if getattr(args, key) is not None:
                payload[key] = getattr(args, key)
        result = await call("demo", payload)
        print(json.dumps(result, indent=2) if raw else demo_summary(result))
    elif cmd == "units":
        cfg = load_config()
        cfg["units"] = args.value.upper()
        _save_settings(cfg)
        print(f"Units set to °{cfg['units']}")
    elif cmd == "battery":
        await call("show_battery")
    elif cmd == "off":
        await call("power_off")
    elif cmd == "factory-reset":
        if not args.yes:
            raise SystemExit("Refusing to factory reset without --yes")
        await call("factory_reset")
    return 0


def main(argv: list[str] | None = None) -> None:
    argv = argv if argv is not None else sys.argv[1:]
    if argv and argv[0] == "daemon":
        from .daemon import main as daemon_main

        # Its own options only: handed the whole command line, the daemon's
        # parser stopped at the word "daemon", so `quickpuff daemon --debug`
        # never started.
        daemon_main(argv[1:])
        return
    raise SystemExit(asyncio.run(async_main(argv)))


if __name__ == "__main__":
    main()


def wrapped_text(w: dict) -> str:
    """Wrapped as a few plain lines."""
    if not w.get("sessions"):
        return f"{w.get('label', '')}: no sessions yet."
    lines = [f"QuickPuff Wrapped · {w['label']}", f"  {w['sessions']} sessions over {w['days_active']} days"]
    if w.get("previous"):
        change = round((w["sessions"] - w["previous"]) / w["previous"] * 100)
        lines[-1] += f" ({change:+d}% on the same stretch of the period before)"
    lines.append(f"  Longest streak: {w['best_streak']} days in a row · busiest day {w['busiest_day']['date']} ({w['busiest_day']['count']})")
    if w.get("top_profile"):
        top = w["top_profile"]
        lines.append(f"  Favourite profile: {top['name']} ({round(top['share'] * 100)}% of sessions)")
    lines.append(f"  Favourite time: {w['top_weekday']}s around {w['top_hour']:02d}:00")
    if w.get("hottest"):
        lines.append(f"  Hottest session: {w['hottest']['temp_f']}°F · average heat-up {w.get('avg_heatup_s') or '?'} s")
    lines.append(f"  You're a {w['personality']['title']}: {w['personality']['line']}")
    return "\n".join(lines)


def ramp_text(status: dict) -> str:
    """Which profiles start low and finish hot."""
    lines = ["Flavour first: starts 40 °F under the profile, finishes 20 °F hot"]
    if status.get("ramp_method") != "live":
        lines.append("  (by Boost, so only the hot finish: run `quickpuff ramp probe --yes` once, next to the Peak, to check for the low start)")
    names = {p.get("index"): p.get("name") for p in status.get("profiles") or [] if isinstance(p, dict)}
    shown = status.get("ramps") or {}
    for index in range(4):
        name = names.get(index) or f"P{index}"
        lines.append(f"  {index} {name}: " + ("on" if shown.get(str(index)) else "off"))
    return "\n".join(lines)
