"""Reproducible baseline/after benchmark for quickpuff."""
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path

sys.dont_write_bytecode = True
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from quickpuff import codec, history, moods, utils, wear


def bench(name, fn, iters=50, warmup=3):
    for _ in range(warmup):
        fn()
    t0 = time.perf_counter()
    for _ in range(iters):
        fn()
    dt = (time.perf_counter() - t0) / iters * 1000.0
    print(f"{name:36s} {dt:9.4f} ms/op ({iters} iters)")
    return dt


def main():
    # Synthetic realistic 2-year heavy-use Peak Pro history: 2000 device sessions + 2000 local events
    base_ts = 1_700_000_000.0
    device_sessions = [
        {
            "index": i,
            "ts": base_ts + i * 25000.0,
            "profile": i % 4,
            "temp_c": 260 + (i % 4) * 15,
            "preheat_s": 18.0 + (i % 5) * 0.4,
            "preheat_estimate_s": 10.0,
        }
        for i in range(2000)
    ]
    events = [
        {
            "ts": base_ts + i * 25000.0 + 30.0,
            "delta": 1,
            "total": i + 1,
            "temp_f": 510 + (i % 4) * 20,
            "time_s": 45.0,
            "color": ("#ff6a1a", "#3dd68c", "#5ea4ff", "#c084fc")[i % 4],
            "battery_start": 80 - (i % 50),
            "battery": 75 - (i % 50),
        }
        for i in range(2000)
    ]
    data = {
        "last_total": 2000,
        "first_seen": base_ts,
        "device_total_seen": True,
        "events": events,
        "device_sessions": device_sessions,
    }

    old_load = history._load
    history._load = lambda: data
    try:
        now = datetime.fromtimestamp(base_ts + 2000 * 25000.0)
        bench("history._session_rows(2k x 2k)", lambda: history._session_rows(data), iters=5, warmup=1)
        bench("history.wrapped(all, 2k)", lambda: history.wrapped("all", now=now), iters=5, warmup=1)
        bench("history.get_stats(2k)", lambda: history.get_stats(14), iters=20, warmup=2)
    finally:
        history._load = old_load

    ulid = "01ARZ3NDEKTSV4RRFFQ69G5FAV"
    raw = codec.ulid26_to_16(ulid)
    bench("codec.ulid26_to_16 (x500)", lambda: [codec.ulid26_to_16(ulid) for _ in range(500)], iters=20)
    bench("codec.ulid16_to_str (x500)", lambda: [codec.ulid16_to_str(raw) for _ in range(500)], iters=20)
    bench("moods.lchycle(6 colors, 60)", lambda: moods.lchycle(["#ff0000", "#ff8800", "#ffff00", "#00ff00", "#0088ff", "#8800ff"], 60, steady=0.2), iters=100)


if __name__ == "__main__":
    main()
