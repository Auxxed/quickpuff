"""Bluetooth switched off on this computer.

No connect can work until it is back on, so the daemon says so plainly and
waits for the adapter instead of running its connect rounds against it.
"""

import asyncio

import pytest

from quickpuff import bluez
from quickpuff.daemon import QuickPuffDaemon

PEAK = "AA:BB:CC:DD:EE:FF"


def problem(monkeypatch, adapters, configured=""):
    async def list_adapters():
        if isinstance(adapters, Exception):
            raise adapters
        return adapters

    monkeypatch.setattr(bluez, "list_adapters", list_adapters)
    monkeypatch.setattr(bluez, "load_config", lambda: {"adapter": configured})
    return asyncio.run(bluez.radio_problem())


def adapter(name, powered):
    return {"name": name, "powered": powered}


def test_a_powered_adapter_is_no_problem(monkeypatch):
    assert problem(monkeypatch, [adapter("hci0", False), adapter("hci1", True)]) == ""


def test_every_adapter_off_says_bluetooth_is_off(monkeypatch):
    assert "Bluetooth is off" in problem(monkeypatch, [adapter("hci0", False)])


def test_the_chosen_adapter_being_off_counts_even_if_another_is_on(monkeypatch):
    found = [adapter("hci0", False), adapter("hci1", True)]
    assert "Bluetooth is off" in problem(monkeypatch, found, "hci0")


def test_a_missing_adapter_is_named(monkeypatch):
    assert "hci1 isn't there" in problem(monkeypatch, [adapter("hci0", True)], "hci1")
    assert "No Bluetooth adapter" in problem(monkeypatch, [])


def test_an_unreadable_adapter_list_lets_the_connect_try(monkeypatch):
    assert problem(monkeypatch, OSError("no system bus")) == ""


def test_an_adapter_that_went_off_is_chosen_afresh(monkeypatch):
    monkeypatch.setattr(bluez, "_adapter_path", "/org/bluez/hci0")
    assert problem(monkeypatch, [adapter("hci0", False), adapter("hci1", True)]) == ""
    assert bluez._adapter_path is None


def test_connect_stops_before_the_agent_and_the_radio(monkeypatch):
    from quickpuff import agent
    from quickpuff.ble import PuffcoBLE

    async def off():
        return "Bluetooth is off on this computer. Turn it on and try again."

    def never(*args, **kwargs):
        raise AssertionError("tried to use the radio while it is off")

    monkeypatch.setattr(bluez, "radio_problem", off)
    monkeypatch.setattr(agent, "PairingAgent", never)
    ble = PuffcoBLE(device_mac=PEAK)
    monkeypatch.setattr(ble, "_gatt_connect", never)
    with pytest.raises(bluez.RadioOff, match="Bluetooth is off"):
        asyncio.run(ble.connect())
    with pytest.raises(bluez.RadioOff):
        asyncio.run(ble.scan(timeout=1))


def test_reconnect_waits_for_the_radio_instead_of_trying(tmp_path, monkeypatch):
    import quickpuff.daemon as qd

    d = QuickPuffDaemon(sock=tmp_path / "quickpuff.sock")
    d._handoff = False
    d._want_connected = True
    checks, tries, waits, seen = [], [], [], []
    real_sleep = asyncio.sleep

    async def fake_sleep(seconds):
        waits.append(seconds)
        await real_sleep(0)

    async def radio_problem():
        checks.append(True)
        return "Bluetooth is off" if len(checks) < 50 else ""

    async def fake_connect(name, mac):
        tries.append(len(checks))
        if len(tries) == 1:
            raise bluez.RadioOff("Bluetooth is off")
        d.device = type("Linked", (), {"is_connected": True})()

    async def observe(event, data):
        seen.append(data["bluetooth_off"])

    monkeypatch.setattr(qd.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(bluez, "radio_problem", radio_problem)
    d._connect = fake_connect
    d._broadcast_event = observe

    async def scenario():
        d._schedule_reconnect()
        await d._reconnect_task

    asyncio.run(scenario())
    # One try found it off; the next came only once it was back on.
    assert tries == [0, 50]
    assert seen == [True, False]
    assert waits == [2.0] + [qd.RADIO_CHECK_S] * 50 + [2.0]
    assert d.status["bluetooth_off"] is False


def test_the_bar_tooltip_says_bluetooth_is_off():
    import json

    from quickpuff.cli import waybar_json

    out = json.loads(waybar_json({"connected": False, "bluetooth_off": True}))
    assert out["tooltip"] == "Bluetooth is off"
    assert out["class"] == "disconnected"
