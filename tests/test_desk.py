"""The rest of the desk: the OLED following the cycle, the lights and the TV on
the ready notification, the switches, and the omarchy-shell calls themselves."""

import asyncio
import os
import stat
from pathlib import Path

import pytest

import quickpuff.desk as desk_mod
from quickpuff.constants import OperatingState
from quickpuff.daemon import QuickPuffDaemon
from quickpuff.desk import Desk
from quickpuff.paths import load_config

IDLE = int(OperatingState.IDLE)
PREHEAT = int(OperatingState.HEAT_CYCLE_PREHEAT)
ACTIVE = int(OperatingState.HEAT_CYCLE_ACTIVE)
FADE = int(OperatingState.HEAT_CYCLE_FADE)

PROFILES = [
    {"index": 0, "name": "Low", "temp_f": 470, "color": "#FF4FA3"},
    {"index": 2, "name": "High", "temp_f": 530, "color": "#ff6a1a"},
]


def install(*keys):
    for key in keys:
        plugin = desk_mod.plugins_dir() / desk_mod.TARGETS[key][0]
        plugin.mkdir(parents=True, exist_ok=True)
        (plugin / "manifest.json").write_text("{}")


def status(state, connected=True, current=2):
    return {"connected": connected, "operating_state_id": state, "current_profile": current, "profiles": PROFILES}


class Recorder:
    """A Desk whose calls are written down instead of run."""

    def __init__(self, settings):
        self.calls = []
        self.desk = Desk(settings, spawn=lambda coro: coro.close())
        self.desk._call = lambda key, method, *args: self.calls.append((key, method, *args))


ALL_ON = {"oled": True, "lights": True, "tv": True}


def test_the_oled_follows_the_cycle_once_each_way():
    install("oled")
    r = Recorder(ALL_ON)
    for state in (IDLE, PREHEAT, PREHEAT, ACTIVE, ACTIVE, FADE, FADE, IDLE, IDLE):
        r.desk.observe(status(state))
    assert r.calls == [("oled", "peak", "on"), ("oled", "peak", "off")]


def test_the_oled_lets_go_when_the_peak_drops_mid_cycle():
    install("oled")
    r = Recorder(ALL_ON)
    r.desk.observe(status(ACTIVE))
    r.desk.observe(status(ACTIVE, connected=False))
    assert r.calls == [("oled", "peak", "on"), ("oled", "peak", "off")]


def test_a_cooling_peak_alone_does_not_take_the_oled():
    install("oled")
    r = Recorder(ALL_ON)
    for state in (FADE, IDLE):
        r.desk.observe(status(state))
    assert r.calls == []


def test_nothing_is_called_while_switched_off_or_not_installed():
    install("oled", "lights")
    off = Recorder({})
    for state in (PREHEAT, ACTIVE, IDLE):
        off.desk.observe(status(state))
    off.desk.ready("Peak is ready", "#ff6a1a")
    assert off.calls == []
    # Switched on, but the TV plugin isn't there.
    r = Recorder({"tv": True})
    r.desk.ready("Peak is ready", "#ff6a1a")
    assert r.calls == []


def test_ready_flashes_the_lights_and_toasts_the_tv():
    install("lights", "tv")
    r = Recorder(ALL_ON)
    r.desk.ready("Peak Pro is ready · 530°F", "#ff6a1a")
    assert r.calls == [("lights", "flash", "#ff6a1a", "3"), ("tv", "toast", "Peak Pro is ready · 530°F")]


def test_no_colour_no_flash_and_the_toast_is_plain_and_short():
    install("lights", "tv")
    r = Recorder(ALL_ON)
    r.desk.ready("Peak\nis\x1b ready" + "!" * 300, None)
    assert len(r.calls) == 1
    key, method, text = r.calls[0]
    assert (key, method) == ("tv", "toast")
    assert text.isprintable() and len(text) == desk_mod.TOAST_MAX and text.startswith("Peak is  ready")


def test_switching_the_oled_off_mid_session_hands_it_back():
    install("oled")
    r = Recorder(ALL_ON)
    r.desk.observe(status(PREHEAT))
    r.desk.set("oled", False)
    r.desk.observe(status(IDLE))
    assert r.calls == [("oled", "peak", "on"), ("oled", "peak", "off")]
    with pytest.raises(ValueError):
        r.desk.set("toaster", True)


def test_settings_take_only_real_trues():
    assert Desk({"oled": True, "lights": "yes", "tv": 1}, spawn=None).settings() == {
        "oled": True,
        "lights": False,
        "tv": False,
    }
    assert Desk(["junk"], spawn=None).settings() == {"oled": False, "lights": False, "tv": False}


def test_profile_colour():
    assert desk_mod.profile_color(status(ACTIVE, current=0)) == "#ff4fa3"
    assert desk_mod.profile_color(status(ACTIVE, current=1)) is None
    assert desk_mod.profile_color({"current_profile": 0, "profiles": [{"index": 0, "color": "red"}]}) is None
    assert desk_mod.profile_color({}) is None


def test_fields_say_what_is_installed_and_on():
    install("tv")
    assert Desk({"tv": True, "oled": True}, spawn=None).fields() == {
        "desk": {
            "oled": {"installed": False, "on": True},
            "lights": {"installed": False, "on": False},
            "tv": {"installed": True, "on": True},
        }
    }


# --------------------------------------------------------------- the daemon


def daemon(tmp_path):
    d = QuickPuffDaemon(sock=tmp_path / "quickpuff.sock")
    d._desktop_notify = lambda title, body, urgency="normal": None
    d.desk_calls = []
    d.desk._call = lambda key, method, *args: d.desk_calls.append((key, method, *args))
    return d


def test_set_desk_saves_and_shows_the_switch(tmp_path):
    install("lights")
    d = daemon(tmp_path)

    async def go():
        return await d.handle("set_desk", {"target": "lights", "enable": True})

    result = asyncio.run(go())
    assert result["desk"]["lights"] == {"installed": True, "on": True}
    assert load_config()["desk"] == {"oled": False, "lights": True, "tv": False}
    assert d.status["desk"]["lights"]["on"] is True
    # Read back by the next daemon.
    assert daemon(tmp_path).desk.settings()["lights"] is True
    with pytest.raises(ValueError):
        asyncio.run(d.handle("set_desk", {"target": "toaster", "enable": True}))


def test_every_status_sent_out_passes_the_desk(tmp_path):
    install("oled")
    d = daemon(tmp_path)
    d.desk.set("oled", True)

    async def go():
        for state in (PREHEAT, ACTIVE, FADE, IDLE):
            d.status.update(status(state))
            await d._broadcast_event("status", d.status)

    asyncio.run(go())
    assert d.desk_calls == [("oled", "peak", "on"), ("oled", "peak", "off")]


def test_the_ready_notification_flashes_the_profile_colour_and_toasts_the_temperature(tmp_path):
    install("lights", "tv")
    d = daemon(tmp_path)
    d.desk.set("lights", True)
    d.desk.set("tv", True)
    d.status.update(status(ACTIVE))
    d.status["device_name"] = "Onyx"
    asyncio.run(d._notify_ready(temp_f=530))
    assert d.desk_calls == [("lights", "flash", "#ff6a1a", "3"), ("tv", "toast", "Onyx is ready · 530°F")]


def test_a_demo_plays_the_desk_too(tmp_path, monkeypatch):
    import quickpuff.daemon as daemon_mod

    install("oled", "lights")
    monkeypatch.setattr(daemon_mod, "DEMO_TICK_S", 0.01)
    d = daemon(tmp_path)
    d.desk.set("oled", True)
    d.desk.set("lights", True)

    async def go():
        await d.handle("demo", {"preheat": 6, "session": 0.2, "cooldown": 0.1, "notify": True})
        await asyncio.wait_for(d._demo_task, 30)

    # Speed the demo's clock up rather than wait out its preheat.
    real = daemon_mod.time.monotonic
    start = real()
    monkeypatch.setattr(daemon_mod.time, "monotonic", lambda: start + (real() - start) * 40)
    asyncio.run(go())
    keys = [(key, method) for key, method, *_ in d.desk_calls]
    assert keys == [("oled", "peak"), ("lights", "flash"), ("oled", "peak")]
    assert d.desk_calls[0][2] == "on" and d.desk_calls[-1][2] == "off"


# ------------------------------------------------------------ the real calls


def fake_shell(tmp_path):
    log = tmp_path / "calls.log"
    script = tmp_path / "omarchy-shell"
    script.write_text(f'#!/bin/sh\necho "$OMARCHY_PATH $*" >> {log}\n')
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    return script, log


def test_calls_run_omarchy_shell_quietly_in_order(tmp_path, monkeypatch):
    install("oled", "tv")
    script, log = fake_shell(tmp_path)
    monkeypatch.setattr(desk_mod, "OMARCHY_SHELL", str(script))
    monkeypatch.delenv("OMARCHY_PATH", raising=False)

    async def go():
        tasks = []
        d = Desk(ALL_ON, spawn=lambda coro: tasks.append(asyncio.ensure_future(coro)))
        d.observe(status(PREHEAT))
        d.observe(status(IDLE))
        d.ready("Peak is ready", None)
        await asyncio.gather(*tasks)

    asyncio.run(go())
    oled = desk_mod.TARGETS["oled"][1]
    lines = log.read_text().splitlines()
    # In order for each plugin; different plugins don't wait on each other.
    assert [line for line in lines if oled in line] == [
        f"/usr/share/omarchy -q {oled} peak on",
        f"/usr/share/omarchy -q {oled} peak off",
    ]
    assert "/usr/share/omarchy -q tv toast Peak is ready" in lines


def test_a_missing_or_wedged_omarchy_shell_is_survived(tmp_path, monkeypatch):
    install("tv")
    monkeypatch.setattr(desk_mod, "OMARCHY_SHELL", str(tmp_path / "nowhere"))

    async def run_once():
        tasks = []
        d = Desk(ALL_ON, spawn=lambda coro: tasks.append(asyncio.ensure_future(coro)))
        d.ready("Peak is ready", None)
        await asyncio.gather(*tasks)

    asyncio.run(run_once())

    slow = tmp_path / "slow-shell"
    slow.write_text("#!/bin/sh\nexec sleep 30\n")
    slow.chmod(0o755)
    monkeypatch.setattr(desk_mod, "OMARCHY_SHELL", str(slow))
    monkeypatch.setattr(desk_mod, "CALL_TIMEOUT_S", 0.2)
    asyncio.run(asyncio.wait_for(run_once(), 5))


def test_plugins_dir_follows_xdg_config_home():
    assert desk_mod.plugins_dir() == Path(os.environ["XDG_CONFIG_HOME"]) / "omarchy/plugins"
