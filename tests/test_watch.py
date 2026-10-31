"""`quickpuff watch`: the status as a feed, through a daemon coming and going."""

import asyncio
import json

from quickpuff import cli, watch
from quickpuff.cli import async_main


async def take(feed, n):
    out = []
    async for item in feed:
        out.append(item)
        if len(out) == n:
            break
    return out


def serve(path, lines):
    """A daemon that sends these lines to whoever connects, then hangs up."""

    async def client(reader, writer):
        for line in lines:
            writer.write(line if isinstance(line, bytes) else (json.dumps(line) + "\n").encode())
        await writer.drain()
        writer.close()

    return asyncio.start_unix_server(client, path=str(path))


def test_status_events_come_through_and_the_rest_are_skipped(tmp_path):
    sock = tmp_path / "q.sock"

    async def go():
        server = await serve(sock, [
            {"event": "status", "data": {"connected": True, "battery": 80}},
            {"event": "notify", "data": {"title": "x"}},
            {"id": 1, "ok": True, "result": {"pid": 1}},
            {"event": "status", "data": {"connected": True, "battery": 79}},
        ])
        async with server:
            return await take(watch.statuses(sock, retry_s=0.01), 3)

    first, second, gone = asyncio.run(go())
    assert (first["battery"], second["battery"], gone) == (80, 79, None)


def test_a_missing_daemon_is_none_and_retried(tmp_path):
    sock = tmp_path / "q.sock"

    async def go():
        feed = watch.statuses(sock, retry_s=0.05)
        assert await feed.__anext__() is None
        server = await serve(sock, [{"event": "status", "data": {"connected": False}}])
        async with server:
            return await feed.__anext__()

    assert asyncio.run(go()) == {"connected": False}


def test_junk_or_an_endless_line_starts_over(tmp_path, monkeypatch):
    sock = tmp_path / "q.sock"
    monkeypatch.setattr(watch, "LINE_LIMIT", 1024)

    async def go():
        server = await serve(sock, [b"x" * 4096 + b"\n"])
        async with server:
            junk = await take(watch.statuses(sock, retry_s=0.01), 1)
        server = await serve(sock, [b"{not json\n"])
        async with server:
            return junk + await take(watch.statuses(sock, retry_s=0.01), 1)

    assert asyncio.run(go()) == [None, None]


def test_the_waybar_feed_prints_each_change_once(monkeypatch, capsys):
    async def fake_statuses():
        for data in (
            {"connected": True, "operating_state_id": 5, "battery": 80},
            {"connected": True, "operating_state_id": 5, "battery": 80},
            None,
            {"connected": True, "operating_state_id": 7, "heater_temp_f": 300, "battery": 80},
        ):
            yield data

    monkeypatch.setattr(watch, "statuses", fake_statuses)
    monkeypatch.setattr(cli, "_ensure", lambda: None)
    assert asyncio.run(async_main(["watch", "--waybar"])) == 0
    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert [line["class"] for line in lines] == ["idle", "disconnected", "preheat"]
    assert lines[2]["text"].startswith("300°F")


def test_the_plain_feed_is_the_status_itself(monkeypatch, capsys):
    async def fake_statuses():
        yield None
        yield {"connected": True, "battery": 50}

    monkeypatch.setattr(watch, "statuses", fake_statuses)
    monkeypatch.setattr(cli, "_ensure", lambda: None)
    asyncio.run(async_main(["watch"]))
    assert [json.loads(line) for line in capsys.readouterr().out.splitlines()] == [
        {"connected": False},
        {"connected": True, "battery": 50},
    ]
