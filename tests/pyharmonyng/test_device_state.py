"""Device state as the Hub publishes it (Harmony-NG docs/API.md 13.5), and power sequences."""

from __future__ import annotations

from datetime import UTC, datetime

from custom_components.harmony_ng.pyharmonyng import (
    ALL_CAPABILITIES,
    CAP_DEVICE_STATE,
    CAP_DEVICE_STATE_REPORTS,
    POWER_UNKNOWN,
    Device,
    DeviceState,
    DeviceStateEvent,
    Inventory,
    PowerStep,
    Snapshot,
    parse,
)

from .conftest import load_frames, load_json


def test_capabilities() -> None:
    assert {CAP_DEVICE_STATE, CAP_DEVICE_STATE_REPORTS} <= ALL_CAPABILITIES
    status = load_json("device_state/status")
    assert {"device_state", "device_state_reports"} <= set(status["capabilities"])


def test_entry_from_get() -> None:
    """A reported device before its first report: unknown, not available, fields null."""
    (entry,) = load_json("device_state/device_state")["devices"]
    state = DeviceState.from_json(entry)
    assert state == DeviceState(
        device="1",
        source="ha",
        available=False,
        power="unknown",
        since=datetime.fromtimestamp(1796938261, UTC),
    )


def test_event() -> None:
    """The event carries the entries that changed, whole."""
    (frame,) = load_frames("device_state/ws_device_state")
    event = parse(frame)
    assert isinstance(event, DeviceStateEvent)
    assert event.removed == ()
    (state,) = event.devices
    assert (state.device, state.source, state.available, state.power) == ("1", "ha", True, "on")
    assert (state.input, state.volume, state.muted) == ("HDMI 2", 0.35, False)
    assert (state.playing, state.app, state.level, state.age) == ("playing", "Netflix", None, 0)


def test_event_with_a_removed_device() -> None:
    """A device that leaves the list comes once as `{"device", "removed": true}`."""
    event = parse(
        {
            "type": "device_state",
            "seq": 3,
            "ts": 0,
            "devices": [
                {"device": "3", "removed": True},
                {"device": "5", "source": "bt_link", "available": True, "power": "off"},
                {"source": "probe"},
                "junk",
            ],
        }
    )
    assert isinstance(event, DeviceStateEvent)
    assert event.removed == ("3",)
    assert [(s.device, s.power) for s in event.devices] == [("5", "off")]


def test_power_values_outside_the_list_are_unknown() -> None:
    """Never invented: anything but on and off reads as unknown."""
    state = DeviceState.from_json(
        {"device": "1", "power": "standby", "volume": True, "level": "0.5"}
    )
    assert (state.power, state.volume, state.level) == (POWER_UNKNOWN, None, None)


def test_snapshot_field() -> None:
    snapshot = Snapshot.from_json(load_json("device_state/snapshot"))
    assert snapshot.device_state is not None
    assert [s.device for s in snapshot.device_state] == ["1"]
    assert Snapshot.from_json(load_json("snapshot")).device_state is None
    assert Snapshot.from_json({**load_json("snapshot"), "device_state": None}).device_state == ()


def test_inventory_state_source() -> None:
    """The firmware's inventory: the TV reports through Home Assistant, the player has none."""
    inventory = Inventory.from_json(load_json("device_state/inventory"))
    tv, player = inventory.devices
    assert (tv.name, tv.state_source) == ("Living Room TV", "ha")
    assert player.state_source is None
    assert (tv.power_on_sequence, tv.power_off_sequence, tv.power_always_on) == ((), (), False)


def test_power_sequences() -> None:
    """As config_store.c loads them: IRCommand unless a type is given, delay and hold in ms."""
    device = Device.from_json(
        {
            "id": "4",
            "name": "Receiver",
            "isPowerAlwaysOn": 0,
            "powerOnSequence": [
                {"command": "PowerOn", "delay": 500},
                {"type": "Delay", "delay": 2000},
                {"type": "BTCommand", "command": "Home", "hold": 800},
                "junk",
            ],
            "powerOffSequence": [{"type": "", "command": "PowerOff", "delay": -5}],
        }
    )
    assert device.power_on_sequence == (
        PowerStep("IRCommand", "PowerOn", delay_ms=500),
        PowerStep("Delay", "", delay_ms=2000),
        PowerStep("BTCommand", "Home", hold_ms=800),
    )
    assert device.power_off_sequence == (PowerStep("IRCommand", "PowerOff"),)
    assert not device.power_always_on
    for value in (True, 1, 2.5):
        assert Device.from_json({"id": "4", "isPowerAlwaysOn": value}).power_always_on
    for value in (False, 0, "1", None):
        assert not Device.from_json({"id": "4", "isPowerAlwaysOn": value}).power_always_on


def test_steps_and_commands_keep_their_ids() -> None:
    """A step's commandId, transport and plugin (parse_steps); each command's id, in order."""
    step = PowerStep.from_json(
        {"command": "Power", "commandId": "c_1", "transport": "ir", "plugin": "p1", "delay": 9}
    )
    assert (step.command_id, step.transport, step.plugin) == ("c_1", "ir", "p1")
    assert PowerStep.from_json({"command": "Power", "commandId": ""}).command_id is None
    device = Device.from_json(
        {"id": "4", "commands": [{"name": "Power", "id": "c_1"}, {"name": "Mute"}, "junk"]}
    )
    assert device.commands == ("Power", "Mute")
    assert device.command_ids == ("c_1", None)
    # The firmware's recorded inventory has an id on every command
    recorded = Inventory.from_json(load_json("device_state/inventory"))
    assert all(len(d.command_ids) == len(d.commands) for d in recorded.devices)
    assert all(command_id for d in recorded.devices for command_id in d.command_ids)
