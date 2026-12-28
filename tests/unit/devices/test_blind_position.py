"""Timed blind presets, position estimate and calibration.

No real blind is touched: the Tuya LAN is a fake ``set_cover``/``list_devices``
and every travel time runs on a fake clock the test advances.
"""

from __future__ import annotations

import asyncio
import threading
import time
from typing import Callable, List, Optional, Tuple

import pytest

from src.devices.tuya import blind_automation as B
from src.devices.tuya import blind_position as P
from src.devices.tuya import blind_timing as T
from src.devices.tuya.tuya_client import (
    COVER_SEND_WAIT_S,
    TuyaCommandError,
    TuyaDeviceInfo,
)

DOWN_S = 20.0
UP_S = 24.0


class FakeClock:
    """``sleep`` only returns once :meth:`advance` passes its deadline."""

    def __init__(self) -> None:
        self.now = 1000.0
        self._waiting: List[Tuple[float, "asyncio.Future[None]"]] = []
        # Worker threads held inside a call that takes time.
        self._held: List[Tuple[float, threading.Event]] = []
        # Sends handed to a worker thread and not finished, and those stuck in a hang.
        self.sending = 0
        self.hanging = 0

    def __call__(self) -> float:
        return self.now

    async def sleep(self, delay: float) -> None:
        future: "asyncio.Future[None]" = asyncio.get_running_loop().create_future()
        self._waiting.append((self.now + delay, future))
        await future

    def hold(self, seconds: float) -> None:
        """Block the calling worker thread for ``seconds`` of fake time."""
        released = threading.Event()
        self._held.append((self.now + seconds, released))
        assert released.wait(20), "the test never advanced the clock past this call"

    async def advance(self, seconds: float) -> None:
        end = self.now + seconds
        await self.settle()
        while True:
            due = [(at, w) for at, w in self._waiting if at <= end and not w.done()]
            due += [(at, h) for at, h in self._held if at <= end and not h.is_set()]
            if not due:
                break
            at, waiter = min(due, key=lambda entry: entry[0])
            self.now = max(self.now, at)
            if isinstance(waiter, threading.Event):
                waiter.set()
            else:
                waiter.set_result(None)
            await self.settle()
        self.now = end

    async def settle(self) -> None:
        """Wait until every send has finished or is parked in its worker thread.

        Moving the clock while a thread is still on its way to :meth:`hold` would
        time that send from the later moment, which a loaded machine does.
        """
        deadline = time.monotonic() + 20
        quiet = 0
        while quiet < 3:
            await asyncio.sleep(0.01)
            parked = self.hanging + sum(not held.is_set() for _, held in self._held)
            quiet = quiet + 1 if self.sending <= parked else 0
            assert time.monotonic() < deadline, "a send neither finished nor parked"


class FakeLan:
    def __init__(self, clock: FakeClock) -> None:
        self.clock = clock
        self.sent: List[Tuple[float, str, str]] = []
        self.fail: List[str] = []
        self.hang: Optional[Callable[[], None]] = None

    def set_cover(self, device_id: str, action: str) -> dict:
        self.sent.append((self.clock.now - 1000.0, device_id, action))
        if self.hang is not None and action != "stop":
            hang, self.hang = self.hang, None
            self.clock.hanging += 1
            try:
                hang()
            finally:
                self.clock.hanging -= 1
        if action in self.fail:
            raise TuyaCommandError("no answer")
        return {}

    @property
    def actions(self) -> List[str]:
        return [action for _, _, action in self.sent]


class FakeBlind:
    """A blind that moves the moment a command frame reaches it.

    ``set_cover`` returns only after the client's fixed wait for the answer,
    as the real call does.
    """

    def __init__(self, clock: FakeClock, down_s: float, up_s: float, position: float) -> None:
        self.clock, self.down_s, self.up_s = clock, down_s, up_s
        self._position, self._action, self._since = position, "stop", clock.now

    @property
    def position(self) -> float:
        elapsed = self.clock.now - self._since
        step = {"close": elapsed / self.down_s, "open": -elapsed / self.up_s, "stop": 0.0}
        return min(1.0, max(0.0, self._position + step[self._action]))

    def set_cover(self, device_id: str, action: str) -> dict:
        self._position = self.position
        self._action, self._since = action, self.clock.now
        self.clock.hold(COVER_SEND_WAIT_S)
        return {}


def _info(device_id: str) -> TuyaDeviceInfo:
    return TuyaDeviceInfo(
        device_id=device_id, name=device_id, ip="192.0.2.1", version=3.4,
        has_local_key=True, category="qt", cover_control_dps="1",
    )


@pytest.fixture
def rig(monkeypatch: pytest.MonkeyPatch):
    clock = FakeClock()
    lan = FakeLan(clock)
    monkeypatch.setattr(B, "set_cover", lan.set_cover)
    run_in = B.run_in

    async def counted_run_in(*args):
        clock.sending += 1
        try:
            return await run_in(*args)
        finally:
            clock.sending -= 1

    monkeypatch.setattr(B, "run_in", counted_run_in)
    monkeypatch.setattr(B, "list_devices", lambda: [_info("a"), _info("b")])
    monkeypatch.setattr(P.presets, "sleep", clock.sleep)
    monkeypatch.setattr(P.presets.tracker, "clock", clock)
    monkeypatch.setattr(P.presets.tracker, "wall", clock)
    monkeypatch.setattr(B, "clock", clock)
    T.update_blind_timing("a", {"down_s": DOWN_S, "up_s": UP_S})
    return clock, lan


def _position(device_id: str = "a") -> Optional[float]:
    return P.presets.tracker.estimate(device_id).position


@pytest.mark.parametrize("fraction", P.PRESETS)
def test_preset_from_the_top_stops_at_its_share_of_the_travel(rig, fraction: float) -> None:
    clock, lan = rig

    async def scenario() -> None:
        P.presets.tracker.set_position("a", 0.0)
        start = await P.presets.go_to("a", fraction)
        assert start.status == "moving" and not start.goes_up_first
        await clock.advance(DOWN_S)

    asyncio.run(scenario())
    assert lan.actions == ["close", "stop"]
    stopped_at = lan.sent[1][0]
    assert stopped_at == pytest.approx(fraction * DOWN_S, abs=0.05 * DOWN_S)
    assert _position() == pytest.approx(fraction, abs=0.05)


def test_preset_above_the_current_position_goes_up_on_the_up_time(rig) -> None:
    clock, lan = rig

    async def scenario() -> None:
        P.presets.tracker.set_position("a", 0.75)
        await P.presets.go_to("a", 0.25)
        await clock.advance(UP_S)

    asyncio.run(scenario())
    assert lan.actions == ["open", "stop"]
    assert lan.sent[1][0] == pytest.approx(0.5 * UP_S, abs=0.05 * UP_S)
    assert _position() == pytest.approx(0.25, abs=0.05)


def test_unknown_position_goes_fully_up_first(rig) -> None:
    clock, lan = rig

    async def scenario() -> None:
        start = await P.presets.go_to("a", 0.5)
        assert start.goes_up_first
        await clock.advance(UP_S + DOWN_S + 10)

    asyncio.run(scenario())
    assert lan.actions == ["open", "close", "stop"]
    assert lan.sent[1][0] >= UP_S
    assert lan.sent[2][0] - lan.sent[1][0] == pytest.approx(0.5 * DOWN_S, abs=0.05 * DOWN_S)
    assert _position() == pytest.approx(0.5, abs=0.05)


@pytest.mark.parametrize("fraction", P.PRESETS)
@pytest.mark.parametrize(
    "known, really_at", [(None, 0.6), (0.0, 0.0), (1.0, 1.0)], ids=["unknown", "top", "bottom"]
)
@pytest.mark.parametrize("down_s, up_s", [(12.0, 14.0), (30.0, 32.0)])
def test_the_blind_itself_ends_at_the_preset(
    rig, monkeypatch, caplog, down_s, up_s, known, really_at, fraction
) -> None:
    """The blind moves when the frame lands, a second before the send returns."""
    clock, _ = rig
    caplog.set_level("INFO")
    blind = FakeBlind(clock, down_s, up_s, really_at)
    monkeypatch.setattr(B, "set_cover", blind.set_cover)
    T.update_blind_timing("a", {"down_s": down_s, "up_s": up_s})

    async def scenario() -> None:
        if known is not None:
            P.presets.tracker.set_position("a", known)
        go = asyncio.create_task(P.presets.go_to("a", fraction))
        await clock.advance(1.1 * up_s + down_s + 5)
        await go

    asyncio.run(scenario())
    assert blind.position == pytest.approx(fraction, abs=0.02)
    assert _position() == pytest.approx(blind.position, abs=0.02)
    log = caplog.text
    assert "planned" in log and "stop scheduled" in log and "stop sent" in log


def test_a_slow_worker_thread_does_not_move_the_fake_clock_early(rig, monkeypatch) -> None:
    """A loaded machine reaches the send late; the clock has to wait for it."""
    clock, _ = rig
    blind = FakeBlind(clock, DOWN_S, UP_S, 0.0)
    stop_sent = threading.Event()

    def late_set_cover(device_id: str, action: str) -> dict:
        if action == "stop":
            stop_sent.set()
        else:
            # The move's thread is slow: it starts only after this real wait,
            # unless a clock that did not wait for it gets the Stop out first.
            stop_sent.wait(0.5)
        return blind.set_cover(device_id, action)

    monkeypatch.setattr(B, "set_cover", late_set_cover)

    async def scenario() -> None:
        P.presets.tracker.set_position("a", 0.0)
        go = asyncio.create_task(P.presets.go_to("a", 0.25))
        await clock.advance(DOWN_S)
        await go

    asyncio.run(scenario())
    assert _position() == pytest.approx(0.25, abs=0.02)
    assert blind.position == pytest.approx(0.25, abs=0.02)


def test_repeated_presets_do_not_drift(rig, monkeypatch) -> None:
    clock, _ = rig
    blind = FakeBlind(clock, DOWN_S, UP_S, 0.0)
    monkeypatch.setattr(B, "set_cover", blind.set_cover)

    async def scenario() -> None:
        P.presets.tracker.set_position("a", 0.0)
        for fraction in (0.25, 0.5, 0.75, 0.25, 0.75, 0.5):
            go = asyncio.create_task(P.presets.go_to("a", fraction))
            await clock.advance(UP_S)
            await go

    asyncio.run(scenario())
    assert blind.position == pytest.approx(0.5, abs=0.02)


def test_a_run_shorter_than_the_send_keeps_the_estimate_right(rig, monkeypatch) -> None:
    clock, _ = rig
    blind = FakeBlind(clock, DOWN_S, UP_S, 0.22)
    monkeypatch.setattr(B, "set_cover", blind.set_cover)

    async def scenario() -> None:
        P.presets.tracker.set_position("a", 0.22)
        go = asyncio.create_task(P.presets.go_to("a", 0.25))
        await clock.advance(5)
        await go

    asyncio.run(scenario())
    assert blind.position == pytest.approx(0.25, abs=0.01)
    assert _position() == pytest.approx(0.25, abs=0.01)


def test_calibration_measures_from_the_moment_the_blind_starts(rig, monkeypatch) -> None:
    clock, _ = rig
    blind = FakeBlind(clock, 17.0, 19.0, 0.0)
    monkeypatch.setattr(B, "set_cover", blind.set_cover)

    async def scenario() -> None:
        start = asyncio.create_task(P.presets.start_calibration("a", "down"))
        await clock.advance(17.0)
        await start
        P.presets.finish_calibration("a", "down")

    asyncio.run(scenario())
    assert T.load_blind_timing("a").down_s == 17.0


@pytest.mark.parametrize("tap", ["open", "close", "stop"])
def test_a_newer_tap_cancels_the_pending_timed_stop(rig, tap: str) -> None:
    clock, lan = rig

    async def scenario() -> None:
        P.presets.tracker.set_position("a", 0.0)
        await P.presets.go_to("a", 0.5)
        await clock.advance(4)
        await B.move_blinds(tap, ["a"])
        await clock.advance(DOWN_S)

    asyncio.run(scenario())
    assert lan.actions == ["close", tap]


def test_a_newer_preset_replaces_the_pending_one(rig) -> None:
    clock, lan = rig

    async def scenario() -> None:
        P.presets.tracker.set_position("a", 0.0)
        await P.presets.go_to("a", 0.25)
        await clock.advance(2)
        await P.presets.go_to("a", 0.75)
        await clock.advance(DOWN_S)

    asyncio.run(scenario())
    assert lan.actions == ["close", "close", "stop"]
    assert lan.sent[2][0] == pytest.approx(0.75 * DOWN_S, abs=0.05 * DOWN_S)


def test_a_move_send_that_hangs_does_not_hold_the_stop_back(rig) -> None:
    clock, lan = rig
    release = threading.Event()
    lan.hang = release.wait

    async def scenario() -> None:
        P.presets.tracker.set_position("a", 0.0)
        go = asyncio.create_task(P.presets.go_to("a", 0.25))
        await clock.advance(0.25 * DOWN_S)
        assert "stop" in lan.actions
        release.set()
        await go

    asyncio.run(scenario())
    # Whether the hung move reached the blind is not known.
    assert _position() is None


def test_a_move_the_blind_refuses_is_stopped_and_reported(rig) -> None:
    clock, lan = rig
    lan.fail = ["close"]

    async def scenario() -> None:
        P.presets.tracker.set_position("a", 0.0)
        with pytest.raises(P.BlindSendError):
            await P.presets.go_to("a", 0.5)
        await clock.advance(DOWN_S)

    asyncio.run(scenario())
    # No 30 s retry of the move: a late retry would run the blind to the end.
    assert lan.actions == ["close", "stop"]


def test_a_failed_timed_stop_is_retried(rig) -> None:
    clock, lan = rig
    lan.fail = ["stop"]

    async def scenario() -> None:
        P.presets.tracker.set_position("a", 0.0)
        await P.presets.go_to("a", 0.25)
        await clock.advance(0.25 * DOWN_S + sum(B.STOP_RETRY_DELAYS_S))

    asyncio.run(scenario())
    assert lan.actions == ["close"] + ["stop"] * 4
    assert _position() is None


def test_preset_needs_both_travel_times(rig) -> None:
    with pytest.raises(P.NotCalibratedError):
        asyncio.run(P.presets.go_to("b", 0.5))
    assert rig[1].sent == []


def test_a_full_move_resets_the_estimate_after_its_travel_time(rig) -> None:
    clock, _ = rig

    async def scenario() -> None:
        await B.move_blinds("close", ["a"])
        await clock.advance(DOWN_S - 1)
        assert _position() is None
        await clock.advance(1)
        assert _position() == 1.0

    asyncio.run(scenario())


def test_calibration_times_each_direction_and_fills_the_group(rig) -> None:
    clock, lan = rig
    T.update_blind_timing("a", {"group": "living"})
    T.update_blind_timing("b", {"group": "living"})

    async def scenario() -> None:
        await P.presets.start_calibration("a", "down")
        await clock.advance(31.0)
        P.presets.finish_calibration("a", "down")
        await P.presets.start_calibration("a", "up")
        await clock.advance(33.5)
        P.presets.finish_calibration("a", "up")

    asyncio.run(scenario())
    assert lan.actions == ["close", "open"]
    assert T.load_blind_timing("a") == T.BlindTiming(31.0, 33.5, "living")
    assert T.load_blind_timing("b") == T.BlindTiming(31.0, 33.5, "living")
    assert _position() == 0.0


def test_another_command_voids_a_calibration(rig) -> None:
    clock, _ = rig

    async def scenario() -> None:
        await P.presets.start_calibration("a", "down")
        await clock.advance(5)
        await B.move_blinds("stop", ["a"])
        with pytest.raises(P.CalibrationError):
            P.presets.finish_calibration("a", "down")

    asyncio.run(scenario())
    assert T.load_blind_timing("a").down_s == DOWN_S


def test_editing_one_blind_leaves_its_group_alone_and_a_joiner_copies_it(rig) -> None:
    T.update_blind_timing("a", {"group": "living"})
    assert T.update_blind_timing("b", {"group": "living"}) == T.BlindTiming(DOWN_S, UP_S, "living")
    T.update_blind_timing("b", {"down_s": 12})
    assert T.load_blind_timing("a").down_s == DOWN_S
    with pytest.raises(ValueError):
        T.update_blind_timing("b", {"up_s": 1})


def _restart(clock: FakeClock, down_for: float = 0.0) -> P.PositionTracker:
    """A new process: empty memory, a monotonic clock that starts over."""
    return P.PositionTracker(clock=lambda: clock.now - 900.0, wall=lambda: clock.now + down_for)


def test_a_stop_mid_travel_is_saved_and_read_back(rig) -> None:
    clock, _ = rig

    async def scenario() -> None:
        P.presets.tracker.set_position("a", 0.0)
        await B.move_blinds("close", ["a"])
        await clock.advance(0.4 * DOWN_S)
        await B.move_blinds("stop", ["a"])

    asyncio.run(scenario())
    saved = _restart(clock).estimate("a")
    assert saved.position == pytest.approx(0.4, abs=0.02)
    assert saved.recorded_at == pytest.approx(clock.now, abs=1.5)
    assert saved.unknown_reason is None


@pytest.mark.parametrize("action, end", [("open", 0.0), ("close", 1.0)])
def test_a_full_move_nobody_read_still_ends_after_a_restart(rig, action, end) -> None:
    clock, _ = rig
    asyncio.run(B.move_blinds(action, ["a"]))
    started = clock.now - COVER_SEND_WAIT_S

    saved = _restart(clock, down_for=3600).estimate("a")
    travel = DOWN_S if action == "close" else UP_S
    assert saved.position == end and saved.moving is None
    assert saved.recorded_at == pytest.approx(started + travel, abs=1.5)


def test_a_preset_after_a_restart_starts_from_the_saved_position(rig, monkeypatch) -> None:
    clock, lan = rig
    P.presets.tracker.set_position("a", 0.25)
    P.presets.reset()

    async def scenario() -> None:
        start = await P.presets.go_to("a", 0.75)
        assert not start.goes_up_first
        await clock.advance(DOWN_S)

    asyncio.run(scenario())
    assert lan.actions == ["close", "stop"]
    assert _position() == pytest.approx(0.75, abs=0.05)


def test_an_unknown_position_says_why(rig) -> None:
    clock, lan = rig
    assert P.presets.tracker.estimate("a").unknown_reason == "no_full_move"

    async def scenario() -> None:
        await B.move_blinds("close", ["a"])
        await clock.advance(5)
        await B.move_blinds("stop", ["a"])
        assert _restart(clock).estimate("a").unknown_reason == "from_unknown"
        lan.fail = ["open"]
        command = B.note_blind_command(["a"])
        await B.send_blind("a", "open", command)

    asyncio.run(scenario())
    assert _restart(clock).estimate("a").unknown_reason == "unconfirmed"


@pytest.mark.parametrize(
    "content", ["not json", "[]", '{"blinds": {"a": 3}}', '{"blinds": {"a": {"position": 7}}}']
)
def test_unreadable_positions_count_as_unknown(rig, caplog, content: str) -> None:
    P.POSITIONS_PATH.write_text(content, encoding="utf-8")
    P.presets.reset()
    assert _position() is None
    P.presets.tracker.set_position("a", 0.5)
    assert _restart(rig[0]).estimate("a").position == 0.5
