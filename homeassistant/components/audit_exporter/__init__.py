"""Append-only, hash-chained audit-log exporter.

Home Assistant's recorder stores every state change, but the SQLite file
is a plain mutable artefact on disk: an attacker with filesystem access
can drop rows, rewrite timestamps, or delete the database outright to
erase evidence of an intrusion. For security-relevant installs we want an
*independent*, *append-only* record of at minimum:

    * state changes on security-relevant domains, and
    * service calls on security-relevant domains (arm/disarm/unlock/…)

This component writes such a record as newline-delimited JSON to a file
in the config directory. Every line carries the SHA-256 hash of the
previous line, producing a hash chain; a single tampered or deleted line
breaks verification downstream. The intent is forensic, not
cryptographic secrecy - readers with filesystem access can still observe
the log; the guarantee is that *silent* tampering is detectable.

A follow-up should add additional sinks (syslog-TLS, S3 with object
lock, append-only socket). The file sink is the minimum viable output
that does not depend on any external service.

The component is configured via ``configuration.yaml``:

.. code-block:: yaml

    audit_exporter:
      # Optional. Defaults to {config}/audit_log.ndjson.
      sink_path: /mnt/audit/audit_log.ndjson
      # Optional. Domains whose state_changed events are recorded.
      domains:
        - alarm_control_panel
        - lock
        - binary_sensor
      # Optional. Domains whose call_service events are recorded.
      services:
        - alarm_control_panel
        - lock
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import hashlib
import json
import logging
from pathlib import Path
from typing import Any

import voluptuous as vol

from homeassistant.const import EVENT_CALL_SERVICE, EVENT_STATE_CHANGED
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.typing import ConfigType
from homeassistant.util import dt as dt_util

from .const import (
    CONF_DOMAINS,
    CONF_SERVICES,
    CONF_SINK_PATH,
    DEFAULT_DOMAINS,
    DEFAULT_SERVICE_DOMAINS,
    DEFAULT_SINK_FILENAME,
    DOMAIN,
)

_LOGGER = logging.getLogger(__name__)

CONFIG_SCHEMA = vol.Schema(
    {
        DOMAIN: vol.Schema(
            {
                vol.Optional(CONF_SINK_PATH): cv.string,
                vol.Optional(CONF_DOMAINS, default=list(DEFAULT_DOMAINS)): vol.All(
                    cv.ensure_list, [cv.string]
                ),
                vol.Optional(
                    CONF_SERVICES, default=list(DEFAULT_SERVICE_DOMAINS)
                ): vol.All(cv.ensure_list, [cv.string]),
            }
        )
    },
    extra=vol.ALLOW_EXTRA,
)


@dataclass
class _ChainState:
    """Tracks the tail hash of the append-only chain."""

    prev_hash: str


class AuditExporter:
    """Subscribe to security events and append them to a hash-chained file."""

    def __init__(
        self,
        hass: HomeAssistant,
        sink_path: Path,
        domains: frozenset[str],
        services: frozenset[str],
    ) -> None:
        """Initialise the exporter."""
        self._hass = hass
        self._sink_path = sink_path
        self._domains = domains
        self._services = services
        self._chain = _ChainState(prev_hash="0" * 64)
        self._write_lock = asyncio.Lock()
        self._unsub_state: callable = lambda: None
        self._unsub_service: callable = lambda: None

    async def async_start(self) -> None:
        """Open the sink and subscribe to events."""
        await self._hass.async_add_executor_job(
            self._sink_path.parent.mkdir, True, True
        )
        # Recover the last chain hash from the file if it already exists,
        # so restarts do not break the chain.
        await self._hass.async_add_executor_job(self._recover_tail_hash)
        self._unsub_state = self._hass.bus.async_listen(
            EVENT_STATE_CHANGED, self._on_state_changed
        )
        self._unsub_service = self._hass.bus.async_listen(
            EVENT_CALL_SERVICE, self._on_call_service
        )

    async def async_stop(self) -> None:
        """Unsubscribe."""
        self._unsub_state()
        self._unsub_service()

    def _recover_tail_hash(self) -> None:
        """Read the last written line and extract its hash as the new prev_hash."""
        if not self._sink_path.exists():
            return
        # Tail the file without loading it all. For typical audit-log sizes
        # this is fine; a production implementation would seek from the end.
        last_line: str | None = None
        try:
            with self._sink_path.open("r", encoding="utf-8") as fh:
                for line in fh:
                    if line.strip():
                        last_line = line
        except OSError:
            _LOGGER.exception("Cannot read existing audit log at %s", self._sink_path)
            return
        if last_line is None:
            return
        try:
            record = json.loads(last_line)
            tail = record.get("hash")
            if isinstance(tail, str) and len(tail) == 64:
                self._chain.prev_hash = tail
        except json.JSONDecodeError:
            _LOGGER.warning(
                "Audit log tail line is not valid JSON; chain will restart "
                "from the genesis hash"
            )

    @callback
    def _on_state_changed(self, event: Event) -> None:
        """Handle a state_changed event."""
        new_state = event.data.get("new_state")
        entity_id = event.data.get("entity_id")
        if not isinstance(entity_id, str):
            return
        domain = entity_id.split(".", 1)[0]
        if domain not in self._domains:
            return
        body = {
            "kind": "state_changed",
            "entity_id": entity_id,
            "domain": domain,
            "new_state": new_state.state if new_state else None,
            "attributes": (
                dict(new_state.attributes) if new_state is not None else None
            ),
            "context_user_id": event.context.user_id,
        }
        self._hass.async_create_task(self._append(body, event))

    @callback
    def _on_call_service(self, event: Event) -> None:
        """Handle a call_service event."""
        domain = event.data.get("domain")
        service = event.data.get("service")
        if not isinstance(domain, str) or domain not in self._services:
            return
        body = {
            "kind": "call_service",
            "domain": domain,
            "service": service,
            "service_data": event.data.get("service_data"),
            "context_user_id": event.context.user_id,
        }
        self._hass.async_create_task(self._append(body, event))

    async def _append(self, body: dict[str, Any], event: Event) -> None:
        """Serialise, hash-chain, and write one record."""
        record: dict[str, Any] = {
            "ts": dt_util.utcnow().isoformat(),
            "context_id": event.context.id,
            "prev_hash": self._chain.prev_hash,
            **body,
        }
        # Compute the hash over the canonical JSON, excluding the "hash"
        # field itself (which we add after).
        payload = json.dumps(record, sort_keys=True, default=str)
        record_hash = hashlib.sha256(
            (self._chain.prev_hash + payload).encode("utf-8")
        ).hexdigest()
        record["hash"] = record_hash
        line = json.dumps(record, sort_keys=True, default=str)

        async with self._write_lock:
            try:
                await self._hass.async_add_executor_job(self._write_line, line)
            except OSError:
                _LOGGER.exception("Failed to append audit record")
                return
            self._chain.prev_hash = record_hash

    def _write_line(self, line: str) -> None:
        """Append one line synchronously."""
        with self._sink_path.open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")
            fh.flush()


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Set up the audit_exporter component."""
    conf = config.get(DOMAIN) or {}
    sink_path_raw = conf.get(CONF_SINK_PATH) or str(
        Path(hass.config.path(DEFAULT_SINK_FILENAME))
    )
    sink_path = Path(sink_path_raw)
    domains = frozenset(conf.get(CONF_DOMAINS, DEFAULT_DOMAINS))
    services = frozenset(conf.get(CONF_SERVICES, DEFAULT_SERVICE_DOMAINS))

    exporter = AuditExporter(hass, sink_path, domains, services)
    await exporter.async_start()
    hass.data[DOMAIN] = exporter

    async def _stop(_event: Event) -> None:
        await exporter.async_stop()

    from homeassistant.const import EVENT_HOMEASSISTANT_STOP  # local import

    hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, _stop)
    _LOGGER.info(
        "audit_exporter writing to %s (domains=%s, services=%s)",
        sink_path,
        sorted(domains),
        sorted(services),
    )
    return True
