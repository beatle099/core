"""Tests for the AlarmPanelEngineMixin reference alarm engine."""

from __future__ import annotations

from datetime import timedelta

from freezegun.api import FrozenDateTimeFactory
import pytest

from homeassistant.components.alarm_control_panel import (
    AlarmControlPanelEntity,
    AlarmControlPanelEntityFeature,
)
from homeassistant.components.alarm_control_panel.const import (
    AlarmControlPanelState,
)
from homeassistant.components.alarm_control_panel.engine import (
    AlarmPanelEngineMixin,
)
from homeassistant.core import HomeAssistant

from tests.common import async_fire_time_changed


class _TestPanel(AlarmPanelEngineMixin, AlarmControlPanelEntity):
    """Minimal entity exercising the engine mixin."""

    _attr_alarm_state = AlarmControlPanelState.DISARMED
    _attr_supported_features = (
        AlarmControlPanelEntityFeature.ARM_AWAY
        | AlarmControlPanelEntityFeature.ARM_HOME
        | AlarmControlPanelEntityFeature.TRIGGER
    )
    _attr_has_entity_name = True
    _attr_name = "engine_panel"
    _attr_unique_id = "engine_panel"

    def __init__(self, hass: HomeAssistant, exit_delay: float, entry_delay: float) -> None:
        """Initialise."""
        super().__init__()
        self.hass = hass
        self._attr_exit_delay = exit_delay
        self._attr_entry_delay = entry_delay
        self.entity_id = "alarm_control_panel.engine_panel"
        self.states: list[AlarmControlPanelState] = []

    async def _commit_state(self, new_state: AlarmControlPanelState) -> None:
        """Record and 'apply' the state; no state-machine write in tests."""
        self._attr_alarm_state = new_state
        self.states.append(new_state)


async def test_arm_without_exit_delay_goes_straight_to_armed(
    hass: HomeAssistant,
) -> None:
    """exit_delay=0 transitions directly to the target armed state."""
    panel = _TestPanel(hass, exit_delay=0.0, entry_delay=0.0)
    await panel.async_engine_arm(AlarmControlPanelState.ARMED_AWAY)
    assert panel.states == [AlarmControlPanelState.ARMED_AWAY]


async def test_arm_with_exit_delay_goes_through_arming(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    """exit_delay>0 holds in ARMING, then transitions to the target."""
    freezer.move_to("2030-01-01 00:00:00+00:00")
    panel = _TestPanel(hass, exit_delay=30.0, entry_delay=0.0)

    await panel.async_engine_arm(AlarmControlPanelState.ARMED_AWAY)
    assert panel.states == [AlarmControlPanelState.ARMING]

    freezer.tick(timedelta(seconds=31))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()

    assert panel.states == [
        AlarmControlPanelState.ARMING,
        AlarmControlPanelState.ARMED_AWAY,
    ]


async def test_disarm_cancels_in_flight_arming(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    """Disarm during ARMING drops the scheduled transition."""
    freezer.move_to("2030-01-01 00:00:00+00:00")
    panel = _TestPanel(hass, exit_delay=30.0, entry_delay=0.0)

    await panel.async_engine_arm(AlarmControlPanelState.ARMED_AWAY)
    assert panel.states == [AlarmControlPanelState.ARMING]

    await panel.async_engine_disarm()
    assert panel.states[-1] == AlarmControlPanelState.DISARMED

    # Advance past the would-be exit-delay; must not flip back to ARMED.
    freezer.tick(timedelta(seconds=60))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert panel.states[-1] == AlarmControlPanelState.DISARMED


async def test_trip_while_armed_enters_pending_then_triggered(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    """entry_delay holds the panel in PENDING before TRIGGERED."""
    freezer.move_to("2030-01-01 00:00:00+00:00")
    panel = _TestPanel(hass, exit_delay=0.0, entry_delay=15.0)

    await panel.async_engine_arm(AlarmControlPanelState.ARMED_AWAY)
    await panel.async_engine_trip()
    assert panel.states[-1] == AlarmControlPanelState.PENDING

    freezer.tick(timedelta(seconds=16))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert panel.states[-1] == AlarmControlPanelState.TRIGGERED


async def test_trip_instant_bypasses_entry_delay(hass: HomeAssistant) -> None:
    """instant=True jumps to TRIGGERED immediately."""
    panel = _TestPanel(hass, exit_delay=0.0, entry_delay=15.0)
    await panel.async_engine_arm(AlarmControlPanelState.ARMED_AWAY)
    await panel.async_engine_trip(instant=True)
    assert panel.states[-1] == AlarmControlPanelState.TRIGGERED


async def test_trip_while_disarmed_is_noop(hass: HomeAssistant) -> None:
    """A trip with the panel disarmed must not change state."""
    panel = _TestPanel(hass, exit_delay=0.0, entry_delay=15.0)
    await panel.async_engine_trip()
    assert panel.states == []


async def test_disarm_cancels_pending_trigger(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    """Disarm during PENDING cancels the TRIGGERED transition."""
    freezer.move_to("2030-01-01 00:00:00+00:00")
    panel = _TestPanel(hass, exit_delay=0.0, entry_delay=15.0)

    await panel.async_engine_arm(AlarmControlPanelState.ARMED_AWAY)
    await panel.async_engine_trip()
    assert panel.states[-1] == AlarmControlPanelState.PENDING

    await panel.async_engine_disarm()
    freezer.tick(timedelta(seconds=30))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert panel.states[-1] == AlarmControlPanelState.DISARMED


async def test_non_armed_target_raises(hass: HomeAssistant) -> None:
    """Passing a non-armed state to async_engine_arm raises ValueError."""
    panel = _TestPanel(hass, exit_delay=0.0, entry_delay=0.0)
    with pytest.raises(ValueError):
        await panel.async_engine_arm(AlarmControlPanelState.DISARMED)
