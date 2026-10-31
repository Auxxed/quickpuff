"""The daemon's status as a feed: each status it sends, for as long as it runs.

`quickpuff waybar` answers once and has to be polled. A client that stays
connected is sent the status every time it changes instead (about every
0.7 s while the Peak heats), so a bar or a script follows the Peak without
polling. When the daemon can't be reached the feed says so with None and
keeps trying.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

from .paths import loads_json, socket_path

# The panel's own feed drops a line past 256 KiB; this leaves room above it.
LINE_LIMIT = 1 << 20
RETRY_S = 3.0


async def statuses(path: Path | None = None, retry_s: float = RETRY_S) -> AsyncIterator[dict[str, Any] | None]:
    """Each status the daemon sends; None once it's gone, then again every
    retry_s until it's back."""
    while True:
        try:
            # The daemon sends the status to a client as soon as it connects,
            # so there's nothing to ask.
            reader, writer = await asyncio.open_unix_connection(str(path or socket_path()), limit=LINE_LIMIT)
        except (OSError, RuntimeError):
            # RuntimeError: no runtime dir to find the socket in.
            yield None
            await asyncio.sleep(retry_s)
            continue
        try:
            while True:
                line = await reader.readline()
                if not line:
                    break
                msg = loads_json(line.decode("utf-8", "replace"))
                if isinstance(msg, dict) and msg.get("event") == "status" and isinstance(msg.get("data"), dict):
                    yield msg["data"]
        except (ConnectionError, ValueError):
            # ValueError: a line past LINE_LIMIT, or one that isn't JSON. Not
            # the daemon talking, so start over on a fresh connection.
            pass
        finally:
            writer.close()
        yield None
        await asyncio.sleep(retry_s)
