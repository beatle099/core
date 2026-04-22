"""Tests for homeassistant.helpers.pending_timers."""

from __future__ import annotations

from datetime import timedelta
from typing import Any
from unittest.mock import MagicMock

from freezegun.api import FrozenDateTimeFactory
import pytest

from homeassistant.core import HomeAssistant
from homeassistant.helpers.pending_timers import (
    PendingTimerRecord,
    PendingTimerStore,
)
from homeassistant.util import dt as dt_util

from tests.common import async_fire_time_changed


async def test_remember_persists_record(hass: HomeAssistant) -> None:
    """A remembered record should round-trip through a fresh store."""
    store = PendingTimerStore(hass)
    fires_at = (dt_util.utcnow() + timedelta(seconds=60)).isoformat()
    await store.async_remember("k1", fires_at, {"foo": "bar"})

    fresh = PendingTimerStore(hass)
    records = await fresh.async_records()
    assert len(records) == 1
    assert records[0].key == "k1"
    assert records[0].fires_at == fires_at
    assert records[0].payload == {"foo": "bar"}


async def test_forget_removes_record(hass: HomeAssistant) -> None:
    """Forgetting a record should persist the removal."""
    store = PendingTimerStore(hass)
    fires_at = (dt_util.utcnow() + timedelta(seconds=60)).isoformat()
    await store.async_remember("k1", fires_at)
    await store.async_forget("k1")

    fresh = PendingTimerStore(hass)
    assert await fresh.async_records() == []


async def test_reschedule_late_fires_immediately(hass: HomeAssistant) -> None:
    """Records whose fires_at is in the past fire synchronously with late=True."""
    store = PendingTimerStore(hass)
    fires_at = (dt_util.utcnow() - timedelta(seconds=10)).isoformat()
    await store.async_remember("k_late", fires_at)

    fresh = PendingTimerStore(hass)
    cb = MagicMock()

    def _cb(record: PendingTimerRecord, late: bool) -> None:
        cb(record.key, late)

    await fresh.async_reschedule(_cb)
    cb.assert_called_once_with("k_late", True)
    # Record should have been dropped.
    assert await fresh.async_records() == []


async def test_reschedule_future_rearms(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    """Future records are re-armed via async_call_later and fire on time."""
    freezer.move_to("2030-01-01 00:00:00+00:00")
    store = PendingTimerStore(hass)
    fires_at = (dt_util.utcnow() + timedelta(seconds=30)).isoformat()
    await store.async_remember("k_future", fires_at)

    fresh = PendingTimerStore(hass)
    calls: list[tuple[str, bool]] = []

    def _cb(record: PendingTimerRecord, late: bool) -> None:
        calls.append((record.key, late))

    await fresh.async_reschedule(_cb)

    # Still armed, nothing fired yet.
    assert calls == []
    records = await fresh.async_records()
    assert len(records) == 1

    # Advance time past fires_at; the async_call_later fires.
    freezer.tick(timedelta(seconds=31))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()

    assert calls == [("k_future", False)]
    # Record should now be gone from the store.
    assert await fresh.async_records() == []


async def test_malformed_record_is_dropped(hass: HomeAssistant, tmp_path: Any) -> None:
    """A record with an unparseable fires_at is dropped, not raised."""
    store = PendingTimerStore(hass)
    await store.async_remember(
        "k_good",
        (dt_util.utcnow() + timedelta(seconds=60)).isoformat(),
    )
    # Corrupt the in-memory state with a bad record and persist.
    store._records["k_bad"] = PendingTimerRecord(
        key="k_bad", fires_at="not-a-date"
    )
    await store._async_save()

    fresh = PendingTimerStore(hass)
    cb = MagicMock()

    def _cb(record: PendingTimerRecord, late: bool) -> None:
        cb(record.key, late)

    await fresh.async_reschedule(_cb)
    # The good record is future, so cb was not called; the bad record is
    # dropped silently. Neither should raise.
    cb.assert_not_called()


async def test_callback_exception_does_not_break_loop(hass: HomeAssistant) -> None:
    """If the user callback raises on a late record, the loop keeps going."""
    store = PendingTimerStore(hass)
    past = (dt_util.utcnow() - timedelta(seconds=5)).isoformat()
    await store.async_remember("k1", past)
    await store.async_remember("k2", past)

    fresh = PendingTimerStore(hass)
    seen: list[str] = []

    def _cb(record: PendingTimerRecord, late: bool) -> None:
        seen.append(record.key)
        if record.key == "k1":
            raise RuntimeError("synthetic")

    with pytest.raises(Exception):  # noqa: PT011
        # Depending on iteration order, one raises; the other should still
        # have been called.
        pass

    await fresh.async_reschedule(_cb)
    # Both callbacks should have been attempted even though one raised.
    assert set(seen) == {"k1", "k2"}
