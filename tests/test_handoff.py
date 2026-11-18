"""Handoff: a laptop and a desktop sharing one Peak.

The Peak Pro keeps a single Bluetooth link, so two machines running QuickPuff
would otherwise take it from each other every few seconds. Handoff gives it to
whichever computer someone is sitting at.
"""

import asyncio
import json
import time

from quickpuff.cli import print_waybar
from quickpuff.daemon import (
    CONCEDED_BACKOFF_S,
    CLAIM_WINDOW_S,
    CONCEDE_AFTER_STRIKES,
    SETTLED_LINK_S,
    CONTENTION_BACKOFF_S,
    CONTENTION_LINK_S,
    QuickPuffDaemon,
    conceded,
    reconnect_delay,
    strikes_after_drop,
    should_hold_peak,
)


class FakePeak:
    def __init__(self):
        self.is_connected = True
        self.address = "AA:BB:CC:11:22:33"
        self.device_mac = None

    async def disconnect(self):
        self.is_connected = False


class FakePresence:
    def __init__(self, active=True, available=True):
        self.active = active
        self.available = available


def make_daemon(tmp_path, peak=None, active=True):
    d = QuickPuffDaemon(sock=tmp_path / "quickpuff.sock")
    d._handoff = True
    d._presence = FakePresence(active=active)
    d._want_connected = True
    if peak:
        d.device = peak
        d.status.update({"connected": True})
    return d


# --- the two decisions, on their own ---------------------------------------

def test_a_quiet_link_reconnects_at_the_old_gentle_pace():
    assert reconnect_delay(0, 2.0) == 2.0
    assert reconnect_delay(0, 12.8) == 12.8


def test_each_strike_stands_further_off():
    delays = [reconnect_delay(n, 2.0) for n in range(1, len(CONTENTION_BACKOFF_S) + 1)]
    assert delays == list(CONTENTION_BACKOFF_S)
    assert delays == sorted(delays)


def test_the_standoff_tops_out_before_conceding():
    """The ladder's last step is the most it will press while still fighting."""
    assert reconnect_delay(CONCEDE_AFTER_STRIKES - 1, 2.0) == CONTENTION_BACKOFF_S[-1]


def test_losing_over_and_over_gives_best_to_the_other_computer():
    """Each further try steals a working link from whoever is using it, so
    past this point back off as far as an empty seat would."""
    assert reconnect_delay(CONCEDE_AFTER_STRIKES, 2.0) == CONCEDED_BACKOFF_S
    assert reconnect_delay(99, 2.0) == CONCEDED_BACKOFF_S


def test_conceding_is_only_a_handoff_idea():
    assert conceded(True, CONCEDE_AFTER_STRIKES) is True
    assert conceded(True, CONCEDE_AFTER_STRIKES - 1) is False
    # With handoff off this machine never gives way, however badly it loses.
    assert conceded(False, 99) is False


def test_the_winner_never_concedes():
    """Strikes reset whenever a link holds, so the machine that is actually
    keeping the Peak can't back itself off by accident."""
    assert conceded(True, 0) is False
    assert reconnect_delay(0, 2.0) == 2.0


def test_an_empty_seat_is_not_a_slower_retry_but_no_retry():
    """It lets the Peak go outright, so the delay ladder never sees it —
    see the yield tests below."""
    assert should_hold_peak(True, False, CLAIM_WINDOW_S + 1) is False


def test_handoff_off_keeps_the_peak_whatever_the_other_computer_wants():
    assert should_hold_peak(False, False, 10_000) is True


def test_an_occupied_seat_keeps_the_peak():
    assert should_hold_peak(True, True, 10_000) is True


def test_a_locked_seat_lets_the_peak_go():
    assert should_hold_peak(True, False, CLAIM_WINDOW_S + 1) is False


def test_a_command_over_ssh_holds_the_peak_on_a_locked_machine():
    assert should_hold_peak(True, False, CLAIM_WINDOW_S - 1) is True


# --- spotting the other computer -------------------------------------------

def test_a_link_that_dies_young_counts_as_the_other_computer(tmp_path):
    d = make_daemon(tmp_path, FakePeak())
    d._link_started = time.monotonic()
    d._on_ble_drop()
    assert d._strikes == 1
    # A second link, dying just as young, is a second strike.
    d._mark_attempt()
    d._on_ble_drop()
    assert d._strikes == 2


def test_one_disconnection_is_only_scored_once(tmp_path):
    """BlueZ calls back, and then the poll fails and finds the link gone. Both
    reach _on_ble_drop for the same lost link. Scoring the second one measured
    it against a clock that had just been restarted, so it always looked short
    and always struck: a single drop took the count up by two, and four of them
    conceded the Peak to a computer that was never there."""
    d = make_daemon(tmp_path, FakePeak())
    d._link_started = time.monotonic()

    d._on_ble_drop()          # BlueZ's disconnected_callback
    assert d._strikes == 1
    d._on_ble_drop()          # the poll, noticing the same disconnection
    assert d._strikes == 1, "the same lost link was scored twice"
    d._on_ble_drop()
    assert d._strikes == 1

    # A link that actually comes up can be scored again.
    d._mark_attempt()
    d._on_ble_drop()
    assert d._strikes == 2


def test_a_repeat_drop_still_schedules_the_reconnect(tmp_path):
    """Scoring once must not stop the rest of the handler: the reconnect is
    scheduled from here, and _wake leans on that to come back in range."""
    d = make_daemon(tmp_path, FakePeak())
    d._link_started = time.monotonic()
    d._on_ble_drop()
    d.status["connected"] = True
    d._on_ble_drop()
    assert d.status["connected"] is False
    assert d.status["operating_state"] == "Disconnected"


def test_holding_the_peak_a_while_takes_one_strike_off(tmp_path):
    """Not a clean slate: two machines trading it a minute at a time would
    reset each other forever and neither would ever give way."""
    d = make_daemon(tmp_path, FakePeak())
    d._strikes = 3
    d._link_started = time.monotonic() - (CONTENTION_LINK_S + 1)
    d._on_ble_drop()
    assert d._strikes == 2


def test_keeping_the_peak_to_itself_forgets_the_argument(tmp_path):
    d = make_daemon(tmp_path, FakePeak())
    d._strikes = 3
    d._link_started = time.monotonic() - (SETTLED_LINK_S + 1)
    d._on_ble_drop()
    assert d._strikes == 0


def test_letting_go_on_purpose_is_not_a_strike(tmp_path):
    d = make_daemon(tmp_path, FakePeak())
    d._yielded = True
    d._link_started = time.monotonic()
    d._on_ble_drop()
    assert d._strikes == 0


# --- handing over and taking back ------------------------------------------

def test_locking_this_computer_hands_the_peak_over(tmp_path):
    peak = FakePeak()
    d = make_daemon(tmp_path, peak)
    d._last_user_cmd = float("-inf")
    d._presence.active = False

    asyncio.run(d._release_for_handoff())

    assert d._yielded is True
    assert peak.is_connected is False
    assert d.device is None
    assert d.status["handed_off"] is True
    assert d.status["connected"] is False


def test_a_locked_computer_someone_is_driving_keeps_the_peak(tmp_path):
    peak = FakePeak()
    d = make_daemon(tmp_path, peak)
    d._presence.active = False
    d._last_user_cmd = time.monotonic()

    asyncio.run(d._release_for_handoff())

    assert d._yielded is False
    assert peak.is_connected is True


def test_coming_back_claims_the_peak_and_drops_the_standoff(tmp_path):
    d = make_daemon(tmp_path, active=False)
    d._yielded = True
    d._strikes = 4
    scheduled = []
    d._schedule_reconnect = lambda: scheduled.append(True)

    asyncio.run(d._claim_peak("back at this computer"))

    assert d._strikes == 0
    assert d._yielded is False
    assert d.status["handed_off"] is False
    assert scheduled == [True]


def test_claiming_while_already_connected_changes_nothing(tmp_path):
    d = make_daemon(tmp_path, FakePeak())
    scheduled = []
    d._schedule_reconnect = lambda: scheduled.append(True)

    asyncio.run(d._claim_peak("claimed by hand"))

    assert scheduled == []


def test_no_logind_means_this_seat_always_counts_as_in_use(tmp_path):
    d = make_daemon(tmp_path)
    d._presence = FakePresence(active=False, available=False)
    assert d._seat_occupied() is True
    assert d._hold_allowed() is True


def test_handoff_switched_off_ignores_an_empty_seat(tmp_path):
    d = make_daemon(tmp_path)
    d._handoff = False
    d._presence.active = False
    assert d._seat_occupied() is True
    assert d._hold_allowed() is True


def test_a_link_lost_mid_handshake_counts_as_the_other_computer(tmp_path):
    """The clearest tell there is: the Peak goes away before setup finishes."""
    d = make_daemon(tmp_path, FakePeak())
    d._link_started = time.monotonic()
    d.device = None
    d._on_ble_drop()
    assert d._strikes == 1


def test_a_drop_before_any_link_is_not_a_strike(tmp_path):
    d = make_daemon(tmp_path)
    d.device = None
    d._on_ble_drop()
    assert d._strikes == 0


def test_each_retry_inside_one_connect_is_timed_on_its_own(tmp_path):
    """connect() retries internally; a later attempt must not be measured
    from the first one, or a string of short links reads as one long one."""
    d = make_daemon(tmp_path, FakePeak())
    d._link_started = time.monotonic()
    d._on_ble_drop()
    assert d._strikes == 1
    # The next try inside connect() starts its own clock, so its short link
    # is a strike too.
    d._mark_attempt()
    d._on_ble_drop()
    assert d._strikes == 2
    # And a long gap after a drop still reads as a link that held.
    d._link_started = time.monotonic() - (SETTLED_LINK_S + 1)
    d._on_ble_drop()
    assert d._strikes == 0


# --- what the bar says ------------------------------------------------------

def test_bar_shows_the_last_battery_when_another_computer_has_the_peak(capsys):
    """A handed-off Peak is healthy, so the bar shouldn't look broken."""
    print_waybar(
        {
            "connected": False,
            "handed_off": True,
            "battery": 84,
            "operating_state": "Handed off",
            "operating_state_id": -1,
        }
    )
    out = json.loads(capsys.readouterr().out)
    assert out["class"] == "resting"
    assert out["text"] == "\uf241 84%"
    assert out["tooltip"].startswith("Another computer has the Peak")


def test_a_genuinely_disconnected_peak_still_looks_disconnected(capsys):
    print_waybar({"connected": False, "operating_state": "Disconnected", "operating_state_id": -1})
    out = json.loads(capsys.readouterr().out)
    assert out["class"] == "disconnected"
    assert out["text"] == "Peak"


def test_resting_wins_over_handoff_in_the_bar(capsys):
    """Battery saver's own wording stays put if both flags are somehow set."""
    print_waybar(
        {"connected": False, "resting": True, "handed_off": True, "battery": 84,
         "operating_state": "Resting", "operating_state_id": -1}
    )
    out = json.loads(capsys.readouterr().out)
    assert out["tooltip"].startswith("Resting to save battery")


def test_pressing_connect_takes_the_peak_back(tmp_path):
    """Connect is deliberate, so it must beat an ongoing standoff."""
    d = make_daemon(tmp_path)
    d._strikes = 4
    d._yielded = True
    seen = []

    async def fake_connect(name, mac):
        seen.append((name, mac))
        return d.status

    d._connect = fake_connect
    asyncio.run(d.handle("connect", {}))

    assert d._strikes == 0
    assert d._yielded is False
    assert seen == [(None, None)]


def test_a_retry_that_never_linked_still_restarts_the_clock(tmp_path):
    """A try that fails outright never reaches _on_ble_drop, so only the
    on_attempt hook keeps the next drop measured against the right try."""
    d = make_daemon(tmp_path, FakePeak())
    d._link_started = time.monotonic() - 600
    d._mark_attempt()
    d._on_ble_drop()
    assert d._strikes == 1


def test_ble_reports_every_internal_attempt(tmp_path):
    """The hook has to fire per try inside connect(), not once per call."""
    import inspect

    from quickpuff.ble import PuffcoBLE

    src = inspect.getsource(PuffcoBLE.connect)
    body = src.split("for attempt in range", 1)
    assert len(body) == 2, "connect() no longer loops over attempts"
    assert "self._on_attempt()" in body[1], "on_attempt is not called inside the retry loop"


def test_slow_setup_is_not_counted_as_time_holding_the_peak(tmp_path):
    """Establishing a link can take tens of seconds on a busy radio. Counting
    that as time we held the Peak made short links look long and lost strikes.
    """
    d = make_daemon(tmp_path, FakePeak())
    d._mark_attempt()
    # ...a slow setup, then the link becomes usable, then dies soon after.
    d._link_started = time.monotonic()
    d._on_ble_drop()
    assert d._strikes == 1


# --- battery saver must not go behind handoff's back -------------------------

def test_a_rest_check_in_leaves_the_peak_alone_when_nobody_is_here(tmp_path):
    """Resting hides drops from the strike count, so a check-in would take the
    Peak off the other computer with nothing to notice it had happened."""
    d = make_daemon(tmp_path, active=False)
    d._last_user_cmd = float("-inf")
    d._resting = True
    tried = []

    async def fake_connect(*a, **kw):
        tried.append(True)
        return d.status

    d._connect = fake_connect
    asyncio.run(d._check_in())
    assert tried == []


def test_a_rest_check_in_still_happens_when_someone_is_here(tmp_path):
    d = make_daemon(tmp_path, active=True)
    d._resting = True
    tried = []

    async def fake_connect(*a, **kw):
        tried.append(True)
        return d.status

    async def noop(*a, **kw):
        return None

    d._connect = fake_connect
    d._sync_usage_safe = noop
    d._rest = noop
    asyncio.run(d._check_in())
    assert tried == [True]


def test_letting_go_while_resting_stops_calling_it_resting(tmp_path):
    """Battery saver's wording wins in the bar, so leaving both flags set
    tells the user the Peak is saving battery when another computer has it."""
    d = make_daemon(tmp_path, FakePeak())
    d._resting = True
    d.status["resting"] = True

    asyncio.run(d._yield_peak())

    assert d.status["resting"] is False
    assert d._resting is False
    assert d.status["handed_off"] is True


def test_the_bar_says_handed_off_not_resting_after_letting_go(tmp_path, capsys):
    d = make_daemon(tmp_path, FakePeak())
    d._resting = True
    d.status["resting"] = True
    d.status["battery"] = 73
    asyncio.run(d._yield_peak())

    print_waybar(d.status)
    out = json.loads(capsys.readouterr().out)
    assert out["tooltip"].startswith("Another computer has the Peak")


def test_the_bar_claims_no_battery_it_never_read(capsys):
    """A daemon started while the other computer has the Peak has never read
    one, so "0% at the last check" would be inventing a reading."""
    print_waybar(
        {"connected": False, "handed_off": True, "battery": 0,
         "operating_state": "Handed off", "operating_state_id": -1}
    )
    out = json.loads(capsys.readouterr().out)
    assert out["tooltip"] == "Another computer has the Peak"
    assert out["text"] == "Peak"
    assert "0%" not in out["tooltip"]


# --- the score that decides who gives way ----------------------------------

def test_a_link_taken_early_is_a_strike_against():
    assert strikes_after_drop(0, 1.0) == 1
    assert strikes_after_drop(3, CONTENTION_LINK_S - 1) == 4


def test_a_link_held_a_while_counts_in_this_machine_s_favour():
    assert strikes_after_drop(3, CONTENTION_LINK_S + 1) == 2
    assert strikes_after_drop(1, SETTLED_LINK_S - 1) == 0


def test_the_score_never_goes_below_nothing():
    assert strikes_after_drop(0, CONTENTION_LINK_S + 1) == 0


def test_trading_the_peak_evenly_still_settles_it():
    """The failure this scoring exists to fix: two machines alternating
    minute-long holds used to reset each other forever, so neither ever
    conceded and the Peak was never left alone.

    Losing twice for every win, a machine reaches the point of giving way.
    """
    strikes = 0
    for _ in range(12):
        strikes = strikes_after_drop(strikes, 2.0)   # taken off it
        strikes = strikes_after_drop(strikes, 2.0)   # taken off it again
        strikes = strikes_after_drop(strikes, 90.0)  # won one back
        if strikes >= CONCEDE_AFTER_STRIKES:
            break
    assert strikes >= CONCEDE_AFTER_STRIKES


def test_the_machine_winning_the_exchanges_never_gives_way():
    """Mirror of the above: it must be the loser that concedes, not both."""
    strikes = 0
    for _ in range(12):
        strikes = strikes_after_drop(strikes, 90.0)  # held it
        strikes = strikes_after_drop(strikes, 90.0)  # held it again
        strikes = strikes_after_drop(strikes, 2.0)   # lost one
        assert strikes < CONCEDE_AFTER_STRIKES


def test_watching_the_panel_claims_the_peak_for_this_machine(tmp_path):
    """With no screen lock to go on, an open panel is the only evidence of
    where the user is — so it must not be the machine that gives way."""
    d = make_daemon(tmp_path, FakePeak())
    d._strikes = CONCEDE_AFTER_STRIKES

    asyncio.run(d.handle("status", {"watch": True}))

    assert d._strikes == 0
    assert conceded(d._handoff, d._strikes) is False


# --- the bar must not claim a link that is gone -----------------------------

def test_status_stops_claiming_a_link_that_died_during_the_snapshot(tmp_path):
    """A connect writes its snapshot after talking to the Peak. If the link
    died in between, the drop has already fired and nothing is left to clear
    the flag — so the bar kept showing a temperature for a Peak the other
    computer had taken, while the log said this machine had given way.
    """
    d = make_daemon(tmp_path)
    d.device = None
    d.status.update(
        {"connected": True, "handed_off": True, "heater_temp_f": 77,
         "operating_state": "Idle", "operating_state_id": 6, "battery": 71}
    )

    result = asyncio.run(d.handle("status", {}))

    assert result["connected"] is False
    assert result["heater_temp_f"] is None
    assert result["operating_state"] == "Handed off"


def test_a_live_link_is_left_alone(tmp_path):
    d = make_daemon(tmp_path, FakePeak())
    d.status.update({"connected": True, "heater_temp_f": 77, "operating_state_id": 6})
    result = asyncio.run(d.handle("status", {}))
    assert result["connected"] is True
    assert result["heater_temp_f"] == 77


def test_the_bar_reads_handed_off_after_a_link_dies_mid_snapshot(tmp_path, capsys):
    d = make_daemon(tmp_path)
    d.device = None
    d.status.update({"connected": True, "handed_off": True, "battery": 71,
                     "heater_temp_f": 77, "operating_state_id": 6})
    print_waybar(asyncio.run(d.handle("status", {})))
    out = json.loads(capsys.readouterr().out)
    assert out["tooltip"].startswith("Another computer has the Peak")
    assert "77" not in out["text"]


def test_uncontended_backoff_climbs_and_stops_hammering():
    """A Peak that is off or out of range must not be retried forever at a
    near-flat interval: each try holds its radio at ~9.6 mA against ~0.5 mA
    for one left alone."""
    from quickpuff.daemon import (
        RECONNECT_BACKOFF_CEILING_S,
        RECONNECT_BACKOFF_GROWTH,
        next_backoff,
    )

    base = 2.0
    waits = []
    for _ in range(12):
        waits.append(base)
        base = next_backoff(base)

    assert waits[0] == 2.0
    assert waits == sorted(waits), "each wait is at least as long as the last"
    assert base == RECONNECT_BACKOFF_CEILING_S, "it settles on the ceiling"
    assert next_backoff(RECONNECT_BACKOFF_CEILING_S) == RECONNECT_BACKOFF_CEILING_S
    # An hour of a Peak that never answers costs far fewer reaches than the
    # flat-20s behaviour that ran 120 attempts in 68 minutes.
    assert sum(waits) > 200.0
    assert RECONNECT_BACKOFF_GROWTH > 1.0


NOT_FOUND = (
    "Bluetooth connect failed (BleakDeviceNotFoundError: Device with address "
    "AA:BB:CC:11:22:33 was not found.). Tap the device to wake it, keep it close, and try again."
)
TIMED_OUT = (
    "Bluetooth connect failed (TimeoutError: TimeoutError). "
    "Tap the device to wake it, keep it close, and try again."
)


def test_only_a_peak_bluez_cannot_see_counts_as_absent():
    from quickpuff.daemon import peak_not_found

    assert peak_not_found(ConnectionError(NOT_FOUND))
    assert not peak_not_found(ConnectionError(TIMED_OUT))
    assert not peak_not_found(RuntimeError("Client not connected"))
    # The Peak answered; only its services didn't resolve.
    assert not peak_not_found(ConnectionError(
        "Bluetooth connect failed (BleakCharacteristicNotFoundError: "
        "Characteristic 0000fff1 was not found!). Tap the device to wake it."
    ))


def test_the_absent_wait_starts_after_enough_misses():
    from quickpuff.daemon import ABSENT_AFTER_MISSES, ABSENT_BACKOFF_S, absent_delay

    assert absent_delay(0, 2.0) == 2.0
    assert absent_delay(ABSENT_AFTER_MISSES - 1, 60.0) == 60.0
    assert absent_delay(ABSENT_AFTER_MISSES, 60.0) == ABSENT_BACKOFF_S
    # A longer standoff (conceded to another computer) is never shortened.
    assert absent_delay(ABSENT_AFTER_MISSES, ABSENT_BACKOFF_S * 2) == ABSENT_BACKOFF_S * 2


def _run_retry(tmp_path, monkeypatch, failures, message, strikes=0):
    """Drive the real reconnect loop: `failures` tries raise `message`, the
    next one links. Returns every wait the loop asked for."""
    import quickpuff.daemon as qd

    d = make_daemon(tmp_path)
    d._strikes = strikes
    waits, tries = [], []
    real_sleep = asyncio.sleep

    async def fake_sleep(seconds):
        waits.append(seconds)
        await real_sleep(0)

    async def fake_connect(name, mac):
        tries.append(True)
        if len(tries) <= failures:
            raise ConnectionError(message)
        d.device = FakePeak()
        return d.status

    monkeypatch.setattr(qd.asyncio, "sleep", fake_sleep)
    d._connect = fake_connect

    async def scenario():
        d._schedule_reconnect()
        await d._reconnect_task

    asyncio.run(scenario())
    assert len(tries) == failures + 1
    return waits


def test_a_peak_that_stays_missing_is_looked_for_rarely(tmp_path, monkeypatch):
    """Seen live: 387 rounds of three ~45 s connects in one day while the
    Peak was away. Once it has been missing for a while, look in rarely."""
    from quickpuff.daemon import ABSENT_AFTER_MISSES, ABSENT_BACKOFF_S

    waits = _run_retry(tmp_path, monkeypatch, ABSENT_AFTER_MISSES + 2, NOT_FOUND)
    assert all(w < ABSENT_BACKOFF_S for w in waits[:ABSENT_AFTER_MISSES])
    assert waits[ABSENT_AFTER_MISSES:] == [ABSENT_BACKOFF_S] * 3


def test_a_peak_that_is_there_but_slow_keeps_the_normal_backoff(tmp_path, monkeypatch):
    from quickpuff.daemon import ABSENT_AFTER_MISSES, RECONNECT_BACKOFF_CEILING_S

    waits = _run_retry(tmp_path, monkeypatch, ABSENT_AFTER_MISSES + 4, TIMED_OUT)
    assert max(waits) <= RECONNECT_BACKOFF_CEILING_S


def test_a_peak_the_other_computer_holds_keeps_handoff_waits(tmp_path, monkeypatch):
    """A Peak held elsewhere stops advertising, so it reads as not found;
    handoff's own standoff waits apply, not the absent one."""
    from quickpuff.daemon import ABSENT_AFTER_MISSES, ABSENT_BACKOFF_S

    waits = _run_retry(tmp_path, monkeypatch, ABSENT_AFTER_MISSES + 3, NOT_FOUND, strikes=1)
    assert max(waits) < ABSENT_BACKOFF_S


class _ParkedLoop:
    """The reconnect loop under a hand-cranked clock: waits shorter than the
    absent wait pass at once, the long one stays parked until released."""

    def __init__(self, tmp_path, monkeypatch):
        import quickpuff.daemon as qd

        self.qd = qd
        self.d = make_daemon(tmp_path)
        self.d._auto_reconnect = True
        self.pending, self.tries = [], []
        self.peak_here = False
        self.real_sleep = asyncio.sleep

        async def fake_sleep(seconds):
            if seconds <= 0.01:
                return await self.real_sleep(0)
            fut = asyncio.get_running_loop().create_future()
            self.pending.append((seconds, fut))
            await fut

        async def fake_connect(name, mac, **kw):
            self.tries.append(self.peak_here)
            if not self.peak_here:
                raise ConnectionError(NOT_FOUND)
            self.d.device = FakePeak()
            return self.d.status

        monkeypatch.setattr(qd.asyncio, "sleep", fake_sleep)
        self.d._connect = fake_connect

    async def settle(self):
        for _ in range(50):
            await self.real_sleep(0)

    async def release_short(self):
        for _ in range(100):
            await self.settle()
            short = [f for s, f in self.pending if not f.done() and s < self.qd.ABSENT_BACKOFF_S]
            if not short:
                return
            for f in short:
                f.set_result(None)

    def waiting(self):
        return [s for s, f in self.pending if not f.done()]

    async def park(self):
        self.d._schedule_reconnect()
        await self.release_short()
        assert self.waiting() == [self.qd.ABSENT_BACKOFF_S]

    def stop(self):
        self.d._want_connected = False
        task = self.d._reconnect_task
        if task and not task.done():
            task.cancel()


def test_connect_during_the_long_wait_then_a_drop_retries_at_once(tmp_path, monkeypatch):
    """Review find: Connect linked the Peak while the loop sat in its 10 min
    wait; a drop a minute later then found that stale loop and did nothing."""
    loop = _ParkedLoop(tmp_path, monkeypatch)

    async def scenario():
        await loop.park()
        loop.peak_here = True
        await loop.d.handle("connect", {})
        n = len(loop.tries)
        loop.d.device.is_connected = False      # the link drops
        loop.d._schedule_reconnect()            # what the drop handler does
        await loop.release_short()
        assert loop.tries[n:] == [True], "a fresh try right away"
        assert loop.waiting() == [], "no stale 10 min wait left behind"
        loop.stop()

    asyncio.run(scenario())


def test_a_long_wait_ending_leaves_a_resting_peak_alone(tmp_path, monkeypatch):
    """Review find: battery saver rested the Peak after Connect; when the
    stale wait ended, the loop reached for it and pulled it out of rest."""
    loop = _ParkedLoop(tmp_path, monkeypatch)

    async def scenario():
        await loop.park()
        loop.peak_here = True
        await loop.d.handle("connect", {})
        loop.d.device = None                    # battery saver let it go
        loop.d._resting = True
        n = len(loop.tries)
        for _, f in loop.pending:
            if not f.done():
                f.set_result(None)
        await loop.settle()
        assert loop.tries[n:] == []
        loop.stop()

    asyncio.run(scenario())


# --- the poll must not outlive its link --------------------------------------

class PollingPeak(FakePeak):
    def __init__(self, fail=False):
        super().__init__()
        self.fail = fail

    async def poll_fast(self):
        if self.fail:
            self.is_connected = False
            raise RuntimeError("Client not connected")
        return {}


def test_a_reconnect_clearing_the_device_mid_poll_is_not_a_strike(tmp_path):
    """Seen live: the poll slept, a reconnect cleared self.device and started
    its attempt clock, the poll woke and reached for None, and that crash was
    scored as a lost link — a strike one second before the connect succeeded."""

    async def scenario():
        d = make_daemon(tmp_path, PollingPeak())
        d._start_poll()
        await asyncio.sleep(0)            # the poll is asleep between reads
        d.device = None                   # a reconnect tears the link down...
        d._mark_attempt()                 # ...and starts its own attempt clock
        d._poll_wake.set()
        await asyncio.wait_for(d._poll_task, timeout=2)
        assert d._strikes == 0

    asyncio.run(scenario())


def test_the_poll_still_reports_its_own_link_dying(tmp_path):
    async def scenario():
        d = make_daemon(tmp_path, PollingPeak(fail=True))
        d._link_started = time.monotonic()
        d._start_poll()
        await asyncio.sleep(0)
        d._poll_wake.set()
        await asyncio.wait_for(d._poll_task, timeout=2)
        assert d._strikes == 1
        assert d.status["connected"] is False

    asyncio.run(scenario())


# --- letting go on purpose ---------------------------------------------------

from quickpuff.ble import LoraxError  # noqa: E402


class SwitchingOffPeak(FakePeak):
    """MASTER_OFF takes the link down before the reply: bleak calls back as the
    link dies, and the pending command fails with "Device disconnected"."""

    def __init__(self, stays_up=False):
        super().__init__()
        self.stays_up = stays_up
        self.daemon = None

    async def power_off(self):
        if self.stays_up:
            raise LoraxError("Lorax status 0x02")
        self.is_connected = False
        self.daemon._on_ble_drop()
        raise LoraxError("Device disconnected")

    async def disconnect(self):
        was = self.is_connected
        self.is_connected = False
        if was and self.daemon:
            self.daemon._on_ble_drop()


def test_switching_the_peak_off_is_a_success_not_a_lost_link(tmp_path):
    async def scenario():
        peak = SwitchingOffPeak()
        d = make_daemon(tmp_path, peak)
        peak.daemon = d
        d._loop = asyncio.get_running_loop()
        d._link_started = time.monotonic()      # a young link: would strike

        assert await d.handle("power_off", {}) == {"ok": True}
        await asyncio.sleep(0)                  # let the drop's follow-up run

        assert d._strikes == 0
        assert d._reconnect_task is None, "chasing a Peak that was switched off"
        assert d.status["resting"] is True
        assert d.status["powered_off"] is True
        d._rest_task.cancel()

    asyncio.run(scenario())


def test_a_power_off_the_peak_refused_still_fails(tmp_path):
    async def scenario():
        peak = SwitchingOffPeak(stays_up=True)
        d = make_daemon(tmp_path, peak)
        peak.daemon = d
        try:
            await d.handle("power_off", {})
        except LoraxError:
            pass
        else:
            raise AssertionError("a refused power-off reported success")
        assert d._resting is False

    asyncio.run(scenario())


def test_pressing_disconnect_is_not_a_strike(tmp_path):
    async def scenario():
        peak = SwitchingOffPeak()
        d = make_daemon(tmp_path, peak)
        peak.daemon = d
        d._link_started = time.monotonic()      # young enough to strike
        await d._disconnect(forget=True)
        assert d._strikes == 0

    asyncio.run(scenario())


def test_bar_says_switched_off_rather_than_resting(capsys):
    print_waybar(
        {
            "connected": False,
            "resting": True,
            "powered_off": True,
            "battery": 39,
            "operating_state": "Resting",
            "operating_state_id": -1,
        }
    )
    out = json.loads(capsys.readouterr().out)
    assert out["class"] == "resting"
    assert out["tooltip"].startswith("Switched off")
    assert "39%" in out["tooltip"]
