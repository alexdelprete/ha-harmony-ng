"""Capability flags and the API version the library requires.

The names match the firmware specification. A flag is present in the Hub's
capability list when the feature is compiled in; settings may still disable it.
"""

from __future__ import annotations

from typing import Final

MIN_API_VERSION: Final = 2
"""First `api_version` with the event bus, the snapshot and `hub_id` in the status."""

CAP_EVENTS: Final = "events"
CAP_SNAPSHOT: Final = "snapshot"
CAP_WS_AUTH: Final = "ws_auth"
CAP_WS_KEEPALIVE: Final = "ws_keepalive"
CAP_IR_RAW: Final = "ir_raw"
CAP_IR_CAPTURE: Final = "ir_capture"
CAP_RF_WAKE: Final = "rf_wake"
CAP_MDNS: Final = "mdns"
CAP_MQTT_V2: Final = "mqtt_v2"
CAP_LEGACY: Final = "legacy"
CAP_UPDATE_STATE: Final = "update_state"
"""The update state in the hub object, pushed on change, and the `update_status` action."""
CAP_HA_BRIDGE: Final = "ha_bridge"
"""The Home Assistant bridge of API.md section 12: catalog, commands, bridge status."""
CAP_DEVICE_STATE: Final = "device_state"
"""The device state of API.md 13.5: `GET /api/device-state`, the event, the snapshot key."""
CAP_DEVICE_STATE_REPORTS: Final = "device_state_reports"
"""Reports of the `ha` state source are accepted (API.md 13.4)."""

ALL_CAPABILITIES: Final = frozenset(
    {
        CAP_EVENTS,
        CAP_SNAPSHOT,
        CAP_WS_AUTH,
        CAP_WS_KEEPALIVE,
        CAP_IR_RAW,
        CAP_IR_CAPTURE,
        CAP_RF_WAKE,
        CAP_MDNS,
        CAP_MQTT_V2,
        CAP_LEGACY,
        CAP_UPDATE_STATE,
        CAP_HA_BRIDGE,
        CAP_DEVICE_STATE,
        CAP_DEVICE_STATE_REPORTS,
    }
)
