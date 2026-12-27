"""The HVAC engine's ``.env`` knobs, read once when :mod:`app.webapp.automation` starts."""

from __future__ import annotations

from dataclasses import dataclass, field

from dotenv import load_dotenv

from src._env import _env_bool, _env_float, _env_int
from src.devices.hvac.hvac_idle import IdleConfig, load_idle_config
from src.devices.hvac.hvac_verify import VerifyConfig, load_verify_config


@dataclass(frozen=True)
class AutomationConfig:
    """Engine knobs, loaded from ``.env`` (all optional)."""

    enabled: bool = True
    poll_interval_s: int = 60
    adjust_interval_s: int = 900  # 15 min between setpoint nudges per unit
    buffer_c: float = 0.5
    # Solar-surplus boost — hysteresis band + debounce, see
    # src.devices.hvac.hvac_automation.next_boost_state.
    boost_surplus_on_w: float = 1500.0
    boost_surplus_off_w: float = 500.0
    boost_min_duration_s: int = 1800  # 30 min
    # A shed unit waits this long before it can be admitted again, so a unit
    # whose own draw causes the deficit is not swung 22 → 18 → 22 °C every few
    # minutes. Six settle intervals: long enough for the sun to settle.
    boost_readmit_dwell_s: int = 1800
    verify: VerifyConfig = field(default_factory=VerifyConfig)
    idle: IdleConfig = field(default_factory=IdleConfig)

    @property
    def fire_grace_s(self) -> int:
        """How long after a schedule's HH:MM it may still fire (catch-up window).

        Two poll cycles or two minutes, whichever is larger — long enough that a
        tick landing just past the minute still fires, short enough that a
        restart hours later does not replay a stale morning schedule.
        """
        return max(120, self.poll_interval_s * 2)


def load_automation_config() -> AutomationConfig:
    """Read the automation knobs from ``.env`` (graceful defaults)."""
    load_dotenv(override=True)
    return AutomationConfig(
        enabled=_env_bool("HVAC_AUTOMATION_ENABLED", True),
        poll_interval_s=max(10, _env_int("HVAC_POLL_INTERVAL_S", 60)),
        adjust_interval_s=max(60, _env_int("HVAC_ADJUST_INTERVAL_S", 900)),
        buffer_c=max(0.0, _env_float("HVAC_BUFFER_C", 0.5)),
        boost_surplus_on_w=max(0.0, _env_float("HVAC_BOOST_SURPLUS_ON_W", 1500.0)),
        boost_surplus_off_w=max(0.0, _env_float("HVAC_BOOST_SURPLUS_OFF_W", 500.0)),
        boost_min_duration_s=max(0, _env_int("HVAC_BOOST_MIN_DURATION_S", 1800)),
        boost_readmit_dwell_s=max(0, _env_int("HVAC_BOOST_READMIT_DWELL_S", 1800)),
        verify=load_verify_config(),
        idle=load_idle_config(),
    )
