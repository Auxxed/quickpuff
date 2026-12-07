"""Tasks held until they finish.

The event loop keeps only a weak reference to a task. A bare create_task
in the drop callback could be collected before the status went out, and
the bar kept showing a link that had already died. spawn() is the one
create_task in the project, so a caller that drops the return value still
keeps the task alive until it ends.
"""

from __future__ import annotations

import asyncio

_held: set[asyncio.Task] = set()


def held() -> set[asyncio.Task]:
    return set(_held)


def spawn(coro) -> asyncio.Task:
    task = asyncio.create_task(coro)
    _held.add(task)
    task.add_done_callback(_held.discard)
    return task
