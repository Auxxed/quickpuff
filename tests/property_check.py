"""Hypothesis property tests for quickpuff."""
import math
import sys
import types
from pathlib import Path

sys.dont_write_bytecode = True
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

# Allow running pure-logic property tests in a minimal Hypothesis venv without BLE/D-Bus deps.
for _mod in ("cbor2", "bleak", "dbus_fast"):
    if _mod not in sys.modules:
        try:
            __import__(_mod)
        except ModuleNotFoundError:
            m = types.ModuleType(_mod)
            if _mod == "bleak":
                m.__path__ = []
                m.BleakClient = object
                m.BleakScanner = object
                exc = types.ModuleType("bleak.exc")
                exc.BleakError = Exception
                sys.modules["bleak.exc"] = exc
                m.exc = exc
                backends = types.ModuleType("bleak.backends")
                backends.__path__ = []
                dev = types.ModuleType("bleak.backends.device")
                dev.BLEDevice = object
                sys.modules["bleak.backends"] = backends
                sys.modules["bleak.backends.device"] = dev
                m.backends = backends
            sys.modules[_mod] = m

from hypothesis import given, settings, strategies as st

from quickpuff import audit, codec, heat_trace, history, ramps, utils, wear


@settings(max_examples=120, deadline=None)
@given(
    st.lists(
        st.tuples(st.floats(1_600_000_000.0, 1_800_000_000.0, allow_nan=False, allow_infinity=False), st.integers(1, 100)),
        max_size=40,
    ),
    st.floats(1_600_000_000.0, 1_800_000_000.0, allow_nan=False, allow_infinity=False),
)
def test_battery_near_matches_naive_oracle(raw_readings, ts):
    readings = sorted(raw_readings)
    reading_ts = [at for at, _ in readings]
    near = [(abs(at - ts), pct) for at, pct in readings if abs(at - ts) <= history.BATTERY_MATCH_S]
    expected = min(near)[1] if near else None
    assert history._battery_near(readings, ts, reading_ts) == expected
    assert history._battery_near(readings, ts) == expected


@settings(max_examples=120, deadline=None)
@given(st.binary(min_size=16, max_size=16))
def test_ulid_roundtrip_and_case_aliases(raw):
    s = codec.ulid16_to_str(raw)
    assert len(s) == 26
    assert codec.ulid26_to_16(s) == raw
    assert codec.ulid26_to_16(s.lower()) == raw
    aliased = s.replace("0", "O").replace("1", "l")
    assert codec.ulid26_to_16(aliased) == raw


def test_codec_edge_cases():
    # Regression for operator precedence bug when parent is None / non-dict or colorLen is bool
    assert codec._decode(b"\xff\x00\x00\x00\xff\x00", parent=None, key="color") == ["#ff0000", "#00ff00"]
    assert codec.decode_puffco_json({"colorLen": True, "color": b"\xff\x00\x00\x00\xff\x00"})["color"] == [
        "#ff0000",
        "#00ff00",
    ]
    try:
        codec.hexify(["not-hex"], key="color")
    except ValueError:
        pass
    else:
        raise AssertionError("hexify accepted invalid color")


@settings(max_examples=120, deadline=None)
@given(st.integers(0, 100_000))
def test_revision_bijection(n):
    s = utils.PuffcoUtils.revision_number_to_string(n)
    assert utils.PuffcoUtils.revision_string_to_number(s) == n


def test_utils_guards():
    assert utils.PuffcoUtils.revision_number_to_string(True) == "True"
    assert utils.PuffcoUtils.revision_number_to_string(False) == "False"
    for bad in (True, False, float("inf"), float("nan"), 10**18, -5, "bad"):
        assert utils.PuffcoUtils.format_birthday(bad) == ""


@settings(max_examples=100, deadline=None)
@given(
    st.lists(
        st.tuples(
            st.floats(0.0, ramps.MAX_STEP_AT_S, allow_nan=False, allow_infinity=False),
            st.floats(-150.0, 150.0, allow_nan=False, allow_infinity=False),
        ),
        min_size=1,
        max_size=ramps.MAX_STEPS,
    ),
    st.floats(ramps.MIN_TEMP_F, ramps.MAX_TEMP_F, allow_nan=False, allow_infinity=False),
    st.sampled_from(ramps.METHODS),
    st.one_of(st.none(), st.floats(10.0, 120.0, allow_nan=False, allow_infinity=False)),
)
def test_ramp_plan_safety_envelope(raw_steps, base_f, method, session_s):
    steps = ramps.normalize(raw_steps)
    actions = ramps.plan(steps, base_f, method, session_s=session_s)
    for a in actions:
        assert ramps.MIN_TEMP_F <= a["target_f"] <= ramps.MAX_TEMP_F
        if session_s is not None:
            assert a["at"] < session_s - ramps.COAST_S
        if method == "boost":
            assert 0.5 <= a["boost_f"] <= ramps.MAX_BOOST_STEP_F
            assert 1.0 <= a["boost_s"] <= 60.0


@settings(max_examples=80, deadline=None)
@given(
    st.lists(
        st.tuples(
            st.floats(0.0, 1000.0, allow_nan=False, allow_infinity=False),
            st.one_of(
                st.floats(-50.0, 800.0),
                st.booleans(),
                st.none(),
                st.text(max_size=5),
            ),
        ),
        max_size=40,
    )
)
def test_heat_trace_finite_and_bounded(samples):
    ht = heat_trace.HeatTrace()
    prev = 5
    for now, temp in samples:
        ht.update(prev, heat_trace.PREHEAT, temp, now, target_f=520.0)
        prev = heat_trace.PREHEAT
    assert len(ht.points) <= heat_trace.MAX_POINTS
    for elapsed, t in ht.points:
        assert elapsed >= 0.0 and math.isfinite(elapsed) and math.isfinite(t)


@settings(max_examples=80, deadline=None)
@given(
    st.one_of(st.booleans(), st.floats(), st.integers(-1000, 100_000), st.none()),
    st.one_of(st.booleans(), st.floats(), st.integers(-1000, 20_000), st.none()),
    st.sampled_from(["peak", "proxy"]),
)
def test_battery_capacity_and_wear_guards(raw_cap, rated, family):
    fields = history.battery_capacity_fields(raw_cap, rated, family)
    hp = fields["battery_health_pct"]
    assert hp is None or (0 <= hp <= 100)
    # Corrupted wear records never crash or leak NaN/Inf
    corrupt_sessions = [
        {"ts": 1_700_000_000.0 + i * 2000.0, "preheat_s": v, "temp_c": v}
        for i, v in enumerate((float("inf"), float("nan"), True, -5.0, 18.0))
    ]
    res = wear.heatup(corrupt_sessions)
    assert res["recent"] is None or math.isfinite(res["recent"])
    corrupt_events = [
        {"ts": 1_700_000_000.0, "battery": float("inf"), "battery_start": float("nan")},
        {"ts": 1_700_000_010.0, "battery": True, "battery_start": 80},
    ]
    bres = wear.battery_per_dab(corrupt_events, corrupt_sessions)
    assert bres["recent"] is None or math.isfinite(bres["recent"])


if __name__ == "__main__":
    test_battery_near_matches_naive_oracle()
    test_ulid_roundtrip_and_case_aliases()
    test_codec_edge_cases()
    test_revision_bijection()
    test_utils_guards()
    test_ramp_plan_safety_envelope()
    test_heat_trace_finite_and_bounded()
    test_battery_capacity_and_wear_guards()
    print("ALL PROPERTY TESTS PASSED")
