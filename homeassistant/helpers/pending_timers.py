"""Persistent store for in-flight automation `for:` timers.

Home Assistant's state trigger supports a `for:` period that requires the
matched state to remain stable for a duration before the automation fires.
Today that period is tracked in memory; if the process restarts before the
period elapses, the pending timer is silently dropped and the automation
never runs. For security-relevant automations (for example "if a door stays
open for 30 seconds while armed, sound the alarm") this is a silent
availability failure.

This helper provides the persistence primitive. It is intentionally
independent of the state trigger module so it can be adopted and tested
without disturbing the hot path. A follow-up change should wire the state
trigger (``homeassistant/components/homeassistant/triggers/state.py``) to
call ``PendingTimerStore.remember`` when it arms a timer, ``forget`` when
the timer cancels or fires normally, and to consume
``async_load_and_reschedule`` at component startup.

Records are stored in ``.storage/automation.pending_timers`` as JSON with
batched writes (``Store(..., atomic_writes=True)`` via the helpers.storage
base class). Records include the absolute UTC ``fires_at`` timestamp so that
a restart that crosses the boundary can detect the miss and re-fire the
action with ``late=True`` semantics.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import asdict, dataclass, field
import logging
from typing import Any

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

_LOGGER = logging.getLogger(__name__)

STORAGE_KEY = "automation.pending_timers"
STORAGE_VERSION = 1


@dataclass
class PendingTimerRecord:
    """A single persistent pending-timer record.

    ``key`` is any stable identifier chosen by the caller (e.g. the
    automation entity id + trigger index + entity id being watched).
    Records with the same key replace each other.

    ``fires_at`` is an absolute UTC ISO-8601 timestamp. The record is
    considered past-due on load if ``fires_at`` is in the past.

    ``payload`` is an opaque caller-supplied dict round-tripped through
    JSON. The trigger module can use it to carry the context required to
    fire the action.
    """

    key: str
    fires_at: str
    created_at: str = field(
        default_factory=lambda: dt_util.utcnow().isoformat()
    )
    payload: dict[str, Any] = field(default_factory=dict)


class PendingTimerStore:
    """Batched persistent store for pending `for:` timers."""

    def __init__(self, hass: HomeAssistant) -> None:
        """Initialise the store."""
        self._hass = hass
        self._store: Store[dict[str, dict[str, Any]]] = Store(
            hass, STORAGE_VERSION, STORAGE_KEY, atomic_writes=True
        )
        self._records: dict[str, PendingTimerRecord] = {}
        self._loaded = False

    async def async_load(self) -> None:
        """Load records from disk."""
        data = await self._store.async_load()
        self._records = {}
        if data:
            for key, raw in data.items():
                try:
                    self._records[key] = PendingTimerRecord(**raw)
                except TypeError:
                    # Skip malformed records on disk; do not refuse to start.
                    _LOGGER.warning(
                        "Discarding malformed pending-timer record: %s", key
                    )
        self._loaded = True

    async def _async_save(self) -> None:
        """Persist to disk. Store batches writes internally via delay_save."""
        await self._store.async_save(
            {key: asdict(r) for key, r in self._records.items()}
        )

    async def async_remember(
        self,
        key: str,
        fires_at_utc: str,
        payload: dict[str, Any] | None = None,
    ) -> None:
        """Record that a timer is pending.

        ``fires_at_utc`` is ISO-8601 UTC. Caller is responsible for
        computing it as ``(dt_util.utcnow() + period).isoformat()``.
        """
        if not self._loaded:
            await self.async_load()
        self._records[key] = PendingTimerRecord(
            key=key,
            fires_at=fires_at_utc,
            payload=payload or {},
        )
        await self._async_save()

    async def async_forget(self, key: str) -> None:
        """Drop a record (the timer fired or was cancelled cleanly)."""
        if not self._loaded:
            await self.async_load()
        if self._records.pop(key, None) is not None:
            await self._async_save()

    async def async_records(self) -> list[PendingTimerRecord]:
        """Return a snapshot of all current records."""
        if not self._loaded:
            await self.async_load()
        return list(self._records.values())

    async def async_reschedule(
        self,
        fire_callback: Callable[[PendingTimerRecord, bool], None],
    ) -> None:
        """Load records and dispatch or re-arm each.

        For every record:
            * if ``fires_at`` is in the past, call ``fire_callback(record, True)``
              synchronously (``late=True``) and drop the record;
            * otherwise schedule ``fire_callback(record, False)`` via
              ``async_call_later`` for the remaining delta, keep the record,
              and drop it from the store once the callback fires.

        Callers are expected to wrap their action dispatch in the callback.
        The callback runs on the event loop.
        """
        if not self._loaded:
            await self.async_load()

        now = dt_util.utcnow()
        late_records: list[PendingTimerRecord] = []
        future_records: list[PendingTimerRecord] = []
        for record in self._records.values():
            try:
                fires_at = dt_util.parse_datetime(record.fires_at)
            except ValueError:
                fires_at = None
            if fires_at is None:
                _LOGGER.warning(
                    "Dropping pending-timer record with unparseable "
                    "fires_at: %s",
                    record.key,
                )
                continue
            if fires_at <= now:
                late_records.append(record)
            else:
                future_records.append(record)

        for record in late_records:
            self._records.pop(record.key, None)
            try:
                fire_callback(record, True)
            except Exception:  # noqa: BLE001
                _LOGGER.exception(
                    "Late-fire callback for pending timer %s raised; "
                    "record already dropped",
                    record.key,
                )
        if late_records:
            await self._async_save()

        for record in future_records:
            fires_at = dt_util.parse_datetime(record.fires_at)
            assert fires_at is not None  # validated above
            delay = (fires_at - now).total_seconds()

            @callback
            def _on_fire(_now: Any, _record: PendingTimerRecord = record) -> None:
                # Keep the store consistent before running user code.
                self._records.pop(_record.key, None)
                self._hass.async_create_task(self._async_save())
                try:
                    fire_callback(_record, False)
                except Exception:  # noqa: BLE001
                    _LOGGER.exception(
                        "Rescheduled pending-timer callback for %s raised",
                        _record.key,
                    )

            async_call_later(self._hass, delay, _on_fire)
