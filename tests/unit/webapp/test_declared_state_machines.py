"""The declared lifecycle states: container phase, VM phase, vehicle state, charge state.

Each concept has one enum and one derive function in its owner module, and the
readers (watchdog, power toggle, sampler, JS views) ask the derived value
instead of comparing a status word. Nothing here talks to Docker, Hyper-V or
Tesla: the derive functions are pure, and the one action path under test is
monkeypatched so it fails loudly if it is ever reached.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from app.webapp import searxng_watchdog as wd
from app.webapp import tesla_sampler as sampler
from src._schedule_store import DailyFireLatch, FireLatchPolicy, derive_fire_day_state
from src.devices import hyperv_client as H
from src.devices.car import charger_client as C
from src.devices.car import tesla_client as T
from src.devices.car.charger_sessions import SessionTracker, record_reading
from src.voice import searxng_client as S


# ------------------------------------------------------------ SearXNG phase
@pytest.mark.parametrize(
    ("status", "reachable", "phase"),
    [
        ("running", True, S.SearxngPhase.SERVING),
        ("running", False, S.SearxngPhase.UNREACHABLE),
        ("exited", False, S.SearxngPhase.DOWN),
        ("created", False, S.SearxngPhase.DOWN),
        ("paused", False, S.SearxngPhase.DOWN),
        ("dead", False, S.SearxngPhase.DOWN),
        ("unknown", False, S.SearxngPhase.DOWN),
        ("not_found", False, S.SearxngPhase.NOT_FOUND),
        (None, False, S.SearxngPhase.NOT_FOUND),
        # A stale probe answer never makes a stopped container serve.
        ("exited", True, S.SearxngPhase.DOWN),
        ("not_found", True, S.SearxngPhase.NOT_FOUND),
    ],
)
def test_searxng_phase_table(status: str, reachable: bool, phase: S.SearxngPhase) -> None:
    assert S.derive_searxng_phase(status, reachable) is phase


def test_searxng_state_carries_its_phase_on_the_wire() -> None:
    state = S.SearxngState(available=False, container_status="running", reachable=False)
    assert state.to_dict()["phase"] == "unreachable"


def test_watchdog_never_restarts_a_stopped_container_or_a_booting_one() -> None:
    """state-machine-proof: searxng-phase

    A restart is only legal from UNREACHABLE and only past the grace window;
    DOWN and NOT_FOUND get ``up -d`` and a booting container gets nothing.
    """
    fresh = wd._WatchdogState()
    for status in ("exited", "created", "paused", "dead", "not_found", "unknown"):
        state = S.SearxngState(available=False, container_status=status, reachable=False)
        assert wd._plan(state, fresh) == "start"
    wedged = S.SearxngState(available=False, container_status="running", reachable=False)
    assert wd._plan(wedged, wd._WatchdogState(unreachable_ticks=wd.UNREACHABLE_GRACE_TICKS)) is None
    assert wd._plan(wedged, wd._WatchdogState(unreachable_ticks=wd.UNREACHABLE_GRACE_TICKS + 1)) == "restart"


# ---------------------------------------------------------------- VM phase
@pytest.mark.parametrize(
    ("word", "phase"),
    [
        ("running", H.VmPhase.RUNNING),
        ("off", H.VmPhase.OFF),
        ("not_found", H.VmPhase.NOT_FOUND),
        ("unknown", H.VmPhase.UNKNOWN),
        ("saved", H.VmPhase.TRANSITIONING),
        ("paused", H.VmPhase.TRANSITIONING),
        ("starting", H.VmPhase.TRANSITIONING),
        ("stopping", H.VmPhase.TRANSITIONING),
    ],
)
def test_vm_phase_table(word: str, phase: H.VmPhase) -> None:
    assert H.derive_vm_phase(word) is phase
    assert H.HyperVState(available=True, state=word).to_dict()["phase"] == phase.value


@pytest.mark.usefixtures("device_writes_allowed")
def test_vm_power_toggle_refuses_a_move_into_the_state_it_is_already_in(monkeypatch: pytest.MonkeyPatch) -> None:
    """state-machine-proof: vm-phase

    Start on a RUNNING VM and stop on an OFF one are refused before any cmdlet
    runs; the cmdlet runner here fails the test if it is reached.
    """
    monkeypatch.setattr(H, "vm_name", lambda: "vm")

    def no_cmdlet(*args: object, **kwargs: object) -> None:
        raise AssertionError("a refused transition must not run a cmdlet")

    monkeypatch.setattr(H, "_run", no_cmdlet)
    monkeypatch.setattr(H, "fetch_hyperv_state", lambda: H.HyperVState(available=True, state="running"))
    with pytest.raises(H.HyperVStateError):
        H.start_vm()
    monkeypatch.setattr(H, "fetch_hyperv_state", lambda: H.HyperVState(available=True, state="off"))
    with pytest.raises(H.HyperVStateError):
        H.stop_vm()
    monkeypatch.setattr(H, "fetch_hyperv_state", lambda: H.HyperVState(available=False, state="not_found"))
    with pytest.raises(H.HyperVNotFoundError):
        H.start_vm()


# ------------------------------------------------------------ vehicle state
@pytest.mark.parametrize(
    ("word", "awake"),
    [
        ("online", True),
        ("asleep", False),
        ("offline", False),
        ("unconfigured", False),
        ("error", False),
        ("unknown", False),
        # A word Tesla grows later is not "awake" until it is declared.
        ("waking", False),
    ],
)
def test_only_an_online_reading_is_awake(word: str, awake: bool) -> None:
    assert T.TeslaReading(state=word).awake is awake


def test_a_non_awake_reading_never_advances_the_idle_clock() -> None:
    """state-machine-proof: vehicle-state

    The quiet-window clock only runs on an awake reading with no activity; an
    asleep, offline or errored reading resets it instead of counting toward
    pausing data reads.
    """
    config = sampler.TeslaSamplerConfig()
    cadence = sampler.CadenceState(idle_since=100.0)
    for word in (T.VehicleState.ASLEEP, T.VehicleState.OFFLINE, T.VehicleState.ERROR, T.VehicleState.UNCONFIGURED):
        cadence.idle_since = 100.0
        sampler.note_reading(cadence, config, T.TeslaReading(state=word.value), now=500.0)
        assert cadence.idle_since is None
        assert cadence.quiet_until == 0.0


# ---------------------------------------------------------- charge state
@pytest.mark.parametrize("code", [None, 3, 9, -1])
def test_an_undeclared_charge_code_is_unknown_and_opens_no_session(code: object, tmp_path: Path) -> None:
    """state-machine-proof: charge-state

    A code the owner does not declare is unknown, never disconnected, and it
    moves neither an open session nor the tracker.
    """
    assert C.derive_charge_state(code) is C.ChargeState.UNKNOWN
    reading = C.parse_reading(json.dumps({"ChargeState": code, "ChargeEnergy": 5}), "6", 100)
    assert (reading.charging, reading.plugged_in) == (None, None)
    tracker = SessionTracker(open_start=50, seen=True)
    store = tmp_path / "untouched.sqlite3"
    record_reading(tracker, reading, store)
    assert tracker == SessionTracker(open_start=50, seen=True) and not store.exists()


# ------------------------------------------------------- daily fire latch
@pytest.mark.parametrize(
    ("spent", "asked", "state"),
    [
        ({}, "2026-06-22", "unfired"),
        ({"k": "2026-06-22"}, "2026-06-22", "fired"),
        # Yesterday's spent day never blocks today's fire.
        ({"k": "2026-06-21"}, "2026-06-22", "unfired"),
        # Another entry's spent day says nothing about this one.
        ({"other": "2026-06-22"}, "2026-06-22", "unfired"),
    ],
)
def test_fire_day_state_table(spent: dict[str, str], asked: str, state: str) -> None:
    latch = DailyFireLatch(FireLatchPolicy(name="t", file_name="t.json", window="grace"))
    latch._days = dict(spent)
    assert derive_fire_day_state(spent.get("k"), asked) == state
    assert latch.fired("k", asked) is (state == "fired")


def test_a_spent_day_survives_a_restart_and_never_blocks_the_next_day() -> None:
    """state-machine-proof: daily-fire-latch

    A day spent by one latch reads ``fired`` on a fresh latch over the same
    file (a restarted process), so the entry is refused a second fire that day;
    the next date reads ``unfired`` again, and spending a new day drops the old
    one rather than accumulating it.
    """
    policy = FireLatchPolicy(name="t", file_name="t_last_fire.json", window="grace")
    first = DailyFireLatch(policy)
    asyncio.run(first.fire_once("k", "2026-06-22", _acted))
    restarted = DailyFireLatch(policy)
    assert restarted.fired("k", "2026-06-22")
    assert not restarted.fired("k", "2026-06-23")
    restarted.mark("k", "2026-06-23")
    assert restarted.days == {"k": "2026-06-23"}
    assert not restarted.fired("k", "2026-06-22")


async def _acted() -> None:
    return None
