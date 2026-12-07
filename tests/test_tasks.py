"""A task the caller does not keep can be collected before it runs.

The loop holds tasks only weakly. A bare create_task in the drop callback
was how a status broadcast could vanish and the bar could keep showing a
link that had already died (7b5e8e1). The same call came back in the seat
watch, with nothing keeping the refresh.
"""

import asyncio
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src" / "quickpuff"


def test_create_task_is_only_called_from_spawn():
    """tasks.spawn() holds the task until it finishes. A bare create_task
    can be collected before it runs (the status broadcast after a drop)."""
    offenders = []
    for path in sorted(SRC.rglob("*.py")):
        if path.name == "tasks.py":
            continue
        for n, line in enumerate(path.read_text().splitlines(), 1):
            code = line.split("#", 1)[0]
            if "create_task(" in code:
                offenders.append(f"{path.relative_to(ROOT)}:{n}: {code.strip()}")
    assert offenders == []


def test_spawn_holds_a_task_the_caller_drops():
    from quickpuff import tasks

    ran = []

    async def go():
        async def work():
            ran.append(True)

        tasks.spawn(work())
        assert len(tasks.held()) == 1
        await asyncio.sleep(0)

    asyncio.run(go())
    assert ran == [True]
    assert tasks.held() == set()


def test_a_seat_change_holds_its_refresh():
    from quickpuff.presence import SESSION_IFACE, SeatPresence

    async def go():
        presence = SeatPresence()

        async def refresh():
            await asyncio.sleep(30)

        presence._refresh_logind = refresh
        presence._changed(SESSION_IFACE, {"Active": True}, [])
        assert len(presence._refresh_tasks) == 1
        task = next(iter(presence._refresh_tasks))
        assert not task.done()
        task.cancel()
        await asyncio.sleep(0)

    asyncio.run(go())
