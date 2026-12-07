"""A system bus is connected in one place, and closed when that attempt fails.

Leaving the connection open was how a dropped link leaked a StartNotify
session per drop, and the same shape is still in the connect path: the bus
is disconnected on the replies BlueZ bothers to return as errors, and not
when the call itself raises or is cancelled.
"""

import asyncio
from pathlib import Path

import pytest

from quickpuff import agent as agent_module
from quickpuff import bluez
from quickpuff.agent import PairingAgent
from quickpuff.ble import PuffcoBLE
from quickpuff.constants import LoraxService
from quickpuff.daemon import QuickPuffDaemon

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src" / "quickpuff"

opened: list = []


class FakeMessageBus:
    """Stands in for dbus_fast's bus. The call after connect fails."""

    def __init__(self, *args, **kwargs):
        opened.append(self)
        self.disconnected = False

    async def connect(self):
        return self

    def disconnect(self):
        self.disconnected = True

    async def call(self, *args, **kwargs):
        raise RuntimeError("dbus call failed")

    def export(self, *args, **kwargs):
        raise RuntimeError("export failed")

    async def introspect(self, *args, **kwargs):
        raise RuntimeError("introspect failed")


def _patch_bus(monkeypatch):
    opened.clear()
    monkeypatch.setattr(bluez, "MessageBus", FakeMessageBus)
    monkeypatch.setattr("dbus_fast.aio.MessageBus", FakeMessageBus)
    # Present before buses were opened in open_bus(); absent after.
    monkeypatch.setattr(agent_module, "MessageBus", FakeMessageBus, raising=False)


def test_message_bus_is_only_opened_in_open_bus():
    """Connect a bus only in open_bus(), and close_bus() it on every exit,
    including when the next call raises or is cancelled."""
    offenders = []
    for path in sorted(SRC.rglob("*.py")):
        lines = path.read_text().splitlines()
        for n, line in enumerate(lines, 1):
            if "MessageBus(" not in line:
                continue
            owner = ""
            for earlier in lines[:n]:
                stripped = earlier.strip()
                if stripped.startswith("def ") or stripped.startswith("async def "):
                    owner = stripped
            if path.name == "bluez.py" and owner.startswith("async def open_bus("):
                continue
            offenders.append(
                f"{path.relative_to(ROOT)}:{n} connects a bus outside open_bus(); "
                "close_bus() it in a finally, including when the next call raises or is cancelled"
            )
    assert offenders == []


def test_a_failing_disconnect_watch_closes_its_bus(monkeypatch):
    _patch_bus(monkeypatch)

    async def go():
        with pytest.raises(RuntimeError):
            await bluez.watch_disconnects(lambda *_a: None)

    asyncio.run(go())
    assert opened[-1].disconnected


def test_a_failing_command_write_closes_its_bus(monkeypatch):
    _patch_bus(monkeypatch)

    class Char:
        obj = ("/org/bluez/hci0/dev_AA/char0",)

    class Services:
        def get_characteristic(self, uuid):
            assert uuid == LoraxService.COMMAND_CHAR
            return Char()

    class Client:
        services = Services()

    ble = PuffcoBLE(device_mac="AA:BB:CC:DD:EE:FF")
    ble.client = Client()

    async def go():
        with pytest.raises(RuntimeError):
            await ble._acquire_command_write()

    asyncio.run(go())
    assert opened[-1].disconnected
    assert ble._write_bus is None


def test_a_pairing_agent_that_fails_to_register_closes_its_bus(monkeypatch):
    _patch_bus(monkeypatch)

    async def go():
        with pytest.raises(RuntimeError):
            await PairingAgent().start()

    asyncio.run(go())
    assert opened[-1].disconnected


def test_a_failed_music_lookup_closes_the_session_bus(tmp_path):
    daemon = QuickPuffDaemon(tmp_path / "quickpuff.sock")

    class Bus:
        def __init__(self):
            self.disconnected = False

        def disconnect(self):
            self.disconnected = True

        async def call(self, *args, **kwargs):
            raise RuntimeError("dbus call failed")

    bus = Bus()
    daemon._session_bus = bus
    assert asyncio.run(daemon._music_palette()) == (None, "")
    assert bus.disconnected
    assert daemon._session_bus is None
