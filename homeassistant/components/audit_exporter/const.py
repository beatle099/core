"""Constants for the audit_exporter integration."""

from typing import Final

DOMAIN: Final = "audit_exporter"

CONF_SINK_PATH: Final = "sink_path"
CONF_DOMAINS: Final = "domains"
CONF_SERVICES: Final = "services"

# Security-relevant defaults. Kept explicit so the intent is auditable.
DEFAULT_DOMAINS: Final = (
    "alarm_control_panel",
    "lock",
    "camera",
    "binary_sensor",
    "person",
)
DEFAULT_SERVICE_DOMAINS: Final = (
    "alarm_control_panel",
    "lock",
    "camera",
    "notify",
)
DEFAULT_SINK_FILENAME: Final = "audit_log.ndjson"
