"""Power switch of a configured device, with the state the Hub keeps for it (roadmap 4.7).

One per configured device that the Hub's activity engine can power on and off, disabled
by default. Its state is the device's `power` in the Hub's device state (API.md 13.5): on
or off when the Hub knows it, an assumed state otherwise, never invented.
"""

from __future__ import annotations

import asyncio
import time
from typing import Any, Final

from homeassistant.components.switch import SwitchEntity, SwitchEntityDescription
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import HarmonyNgConfigEntry
from .coordinator import HarmonyNgCoordinator
from .entity import HarmonyNgEntity, async_add_dynamic_entities
from .helpers import hub_call
from .power import can_power, power_plan, run_power
from .pyharmonyng import POWER_OFF, POWER_ON, Device, DeviceState

DEVICE_POWER_DESCRIPTION = SwitchEntityDescription(
    key="device_power", entity_registry_enabled_default=False
)

# Each switch keeps its own calls in order; different devices power up side by side
PARALLEL_UPDATES = 0

TOGGLE_SETTLES: Final = 10.0
"""Seconds a toggle just sent counts as the device's power while the Hub has not shown it.

The Hub sends a device's state at most once a second, and a Home Assistant reporter
coalesces its changes over 2 s (API.md 13.4, 13.5): a second call meanwhile must not send
the toggle again.
"""


def monotonic() -> float:
    """Return the switch's clock; the tests replace it."""
    return time.monotonic()


async def async_setup_entry(
    hass: HomeAssistant,
    entry: HarmonyNgConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add a power switch for every configured device the Hub can power on and off."""
    entry.async_on_unload(
        async_add_dynamic_entities(
            entry.runtime_data.coordinator,
            async_add_entities,
            lambda state: [device.id for device in state.inventory.devices if can_power(device)],
            lambda coord, device_id: [HarmonyNgDevicePowerSwitch(coord, device_id)],
        )
    )


class HarmonyNgDevicePowerSwitch(HarmonyNgEntity, SwitchEntity):
    """Powers a configured device on and off as the Hub's activities do."""

    def __init__(self, coordinator: HarmonyNgCoordinator, device_id: str) -> None:
        """Attach the switch to the device's child device."""
        super().__init__(coordinator, DEVICE_POWER_DESCRIPTION)
        self._device_id = device_id
        self._attr_unique_id = coordinator.device_power_unique_id(device_id)
        self._attr_device_info = coordinator.child_device_info(device_id)
        self._lock = asyncio.Lock()
        self._toggled: tuple[bool, float] | None = None

    @property
    def device(self) -> Device | None:
        """Return the device while the Hub can still power it."""
        device = self.state_data.inventory.device(self._device_id)
        return device if device is not None and can_power(device) else None

    @property
    def device_state(self) -> DeviceState | None:
        """Return the state the Hub keeps for the device, if any."""
        return self.state_data.state_of(self._device_id)

    @property
    def available(self) -> bool:
        """Unavailable once the device left the inventory or can no longer be powered."""
        return super().available and self.device is not None

    @property
    def is_on(self) -> bool | None:
        """Return the device's power as the Hub knows it; None while it does not."""
        state = self.device_state
        if state is None or not state.available:
            return None
        if state.power == POWER_ON:
            return True
        if state.power == POWER_OFF:
            return False
        return None

    @property
    def assumed_state(self) -> bool:
        """The state is assumed while the Hub does not know the device's power."""
        return self.is_on is None

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Power the device on."""
        await self._power(on=True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Power the device off."""
        await self._power(on=False)

    @callback
    def _handle_coordinator_update(self) -> None:
        """Forget a toggle once the Hub shows its result."""
        if self._toggled is not None and self.is_on is self._toggled[0]:
            self._toggled = None
        super()._handle_coordinator_update()

    def _power_now(self) -> bool | None:
        """Return the device's power, or the one a toggle just sent asks for.

        A toggle counts until the Hub shows its result, for at most `TOGGLE_SETTLES`.
        """
        if self._toggled is not None:
            target, sent_at = self._toggled
            if self.is_on is not target and monotonic() - sent_at < TOGGLE_SETTLES:
                return target
            self._toggled = None
        return self.is_on

    async def _power(self, *, on: bool) -> None:
        async with self._lock:
            device = self.device
            plan = power_plan(device, on) if device is not None else None
            if plan is None:
                return
            if plan.toggle:
                # A toggle with a known state is sent only when the device is not there yet
                # (design section 5.3); with an unknown state it is sent, as the Hub does
                if self._power_now() is on:
                    return
                self._toggled = (on, monotonic())
            try:
                await hub_call(run_power(self.coordinator.transport, self._device_id, plan))
            except Exception:
                if plan.toggle:
                    self._toggled = None
                raise
