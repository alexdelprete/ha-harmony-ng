"""Activity select, and the input select of a configured device.

The activity select offers the activity names plus PowerOff, as the core integration does.
A configured device with input commands gets an input select (roadmap 4.7), disabled by
default, whose current option is the input the Hub reports for it (API.md 13.5).
"""

from __future__ import annotations

from homeassistant.components.select import SelectEntity, SelectEntityDescription
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import HarmonyNgConfigEntry
from .const import POWER_OFF_LABEL
from .coordinator import HarmonyNgCoordinator
from .entity import HarmonyNgEntity, async_add_dynamic_entities
from .helpers import hub_call, resolve_activity
from .power import input_commands
from .pyharmonyng import CommandAction

ACTIVITY_DESCRIPTION = SelectEntityDescription(key="activity")
DEVICE_INPUT_DESCRIPTION = SelectEntityDescription(
    key="device_input", entity_registry_enabled_default=False
)

PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant,
    entry: HarmonyNgConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the activity select and the input select of each device with inputs."""
    coordinator = entry.runtime_data.coordinator
    async_add_entities([HarmonyNgActivitySelect(coordinator)])
    entry.async_on_unload(
        async_add_dynamic_entities(
            coordinator,
            async_add_entities,
            lambda state: [d.id for d in state.inventory.devices if input_commands(d)],
            lambda coord, device_id: [HarmonyNgDeviceInputSelect(coord, device_id)],
        )
    )


class HarmonyNgActivitySelect(HarmonyNgEntity, SelectEntity):
    """Pick the running activity."""

    def __init__(self, coordinator: HarmonyNgCoordinator) -> None:
        """Create the Hub's activity select."""
        super().__init__(coordinator, ACTIVITY_DESCRIPTION)

    @property
    def options(self) -> list[str]:
        """Return PowerOff and the activity names."""
        return [POWER_OFF_LABEL, *(activity.name for activity in self.state_data.activities)]

    @property
    def current_option(self) -> str:
        """Return the running activity's name, or PowerOff."""
        state = self.state_data
        return state.activity_name(state.activity.activity_id) or POWER_OFF_LABEL

    async def async_select_option(self, option: str) -> None:
        """Start the chosen activity, or power off."""
        if option == POWER_OFF_LABEL:
            await hub_call(self.coordinator.transport.power_off())
            return
        activity = resolve_activity(self.state_data, option)
        await hub_call(self.coordinator.transport.start_activity(activity.id))


class HarmonyNgDeviceInputSelect(HarmonyNgEntity, SelectEntity):
    """Switches a configured device to one of its inputs."""

    def __init__(self, coordinator: HarmonyNgCoordinator, device_id: str) -> None:
        """Attach the select to the device's child device."""
        super().__init__(coordinator, DEVICE_INPUT_DESCRIPTION)
        self._device_id = device_id
        self._attr_unique_id = coordinator.device_input_unique_id(device_id)
        self._attr_device_info = coordinator.child_device_info(device_id)

    @property
    def options(self) -> list[str]:
        """Return the device's input commands."""
        device = self.state_data.inventory.device(self._device_id)
        return list(input_commands(device)) if device is not None else []

    @property
    def available(self) -> bool:
        """Unavailable once the device left the inventory or has no input command."""
        return super().available and bool(self.options)

    @property
    def current_option(self) -> str | None:
        """Return the input the Hub reports, when it names one of the input commands.

        The Hub keeps no list of a device's inputs yet (API.md 13.4), so the reported
        input is shown only when it is the name of an input command; otherwise None.
        """
        state = self.state_data.state_of(self._device_id)
        if state is None or not state.available or state.input is None:
            return None
        wanted = state.input.casefold()
        return next((option for option in self.options if option.casefold() == wanted), None)

    async def async_select_option(self, option: str) -> None:
        """Send the input command."""
        await hub_call(
            self.coordinator.transport.send_command(self._device_id, option, CommandAction.TAP, 1)
        )
