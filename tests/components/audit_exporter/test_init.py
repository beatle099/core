"""Tests for the audit_exporter component."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from homeassistant.components.alarm_control_panel import (
    DOMAIN as ALARM_DOMAIN,
)
from homeassistant.components.audit_exporter.const import (
    CONF_DOMAINS,
    CONF_SERVICES,
    CONF_SINK_PATH,
    DOMAIN,
)
from homeassistant.const import (
    EVENT_CALL_SERVICE,
    EVENT_STATE_CHANGED,
    SERVICE_ALARM_DISARM,
)
from homeassistant.core import Context, HomeAssistant, State
from homeassistant.setup import async_setup_component


@pytest.fixture
def sink_path(tmp_path: Path) -> Path:
    """Return a unique sink path for this test."""
    return tmp_path / "audit.ndjson"


async def test_state_change_is_recorded(
    hass: HomeAssistant, sink_path: Path
) -> None:
    """State changes on configured domains are written to the sink."""
    assert await async_setup_component(
        hass,
        DOMAIN,
        {
            DOMAIN: {
                CONF_SINK_PATH: str(sink_path),
                CONF_DOMAINS: [ALARM_DOMAIN],
                CONF_SERVICES: [ALARM_DOMAIN],
            }
        },
    )
    await hass.async_block_till_done()

    # Emit a state_changed event for a watched domain.
    hass.bus.async_fire(
        EVENT_STATE_CHANGED,
        {
            "entity_id": f"{ALARM_DOMAIN}.front_door",
            "old_state": None,
            "new_state": State(
                f"{ALARM_DOMAIN}.front_door", "armed_away", {"code_arm_required": True}
            ),
        },
    )
    await hass.async_block_till_done()

    lines = sink_path.read_text().splitlines()
    assert len(lines) == 1
    record = json.loads(lines[0])
    assert record["kind"] == "state_changed"
    assert record["entity_id"] == f"{ALARM_DOMAIN}.front_door"
    assert record["new_state"] == "armed_away"
    assert len(record["hash"]) == 64


async def test_non_security_domain_is_not_recorded(
    hass: HomeAssistant, sink_path: Path
) -> None:
    """State changes on non-configured domains must not appear in the sink."""
    assert await async_setup_component(
        hass,
        DOMAIN,
        {
            DOMAIN: {
                CONF_SINK_PATH: str(sink_path),
                CONF_DOMAINS: [ALARM_DOMAIN],
                CONF_SERVICES: [ALARM_DOMAIN],
            }
        },
    )
    await hass.async_block_till_done()

    hass.bus.async_fire(
        EVENT_STATE_CHANGED,
        {
            "entity_id": "light.kitchen",
            "old_state": None,
            "new_state": State("light.kitchen", "on"),
        },
    )
    await hass.async_block_till_done()

    assert not sink_path.exists() or sink_path.read_text() == ""


async def test_service_call_is_recorded(
    hass: HomeAssistant, sink_path: Path
) -> None:
    """call_service events on configured domains are written."""
    assert await async_setup_component(
        hass,
        DOMAIN,
        {
            DOMAIN: {
                CONF_SINK_PATH: str(sink_path),
                CONF_DOMAINS: [ALARM_DOMAIN],
                CONF_SERVICES: [ALARM_DOMAIN],
            }
        },
    )
    await hass.async_block_till_done()

    hass.bus.async_fire(
        EVENT_CALL_SERVICE,
        {
            "domain": ALARM_DOMAIN,
            "service": SERVICE_ALARM_DISARM,
            "service_data": {"entity_id": f"{ALARM_DOMAIN}.front_door"},
        },
        context=Context(user_id="user-abc"),
    )
    await hass.async_block_till_done()

    lines = sink_path.read_text().splitlines()
    assert len(lines) == 1
    record = json.loads(lines[0])
    assert record["kind"] == "call_service"
    assert record["service"] == SERVICE_ALARM_DISARM
    assert record["context_user_id"] == "user-abc"


async def test_hash_chain_links_and_is_verifiable(
    hass: HomeAssistant, sink_path: Path
) -> None:
    """The per-line hash is a SHA-256 of (prev_hash + canonical_body)."""
    assert await async_setup_component(
        hass,
        DOMAIN,
        {
            DOMAIN: {
                CONF_SINK_PATH: str(sink_path),
                CONF_DOMAINS: [ALARM_DOMAIN],
                CONF_SERVICES: [ALARM_DOMAIN],
            }
        },
    )
    await hass.async_block_till_done()

    for i in range(3):
        hass.bus.async_fire(
            EVENT_STATE_CHANGED,
            {
                "entity_id": f"{ALARM_DOMAIN}.front_door",
                "old_state": None,
                "new_state": State(
                    f"{ALARM_DOMAIN}.front_door", f"state_{i}"
                ),
            },
        )
    await hass.async_block_till_done()

    lines = sink_path.read_text().splitlines()
    assert len(lines) == 3

    expected_prev = "0" * 64
    for line in lines:
        record = json.loads(line)
        assert record["prev_hash"] == expected_prev
        body = {k: v for k, v in record.items() if k != "hash"}
        computed = hashlib.sha256(
            (expected_prev + json.dumps(body, sort_keys=True, default=str)).encode(
                "utf-8"
            )
        ).hexdigest()
        assert computed == record["hash"], "chain hash mismatch"
        expected_prev = record["hash"]


async def test_restart_continues_chain(
    hass: HomeAssistant, sink_path: Path
) -> None:
    """Pre-existing file: the second setup must continue the hash chain."""
    # Simulate a prior record already on disk.
    prior_hash = "a" * 64
    sink_path.write_text(
        json.dumps({"hash": prior_hash, "ts": "2030-01-01T00:00:00+00:00"}) + "\n"
    )

    assert await async_setup_component(
        hass,
        DOMAIN,
        {
            DOMAIN: {
                CONF_SINK_PATH: str(sink_path),
                CONF_DOMAINS: [ALARM_DOMAIN],
                CONF_SERVICES: [ALARM_DOMAIN],
            }
        },
    )
    await hass.async_block_till_done()

    hass.bus.async_fire(
        EVENT_STATE_CHANGED,
        {
            "entity_id": f"{ALARM_DOMAIN}.front_door",
            "old_state": None,
            "new_state": State(f"{ALARM_DOMAIN}.front_door", "triggered"),
        },
    )
    await hass.async_block_till_done()

    lines = sink_path.read_text().splitlines()
    assert len(lines) == 2
    new_record = json.loads(lines[1])
    assert new_record["prev_hash"] == prior_hash
