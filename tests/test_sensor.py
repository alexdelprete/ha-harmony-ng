"""Tests for the sensors."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from unittest.mock import patch

from freezegun.api import FrozenDateTimeFactory
import pytest
from pytest_homeassistant.common import MockConfigEntry, snapshot_platform
from syrupy.assertion import SnapshotAssertion

from custom_components.harmony_ng.pyharmonyng import Snapshot
from custom_components.harmony_ng.sensor import _sleep_timer_attributes
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er

from .conftest import FakeTransport
from .pyharmonyng.conftest import load_frames, load_json


@pytest.fixture(autouse=True)
def only_sensor() -> None:
    with patch("custom_components.harmony_ng.PLATFORMS", [Platform.SENSOR]):
        yield


@pytest.mark.freeze_time("2026-11-06T12:00:00+00:00")
@pytest.mark.usefixtures("entity_registry_enabled_by_default")
async def test_entities(
    hass: HomeAssistant,
    init_integration: MockConfigEntry,
    entity_registry: er.EntityRegistry,
    snapshot: SnapshotAssertion,
) -> None:
    await snapshot_platform(hass, entity_registry, snapshot, init_integration.entry_id)


async def test_uptime_and_firmware(
    hass: HomeAssistant, mock_config_entry: MockConfigEntry, fake_transport: FakeTransport
) -> None:
    data = load_json("snapshot")
    data["hub"]["version"] = ""
    del data["hub"]["uptime_sec"]
    fake_transport.snapshot = Snapshot.from_json(data)
    mock_config_entry.add_to_hass(hass)
    await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()
    assert hass.states.get("sensor.living_room_hub_firmware").state == "unknown"
    registry = er.async_get(hass)
    registry.async_update_entity("sensor.living_room_hub_last_boot", disabled_by=None)
    await hass.config_entries.async_reload(mock_config_entry.entry_id)
    await hass.async_block_till_done()
    assert hass.states.get("sensor.living_room_hub_last_boot").state == "unknown"


async def test_second_remote_appears(
    hass: HomeAssistant, init_integration: MockConfigEntry, fake_transport: FakeTransport
) -> None:
    assert hass.states.get("sensor.harmony_elite_battery") is None
    frame = load_frames("ws_rf_status")[0]
    frame["slots"][1] = {
        "slot": 2,
        "active": True,
        "remote_id": "20141001120000-000003",
        "model": "elite",
        "model_name": "Harmony Elite",
        "skin": 111,
        "equad_id": 16417,
        "battery": {"percent": 55, "charging": True, "voltage_mv": 3700},
        "in_sync": False,
    }
    fake_transport.push(frame)
    await hass.async_block_till_done()
    assert hass.states.get("sensor.harmony_elite_battery").state == "55"


async def test_battery_before_first_report(
    hass: HomeAssistant, init_integration: MockConfigEntry, fake_transport: FakeTransport
) -> None:
    """The Hub's 0 % at 0 mV before a remote reports is shown as unknown, not as empty."""
    frame = load_frames("ws_rf_status")[0]
    frame["slots"][0]["battery"] = {"percent": 0, "charging": False, "voltage_mv": 0}
    fake_transport.push(frame)
    await hass.async_block_till_done()
    assert hass.states.get("sensor.harmony_ultimate_battery").state == "unknown"


@pytest.mark.usefixtures("entity_registry_enabled_by_default")
async def test_last_boot_does_not_creep(
    hass: HomeAssistant,
    init_integration: MockConfigEntry,
    fake_transport: FakeTransport,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Computed once per snapshot from the uptime; later events do not move it."""
    before = hass.states.get("sensor.living_room_hub_last_boot").state
    freezer.tick(timedelta(minutes=10))
    fake_transport.push(load_frames("ws_rf_status")[0])
    await hass.async_block_till_done()
    assert hass.states.get("sensor.living_room_hub_last_boot").state == before


@pytest.mark.usefixtures("entity_registry_enabled_by_default")
async def test_last_boot_from_boot_time(
    hass: HomeAssistant, mock_config_entry: MockConfigEntry, fake_transport: FakeTransport
) -> None:
    data = load_json("snapshot")
    data["hub"]["boot_time"] = 1793936234
    fake_transport.snapshot = Snapshot.from_json(data)
    mock_config_entry.add_to_hass(hass)
    await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()
    assert hass.states.get("sensor.living_room_hub_last_boot").state == datetime.fromtimestamp(
        1793936234, tz=UTC
    ).isoformat(timespec="seconds")


async def test_battery_report_time(
    hass: HomeAssistant, init_integration: MockConfigEntry, fake_transport: FakeTransport
) -> None:
    entity = "sensor.harmony_ultimate_last_battery_report"
    assert hass.states.get(entity).state == "unknown"
    frame = load_frames("ws_rf_status")[0]
    frame["slots"][0]["battery"]["reported_at"] = 1794000000
    fake_transport.push(frame)
    await hass.async_block_till_done()
    assert hass.states.get(entity).state == "2026-11-06T21:20:00+00:00"
    # Never reported: the Hub's placeholder is unknown, whatever its numbers say
    frame["slots"][0]["battery"] = {"percent": 0, "voltage_mv": 0, "reported_at": None}
    fake_transport.push(frame)
    await hass.async_block_till_done()
    assert hass.states.get("sensor.harmony_ultimate_battery").state == "unknown"
    assert hass.states.get(entity).state == "unknown"


SLEEP_TIMER = "sensor.living_room_hub_sleep_timer"
IDLE_TIMER = {
    "active": False,
    "activity": None,
    "minutes": None,
    "endsAt": None,
    "remainingS": None,
}


def sleep_timer(seq: int, reason: str, remaining_s: int | None = None, **fields: object) -> dict:
    """Return a sleep_timer event: running with remaining_s left, else not running."""
    running = remaining_s is not None
    return {
        "type": "sleep_timer",
        "seq": seq,
        "ts": 0,
        "active": running,
        "activity": "123456" if running else None,
        "minutes": 30 if running else None,
        # The Hub's clock is wrong on purpose: the end comes from remainingS
        "endsAt": 1 if running else None,
        "remainingS": remaining_s,
        "reason": reason,
        **fields,
    }


@pytest.mark.freeze_time("2026-12-04T21:00:00+00:00")
async def test_sleep_timer(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    fake_transport: FakeTransport,
    freezer: FrozenDateTimeFactory,
) -> None:
    """When the Hub powers the activity off; unknown while no timer runs."""
    data = load_json("snapshot")
    data["sleep_timer"] = IDLE_TIMER
    fake_transport.snapshot = Snapshot.from_json(data)
    mock_config_entry.add_to_hass(hass)
    await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()
    state = hass.states.get(SLEEP_TIMER)
    assert state.state == "unknown"
    assert state.attributes["activity"] is None

    fake_transport.push(sleep_timer(70, "started", 1800))
    await hass.async_block_till_done()
    state = hass.states.get(SLEEP_TIMER)
    assert state.state == "2026-12-04T21:30:00+00:00"
    assert state.attributes["activity"] == "Watch TV"
    assert state.attributes["activity_id"] == "123456"
    assert state.attributes["minutes"] == 30
    assert state.attributes["reason"] == "started"

    freezer.tick(timedelta(minutes=29))
    fake_transport.push(sleep_timer(71, "warning", 60))
    await hass.async_block_till_done()
    state = hass.states.get(SLEEP_TIMER)
    assert state.state == "2026-12-04T21:30:00+00:00"
    assert state.attributes["reason"] == "warning"

    freezer.tick(timedelta(minutes=1))
    fake_transport.push(sleep_timer(72, "expired"))
    await hass.async_block_till_done()
    state = hass.states.get(SLEEP_TIMER)
    assert state.state == "unknown"
    assert state.attributes["reason"] == "expired"
    assert state.attributes["minutes"] is None


@pytest.mark.freeze_time("2026-12-04T21:00:00+00:00")
async def test_sleep_timer_running_at_connect(
    hass: HomeAssistant, mock_config_entry: MockConfigEntry, fake_transport: FakeTransport
) -> None:
    """A timer set before Home Assistant connected comes with the snapshot."""
    data = load_json("snapshot")
    data["sleep_timer"] = {
        "active": True,
        "activity": "999",
        "minutes": 60,
        "endsAt": 1,
        "remainingS": 600,
    }
    fake_transport.snapshot = Snapshot.from_json(data)
    mock_config_entry.add_to_hass(hass)
    await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()
    state = hass.states.get(SLEEP_TIMER)
    assert state.state == "2026-12-04T21:10:00+00:00"
    # An activity the Hub no longer lists: its id, no name
    assert state.attributes["activity"] is None
    assert state.attributes["activity_id"] == "999"
    assert state.attributes["reason"] is None


async def test_sleep_timer_without_remaining_time(
    hass: HomeAssistant, mock_config_entry: MockConfigEntry, fake_transport: FakeTransport
) -> None:
    """Without remainingS the Hub's own end time counts."""
    data = load_json("snapshot")
    data["sleep_timer"] = {
        "active": True,
        "activity": "123456",
        "minutes": 30,
        "endsAt": 1796031000,
    }
    fake_transport.snapshot = Snapshot.from_json(data)
    mock_config_entry.add_to_hass(hass)
    await hass.config_entries.async_setup(mock_config_entry.entry_id)
    await hass.async_block_till_done()
    state = hass.states.get(SLEEP_TIMER)
    assert state.state == datetime.fromtimestamp(1796031000, UTC).isoformat()


async def test_sleep_timer_unsupported(
    hass: HomeAssistant, init_integration: MockConfigEntry
) -> None:
    """Firmware without the timer: the sensor is there, unavailable, with no attributes."""
    state = hass.states.get(SLEEP_TIMER)
    assert state.state == "unavailable"
    assert "reason" not in state.attributes
    assert _sleep_timer_attributes(init_integration.runtime_data.coordinator.data) == {}
