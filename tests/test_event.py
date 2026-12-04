"""Tests for the button event entities of remotes and of MQTT-type devices."""

from __future__ import annotations

from dataclasses import replace
from datetime import timedelta
from unittest.mock import patch

import pytest
from pytest_homeassistant.common import MockConfigEntry, async_fire_time_changed, snapshot_platform
from syrupy.assertion import SnapshotAssertion

from custom_components.harmony_ng.const import DOMAIN
from custom_components.harmony_ng.pyharmonyng import Inventory
from homeassistant.const import STATE_UNKNOWN, Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util

from .conftest import FakeTransport
from .pyharmonyng.conftest import load_frames

ENTITY = "event.harmony_ultimate_button"


@pytest.fixture(autouse=True)
def only_event() -> None:
    with patch("custom_components.harmony_ng.PLATFORMS", [Platform.EVENT]):
        yield


async def test_entity(
    hass: HomeAssistant,
    init_integration: MockConfigEntry,
    entity_registry: er.EntityRegistry,
    snapshot: SnapshotAssertion,
) -> None:
    await snapshot_platform(hass, entity_registry, snapshot, init_integration.entry_id)


async def test_press_and_release(
    hass: HomeAssistant, init_integration: MockConfigEntry, fake_transport: FakeTransport
) -> None:
    press, release = load_frames("ws_button")
    fake_transport.push(press)
    await hass.async_block_till_done()
    state = hass.states.get(ENTITY)
    assert state.attributes["event_type"] == "press"
    assert state.attributes["button"] == "VolumeUp"
    assert state.attributes["device_id"] == "70321456"
    assert state.attributes["command"] == "VolumeUp"
    assert state.attributes["source"] == "elite_rf"

    fake_transport.push(release)
    await hass.async_block_till_done()
    assert hass.states.get(ENTITY).attributes["event_type"] == "release"

    fake_transport.push({**press, "action": "hold", "seq": 99})
    other_slot = {**press, "slot": 2, "seq": 100}
    fake_transport.push(other_slot)
    await hass.async_block_till_done()
    assert hass.states.get(ENTITY).attributes["event_type"] == "release"


MQTT_DEVICE = "70321457"


def mqtt_inventory(inventory: Inventory, *mqtt_ids: str) -> Inventory:
    """Return the inventory with these devices made MQTT-type devices."""
    return Inventory(devices=tuple(replace(d, mqtt=d.id in mqtt_ids) for d in inventory.devices))


def command(device_id: str, name: str, action: str = "press", **fields: object) -> dict:
    """Return the event the Hub emits when it sends a command to an MQTT-type device."""
    return {
        "type": "button",
        "button": name,
        "action": action,
        "source": "api",
        "deviceId": device_id,
        "command": name,
        "seq": 200,
        "ts": 0,
        **fields,
    }


@pytest.fixture
async def mqtt_device(
    hass: HomeAssistant, mock_config_entry: MockConfigEntry, fake_transport: FakeTransport
) -> str:
    """Set the integration up with one MQTT-type device; return its event entity id."""
    fake_transport.inventory = mqtt_inventory(fake_transport.inventory, MQTT_DEVICE)
    mock_config_entry.add_to_hass(hass)
    await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()
    coordinator = mock_config_entry.runtime_data.coordinator
    entity_id = er.async_get(hass).async_get_entity_id(
        "event", DOMAIN, coordinator.device_event_unique_id(MQTT_DEVICE)
    )
    assert entity_id is not None
    return entity_id


async def test_command_sent_to_an_mqtt_device(
    hass: HomeAssistant, mqtt_device: str, fake_transport: FakeTransport
) -> None:
    """The device's entity fires; the remote in slot 1 does not."""
    fake_transport.push(command(MQTT_DEVICE, "PowerToggle"))
    await hass.async_block_till_done()
    state = hass.states.get(mqtt_device)
    assert state.attributes["event_type"] == "press"
    assert state.attributes["command"] == "PowerToggle"
    assert state.attributes["device_id"] == MQTT_DEVICE
    assert state.attributes["source"] == "api"
    assert hass.states.get(ENTITY).state == STATE_UNKNOWN

    fake_transport.push(command(MQTT_DEVICE, "PowerToggle", "release", seq=201))
    await hass.async_block_till_done()
    assert hass.states.get(mqtt_device).attributes["event_type"] == "release"
    assert hass.states.get(ENTITY).state == STATE_UNKNOWN


async def test_key_bound_to_an_mqtt_device(
    hass: HomeAssistant, mqtt_device: str, fake_transport: FakeTransport
) -> None:
    """The Hub sends two events: each entity sees its own once."""
    fake_transport.push(command(MQTT_DEVICE, "Mute", seq=210))
    fake_transport.push(command(MQTT_DEVICE, "Mute", seq=211, slot=1, source="remote_rf"))
    await hass.async_block_till_done()
    remote = hass.states.get(ENTITY)
    assert remote.attributes["source"] == "remote_rf"
    assert remote.attributes["command"] == "Mute"
    device = hass.states.get(mqtt_device)
    assert device.attributes["source"] == "api"
    fired_at = device.state

    # A key on the remote in slot 2 reaches neither the slot 1 remote nor the device's entity
    fake_transport.push(command(MQTT_DEVICE, "Mute", seq=212, slot=2, source="remote_rf"))
    await hass.async_block_till_done()
    assert hass.states.get(mqtt_device).state == fired_at
    assert hass.states.get(ENTITY).attributes["source"] == "remote_rf"


async def test_events_without_an_entity(
    hass: HomeAssistant, mqtt_device: str, fake_transport: FakeTransport
) -> None:
    """A Bluetooth remote key, an IR device's command and a held key fire nothing."""
    fake_transport.push(command(MQTT_DEVICE, "Mute", seq=220, source="bt_remote"))
    fake_transport.push(command("70321456", "PowerToggle", seq=221))
    fake_transport.push(command(MQTT_DEVICE, "Mute", "hold", seq=222))
    fake_transport.push({"type": "button", "button": "Menu", "action": "press", "seq": 223})
    await hass.async_block_till_done()
    assert hass.states.get(mqtt_device).state == STATE_UNKNOWN
    assert hass.states.get(ENTITY).state == STATE_UNKNOWN


async def test_one_entity_per_mqtt_device(hass: HomeAssistant, mqtt_device: str) -> None:
    """IR and Bluetooth devices get no command event entity."""
    entries = [
        entry
        for entry in er.async_get(hass).entities.values()
        if entry.domain == "event" and entry.platform == DOMAIN
    ]
    assert sorted(entry.translation_key for entry in entries) == ["button", "commands"]
    assert hass.states.get(mqtt_device).attributes["friendly_name"].endswith("Commands")


async def test_device_no_longer_mqtt(
    hass: HomeAssistant,
    mqtt_device: str,
    mock_config_entry: MockConfigEntry,
    fake_transport: FakeTransport,
) -> None:
    """The entity goes once the Hub stops sending the device's commands over MQTT."""
    fake_transport.inventory = mqtt_inventory(fake_transport.inventory)
    fake_transport.push({"type": "config_changed", "files": ["devices"], "seq": 230, "ts": 1})
    await hass.async_block_till_done()
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=5))
    await hass.async_block_till_done()
    assert er.async_get(hass).async_get(mqtt_device) is None

    # And comes back when it is one again
    fake_transport.inventory = mqtt_inventory(fake_transport.inventory, MQTT_DEVICE)
    fake_transport.push({"type": "config_changed", "files": ["devices"], "seq": 231, "ts": 2})
    await hass.async_block_till_done()
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=10))
    await hass.async_block_till_done()
    assert hass.states.get(mqtt_device) is not None
