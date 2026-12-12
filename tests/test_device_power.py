"""Power switch and input select of a configured device (Harmony-NG roadmap 4.7).

The state comes from the Hub's device state (docs/API.md 13.5); the power commands are
the ones the Hub's activity engine uses (orchestrator_queue.c, orch_build_steps).
"""

from __future__ import annotations

import asyncio
from dataclasses import replace
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from pytest_homeassistant.common import MockConfigEntry

from custom_components.harmony_ng.power import (
    PowerPlan,
    can_power,
    input_commands,
    power_plan,
    run_power,
)
from custom_components.harmony_ng.pyharmonyng import (
    CommandAction,
    Device,
    DeviceState,
    HarmonyNgApiError,
    HarmonyNgConnectionError,
    HarmonyNgError,
    Inventory,
    KeyAction,
    PowerStep,
)
from homeassistant.components.select import (
    ATTR_OPTION,
    DOMAIN as SELECT_DOMAIN,
    SERVICE_SELECT_OPTION,
)
from homeassistant.components.switch import DOMAIN as SWITCH_DOMAIN
from homeassistant.const import (
    ATTR_ASSUMED_STATE,
    ATTR_ENTITY_ID,
    SERVICE_TURN_OFF,
    SERVICE_TURN_ON,
    STATE_OFF,
    STATE_ON,
    STATE_UNKNOWN,
)
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er

from .conftest import HUB_ID, FakeTransport

TV, SOUNDBAR, APPLE_TV = "70321456", "70321457", "70321458"
TV_POWER = "switch.living_room_hub_lg_oled_tv_power"
SOUNDBAR_POWER = "switch.living_room_hub_soundbar_power"
TV_INPUT = "select.living_room_hub_lg_oled_tv_input"


def state_entry(device: str, power: str = "on", **fields: Any) -> dict[str, Any]:
    """Return a device state entry as the Hub sends it (13.5), whole."""
    return {
        "device": device,
        "source": "ha",
        "available": True,
        "power": power,
        "input": None,
        "volume": None,
        "muted": None,
        "playing": None,
        "app": None,
        "level": None,
        "since": 1796938270,
        "age": 0,
        **fields,
    }


def step(device: str, command: str) -> tuple[str, tuple[Any, ...]]:
    """Return a power step as the fake transport records it: no id, transport or hold."""
    return ("send_step", (device, command, None, None, None, 0.0))


def push_state(transport: FakeTransport, *entries: dict[str, Any]) -> None:
    transport.push({"type": "device_state", "seq": 900, "ts": 0, "devices": list(entries)})


# The switch and the select are disabled by default; the tests that use them turn them on
enabled = pytest.mark.usefixtures("entity_registry_enabled_by_default")


def test_power_plan() -> None:
    """As the activity engine resolves it: sequence, discrete command, toggle, none."""
    soundbar = Device.from_json(
        {"id": "1", "commands": [{"name": "poweron"}, {"name": "POWEROFF"}, {"name": "Power"}]}
    )
    assert power_plan(soundbar, True) == PowerPlan((PowerStep("IRCommand", "poweron"),), False)
    assert power_plan(soundbar, False) == PowerPlan((PowerStep("IRCommand", "POWEROFF"),), False)
    # The first toggle in the device's own order, with the command's id (orch_build_steps)
    tv = Device.from_json(
        {
            "id": "2",
            "commands": [{"name": "Power", "id": "c_1"}, {"name": "PowerToggle", "id": "c_2"}],
        }
    )
    assert power_plan(tv, True) == PowerPlan(
        (PowerStep("IRCommand", "Power", command_id="c_1"),), True
    )
    sequence = Device.from_json(
        {
            "id": "3",
            "commands": [{"name": "PowerOn"}],
            "powerOnSequence": [{"command": "Home"}, {"command": "PowerOn"}],
        }
    )
    plan = power_plan(sequence, True)
    assert plan is not None
    assert [s.command for s in plan.steps] == ["Home", "PowerOn"]
    # No PowerOff and no toggle: it can be powered on only, so it gets no switch
    assert power_plan(sequence, False) is None
    assert not can_power(sequence)
    always = Device.from_json({"id": "4", "isPowerAlwaysOn": True, "commands": [{"name": "Power"}]})
    assert power_plan(always, True) is None
    assert not can_power(always)


def test_input_commands() -> None:
    """Commands named Input<Name>, as design section 6 has them; a bare Input is not one."""
    device = Device.from_json(
        {"id": "1", "commands": [{"name": n} for n in ("Input", "InputHdmi1", "inputTv", "Mute")]}
    )
    assert input_commands(device) == ("InputHdmi1", "inputTv")


async def test_run_power_waits_as_the_hub_does() -> None:
    """Delays after each step but the last, from the end of a hold; the Hub holds the key."""
    transport = AsyncMock()
    waits: list[float] = []

    async def sleep(seconds: float) -> None:
        waits.append(seconds)

    plan = PowerPlan(
        (
            PowerStep("IRCommand", "PowerOn", delay_ms=500, command_id="c_1", transport="ir"),
            PowerStep("Delay", "", delay_ms=0),
            PowerStep("BTCommand", "Home"),
            PowerStep("IRCommand", "Select", hold_ms=800, plugin="p1"),
            PowerStep("IRCommand", "Long", hold_ms=30000),
            PowerStep("Delay", "", delay_ms=3000),
        ),
        toggle=False,
    )
    await run_power(transport, "9", plan, sleep=sleep)
    assert [(call[0], call.args, call.kwargs) for call in transport.method_calls] == [
        (
            "send_step",
            ("9", "PowerOn"),
            {"command_id": "c_1", "transport": "ir", "plugin": None, "hold_secs": 0.0},
        ),
        ("bt_key", ("Home", KeyAction.TAP, None), {}),
        (
            "send_step",
            ("9", "Select"),
            {"command_id": None, "transport": None, "plugin": "p1", "hold_secs": 0.8},
        ),
        # A hold is cut to 10 s, as the activity engine cuts it (step_hold_ms)
        (
            "send_step",
            ("9", "Long"),
            {"command_id": None, "transport": None, "plugin": None, "hold_secs": 10.0},
        ),
    ]
    # 0.5 after PowerOn, 0.05 for the empty Delay, 0.25 after Home, the 0.8 hold and 0.25
    # after Select, the 10 s hold and 0.25 after Long; the last Delay is not waited
    assert waits == [0.5, 0.05, 0.25, 1.05, 10.25]


async def test_bluetooth_link_steps() -> None:
    """CONNECT, RECONNECT and bt_connect connect the default host, DISCONNECT closes it."""
    transport = AsyncMock()
    names = ("CONNECT", "reconnect", "bt_connect", "Disconnect", "HID:0C:0030", "")
    plan = PowerPlan(tuple(PowerStep("BTCommand", name) for name in names), toggle=False)
    await run_power(transport, "9", plan, sleep=AsyncMock())
    assert [(call[0], call.args) for call in transport.method_calls] == [
        ("bt_connect", ()),
        ("bt_connect", ()),
        ("bt_connect", ()),
        ("bt_disconnect", ()),
        ("bt_key", ("HID:0C:0030", KeyAction.TAP, None)),
    ]


async def test_a_failed_step_does_not_stop_the_others() -> None:
    """The activity engine counts a failed step and goes on; a lost connection stops."""
    transport = AsyncMock()
    transport.send_step.side_effect = [HarmonyNgApiError("Command not found"), None]
    plan = PowerPlan(
        (PowerStep("IRCommand", "Switched"), PowerStep("IRCommand", "PowerOn")), toggle=False
    )
    with pytest.raises(HarmonyNgError, match="1 of 2 power steps were not sent: Switched"):
        await run_power(transport, "9", plan, sleep=AsyncMock())
    assert [call.args[1] for call in transport.send_step.call_args_list] == ["Switched", "PowerOn"]
    transport.send_step.reset_mock()
    transport.send_step.side_effect = HarmonyNgConnectionError("down")
    with pytest.raises(HarmonyNgConnectionError):
        await run_power(transport, "9", plan, sleep=AsyncMock())
    assert transport.send_step.call_count == 1


@enabled
async def test_switch_state_follows_the_device_state(
    hass: HomeAssistant, init_integration: MockConfigEntry, fake_transport: FakeTransport
) -> None:
    """On and off when the Hub knows; an assumed state otherwise, never invented."""
    state = hass.states.get(SOUNDBAR_POWER)
    assert state.state == STATE_UNKNOWN
    assert state.attributes[ATTR_ASSUMED_STATE] is True
    push_state(fake_transport, state_entry(SOUNDBAR, "on"))
    await hass.async_block_till_done()
    state = hass.states.get(SOUNDBAR_POWER)
    assert state.state == STATE_ON
    assert ATTR_ASSUMED_STATE not in state.attributes
    push_state(fake_transport, state_entry(SOUNDBAR, "off"))
    await hass.async_block_till_done()
    assert hass.states.get(SOUNDBAR_POWER).state == STATE_OFF
    for entry in (
        state_entry(SOUNDBAR, "unknown"),
        state_entry(SOUNDBAR, "on", available=False),
    ):
        push_state(fake_transport, entry)
        await hass.async_block_till_done()
        assert hass.states.get(SOUNDBAR_POWER).state == STATE_UNKNOWN
    push_state(fake_transport, state_entry(SOUNDBAR, "on"))
    fake_transport.push(
        {
            "type": "device_state",
            "seq": 901,
            "ts": 0,
            "devices": [{"device": SOUNDBAR, "removed": True}],
        }
    )
    await hass.async_block_till_done()
    assert hass.states.get(SOUNDBAR_POWER).state == STATE_UNKNOWN


@enabled
async def test_state_from_the_snapshot(
    hass: HomeAssistant, init_integration: MockConfigEntry, fake_transport: FakeTransport
) -> None:
    """A reconnect's snapshot replaces the whole list."""
    push_state(fake_transport, state_entry(SOUNDBAR, "on"))
    await hass.async_block_till_done()
    snapshot = replace(
        fake_transport.snapshot,
        device_state=(DeviceState.from_json(state_entry(TV, "off")),),
    )
    fake_transport.restore(snapshot)
    await hass.async_block_till_done()
    assert hass.states.get(SOUNDBAR_POWER).state == STATE_UNKNOWN
    assert hass.states.get(TV_POWER).state == STATE_OFF


@enabled
async def test_switch_entities(
    hass: HomeAssistant, init_integration: MockConfigEntry, fake_transport: FakeTransport
) -> None:
    """One per device the Hub can power on and off, disabled by default."""
    registry = er.async_get(hass)
    entries = {
        e.entity_id: e
        for e in er.async_entries_for_config_entry(registry, init_integration.entry_id)
        if e.domain == SWITCH_DOMAIN
    }
    assert set(entries) == {TV_POWER, SOUNDBAR_POWER}
    assert entries[TV_POWER].unique_id == f"{HUB_ID}:device:{TV}_power"


async def test_disabled_by_default(hass: HomeAssistant, init_integration: MockConfigEntry) -> None:
    """Nothing changes for a user who does not turn them on: registered, disabled, no state."""
    registry = er.async_get(hass)
    for entity_id in (TV_POWER, SOUNDBAR_POWER, TV_INPUT):
        entry = registry.async_get(entity_id)
        assert entry is not None
        assert entry.disabled_by is er.RegistryEntryDisabler.INTEGRATION
        assert hass.states.get(entity_id) is None


@enabled
async def test_turn_on_and_off(
    hass: HomeAssistant, init_integration: MockConfigEntry, fake_transport: FakeTransport
) -> None:
    """Discrete commands always; a toggle only when the known state differs."""

    async def call(service: str, entity: str) -> None:
        await hass.services.async_call(
            SWITCH_DOMAIN, service, {ATTR_ENTITY_ID: entity}, blocking=True
        )

    await call(SERVICE_TURN_ON, SOUNDBAR_POWER)
    await call(SERVICE_TURN_OFF, SOUNDBAR_POWER)
    # The TV has only a toggle: with an unknown state it is sent, as the Hub does
    await call(SERVICE_TURN_ON, TV_POWER)
    assert fake_transport.commands() == [
        step(SOUNDBAR, "PowerOn"),
        step(SOUNDBAR, "PowerOff"),
        step(TV, "PowerToggle"),
    ]
    fake_transport.calls.clear()
    push_state(fake_transport, state_entry(TV, "on"))
    await hass.async_block_till_done()
    await call(SERVICE_TURN_ON, TV_POWER)
    assert fake_transport.commands() == []
    await call(SERVICE_TURN_OFF, TV_POWER)
    assert fake_transport.commands() == [step(TV, "PowerToggle")]
    fake_transport.errors["send_step"] = HarmonyNgConnectionError("down")
    with pytest.raises(HomeAssistantError):
        await call(SERVICE_TURN_ON, SOUNDBAR_POWER)


@enabled
async def test_a_toggle_just_sent_is_not_sent_again(
    hass: HomeAssistant, init_integration: MockConfigEntry, fake_transport: FakeTransport
) -> None:
    """Two calls before the Hub shows the first toggle send it once; it counts 10 s at most."""
    clock = [1000.0]

    async def turn_on() -> None:
        await hass.services.async_call(
            SWITCH_DOMAIN, SERVICE_TURN_ON, {ATTR_ENTITY_ID: TV_POWER}, blocking=True
        )

    with patch("custom_components.harmony_ng.switch.monotonic", lambda: clock[0]):
        push_state(fake_transport, state_entry(TV, "off"))
        await hass.async_block_till_done()
        await asyncio.gather(turn_on(), turn_on())
        assert fake_transport.commands() == [step(TV, "PowerToggle")]
        # The Hub has not shown it yet: still sent once
        await turn_on()
        assert len(fake_transport.commands()) == 1
        # It never showed it: after 10 s the toggle is sent again
        clock[0] += 10
        await turn_on()
        assert len(fake_transport.commands()) == 2
        # Shown on, then off by another remote: a new toggle goes out at once
        push_state(fake_transport, state_entry(TV, "on"))
        await hass.async_block_till_done()
        push_state(fake_transport, state_entry(TV, "off"))
        await hass.async_block_till_done()
        await turn_on()
        assert len(fake_transport.commands()) == 3
        # A toggle that failed does not count
        fake_transport.errors["send_step"] = HarmonyNgApiError("Command not found")
        push_state(fake_transport, state_entry(TV, "off"))
        await hass.async_block_till_done()
        clock[0] += 10
        with pytest.raises(HomeAssistantError):
            await turn_on()
        del fake_transport.errors["send_step"]
        await turn_on()
        assert len(fake_transport.commands()) == 5


@enabled
async def test_power_sequence(
    hass: HomeAssistant, mock_config_entry: MockConfigEntry, fake_transport: FakeTransport
) -> None:
    """A device with a power sequence: its steps, with their waits."""
    data = fake_transport.inventory
    soundbar = data.device(SOUNDBAR)
    assert soundbar is not None
    sequence = (PowerStep("IRCommand", "PowerOn", delay_ms=700), PowerStep("IRCommand", "VolumeUp"))
    fake_transport.inventory = Inventory(
        tuple(
            replace(d, power_on_sequence=sequence) if d.id == SOUNDBAR else d for d in data.devices
        )
    )
    mock_config_entry.add_to_hass(hass)
    await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()
    waits: list[float] = []

    async def sleep(seconds: float) -> None:
        waits.append(seconds)

    with patch("custom_components.harmony_ng.power.asyncio.sleep", sleep):
        await hass.services.async_call(
            SWITCH_DOMAIN, SERVICE_TURN_ON, {ATTR_ENTITY_ID: SOUNDBAR_POWER}, blocking=True
        )
    assert fake_transport.commands() == [step(SOUNDBAR, "PowerOn"), step(SOUNDBAR, "VolumeUp")]
    assert waits == [0.7]


@enabled
async def test_input_select(
    hass: HomeAssistant, init_integration: MockConfigEntry, fake_transport: FakeTransport
) -> None:
    """Options from the input commands; the current one only when the Hub names one."""
    state = hass.states.get(TV_INPUT)
    assert state.attributes["options"] == ["InputHdmi2"]
    assert state.state == STATE_UNKNOWN
    push_state(fake_transport, state_entry(TV, "on", input="inputhdmi2"))
    await hass.async_block_till_done()
    assert hass.states.get(TV_INPUT).state == "InputHdmi2"
    # Home Assistant's source name is not a command name: no current option (open question)
    push_state(fake_transport, state_entry(TV, "on", input="HDMI 2"))
    await hass.async_block_till_done()
    assert hass.states.get(TV_INPUT).state == STATE_UNKNOWN
    push_state(fake_transport, state_entry(TV, "on", input="InputHdmi2", available=False))
    await hass.async_block_till_done()
    assert hass.states.get(TV_INPUT).state == STATE_UNKNOWN
    await hass.services.async_call(
        SELECT_DOMAIN,
        SERVICE_SELECT_OPTION,
        {ATTR_ENTITY_ID: TV_INPUT, ATTR_OPTION: "InputHdmi2"},
        blocking=True,
    )
    assert fake_transport.commands()[-1] == (
        "send_command",
        (TV, "InputHdmi2", CommandAction.TAP, 1),
    )
    # Only the TV has inputs
    registry = er.async_get(hass)
    selects = [
        e.unique_id
        for e in er.async_entries_for_config_entry(registry, init_integration.entry_id)
        if e.domain == SELECT_DOMAIN and ":device:" in e.unique_id
    ]
    assert selects == [f"{HUB_ID}:device:{TV}_input"]


@enabled
async def test_entities_follow_the_inventory(
    hass: HomeAssistant, init_integration: MockConfigEntry, fake_transport: FakeTransport
) -> None:
    """A device that loses its power or input commands loses its switch or select."""
    coordinator = init_integration.runtime_data.coordinator
    fake_transport.inventory = Inventory(
        tuple(
            replace(d, commands=("VolumeUp",)) if d.id == TV else d
            for d in fake_transport.inventory.devices
        )
    )
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    registry = er.async_get(hass)
    assert registry.async_get(TV_POWER) is None
    assert registry.async_get(TV_INPUT) is None
    assert registry.async_get(SOUNDBAR_POWER) is not None
    assert hass.states.get(TV_POWER) is None
