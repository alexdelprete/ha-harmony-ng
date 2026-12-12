"""The Harmony NG integration."""

from __future__ import annotations

from dataclasses import dataclass
import logging

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_HOST, CONF_PORT
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr, issue_registry as ir
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.storage import Store
from homeassistant.helpers.typing import ConfigType

from .bridge import STORE_VERSION, HaBridge
from .const import (
    CONF_MQTT_BASE_TOPIC,
    CONF_TOKEN,
    CONF_TRANSPORT,
    DEFAULT_PORT,
    DOMAIN,
    ISSUE_HOST_MISSING,
    PLATFORMS,
    TRANSPORT_MQTT,
)
from .coordinator import HarmonyNgCoordinator
from .report import StateReporter
from .services import async_setup_services
from .transport import HarmonyNgTransport
from .transport.api import ApiTransport

_LOGGER = logging.getLogger(__name__)


@dataclass
class HarmonyNgData:
    """Runtime data of a config entry."""

    coordinator: HarmonyNgCoordinator
    bridge: HaBridge
    reporter: StateReporter


type HarmonyNgConfigEntry = ConfigEntry[HarmonyNgData]


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Register the integration's services; they exist whether or not a Hub is set up."""
    async_setup_services(hass)
    return True


def build_transport(hass: HomeAssistant, entry: ConfigEntry) -> HarmonyNgTransport:
    """Return the transport: REST plus the WebSocket, the only one since 1.2."""
    return ApiTransport(
        entry.data[CONF_HOST],
        async_get_clientsession(hass),
        port=entry.data.get(CONF_PORT, DEFAULT_PORT),
        token=entry.data.get(CONF_TOKEN),
    )


async def async_migrate_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Bring an entry to the current version; the entities and their ids stay as they are.

    Config entry version 1.2 (release 0.1.13): the MQTT transport is gone (Harmony-NG
    discussion 351). Every entry drops `transport` and `mqtt_base_topic` and keeps
    `host`, `port` and `token`; an MQTT entry thus becomes an API entry on the host
    the flow probed when it was added.
    Home Assistant itself refuses an entry of a higher major version; one of a higher
    minor version (a downgrade) is kept as it is.
    """
    if entry.minor_version < 2:
        transport = entry.data.get(CONF_TRANSPORT)
        data = {
            key: value
            for key, value in entry.data.items()
            if key not in (CONF_TRANSPORT, CONF_MQTT_BASE_TOPIC)
        }
        hass.config_entries.async_update_entry(entry, data=data, minor_version=2)
        if transport == TRANSPORT_MQTT:
            _LOGGER.info(
                "%s now connects over the WebSocket: the MQTT transport is gone", entry.title
            )
    return True


async def async_setup_entry(hass: HomeAssistant, entry: HarmonyNgConfigEntry) -> None:
    """Set up a Hub from a config entry.

    Returns None; failure is signalled by raising ConfigEntryNotReady or
    ConfigEntryAuthFailed from the coordinator's first refresh. An entry without a
    host (an MQTT entry from before config entry version 1.2 that never stored one) loads without
    connecting and raises a repair that asks for Reconfigure, which reloads it.
    """
    with ir.async_refresh_issues(
        hass, DOMAIN, issue_ids=[ISSUE_HOST_MISSING], config_entry_id=entry.entry_id
    ):
        if not entry.data.get(CONF_HOST):
            ir.async_create_issue(
                hass,
                DOMAIN,
                ISSUE_HOST_MISSING,
                config_entry_id=entry.entry_id,
                is_fixable=False,
                severity=ir.IssueSeverity.ERROR,
                translation_key=ISSUE_HOST_MISSING,
                translation_placeholders={"name": entry.title},
            )
            return
    coordinator = HarmonyNgCoordinator(hass, entry, build_transport(hass, entry))
    await coordinator.async_config_entry_first_refresh()
    # The Home Assistant bridge (API.md 12): idle unless entities are exported
    bridge = HaBridge(hass, entry, coordinator.transport)
    await bridge.async_setup()
    # Registered at once, so a setup that fails below stops the bridge too
    entry.async_on_unload(bridge.async_stop)
    # Device state reports (API.md 13.4): idle unless the Hub takes them and a device has a source
    reporter = StateReporter(hass, entry, coordinator, bridge)
    entry.runtime_data = HarmonyNgData(coordinator=coordinator, bridge=bridge, reporter=reporter)

    # The Hub device exists before any entity, so remotes can link to it by
    # registry id (via_device_id) and the coordinator can find it by identifier.
    dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id, **coordinator.hub_device_info()
    )

    # A remote whose unit id arrived while Home Assistant was not running keeps its device
    coordinator.async_migrate_remote_identities()
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    # Remotes, hosts and devices the Hub dropped while Home Assistant was not running
    coordinator.async_remove_stale()
    # From here on the coordinator refreshes it whenever the Hub reports a change
    coordinator.async_refresh_discovery_issue(coordinator.data.hub.ha_discovery)
    entry.async_on_unload(coordinator.async_add_connect_listener(bridge.async_connected))
    entry.async_on_unload(
        coordinator.async_add_listener(lambda: bridge.async_status(coordinator.data.ha_bridge))
    )
    bridge.async_status(coordinator.data.ha_bridge)
    bridge.async_connected()
    reporter.async_setup()
    entry.async_on_unload(coordinator.async_add_connect_listener(reporter.async_connected))
    reporter.async_connected()


async def async_unload_entry(hass: HomeAssistant, entry: HarmonyNgConfigEntry) -> None:
    """Unload a config entry and close its transport."""
    if not hasattr(entry, "runtime_data"):
        # Loaded without a host: nothing was set up
        return
    await hass.config_entries.async_unload_platforms_or_raise(entry, PLATFORMS)
    await entry.runtime_data.coordinator.async_shutdown()


async def async_remove_entry(hass: HomeAssistant, entry: HarmonyNgConfigEntry) -> None:
    """Drop what the bridge stored for the entry (its names and profiles)."""
    await Store(hass, STORE_VERSION, f"{DOMAIN}.bridge.{entry.entry_id}").async_remove()


async def async_remove_config_entry_device(
    hass: HomeAssistant, entry: HarmonyNgConfigEntry, device: dr.DeviceEntry
) -> bool:
    """Let the user delete a remote that is no longer paired; never the Hub."""
    if not hasattr(entry, "runtime_data"):
        # Loaded without a host: the Hub cannot say what is still paired
        return False
    coordinator = entry.runtime_data.coordinator
    identifiers = {identifier for domain, identifier in device.identifiers if domain == DOMAIN}
    if coordinator.hub_id in identifiers:
        return False
    for rf_slot in coordinator.data.rf.active_slots:
        if coordinator.remote_identifier(rf_slot.slot) in identifiers:
            return False
    for configured in coordinator.data.inventory.devices:
        if coordinator.child_identifier(configured.id) in identifiers:
            return False
    return True
