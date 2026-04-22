"""Reference alarm engine for AlarmControlPanelEntity implementations.

The base ``AlarmControlPanelEntity`` defines the *surface* of an alarm
panel (states, services, code validation) but delegates all behaviour
above the protocol to individual integrations. As a consequence, each
integration re-implements exit delay, entry delay, and trigger
propagation differently, or not at all, and a user assembling a DIY
alarm from a software panel has to build these semantics in automations.

This module ships an optional mixin that implements the canonical state
machine in one place:

    * **exit delay** - after ``async_alarm_arm_*`` the panel enters
      ``ARMING`` for ``exit_delay`` seconds before advancing to the
      target ``ARMED_*`` state.
    * **entry delay** - while armed, ``async_alarm_trip`` (called by
      integration-level sensor plumbing) moves the panel into
      ``PENDING`` for ``entry_delay`` seconds; if not disarmed within
      the window, the panel transitions to ``TRIGGERED``.
    * **instant trip** - ``async_alarm_trip(instant=True)`` bypasses
      the entry delay (e.g., for a smashed-window sensor).
    * **disarm cancels** - ``async_alarm_disarm`` from any transient or
      armed state cancels outstanding timers and returns to
      ``DISARMED``.

Integrations opt in by subclassing both ``AlarmControlPanelEntity`` and
``AlarmPanelEngineMixin`` and implementing ``_commit_state`` (persist
the new state into the integration's in-memory model and call
``async_write_ha_state``). The mixin does not touch ``_attr_alarm_state``
directly; ``_commit_state`` is the single integration hook.

This implementation is deliberately local: no new persistent store, no
interaction with ``PendingTimerStore``. Integrations that need timer
persistence across restarts should wire that in separately. The mixin
is a focused building block, not a framework.
"""

from __future__ import annotations

from collections.abc import Callable
import logging
from typing import TYPE_CHECKING

from homeassistant.core import callback
from homeassistant.helpers.event import async_call_later

from .const import AlarmControlPanelState

if TYPE_CHECKING:
    from . import AlarmControlPanelEntity

_LOGGER = logging.getLogger(__name__)


class AlarmPanelEngineMixin:
    """Reference alarm state machine for AlarmControlPanelEntity subclasses.

    Default exit and entry delays are zero (no grace period). Subclasses
    or integrations can override ``exit_delay`` and ``entry_delay`` as
    properties to drive these from user configuration.
    """

    # Defaults; subclasses may override via attribute or property.
    _attr_exit_delay: float = 0.0
    _attr_entry_delay: float = 0.0

    # Populated by the mixin to cancel in-flight transitions.
    _engine_cancel: Callable[[], None] | None = None
    _engine_target_state: AlarmControlPanelState | None = None

    @property
    def exit_delay(self) -> float:
        """Seconds the panel stays in ARMING before reaching ARMED_*."""
        return self._attr_exit_delay

    @property
    def entry_delay(self) -> float:
        """Seconds the panel stays in PENDING before TRIGGERED."""
        return self._attr_entry_delay

    # --------------------------------------------------------------------- #
    # Hook to be implemented by the integration.
    # --------------------------------------------------------------------- #

    async def _commit_state(
        self: AlarmControlPanelEntity,
        new_state: AlarmControlPanelState,
    ) -> None:
        """Persist a state transition into the entity and write it out.

        Implementations typically do::

            self._attr_alarm_state = new_state
            self.async_write_ha_state()
        """
        raise NotImplementedError

    # --------------------------------------------------------------------- #
    # Public entrypoints. Subclasses route alarm_arm_*/disarm/trigger here.
    # --------------------------------------------------------------------- #

    async def async_engine_arm(
        self: AlarmControlPanelEntity,
        target_state: AlarmControlPanelState,
    ) -> None:
        """Begin arming toward ``target_state`` with the configured exit delay."""
        if target_state not in _ARMED_STATES:
            raise ValueError(
                f"async_engine_arm target {target_state!r} is not an armed state"
            )
        self._cancel_pending()
        delay = max(0.0, self.exit_delay)  # type: ignore[attr-defined]
        if delay <= 0.0:
            await self._commit_state(target_state)
            return
        self._engine_target_state = target_state  # type: ignore[attr-defined]
        await self._commit_state(AlarmControlPanelState.ARMING)

        @callback
        def _finish_arming(_now: object) -> None:
            self._engine_cancel = None  # type: ignore[attr-defined]
            self._engine_target_state = None  # type: ignore[attr-defined]
            self.hass.async_create_task(self._commit_state(target_state))

        self._engine_cancel = async_call_later(  # type: ignore[attr-defined]
            self.hass, delay, _finish_arming
        )

    async def async_engine_disarm(self: AlarmControlPanelEntity) -> None:
        """Disarm immediately, cancelling any in-flight transition."""
        self._cancel_pending()
        await self._commit_state(AlarmControlPanelState.DISARMED)

    async def async_engine_trip(
        self: AlarmControlPanelEntity,
        *,
        instant: bool = False,
    ) -> None:
        """Sensor trip while armed: enter PENDING or TRIGGERED.

        If the panel is not in an armed state, the trip is ignored.
        """
        current = self.alarm_state  # type: ignore[attr-defined]
        if current not in _ARMED_STATES:
            return
        self._cancel_pending()
        delay = max(0.0, self.entry_delay)  # type: ignore[attr-defined]
        if instant or delay <= 0.0:
            await self._commit_state(AlarmControlPanelState.TRIGGERED)
            return
        await self._commit_state(AlarmControlPanelState.PENDING)

        @callback
        def _trigger(_now: object) -> None:
            self._engine_cancel = None  # type: ignore[attr-defined]
            self.hass.async_create_task(
                self._commit_state(AlarmControlPanelState.TRIGGERED)
            )

        self._engine_cancel = async_call_later(  # type: ignore[attr-defined]
            self.hass, delay, _trigger
        )

    # --------------------------------------------------------------------- #
    # Internals.
    # --------------------------------------------------------------------- #

    def _cancel_pending(self) -> None:
        """Cancel any in-flight exit or entry delay."""
        cancel = self._engine_cancel
        if cancel is not None:
            cancel()
            self._engine_cancel = None
            self._engine_target_state = None


_ARMED_STATES: frozenset[AlarmControlPanelState] = frozenset(
    {
        AlarmControlPanelState.ARMED_HOME,
        AlarmControlPanelState.ARMED_AWAY,
        AlarmControlPanelState.ARMED_NIGHT,
        AlarmControlPanelState.ARMED_VACATION,
        AlarmControlPanelState.ARMED_CUSTOM_BYPASS,
    }
)
