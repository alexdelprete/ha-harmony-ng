"""Event entities: the keys of each remote and of the Hub, and the commands sent to MQTT devices."""

from __future__ import annotations

from homeassistant.components.event import EventDeviceClass, EventEntity, EventEntityDescription
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import HarmonyNgConfigEntry
from .coordinator import HarmonyNgCoordinator
from .entity import HarmonyNgEntity, async_add_dynamic_entities, async_add_remote_entities
from .pyharmonyng import Device, RemoteButton

EVENT_PRESS = "press"
EVENT_RELEASE = "release"

BUTTON_DESCRIPTION = EventEntityDescription(
    key="button",
    device_class=EventDeviceClass.BUTTON,
    event_types=[EVENT_PRESS, EVENT_RELEASE],
)
HUB_BUTTON_DESCRIPTION = EventEntityDescription(
    key="hub_button",
    device_class=EventDeviceClass.BUTTON,
    event_types=[EVENT_PRESS, EVENT_RELEASE],
)
DEVICE_COMMANDS_DESCRIPTION = EventEntityDescription(
    key="commands",
    device_class=EventDeviceClass.BUTTON,
    event_types=[EVENT_PRESS, EVENT_RELEASE],
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: HarmonyNgConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the Hub's button event entity, and one per paired remote and MQTT-type device."""
    coordinator = entry.runtime_data.coordinator
    async_add_entities([HarmonyNgHubButtonEvent(coordinator)])
    entry.async_on_unload(
        async_add_remote_entities(
            coordinator,
            async_add_entities,
            lambda coord, slot: [HarmonyNgButtonEvent(coord, slot)],
        )
    )
    entry.async_on_unload(
        async_add_dynamic_entities(
            coordinator,
            async_add_entities,
            lambda state: [device.id for device in state.inventory.devices if device.mqtt],
            lambda coord, device_id: [HarmonyNgDeviceCommandEvent(coord, device_id)],
        )
    )


class HarmonyNgButtonEvent(HarmonyNgEntity, EventEntity):
    """Fires for every key press and release on the remote in one slot."""

    entity_description: EventEntityDescription

    def __init__(self, coordinator: HarmonyNgCoordinator, slot: int) -> None:
        """Attach the entity to the remote's device."""
        super().__init__(coordinator, BUTTON_DESCRIPTION, slot=slot)

    async def async_added_to_hass(self) -> None:
        """Subscribe to the remote's buttons while the entity lives."""
        await super().async_added_to_hass()
        self.async_on_remove(
            self.coordinator.async_add_button_listener(self._slot or 0, self._handle_button)
        )

    @callback
    def _handle_button(self, button: RemoteButton) -> None:
        if button.action not in (EVENT_PRESS, EVENT_RELEASE):
            return
        self._trigger_event(button.action, _event_data(button))
        self.async_write_ha_state()


class HarmonyNgHubButtonEvent(HarmonyNgEntity, EventEntity):
    """Fires for the keys that come from no RF remote, such as a Bluetooth remote's."""

    entity_description: EventEntityDescription

    def __init__(self, coordinator: HarmonyNgCoordinator) -> None:
        """Attach the entity to the Hub."""
        super().__init__(coordinator, HUB_BUTTON_DESCRIPTION)

    async def async_added_to_hass(self) -> None:
        """Subscribe to the Hub's keys while the entity lives."""
        await super().async_added_to_hass()
        self.async_on_remove(self.coordinator.async_add_hub_button_listener(self._handle_button))

    @callback
    def _handle_button(self, button: RemoteButton) -> None:
        if button.action not in (EVENT_PRESS, EVENT_RELEASE):
            return
        self._trigger_event(button.action, _event_data(button))
        self.async_write_ha_state()


def _event_data(button: RemoteButton) -> dict[str, str | None]:
    return {
        "button": button.button,
        "device_id": button.device_id,
        "command": button.command,
        "source": button.source,
    }


class HarmonyNgDeviceCommandEvent(HarmonyNgEntity, EventEntity):
    """Fires for every command the Hub sends to an MQTT-type device, whoever asked for it.

    The Hub sends a device's commands from a remote key, an activity step, its web UI or
    Home Assistant, and reports each one as a `button` event without a slot.
    """

    entity_description: EventEntityDescription

    def __init__(self, coordinator: HarmonyNgCoordinator, device_id: str) -> None:
        """Attach the entity to the device's child device."""
        super().__init__(coordinator, DEVICE_COMMANDS_DESCRIPTION)
        self._device_id = device_id
        self._attr_unique_id = coordinator.device_event_unique_id(device_id)
        self._attr_device_info = coordinator.child_device_info(device_id)

    @property
    def device(self) -> Device | None:
        """Return the device while the Hub reports it as an MQTT-type device."""
        device = self.state_data.inventory.device(self._device_id)
        return device if device is not None and device.mqtt else None

    @property
    def available(self) -> bool:
        """Unavailable once the device left the inventory or is no longer an MQTT device."""
        return super().available and self.device is not None

    async def async_added_to_hass(self) -> None:
        """Subscribe to the device's commands while the entity lives."""
        await super().async_added_to_hass()
        self.async_on_remove(
            self.coordinator.async_add_device_button_listener(self._device_id, self._handle_command)
        )

    @callback
    def _handle_command(self, button: RemoteButton) -> None:
        if button.action not in (EVENT_PRESS, EVENT_RELEASE):
            return
        self._trigger_event(button.action, _event_data(button))
        self.async_write_ha_state()
