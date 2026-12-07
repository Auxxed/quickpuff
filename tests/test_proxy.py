"""The Proxy beside the Peak Pro: same Lorax paths, its own number format,
its own LED offsets and log layout, and settings that stay with each device."""

import asyncio
import math
import struct

import cbor2
import pytest

from quickpuff import audit, history, saved_lights
from quickpuff.ble import LoraxError, PuffcoBLE, proxy_encoding
from quickpuff.codec import hexify
from quickpuff.constants import LoraxOpCodes
from quickpuff.daemon import DEVICE_SETTINGS, remember_device, swap_device_settings
from quickpuff.lights import solid_color_payload
from quickpuff.moods import (
    DISCO_OFFSETS,
    PROXY_DISCO_OFFSETS,
    PROXY_FILL_OFFSETS,
    PROXY_SPLIT_OFFSETS,
    cycle_payload,
    decode_cycle,
    styles_for,
)


class FakeLorax(PuffcoBLE):
    """A PuffcoBLE whose Lorax files live in a dict."""

    def __init__(self, family, files=None):
        super().__init__()
        self.family = family
        self.files = dict(files or {})
        self.writes = []

    async def run_command(self, op, body, timeout=3.0, log_msg=""):
        if op == LoraxOpCodes.READ_SHORT:
            offset, size = struct.unpack_from("<HH", body)
            path = body[4:].decode()
            if path not in self.files:
                raise LoraxError(f"no {path}", 2)
            return self.files[path][offset : offset + size]
        if op == LoraxOpCodes.WRITE_SHORT:
            offset, flags = struct.unpack_from("<HB", body)
            path, _, value = body[3:].partition(b"\x00")
            self.writes.append((path.decode(), bytes(value)))
            self.files[path.decode()] = bytes(value)
            return b""
        raise AssertionError(op)


def i32(value):
    return struct.pack("<i", value)


class TestEncoding:
    def test_known_paths_map_to_the_apps_fixed_point(self):
        assert proxy_encoding("/p/app/htr/temp") == ("int32", 10)
        assert proxy_encoding("/p/bat/soc") == ("int32", 100)
        assert proxy_encoding("/p/app/stat/elap") == ("int32", 200)
        assert proxy_encoding("/u/app/hc/2/temp") == ("int32", 10)
        assert proxy_encoding("/u/app/hc/0/btim") == ("int32", 200)
        assert proxy_encoding("/u/app/hc/3/intn") == ("int32", 256)
        assert proxy_encoding("/p/app/odom/0/nc") == ("uint32", 1)
        assert proxy_encoding("/p/sys/uptm") == ("uint32", 1)

    def test_unknown_paths_have_no_mapping(self):
        assert proxy_encoding("/p/htr/temp") is None
        assert proxy_encoding("/u/app/hc/x/temp") is None
        assert proxy_encoding("/u/app/hc/1/name") is None

    def test_proxy_reads_fixed_point(self):
        dev = FakeLorax("proxy", {"/p/app/htr/temp": i32(2321), "/p/bat/soc": i32(8750)})
        assert asyncio.run(dev.get_heater_temp_c()) == pytest.approx(232.1)
        assert asyncio.run(dev.get_battery_level()) == 88

    def test_peak_reads_float32_at_the_same_path(self):
        dev = FakeLorax("peak", {"/p/app/htr/temp": struct.pack("<f", 232.1)})
        assert asyncio.run(dev.get_heater_temp_c()) == pytest.approx(232.1, abs=1e-3)

    def test_proxy_writes_fixed_point_and_never_float32(self):
        dev = FakeLorax("proxy")
        asyncio.run(dev.set_profile_temp_c(1, 232.2))
        asyncio.run(dev.set_profile_time(1, 45))
        assert dev.writes == [("/u/app/hc/1/temp", i32(2322)), ("/u/app/hc/1/time", i32(9000))]

    def test_peak_writes_stay_float32(self):
        dev = FakeLorax("peak")
        asyncio.run(dev.set_profile_temp_c(1, 232.2))
        assert dev.writes == [("/u/app/hc/1/temp", struct.pack("<f", 232.2))]

    def test_an_unmapped_float_on_the_proxy_is_refused_not_guessed(self):
        dev = FakeLorax("proxy", {"/p/app/info/dtot": i32(5)})
        with pytest.raises(LoraxError):
            asyncio.run(dev.read("/p/app/info/dtot", 0, 4, "float32"))
        with pytest.raises(LoraxError):
            asyncio.run(dev.write("/p/app/info/dtot", 1.0, data_type="float32"))
        assert dev.writes == []

    def test_sentinels(self):
        dev = FakeLorax("proxy", {"/p/bat/chg/etf": i32(-1), "/p/app/stat/tott": i32(-2147483648)})
        assert asyncio.run(dev.read("/p/bat/chg/etf", 0, 4, "float32")) == math.inf
        assert math.isnan(asyncio.run(dev.read("/p/app/stat/tott", 0, 4, "float32")))
        assert asyncio.run(dev.get_charge_eta()) is None

    def test_counters_are_plain_uint32_on_the_proxy(self):
        dev = FakeLorax("proxy", {"/p/app/odom/0/nc": struct.pack("<I", 1234) + b"\0" * 8, "/p/sys/uptm": struct.pack("<I", 90061)})
        assert asyncio.run(dev.get_total_dabs()) == 1234
        assert asyncio.run(dev.get_uptime()) == 90061

    def test_proxy_brightness_is_one_value(self):
        dev = FakeLorax("proxy", {"/u/app/ui/lbrt": i32(128 * 256)})
        assert asyncio.run(dev.get_led_brightness()) == {"base": 128, "mid": 128, "glass": 128, "logo": 128}
        asyncio.run(dev.set_led_brightness(10, 20, 200, 40))
        assert dev.writes == [("/u/app/ui/lbrt", i32(200 * 256))]

    def test_proxy_has_no_charge_source_and_always_cbor_lamps(self):
        dev = FakeLorax("proxy")
        assert asyncio.run(dev.get_battery_charge_source()) is None
        assert asyncio.run(dev.get_led_api()) == 3

    def test_family_comes_from_the_api_series(self):
        proxy = FakeLorax(None, {"/p/sys/fw/api": struct.pack("<I", (1 << 16) | 0x30)})
        asyncio.run(proxy._read_family())
        assert proxy.family == "proxy"
        peak = FakeLorax(None, {"/p/sys/fw/api": struct.pack("<I", 0x34)})
        asyncio.run(peak._read_family())
        assert peak.family == "peak"
        old = FakeLorax(None)
        asyncio.run(old._read_family())
        assert old.family == "peak"
        odd = FakeLorax(None, {"/p/sys/fw/api": struct.pack("<I", 7 << 16)})
        with pytest.raises(LoraxError):
            asyncio.run(odd._read_family())

    def test_proxy_stop_returns_to_idle_like_the_app(self):
        dev = FakeLorax("proxy")
        asyncio.run(dev.stop_heat_cycle())
        assert dev.writes == [("/p/app/mc", bytes([8])), ("/p/app/mc", bytes([2]))]

    def test_proxy_product_comes_from_the_serial(self):
        dev = FakeLorax("proxy", {"/p/sys/hw/mdcd": struct.pack("<I", 0), "/p/sys/hw/ser": b"12A34B567\0"})
        info = asyncio.run(dev.get_device_info())
        assert info["label"] == "Proxy Onyx Core"
        assert info["family"] == "proxy"


class TestLights:
    def test_peak_payloads_are_unchanged(self):
        assert cycle_payload("disco", ["#ff0000", "#00ff00"]) == cycle_payload("disco", ["#ff0000", "#00ff00"], family="peak")
        assert len(cycle_payload("fade", ["#ff0000", "#00ff00"])["lamp"]["param"]["offset"]) == 20

    def test_proxy_offsets_per_style(self):
        two = ["#ff0000", "#0000ff"]
        param = lambda style, colors=two: cycle_payload(style, colors, family="proxy")["lamp"]["param"]
        assert param("fade")["offset"] == [0] * 12
        assert param("spin")["offset"] == [0] * 12
        assert param("spin")["anim"] == 7
        assert param("disco")["offset"] == [round(v * 2) for v in PROXY_DISCO_OFFSETS]
        assert param("fill")["offset"] == PROXY_FILL_OFFSETS
        for n in range(2, 7):
            colors = ["#ff0000", "#00ff00", "#0000ff", "#ffff00", "#00ffff", "#ff00ff"][:n]
            assert param("split", colors)["offset"] == PROXY_SPLIT_OFFSETS[n]

    def test_split_offsets_keep_their_nested_entries_through_cbor(self):
        payload = cycle_payload("split", ["#ff0000", "#0000ff"], family="proxy")
        back = cbor2.loads(cbor2.dumps(hexify(payload), canonical=True))
        assert back["lamp"]["param"]["offset"][4] == [23040, 160, 7680, 160]
        # Building the payload must not hand out the shared table.
        payload["lamp"]["param"]["offset"][4].append(1)
        assert PROXY_SPLIT_OFFSETS[2][4] == [23040, 160, 7680, 160]

    def test_styles_the_proxy_has_no_lamp_for_are_refused(self):
        assert "lava" not in styles_for("proxy") and "breathe" not in styles_for("proxy")
        assert set(styles_for("peak")) >= {"lava", "confetti", "breathe"}
        for style in ("lava", "confetti", "breathe"):
            with pytest.raises(ValueError):
                cycle_payload(style, ["#ff0000", "#0000ff"], family="proxy")

    def test_proxy_lamps_read_back(self):
        colors = ["#ff0000", "#00ff00", "#0000ff"]
        for style in ("fade", "spin", "disco", "split", "fill"):
            payload = cycle_payload(style, colors, tempo=0.5, family="proxy")
            back = decode_cycle(payload)
            assert back["style"] == style, style
        assert decode_cycle(cycle_payload("disco", colors))["style"] == "disco"
        assert DISCO_OFFSETS != PROXY_DISCO_OFFSETS

    def test_proxy_solid_colour_lights_all_twelve(self):
        param = solid_color_payload("#3dd68c", "proxy")["lamp"]["param"]
        assert param["offset"] == [0] * 12 and param["colorLen"] == 32
        assert len(solid_color_payload("#3dd68c")["lamp"]["param"]["offset"]) == 20

    def test_proxy_lantern_falls_back_to_fade_for_breathe(self):
        dev = FakeLorax("proxy")
        dev._led_api = 3

        async def blob(path, raw):
            dev.writes.append((path, raw))

        dev.write_blob_full = blob
        asyncio.run(dev.set_lantern_light(["#ff0000", "#0000ff"], style="breathe"))
        written = cbor2.loads(dev.writes[0][1])
        assert written["lamp"]["param"]["anim"] == 1
        assert written["lamp"]["param"]["offset"] == [0] * 12

    def test_proxy_skips_the_peak_firmware_gates(self):
        dev = FakeLorax("proxy")
        dev._led_api = 3

        async def no_api():
            raise AssertionError("the Peak's revision gates don't apply to a Proxy")

        dev.get_api_version = no_api
        seen = []

        async def keep(index, raw=None, **_):
            seen.append(raw)

        dev.set_profile_colour = keep
        asyncio.run(dev.set_profile_cycle(0, "fade", ["#ff0000", "#0000ff"], 0.5, inhale=True))
        assert cbor2.loads(seen[0])["lamp"]["param"]["diFrac"] == 1
        with pytest.raises(LoraxError):
            asyncio.run(dev.set_profile_cycle(0, "lava", ["#ff0000", "#0000ff"], 0.5))


class TestSavedLights:
    def raw(self, family):
        return cbor2.dumps(hexify(cycle_payload("fade", ["#ff0000", "#0000ff"], family=family)), canonical=True)

    def test_each_light_goes_back_only_on_its_own_kind_of_device(self):
        peak = saved_lights.save("Peak fade", self.raw("peak"))
        proxy = saved_lights.save("Proxy fade", self.raw("proxy"), "proxy")
        assert [x["name"] for x in saved_lights.listing("peak")] == ["Peak fade"]
        assert [x["name"] for x in saved_lights.listing("proxy")] == ["Proxy fade"]
        assert len(saved_lights.listing()) == 2
        assert saved_lights.get_raw(proxy["id"], "proxy") == self.raw("proxy")
        with pytest.raises(ValueError, match="Peak"):
            saved_lights.get_raw(peak["id"], "proxy")
        with pytest.raises(ValueError, match="Proxy"):
            saved_lights.get_raw(proxy["id"], "peak")

    def test_lights_saved_before_the_proxy_are_peak_lights(self):
        entry = saved_lights.save("Old", self.raw("peak"))
        stored = saved_lights._load()
        for x in stored:
            x.pop("family", None)
        saved_lights._store(stored)
        assert [x["id"] for x in saved_lights.listing("peak")] == [entry["id"]]
        assert saved_lights.listing("proxy") == []


class TestDeviceSettings:
    def test_switching_puts_one_devices_settings_away_and_brings_the_others_back(self):
        cfg = {"ramps": {"1": {"rise": 25}}, "lantern_before": "aa", "units": "F", "last_serial": "PEAK1"}
        to_proxy = swap_device_settings(cfg, "PEAK1", "PROXY1")
        assert "ramps" not in to_proxy and "lantern_before" not in to_proxy
        assert to_proxy["units"] == "F"
        assert to_proxy["device_settings"]["PEAK1"] == {"ramps": {"1": {"rise": 25}}, "lantern_before": "aa"}
        to_proxy["ramps"] = {"0": {"rise": 10}}
        back = swap_device_settings(to_proxy, "PROXY1", "PEAK1")
        assert back["ramps"] == {"1": {"rise": 25}} and back["lantern_before"] == "aa"
        assert back["device_settings"] == {"PROXY1": {"ramps": {"0": {"rise": 10}}}}

    def test_same_device_or_first_connect_changes_nothing(self):
        cfg = {"ramps": {"1": {}}}
        assert swap_device_settings(cfg, "A", "A") is cfg
        assert swap_device_settings(cfg, "", "A") is cfg
        assert swap_device_settings(cfg, "A", "") is cfg

    def test_only_device_settings_come_back(self):
        cfg = {"device_settings": {"B": {"ramps": {}, "units": "C"}}}
        assert "units" not in swap_device_settings(cfg, "A", "B")
        assert "units" not in DEVICE_SETTINGS

    def test_known_devices_most_recent_first_without_duplicates(self):
        peak = {"serial": "P1", "device_mac": "AA:BB", "device_name": "Peak Pro Demo", "product": {"family": "peak", "label": "Peak Pro Onyx", "marketing_name": "Onyx"}}
        proxy = {"serial": "X1", "device_mac": "CC:DD", "device_name": "Proxy Demo", "product": {"family": "proxy", "label": "Proxy Onyx Core", "marketing_name": "Onyx Core"}}
        devices = remember_device([], peak, 100)
        devices = remember_device(devices, proxy, 200)
        assert [d["serial"] for d in devices] == ["X1", "P1"]
        assert devices[0]["family"] == "proxy" and devices[1]["family"] == "peak"
        devices = remember_device(devices, {**peak, "device_mac": "aa:bb"}, 300)
        assert [d["serial"] for d in devices] == ["P1", "X1"]
        assert remember_device("junk", peak, 1)[0]["serial"] == "P1"


class TestProxyLog:
    @staticmethod
    def entry(code, seconds, extra=b""):
        units = int(seconds * 32768)
        head = struct.pack("<HHI", code, units & 0xFFFF, units >> 16)
        return head + extra.ljust(32, b"\0")

    def test_time_is_48_bit_in_1_32768ths(self):
        e = audit.parse_entry(5, self.entry(1029, 1_760_000_000), 2)
        assert e.code == 1029 and e.ts == 1_760_000_000

    def test_reached_temperature_sessions_carry_profile_and_temperature(self):
        heat = struct.pack("<bBhhhHH", 2, 0x11, 2321, 2321, 2300, 0, 0)
        oneoff = struct.pack("<bBhhhHH", -1, 0x11, 2000, 2000, 1990, 0, 0)
        entries = [
            audit.parse_entry(1, self.entry(audit.V2_ENTER_PREHEAT, 1_760_000_000, heat), 2),
            audit.parse_entry(2, self.entry(audit.V2_HEAT_CYCLE_ACTIVE, 1_760_000_030, heat), 2),
            audit.parse_entry(3, self.entry(audit.V2_HEAT_CYCLE_ACTIVE, 1_760_000_900, oneoff), 2),
        ]
        found = audit.sessions(entries, 1_760_001_000, 1_760_001_000.0, 2)
        assert found == [
            {"index": 2, "ts": 1_760_000_030.0, "profile": 2, "temp_c": 232},
            {"index": 3, "ts": 1_760_000_900.0, "profile": -1, "temp_c": 200},
        ]

    def test_peak_log_is_untouched(self):
        raw = struct.pack("<IB", 1_760_000_000, audit.REACHED_TEMP).ljust(16, b"\0")
        assert audit.parse_entry(1, raw) == audit.parse_entry(1, raw, 1)


def test_proxy_battery_health_waits_for_a_rated_size():
    fields = history.battery_capacity_fields(3.6 * 1400, None, "proxy")
    assert fields["battery_capacity_mah"] == 1400
    assert fields["battery_health_pct"] is None and fields["battery_rated_mah"] is None
    assert history.battery_capacity_fields(3.6 * 1400, 1500, "proxy")["battery_health_pct"] == 93
    assert history.battery_capacity_fields(3.6 * 1400, None)["battery_rated_mah"] == history.DEFAULT_RATED_MAH


class TestSwitching:
    """Connecting to the other device: the daemon drops the first link, takes
    the second device's settings, and both stay in the switcher."""

    @staticmethod
    def daemon(tmp_path, monkeypatch):
        import quickpuff.daemon as daemon_mod
        from quickpuff.constants import OperatingState
        from quickpuff.paths import load_config, save_config

        devices = {
            "AA:AA": {"serial": "P1", "device_name": "Peak Pro Demo", "family": "peak",
                      "product": {"family": "peak", "label": "Peak Pro Onyx", "marketing_name": "Onyx"}},
            "BB:BB": {"serial": "X1", "device_name": "Proxy Demo", "family": "proxy",
                      "product": {"family": "proxy", "label": "Proxy Onyx Core", "marketing_name": "Onyx Core"}},
        }

        class Device:
            def __init__(self, device_mac=None, **_):
                self.device_mac = self.address = device_mac
                self.family = devices[device_mac]["family"]
                self.is_connected = False

            async def connect(self):
                self.is_connected = True

            async def disconnect(self):
                self.is_connected = False

            async def require_supported(self):
                pass

            async def snapshot(self, include_profiles=True):
                return {"operating_state_id": int(OperatingState.IDLE), "battery": 60,
                        "device_mac": self.address, **devices[self.address]}

        monkeypatch.setattr(daemon_mod, "PuffcoBLE", Device)
        d = daemon_mod.QuickPuffDaemon(sock=tmp_path / "quickpuff.sock")
        d._start_poll = lambda: None
        d._desktop_notify = lambda *a, **k: None
        return d, load_config, save_config

    def test_switch_and_back(self, tmp_path, monkeypatch):
        d, load_config, save_config = self.daemon(tmp_path, monkeypatch)
        asyncio.run(d._connect(None, "AA:AA", sync=False))
        cfg = load_config()
        cfg["ramps"] = {"1": {"rise": 25}}
        save_config(cfg)

        asyncio.run(d._connect(None, "BB:BB", sync=False))
        assert d.device.address == "BB:BB" and d.status["family"] == "proxy"
        cfg = load_config()
        assert "ramps" not in cfg and cfg["device_mac"] == "BB:BB"
        assert [(x["serial"], x["current"]) for x in d.status["devices"]] == [("X1", True), ("P1", False)]

        asyncio.run(d._connect(None, "AA:AA", sync=False))
        assert load_config()["ramps"] == {"1": {"rise": 25}}
        assert d.status["family"] == "peak"
        assert [(x["serial"], x["current"]) for x in d.status["devices"]] == [("P1", True), ("X1", False)]

    def test_forget_only_a_device_that_isnt_connected(self, tmp_path, monkeypatch):
        d, load_config, _ = self.daemon(tmp_path, monkeypatch)
        asyncio.run(d._connect(None, "AA:AA", sync=False))
        asyncio.run(d._connect(None, "BB:BB", sync=False))
        with pytest.raises(ValueError):
            asyncio.run(d.handle("forget_device", {"serial": "X1"}))
        result = asyncio.run(d.handle("forget_device", {"serial": "P1"}))
        assert [x["serial"] for x in result["devices"]] == ["X1"]
        assert "P1" not in load_config().get("device_settings", {})
        with pytest.raises(ValueError):
            asyncio.run(d.handle("forget_device", {"serial": "P1"}))


class TestPickDevice:
    """`quickpuff switch [target]` picks which known device to connect."""

    DEVICES = [
        {"name": "Proxy Demo", "label": "Proxy Onyx Core", "family": "proxy", "mac": "aa:bb:cc:dd:ee:11", "serial": "12345", "current": True},
        {"name": "QuickPuff", "label": "Peak Pro Onyx", "family": "peak", "mac": "aa:bb:cc:dd:ee:01", "serial": "PEAK-DEMO", "current": False},
    ]

    def test_no_target_flips_to_the_other_device(self):
        from quickpuff.cli import pick_device

        assert pick_device(self.DEVICES, None)["family"] == "peak"

    def test_family_name_mac_and_serial_all_pick(self):
        from quickpuff.cli import pick_device

        assert pick_device(self.DEVICES, "proxy")["serial"] == "12345"
        assert pick_device(self.DEVICES, "quickpuff")["family"] == "peak"
        assert pick_device(self.DEVICES, "AA:BB:CC:DD:EE:01")["family"] == "peak"
        assert pick_device(self.DEVICES, "12345")["family"] == "proxy"

    def test_ambiguous_or_unknown_targets_refuse(self):
        from quickpuff.cli import pick_device

        two_peaks = [dict(self.DEVICES[1]), {**self.DEVICES[1], "name": "Desk Peak", "mac": "aa:bb:cc:dd:ee:ff", "serial": "PEAK-DEMO-2"}]
        with pytest.raises(SystemExit, match="more than one"):
            pick_device(two_peaks, "peak")
        with pytest.raises(SystemExit, match="No known device"):
            pick_device(self.DEVICES, "pivot")
        with pytest.raises(SystemExit, match="Only one device"):
            pick_device(self.DEVICES[:1], None)
