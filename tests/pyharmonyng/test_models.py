"""Tests of the models, parsing the recorded fixtures."""

from __future__ import annotations

import pytest

from custom_components.harmony_ng.pyharmonyng import (
    POWER_OFF_ACTIVITY_ID,
    Activity,
    ActivityProgress,
    ActivityState,
    ActivityStatus,
    BtStatus,
    Device,
    HarmonyNgUnsupportedError,
    HelpResult,
    HubStatus,
    Inventory,
    IrSignal,
    MqttInfo,
    RemoteButton,
    RfSlot,
    RfStatus,
    SleepTimer,
    Snapshot,
    UpdateState,
    UpdateStatus,
)
from custom_components.harmony_ng.pyharmonyng.models import _bool, _int, _opt_int, _opt_str, _str

from .conftest import load_frames, load_json


def test_hub_status_from_fixture() -> None:
    status = HubStatus.from_json(load_json("status"))
    assert status.hub_id == "20140101120000-000001"
    assert status.hub_name == "Living Room Hub"
    assert status.version == "2.2.0"
    assert status.commit == "abc1234"
    assert status.api_version == 2
    assert status.has("events")
    assert not status.has("mqtt_v2")
    assert status.auth_enabled is False
    assert status.uptime_sec == 34821
    assert status.firmware == "4.15.600"
    assert status.mqtt == MqttInfo(connected=False, broker="", port=1883, base_topic="harmony/hub")


def test_hub_status_accepts_documented_mqtt_keys() -> None:
    data = {
        **load_json("status"),
        "mqtt": {"host": "broker", "base_topic": "x/y", "connected": True},
    }
    status = HubStatus.from_json(data)
    assert status.mqtt == MqttInfo(connected=True, broker="broker", port=1883, base_topic="x/y")


def test_hub_status_without_mqtt_and_uptime() -> None:
    data = {k: v for k, v in load_json("status").items() if k not in ("mqtt", "uptime_sec")}
    status = HubStatus.from_json(data)
    assert status.mqtt is None
    assert status.uptime_sec is None


def test_hub_status_discovery_setting() -> None:
    """Unknown from the hub object, also when the retained MQTT copy names it."""
    data = load_json("status")
    assert HubStatus.from_json(data).ha_discovery is None
    assert HubStatus.from_json({**data, "ha_discovery": False}).ha_discovery is None


def test_hub_status_rejects_old_firmware() -> None:
    data = load_json("status")
    with pytest.raises(HarmonyNgUnsupportedError, match="hub_id"):
        HubStatus.from_json({k: v for k, v in data.items() if k != "hub_id"})
    with pytest.raises(HarmonyNgUnsupportedError, match="API version 1"):
        HubStatus.from_json({**data, "api_version": 1})


def test_activity_status_codes() -> None:
    assert ActivityStatus.from_code(0) is ActivityStatus.IDLE
    assert ActivityStatus.from_code(1) is ActivityStatus.STARTING
    assert ActivityStatus.from_code(2) is ActivityStatus.RUNNING
    assert ActivityStatus.from_code(3) is ActivityStatus.STOPPING
    assert ActivityStatus.from_code(9) is ActivityStatus.IDLE


def test_activity_state_from_rest_and_event() -> None:
    rest = ActivityState.from_json(load_json("activity"))
    assert rest == ActivityState(POWER_OFF_ACTIVITY_ID, ActivityStatus.IDLE, False, False)
    assert rest.is_on is False
    event = ActivityState.from_json(load_frames("ws_activity_switch")[0])
    assert event == ActivityState("123456", ActivityStatus.STARTING, True, True)
    assert event.is_on is True
    assert ActivityState.from_json({}).activity_id == POWER_OFF_ACTIVITY_ID


def test_activity_state_queued() -> None:
    """The request waiting behind the running transition; absent on older firmware."""
    frame = load_frames("ws_activity_switch")[0]
    assert ActivityState.from_json(frame).queued is None
    assert ActivityState.from_json({**frame, "queued": None}).queued is None
    assert ActivityState.from_json({**frame, "queued": "-1"}).queued == POWER_OFF_ACTIVITY_ID
    assert ActivityState.from_json({**frame, "queued": "234567"}).queued == "234567"


def test_activity_progress() -> None:
    progress = ActivityProgress.from_json(load_frames("ws_activity_switch")[1])
    assert progress == ActivityProgress(
        "123456", ActivityStatus.STARTING, 1, 3, "LG OLED TV PowerToggle"
    )


def test_activities_and_inventory() -> None:
    activities = [Activity.from_json(item) for item in load_json("activities")["activities"]]
    assert [a.name for a in activities] == ["Watch TV", "Listen to Music"]
    assert activities[0] == Activity("123456", "Watch TV", "Custom", 1)

    inventory = Inventory.from_json(load_json("inventory"))
    assert [d.id for d in inventory.devices] == ["70321456", "70321457", "70321458"]
    tv = inventory.device("70321456")
    assert tv is not None
    assert tv.commands == ("PowerToggle", "VolumeUp", "VolumeDown", "Mute", "InputHdmi2")
    assert tv.has_command("volumeup")
    assert not tv.has_command("Play")
    assert inventory.device_by_name("soundbar") == inventory.device("70321457")
    assert inventory.device("nope") is None
    assert inventory.device_by_name("nope") is None


def test_device_keeps_named_commands_only() -> None:
    device = Device.from_json(
        {
            "id": "1",
            "name": "X",
            "commands": ["A", {"name": "B"}, {"raw": "no name"}, 7],
            "control_port": 2,
        }
    )
    assert device.commands == ("B",)
    assert device.control_port == 2
    assert [d.id for d in Inventory.from_json({"devices": [{"id": "1"}, "junk"]}).devices] == ["1"]


def test_rf_status() -> None:
    status = RfStatus.from_json(load_json("rf_status"))
    assert status.running and status.connected and status.paired
    assert status.pairing_active is False
    assert len(status.slots) == 2
    assert len(status.active_slots) == 1
    slot = status.slot(1)
    assert slot == RfSlot(
        slot=1,
        active=True,
        remote_id="20141001120000-000002",
        model="ultimate",
        model_name="Harmony Ultimate",
        skin=100,
        equad_id=16417,
        has_screen=True,
        battery_percent=87,
        charging=False,
        voltage_mv=3980,
        config_version=12,
        hub_config_version=12,
        in_sync=True,
        sw_version="2.2.0",
        last_seen_s=2,
    )
    empty = status.slot(2)
    assert empty is not None
    assert empty.active is False
    assert empty.remote_id is None
    assert empty.battery_percent is None
    assert empty.charging is None
    assert empty.in_sync is None
    assert empty.model_name is None and empty.skin is None and empty.equad_id is None
    assert slot.product_name == "Harmony Ultimate"
    assert empty.product_name is None
    assert status.slot(3) is None


@pytest.mark.parametrize(
    ("data", "expected"),
    [
        ({"model": "ultimate", "model_name": "Harmony Ultimate"}, "Harmony Ultimate"),
        ({"model": "elite"}, None),
        ({"model": "companion"}, "Harmony Companion"),
        ({"model": "smart_control"}, "Harmony Smart Control"),
        ({"model": "unknown", "model_name": ""}, None),
    ],
)
def test_rf_slot_product_name(data: dict[str, str], expected: str | None) -> None:
    """Only a reported model name or an EquadID-identified screenless model names a remote."""
    assert RfSlot.from_json({"slot": 1, "active": True, **data}).product_name == expected


def test_bt_status() -> None:
    status = BtStatus.from_json(load_json("bt_status"))
    assert status.running and status.connected
    assert status.target == "AA:BB:CC:DD:EE:FF"
    assert [(h.name, h.connected) for h in status.hosts] == [("Apple TV", True), ("Shield", False)]
    offline = BtStatus.from_json({**load_json("bt_status"), "connected": False, "target": ""})
    assert offline.target is None
    assert all(not h.connected for h in offline.hosts)


def test_remote_button() -> None:
    press = RemoteButton.from_json(load_frames("ws_button")[0])
    assert press == RemoteButton(1, "VolumeUp", "press", "70321456", "VolumeUp", "elite_rf")
    # Without a slot the event is no RF remote's key: slot 0, never slot 1
    minimal = RemoteButton.from_json({"command": "Menu"})
    assert minimal == RemoteButton(0, "Menu", "press", None, "Menu", "")


@pytest.mark.parametrize(
    ("fields", "mqtt"),
    [
        ({}, False),
        ({"type": "Television", "manufacturer": "Samsung"}, False),
        ({"mqttEnabled": True}, True),
        ({"mqttEnabled": 1}, True),
        ({"mqttEnabled": "true"}, True),
        ({"mqttEnabled": "1"}, True),
        ({"mqttEnabled": False}, False),
        ({"mqttEnabled": 0}, False),
        ({"mqttEnabled": "no"}, False),
        ({"type": "MQTT"}, True),
        ({"type": "Virtual mqtt switch"}, True),
        ({"manufacturer": "MQTT"}, True),
        ({"mqttEnabled": 0.5}, False),
        ({"mqttEnabled": 2.0}, True),
        ({"mqttTopic": "home/lamp"}, True),
        ({"mqttTopic": ""}, False),
        # Sent by their own branch first, whatever else they carry
        ({"type": "HTTP", "manufacturer": "MQTT Gateway"}, False),
        ({"type": "tcp", "mqttEnabled": True}, False),
        ({"type": "BT", "mqttTopic": "home/lamp"}, False),
        ({"type": "Bluetooth keyboard", "mqttEnabled": 1}, False),
        ({"type": "plugin:shelly", "mqttEnabled": True}, False),
        ({"plugin": "shelly", "mqttTopic": "home/lamp"}, False),
        # A combined device: its transports decide, not the other fields
        ({"type": "Combined", "transports": ["ir", "mqtt"]}, True),
        ({"type": "Combined", "transports": ["ir", "bt", 7], "mqttEnabled": True}, False),
    ],
)
def test_device_mqtt(fields: dict[str, object], mqtt: bool) -> None:
    """The firmware's own rule for a device whose commands go out as MQTT messages."""
    assert Device.from_json({"id": "1", "name": "X", **fields}).mqtt is mqtt


def test_snapshot() -> None:
    snapshot = Snapshot.from_json(load_json("snapshot"))
    assert snapshot.hub.hub_id == "20140101120000-000001"
    assert snapshot.activity_state.state is ActivityStatus.IDLE
    assert snapshot.rf_status.active_slots[0].remote_id == "20141001120000-000002"
    assert snapshot.bt_status.hosts[0].connected
    assert snapshot.config_files == {
        "devices": 1762387000,
        "activities": 1762387000,
        "settings": 1762380000,
        "remote_map": 1762387000,
    }
    assert snapshot.seq == 42
    assert snapshot.gap is False
    assert snapshot.with_gap(True).gap is True
    assert snapshot.hub.ha_discovery is None
    with_mqtt = {
        **load_json("snapshot"),
        "mqtt_status": {"type": "mqtt_status", "haDiscovery": False},
    }
    assert Snapshot.from_json(with_mqtt).hub.ha_discovery is False


def test_help_result() -> None:
    result = HelpResult.from_json(load_json("help"))
    assert result.activity_id == "123456"
    assert [(d.id, d.command) for d in result.toggle_devices] == [("70321456", "PowerToggle")]
    assert HelpResult.from_json({}).activity_id == POWER_OFF_ACTIVITY_ID


def test_helpers_tolerate_odd_values() -> None:
    assert _int({"a": "12"}, "a") == 12
    assert _int({"a": "-1"}, "a") == -1
    assert _int({"a": "x"}, "a", default=5) == 5
    assert _int({"a": True}, "a") == 1
    assert _int({"a": 2.7}, "a") == 2
    assert _opt_int({"a": None}, "a") is None
    assert _str({"a": None, "b": 3}, "a", "b") == "3"
    assert _opt_str({"a": ""}, "a") is None
    assert _bool({"a": 0}, "a", default=True) is False


def test_update_status_and_ir_signal() -> None:
    status = UpdateStatus.from_json(load_json("update_status"))
    assert status == UpdateStatus("2.2.0", "2.3.0", True, "")
    check = UpdateStatus.from_json(load_json("update_check"))
    assert check == UpdateStatus("2.2.0", None, True, "A newer release is available (v2.3.0).")
    signal = IrSignal.from_json(load_frames("ws_ir_received")[0])
    assert signal.modulation == 38000
    assert signal.timings[:2] == (9000, -4500)
    assert IrSignal.from_json({"timings": ["x", 1.5], "frequency": "36000"}) == IrSignal(
        (1,), 36000
    )


def test_update_status_v31() -> None:
    """Firmware 3.1 reports whether a release installs online and the state of an update."""
    data = load_json("update_status_v31")
    status = UpdateStatus.from_json(data)
    assert status.latest_version == "3.1.2"
    assert status.update_available is False
    assert status.ota_installable is True
    assert status.release_url == "https://github.com/iranl/harmony-ng/releases/tag/v3.1.2"
    assert status.next_major_version == "4.0.0"
    assert status.channel == "stable"
    assert status.state is UpdateState.IDLE
    assert not status.updating
    assert status.kernel_incomplete is False

    running = UpdateStatus.from_json(
        {**data, "update_state": "running", "updating": True, "update_step": "[*] Downloading"}
    )
    assert running.updating
    assert running.step == "[*] Downloading"
    restarting = UpdateStatus.from_json(
        {**data, "update_state": "restarting", "update_target": "v3.1.3"}
    )
    assert restarting.updating
    assert restarting.target == "3.1.3"
    failed = UpdateStatus.from_json(
        {**data, "update_state": "failed", "update_error": "[-] flash full"}
    )
    assert failed.state is UpdateState.FAILED
    assert failed.error == "[-] flash full"
    assert not failed.updating
    assert UpdateStatus.from_json({**data, "next_major_version": ""}).next_major_version is None
    assert UpdateStatus.from_json({**data, "ota_installable": False}).ota_installable is False


def test_update_status_before_v31() -> None:
    """No ota_installable: every release installs; no update_state: from updating."""
    status = UpdateStatus.from_json(load_json("update_status"))
    assert status.ota_installable is True
    assert status.state is UpdateState.IDLE
    assert UpdateStatus.from_json({"updating": True}).state is UpdateState.RUNNING
    assert UpdateStatus.from_json({"update_state": "later", "updating": False}).state is (
        UpdateState.IDLE
    )


def test_bt_status_documented_shape() -> None:
    """The API document's shape, devices with bdaddr and no per-host flag, still parses."""
    status = BtStatus.from_json(
        {
            "connected": True,
            "target": "AA:BB:CC:DD:EE:FF",
            "devices": [
                {"bdaddr": "AA:BB:CC:DD:EE:FF", "name": "Apple TV"},
                {"bdaddr": "11:22:33:44:55:66", "name": "Shield"},
                "junk",
            ],
        }
    )
    assert [(h.bdaddr, h.connected) for h in status.hosts] == [
        ("AA:BB:CC:DD:EE:FF", True),
        ("11:22:33:44:55:66", False),
    ]


def test_bt_status_daemon_file() -> None:
    """The Bluetooth daemon's own status file: no top-level running or connected flag."""
    status = BtStatus.from_json(load_json("bt_status_daemon"))
    assert status.running
    assert status.connected
    # The top-level target is the physical remote; the connected host is under host
    assert status.target == "11:22:33:44:55:66"
    assert [(h.name, h.connected) for h in status.hosts] == [("Apple TV", False), ("Shield", True)]
    idle = load_json("bt_status_daemon")
    idle["host"]["connected"] = False
    idle["hosts"][1]["connected"] = False
    status = BtStatus.from_json(idle)
    assert not status.connected
    assert status.target is None
    assert not any(h.connected for h in status.hosts)
    assert not BtStatus.from_json({"hosts": []}).running


def test_snapshot_sleep_timer() -> None:
    """Absent on firmware without the timer; an object, or null, on firmware with it."""
    data = load_json("snapshot")
    assert Snapshot.from_json(data).sleep_timer is None
    idle = {"active": False, "activity": None, "minutes": None, "endsAt": None, "remainingS": None}
    assert Snapshot.from_json({**data, "sleep_timer": idle}).sleep_timer == SleepTimer(
        False, None, None, None, None
    )
    assert Snapshot.from_json({**data, "sleep_timer": None}).sleep_timer == SleepTimer(
        False, None, None, None, None
    )
    running = {
        "active": True,
        "activity": "1",
        "minutes": 30,
        "endsAt": 1796031000,
        "remainingS": 1795,
    }
    timer = Snapshot.from_json({**data, "sleep_timer": running}).sleep_timer
    assert timer is not None
    assert (timer.activity_id, timer.minutes, timer.remaining_s, timer.reason) == (
        "1",
        30,
        1795,
        None,
    )
    # Stale fields of a timer that is not running are not kept
    stale = {**running, "active": False}
    assert Snapshot.from_json({**data, "sleep_timer": stale}).sleep_timer == SleepTimer(
        False, None, None, None, None
    )
