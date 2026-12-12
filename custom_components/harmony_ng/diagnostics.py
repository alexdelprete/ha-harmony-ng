"""Diagnostics: the entry, the options and the last state, with secrets redacted."""

from __future__ import annotations

from dataclasses import asdict, is_dataclass
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers.redact import async_redact_data

from . import HarmonyNgConfigEntry
from .const import CONF_TOKEN

TO_REDACT = {"host", CONF_TOKEN, "target", "bdaddr", "unique_id"}


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: HarmonyNgConfigEntry
) -> dict[str, Any]:
    """Return diagnostics for a config entry."""
    if not hasattr(entry, "runtime_data"):
        # Loaded without a host: nothing but the entry to show
        return {"entry": async_redact_data(entry.as_dict(), TO_REDACT), "state": None}
    coordinator = entry.runtime_data.coordinator
    bridge = entry.runtime_data.bridge
    reporter = entry.runtime_data.reporter
    state = coordinator.data
    return {
        "entry": async_redact_data(entry.as_dict(), TO_REDACT),
        "connected": coordinator.transport.connected,
        "capabilities": sorted(coordinator.transport.capabilities),
        "state": async_redact_data(_to_plain(state), TO_REDACT) if state is not None else None,
        # The Hub's side is `state.ha_bridge` (API.md 12.6); this is the integration's
        "bridge": {
            "exported": len(bridge.export),
            "devices": len(bridge.catalog.devices) if bridge.catalog else 0,
            "device_ids": bridge.device_ids,
            "left_out": [_to_plain(left) for left in bridge.left_out],
            "last_answer": bridge.last_answer,
        },
        # Device state reports (API.md 13.4)
        "reports": {
            "devices": sorted(reporter.sources()),
            "mapped": len(reporter.mapping),
            "session": reporter.session,
            "seq": reporter.seq,
            "last_answer": reporter.last_answer,
            "rejected": [dict(item) for item in reporter.rejected],
        },
    }


def _to_plain(value: Any) -> Any:
    """Turn the state's dataclasses, sets and enums into JSON-friendly values."""
    if is_dataclass(value) and not isinstance(value, type):
        return _to_plain(asdict(value))
    if isinstance(value, dict):
        return {str(key): _to_plain(item) for key, item in value.items()}
    if isinstance(value, set | frozenset):
        return sorted(_to_plain(item) for item in value)
    if isinstance(value, list | tuple):
        return [_to_plain(item) for item in value]
    if hasattr(value, "isoformat"):
        return value.isoformat()
    if hasattr(value, "value") and not isinstance(value, str | int | float | bool):
        return value.value
    return value
