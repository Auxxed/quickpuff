"""Small BlueZ helpers: adapter discovery, and connecting without a live scan."""

from __future__ import annotations

import asyncio
import logging

from collections.abc import Callable

from dbus_fast import BusType, Message, MessageType, Variant
from dbus_fast.aio import MessageBus

from .paths import load_config

log = logging.getLogger("puffcoble.bluez")

BLUEZ = "org.bluez"
ADAPTER_IFACE = "org.bluez.Adapter1"
DEVICE_IFACE = "org.bluez.Device1"

_adapter_path: str | None = None


async def open_bus(bus_type: BusType = BusType.SYSTEM, *, negotiate_unix_fd: bool = False):
    """The only place a D-Bus connection is opened. close_bus() the result
    on every exit, including when the next call raises or is cancelled; a
    bus left open keeps its StartNotify session for the life of the daemon."""
    return await MessageBus(bus_type=bus_type, negotiate_unix_fd=negotiate_unix_fd).connect()


def close_bus(bus) -> None:
    """Disconnect a bus once. A second call, or a bus already torn down, is quiet."""
    if bus is None:
        return
    try:
        bus.disconnect()
    except Exception:
        log.debug("bus disconnect failed", exc_info=True)


async def _bus():
    return await open_bus()


async def _managed_objects(bus) -> dict:
    introspect = await bus.introspect(BLUEZ, "/")
    obj = bus.get_proxy_object(BLUEZ, "/", introspect)
    manager = obj.get_interface("org.freedesktop.DBus.ObjectManager")
    return await manager.call_get_managed_objects()


def _normalize(name: str) -> str:
    name = (name or "").strip()
    if not name:
        return ""
    return name if name.startswith("/") else f"/org/bluez/{name}"


async def _resolve_adapter(bus) -> str:
    objects = await _managed_objects(bus)
    adapters = sorted(p for p, ifaces in objects.items() if ADAPTER_IFACE in ifaces)
    if not adapters:
        raise RuntimeError("No Bluetooth adapter found. Is the radio enabled?")

    want = _normalize(str(load_config().get("adapter") or ""))
    if want:
        if want not in adapters:
            raise RuntimeError(
                f"Configured Bluetooth adapter {want} not found. "
                f"Available: {', '.join(adapters)}"
            )
        return want

    for path in adapters:
        powered = objects[path][ADAPTER_IFACE].get("Powered")
        if powered is not None and powered.value:
            return path
    return adapters[0]


async def list_adapters() -> list[dict]:
    """Every adapter BlueZ knows, by hciN name, and whether it's powered on."""
    bus = await _bus()
    try:
        objects = await _managed_objects(bus)
    finally:
        bus.disconnect()
    found = []
    for path in sorted(p for p, ifaces in objects.items() if ADAPTER_IFACE in ifaces):
        powered = objects[path][ADAPTER_IFACE].get("Powered")
        found.append({"name": path.rsplit("/", 1)[-1], "powered": bool(powered is not None and powered.value)})
    return found


class RadioOff(ConnectionError):
    """No powered Bluetooth adapter to reach the Peak with."""


async def radio_problem() -> str:
    """Why no connect can work right now, or "" if one might.

    This only asks BlueZ, so it costs the radio nothing. Anything that can't
    be read counts as fine: the connect itself then says what is wrong.
    """
    global _adapter_path
    try:
        found = await list_adapters()
    except Exception as exc:
        log.debug("adapter power check failed: %r", exc)
        return ""
    powered = {a["name"]: a["powered"] for a in found}
    want = _normalize(str(load_config().get("adapter") or "")).rsplit("/", 1)[-1]
    if _adapter_path and not powered.get(_adapter_path.rsplit("/", 1)[-1]):
        # Chosen while it was on; pick again when something is.
        _adapter_path = None
    if not found:
        return "No Bluetooth adapter found on this computer. Plug one in or enable it, then try again."
    if want and want not in powered:
        return f"Bluetooth adapter {want} isn't there. Plug it back in, or run quickpuff doctor."
    if not (powered[want] if want else any(powered.values())):
        return "Bluetooth is off on this computer. Turn it on and try again."
    return ""


async def adapter_path(bus=None) -> str:
    """Resolve the adapter object path once, then remember it.

    hci0 is the common case, not a guarantee — a USB dongle or a second
    radio lands on hci1+, and assuming hci0 made every connect on such a
    machine fail with an unexplained InterfaceNotFoundError.
    """
    global _adapter_path
    if _adapter_path:
        return _adapter_path
    if bus is not None:
        _adapter_path = await _resolve_adapter(bus)
    else:
        own = await _bus()
        try:
            _adapter_path = await _resolve_adapter(own)
        finally:
            own.disconnect()
    log.info("Using Bluetooth adapter %s", _adapter_path)
    return _adapter_path


async def adapter_name() -> str | None:
    """Short name ("hci1") for bleak's BlueZ backend arguments."""
    try:
        return (await adapter_path()).rsplit("/", 1)[-1]
    except Exception as exc:
        log.debug("adapter lookup failed: %r", exc)
        return None


async def bleak_args() -> dict:
    """Keep bleak on the same adapter as these D-Bus helpers."""
    name = await adapter_name()
    return {"bluez": {"adapter": name}} if name else {}


async def _device_path(bus, address: str) -> str:
    """Find the device object wherever BlueZ filed it."""
    suffix = f"dev_{address.replace(':', '_').upper()}"
    objects = await _managed_objects(bus)
    for path, ifaces in objects.items():
        if DEVICE_IFACE in ifaces and path.rsplit("/", 1)[-1] == suffix:
            return path
    return f"{await adapter_path(bus)}/{suffix}"


async def stop_discovery() -> None:
    """Best effort — this runs in the connect path and must not abort it."""
    try:
        bus = await _bus()
    except Exception as exc:
        log.debug("stop_discovery bus: %r", exc)
        return
    try:
        path = await adapter_path(bus)
        introspect = await bus.introspect(BLUEZ, path)
        obj = bus.get_proxy_object(BLUEZ, path, introspect)
        adapter = obj.get_interface(ADAPTER_IFACE)
        await adapter.call_stop_discovery()
        log.info("Stopped BlueZ discovery")
    except Exception as exc:
        log.debug("StopDiscovery: %s", exc)
    finally:
        bus.disconnect()


async def trust_device(address: str) -> None:
    bus = await _bus()
    try:
        path = await _device_path(bus, address)
        introspect = await bus.introspect(BLUEZ, path)
        obj = bus.get_proxy_object(BLUEZ, path, introspect)
        props = obj.get_interface("org.freedesktop.DBus.Properties")
        await props.call_set(DEVICE_IFACE, "Trusted", Variant("b", True))
        log.info("Trusted %s", address)
    except Exception as exc:
        log.debug("trust %s: %s", address, exc)
    finally:
        bus.disconnect()


async def _device_flag(address: str, name: str) -> bool:
    bus = await _bus()
    try:
        path = await _device_path(bus, address)
        introspect = await bus.introspect(BLUEZ, path)
        obj = bus.get_proxy_object(BLUEZ, path, introspect)
        props = obj.get_interface("org.freedesktop.DBus.Properties")
        value = await props.call_get(DEVICE_IFACE, name)
        return bool(getattr(value, "value", value))
    except Exception:
        return False
    finally:
        bus.disconnect()


async def device_connected(address: str) -> bool:
    return await _device_flag(address, "Connected")


async def device_paired(address: str) -> bool:
    return await _device_flag(address, "Paired") or await _device_flag(address, "Bonded")


async def wait_services_resolved(address: str, timeout: float = 8.0) -> bool:
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        if await _device_flag(address, "ServicesResolved"):
            return True
        await asyncio.sleep(0.15)
    return await _device_flag(address, "ServicesResolved")


async def wait_bonded(address: str, timeout: float = 8.0) -> bool:
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        if await device_paired(address):
            return True
        await asyncio.sleep(0.25)
    return await device_paired(address)


async def bluez_connect(address: str) -> None:
    """Call Device1.Connect the same way bluetoothctl does."""
    bus = await _bus()
    try:
        path = await _device_path(bus, address)
        introspect = await bus.introspect(BLUEZ, path)
        obj = bus.get_proxy_object(BLUEZ, path, introspect)
        dev = obj.get_interface(DEVICE_IFACE)
        await dev.call_connect()
        log.info("BlueZ Connect succeeded for %s", address)
    finally:
        bus.disconnect()


async def pair_device(address: str) -> None:
    """LE Just Works pair. Lorax command writes stall until the link is bonded."""
    bus = await _bus()
    try:
        path = await _device_path(bus, address)
        introspect = await bus.introspect(BLUEZ, path)
        obj = bus.get_proxy_object(BLUEZ, path, introspect)
        dev = obj.get_interface(DEVICE_IFACE)
        await dev.call_pair()
        log.info("Paired %s", address)
    finally:
        bus.disconnect()


# Why BlueZ says a link ended (Device1.Disconnected, BlueZ 5.73+). A timeout
# means packets stopped getting through; "remote" means the Peak hung up.
DISCONNECT_REASONS = {
    "org.bluez.Reason.Timeout": "timeout",
    "org.bluez.Reason.Remote": "closed by the Peak",
    "org.bluez.Reason.Local": "closed by this computer",
    "org.bluez.Reason.Authentication": "authentication failed",
    "org.bluez.Reason.Suspend": "adapter suspended",
    "org.bluez.Reason.Unknown": "unknown",
}


def address_from_path(path: str) -> str | None:
    tail = path.rsplit("/", 1)[-1]
    if not tail.startswith("dev_"):
        return None
    return tail[4:].replace("_", ":")


async def watch_disconnects(on_disconnect: Callable[[str, str, str], None]) -> MessageBus:
    """Call on_disconnect(address, reason, message) whenever BlueZ reports why a
    link ended. Returns the bus, which the caller closes. On a BlueZ too old to
    send the signal this simply never fires."""
    rule = (
        f"type='signal',interface='{DEVICE_IFACE}',member='Disconnected',"
        "path_namespace='/org/bluez'"
    )
    bus = await open_bus()
    try:
        reply = await bus.call(
            Message(
                destination="org.freedesktop.DBus",
                path="/org/freedesktop/DBus",
                interface="org.freedesktop.DBus",
                member="AddMatch",
                signature="s",
                body=[rule],
            )
        )
        if reply and reply.message_type == MessageType.ERROR:
            raise RuntimeError(f"AddMatch refused: {reply.body}")
    except BaseException:
        close_bus(bus)
        raise

    def handler(msg: Message) -> None:
        if msg.message_type != MessageType.SIGNAL or msg.member != "Disconnected":
            return
        if msg.interface != DEVICE_IFACE:
            return
        address = address_from_path(msg.path or "")
        if not address:
            return
        body = list(msg.body or []) + ["", ""]
        try:
            on_disconnect(address, str(body[0]), str(body[1]))
        except Exception:
            log.debug("disconnect reason callback failed", exc_info=True)

    bus.add_message_handler(handler)
    return bus
