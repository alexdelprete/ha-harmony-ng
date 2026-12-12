"""Typed models of what the Hub reports.

Every model is a frozen dataclass with a `from_json` constructor. Unknown keys are
ignored and missing optional keys fall back to a default, so a reply from a newer
or older firmware never raises while being parsed. The one exception is the hub
status, which refuses a firmware older than the API this library speaks.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any, Final, Self

from .capabilities import MIN_API_VERSION
from .exceptions import HarmonyNgUnsupportedError

type JsonDict = Mapping[str, Any]

POWER_OFF_ACTIVITY_ID = "-1"
"""Activity id the Hub reports while no activity runs."""

IR_PORT_FRONT = 1
IR_PORT_JACK1 = 2
IR_PORT_JACK2 = 4
IR_PORT_ALL = 7


class ActivityStatus(StrEnum):
    """Orchestrator state, as the Hub numbers it."""

    IDLE = "idle"
    STARTING = "starting"
    RUNNING = "running"
    STOPPING = "stopping"

    @classmethod
    def from_code(cls, code: int) -> ActivityStatus:
        """Map the Hub's numeric state to the enum, idle for anything unknown."""
        try:
            return _STATUS_BY_CODE[code]
        except KeyError:
            return cls.IDLE


_STATUS_BY_CODE = {
    0: ActivityStatus.IDLE,
    1: ActivityStatus.STARTING,
    2: ActivityStatus.RUNNING,
    3: ActivityStatus.STOPPING,
}


class CommandAction(StrEnum):
    """How a device command is sent."""

    TAP = "tap"
    PRESS = "press"
    HOLD = "hold"
    RELEASE = "release"


class KeyAction(StrEnum):
    """How a Bluetooth HID key is sent."""

    TAP = "tap"
    DOWN = "down"
    UP = "up"
    RELEASE_ALL = "release_all"


def _str(data: JsonDict, *keys: str, default: str = "") -> str:
    for key in keys:
        value = data.get(key)
        if value is not None:
            return str(value)
    return default


def _opt_str(data: JsonDict, *keys: str) -> str | None:
    for key in keys:
        value = data.get(key)
        if value is not None and value != "":
            return str(value)
    return None


def _opt_version(data: JsonDict, key: str) -> str | None:
    value = _opt_str(data, key)
    return value.lstrip("vV") if value else None


def _int(data: JsonDict, *keys: str, default: int = 0) -> int:
    for key in keys:
        value = data.get(key)
        if isinstance(value, bool):
            return int(value)
        if isinstance(value, int | float):
            return int(value)
        if isinstance(value, str) and value.lstrip("-").isdigit():
            return int(value)
    return default


def _opt_int(data: JsonDict, *keys: str) -> int | None:
    for key in keys:
        if data.get(key) is not None:
            return _int(data, key)
    return None


def _opt_epoch(data: JsonDict, key: str) -> datetime | None:
    """A Unix time in seconds; None when missing, null or not positive."""
    value = _opt_int(data, key)
    return datetime.fromtimestamp(value, tz=UTC) if value and value > 0 else None


def _bool(data: JsonDict, *keys: str, default: bool = False) -> bool:
    for key in keys:
        value = data.get(key)
        if value is not None:
            return bool(value)
    return default


def _opt_bool(data: JsonDict, key: str) -> bool | None:
    value = data.get(key)
    return value if isinstance(value, bool) else None


def _opt_float(data: JsonDict, key: str) -> float | None:
    value = data.get(key)
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return float(value)


def _list(data: JsonDict, *keys: str) -> list[Any]:
    for key in keys:
        value = data.get(key)
        if isinstance(value, list):
            return value
    return []


def _dict(data: JsonDict, key: str) -> JsonDict:
    value = data.get(key)
    return value if isinstance(value, Mapping) else {}


@dataclass(frozen=True, slots=True)
class MqttInfo:
    """The Hub's MQTT client settings as `GET /api/status` reports them."""

    connected: bool
    broker: str
    port: int
    base_topic: str

    @classmethod
    def from_json(cls, data: JsonDict) -> Self:
        """Build from the `mqtt` member of the status reply."""
        return cls(
            connected=_bool(data, "connected"),
            broker=_str(data, "broker", "host"),
            port=_int(data, "port", default=1883),
            base_topic=_str(data, "baseTopic", "base_topic"),
        )


class UpdateState(StrEnum):
    """State of the last firmware update since the Hub started."""

    IDLE = "idle"
    RUNNING = "running"
    RESTARTING = "restarting"
    FAILED = "failed"


def _update_state(data: JsonDict) -> UpdateState | None:
    """Return the update state, from `updating` where only that is sent; None if neither."""
    try:
        return UpdateState(_str(data, "update_state"))
    except ValueError:
        if "updating" not in data:
            return None
        return UpdateState.RUNNING if _bool(data, "updating") else UpdateState.IDLE


@dataclass(frozen=True, slots=True)
class HubStatus:
    """Identity, version and capabilities of the Hub."""

    hub_id: str
    hub_name: str
    version: str
    commit: str
    api_version: int
    capabilities: frozenset[str]
    auth_enabled: bool
    uptime_sec: int | None
    legacy_enabled: bool
    mdns_enabled: bool
    firmware: str
    mqtt: MqttInfo | None
    boot_time: datetime | None = None
    ir_capture: bool | None = None
    ir_capture_error: str | None = None
    ha_discovery: bool | None = None
    """Whether the Hub publishes Home Assistant MQTT discovery; None while unknown.

    Set from the snapshot's `mqtt_status` and the `mqtt_status` event, never from the
    hub object itself: only the retained MQTT `<base>/hub` carries it there.
    """
    update_state: UpdateState | None = None
    """The firmware update's state, pushed with capability `update_state`; else None."""
    update_target: str | None = None
    update_error: str | None = None
    update_run: str | None = None
    """The id of the apply the update state belongs to (#328); None without a record of one."""

    @classmethod
    def from_json(cls, data: JsonDict) -> Self:
        """Build from `GET /api/status` or the `hub` member of a snapshot.

        Raises:
            HarmonyNgUnsupportedError: the reply has no `hub_id` or an `api_version`
                below the one this library speaks, which means a firmware before
                milestone 1.
        """
        hub_id = _opt_str(data, "hub_id")
        if hub_id is None:
            raise HarmonyNgUnsupportedError("the Hub reports no hub_id; a newer firmware is needed")
        api_version = _int(data, "api_version")
        if api_version < MIN_API_VERSION:
            raise HarmonyNgUnsupportedError(
                f"API version {api_version} is below the required {MIN_API_VERSION}"
            )
        mqtt = data.get("mqtt")
        return cls(
            hub_id=hub_id,
            hub_name=_str(data, "hub_name", default="Harmony Hub"),
            version=_str(data, "version"),
            commit=_str(data, "commit"),
            api_version=api_version,
            capabilities=frozenset(str(flag) for flag in _list(data, "capabilities")),
            auth_enabled=_bool(data, "auth_enabled"),
            uptime_sec=_opt_int(data, "uptime_sec"),
            legacy_enabled=_bool(data, "legacy_enabled"),
            mdns_enabled=_bool(data, "mdns_enabled"),
            firmware=_str(data, "firmware"),
            mqtt=MqttInfo.from_json(mqtt) if isinstance(mqtt, Mapping) else None,
            boot_time=_opt_epoch(data, "boot_time"),
            ir_capture=bool(data["ir_capture"]) if data.get("ir_capture") is not None else None,
            ir_capture_error=_opt_str(data, "ir_capture_error"),
            # From firmware with capability update_state (GET /api/status has it before)
            update_state=_update_state(data) if "update_state" in data else None,
            update_target=_opt_version(data, "update_target"),
            update_error=_opt_str(data, "update_error"),
            update_run=_opt_str(data, "update_run"),
        )

    def has(self, capability: str) -> bool:
        """Return whether the Hub lists the capability."""
        return capability in self.capabilities


@dataclass(frozen=True, slots=True)
class ActivityState:
    """Current activity and orchestrator state."""

    activity_id: str
    state: ActivityStatus
    busy: bool
    sending: bool
    # The request waiting behind the running transition ("-1" is power off); None when
    # there is none or the firmware does not queue requests
    queued: str | None = None

    @classmethod
    def from_json(cls, data: JsonDict) -> Self:
        """Build from `GET /api/activity`, an `activity_state` event or a snapshot."""
        return cls(
            activity_id=_str(data, "activity", "activityId", default=POWER_OFF_ACTIVITY_ID),
            state=ActivityStatus.from_code(_int(data, "state")),
            busy=_bool(data, "busy"),
            sending=_bool(data, "sending"),
            queued=_opt_str(data, "queued"),
        )

    @property
    def is_on(self) -> bool:
        """Return whether an activity is selected, starting or running."""
        return self.activity_id != POWER_OFF_ACTIVITY_ID


@dataclass(frozen=True, slots=True)
class ActivityProgress:
    """One step of an activity start or stop sequence."""

    activity_id: str
    state: ActivityStatus
    step: int
    total: int
    description: str

    @classmethod
    def from_json(cls, data: JsonDict) -> Self:
        """Build from an `activity_progress` event."""
        return cls(
            activity_id=_str(data, "activity", "activityId", default=POWER_OFF_ACTIVITY_ID),
            state=ActivityStatus.from_code(_int(data, "stateCode")),
            step=_int(data, "step", "currentStep"),
            total=_int(data, "total", "totalSteps"),
            description=_str(data, "desc", "stepDesc"),
        )


@dataclass(frozen=True, slots=True)
class Activity:
    """A configured activity."""

    id: str
    name: str
    type: str
    order: int

    @classmethod
    def from_json(cls, data: JsonDict) -> Self:
        """Build from one item of `GET /api/activities`."""
        return cls(
            id=_str(data, "id"),
            name=_str(data, "name", "label"),
            type=_str(data, "type"),
            order=_int(data, "order"),
        )


def _is_mqtt_device(data: JsonDict) -> bool:
    """Return whether the Hub sends this device's commands over MQTT, as `hw_action.c` decides.

    A combined device: `mqtt` among its transports (each command names its own). Otherwise a
    plugin, HTTP, HTTPS, TCP or Bluetooth device goes through its own branch first, whatever
    else it carries. Any other device is MQTT-type with `mqttEnabled` set (true, a number
    whose integer part is positive, "1" or "true"), "mqtt" in its type or manufacturer, or a
    non-empty `mqttTopic`.
    """
    device_type = _str(data, "type").casefold()
    if device_type == "combined":
        return any(
            isinstance(transport, str) and transport.casefold() == "mqtt"
            for transport in _list(data, "transports")
        )
    if (
        _str(data, "plugin")
        or device_type.startswith("plugin:")
        or device_type in ("http", "https", "tcp", "bt")
        or "bluetooth" in device_type
    ):
        return False
    enabled = data.get("mqttEnabled")
    if enabled is True or (
        isinstance(enabled, int | float) and not isinstance(enabled, bool) and int(enabled) > 0
    ):
        return True
    if isinstance(enabled, str) and (enabled == "1" or enabled.casefold() == "true"):
        return True
    if "mqtt" in device_type or "mqtt" in _str(data, "manufacturer").casefold():
        return True
    return bool(_str(data, "mqttTopic"))


@dataclass(frozen=True, slots=True)
class PowerStep:
    """One step of a device's `powerOnSequence` or `powerOffSequence`.

    As `config_store.c` loads it: the type is `IRCommand` unless given (any command of the
    device, whatever its transport), `Delay` or `BTCommand`; `delay` and `hold` are
    milliseconds. The step names one of the device's own commands, by name and, when the
    configuration has them, by `commandId`, `transport` and `plugin`, which pick one command
    among several of that name (`parse_steps`).
    """

    type: str
    command: str
    delay_ms: int = 0
    hold_ms: int = 0
    command_id: str | None = None
    transport: str | None = None
    plugin: str | None = None

    @classmethod
    def from_json(cls, data: JsonDict) -> Self:
        """Build from one item of a power sequence."""
        return cls(
            type=_str(data, "type", default="IRCommand") or "IRCommand",
            command=_str(data, "command"),
            delay_ms=max(0, _int(data, "delay")),
            hold_ms=max(0, _int(data, "hold")),
            command_id=_str(data, "commandId") or None,
            transport=_str(data, "transport") or None,
            plugin=_str(data, "plugin") or None,
        )


def _power_always_on(data: JsonDict) -> bool:
    """Return `isPowerAlwaysOn` as `config_store.c` reads it: true, or a number above 0."""
    value = data.get("isPowerAlwaysOn")
    if value is True:
        return True
    return isinstance(value, int | float) and not isinstance(value, bool) and int(value) > 0


def _power_steps(data: JsonDict, key: str) -> tuple[PowerStep, ...]:
    return tuple(
        PowerStep.from_json(item) for item in _list(data, key) if isinstance(item, Mapping)
    )


@dataclass(frozen=True, slots=True)
class Device:
    """A configured device with the names of its commands."""

    id: str
    name: str
    type: str
    manufacturer: str
    model: str
    control_port: int
    commands: tuple[str, ...]
    mqtt: bool = False
    """An MQTT-type device: the Hub sends its commands as MQTT messages and reports each one
    as a `button` event without a slot."""
    ha_key: str | None = None
    """The catalog key of a `HomeAssistant` device (API.md 12.3), None for other devices."""
    state_source: str | None = None
    """How the Hub knows the device's state (API.md 13.1); None means `assumed`."""
    power_always_on: bool = False
    """`isPowerAlwaysOn`: the activity engine never powers the device on or off."""
    power_on_sequence: tuple[PowerStep, ...] = ()
    power_off_sequence: tuple[PowerStep, ...] = ()
    command_ids: tuple[str | None, ...] = ()
    """The `id` of each command, in the order of `commands`; None where it has none."""

    @classmethod
    def from_json(cls, data: JsonDict) -> Self:
        """Build from one item of `GET /api/inventory`.

        The inventory lists commands as objects with the raw code; the name and the id are
        kept.
        """
        items = [
            (name, _opt_str(item, "id"))
            for item in _list(data, "commands")
            if isinstance(item, Mapping) and (name := _opt_str(item, "name")) is not None
        ]
        names = tuple(name for name, _ in items)
        return cls(
            id=_str(data, "id"),
            name=_str(data, "name", "label"),
            type=_str(data, "type"),
            manufacturer=_str(data, "manufacturer"),
            model=_str(data, "model"),
            control_port=_int(data, "controlPort", "control_port"),
            commands=names,
            mqtt=_is_mqtt_device(data),
            ha_key=_opt_str(_dict(data, "ha"), "key"),
            state_source=_opt_str(data, "stateSource"),
            power_always_on=_power_always_on(data),
            power_on_sequence=_power_steps(data, "powerOnSequence"),
            power_off_sequence=_power_steps(data, "powerOffSequence"),
            command_ids=tuple(command_id for _, command_id in items),
        )

    def has_command(self, command: str) -> bool:
        """Return whether the device knows the command, case-insensitively."""
        wanted = command.casefold()
        return any(name.casefold() == wanted for name in self.commands)


@dataclass(frozen=True, slots=True)
class Inventory:
    """Every configured device."""

    devices: tuple[Device, ...]

    @classmethod
    def from_json(cls, data: JsonDict) -> Self:
        """Build from `GET /api/inventory`."""
        return cls(
            devices=tuple(
                Device.from_json(item)
                for item in _list(data, "devices")
                if isinstance(item, Mapping)
            ),
        )

    def device(self, device_id: str) -> Device | None:
        """Return the device with that id, or None."""
        return next((device for device in self.devices if device.id == device_id), None)

    def device_by_name(self, name: str) -> Device | None:
        """Return the device with that name, case-insensitively, or None."""
        wanted = name.casefold()
        return next((device for device in self.devices if device.name.casefold() == wanted), None)


# Screenless remotes run stock firmware; the Hub identifies them by EquadID, reliably.
SCREENLESS_PRODUCT_NAMES: dict[str, str] = {
    "companion": "Harmony Companion",
    "smart_control": "Harmony Smart Control",
}


@dataclass(frozen=True, slots=True)
class RfSlot:
    """One RF remote slot of the Hub."""

    slot: int
    active: bool
    remote_id: str | None
    model: str
    model_name: str | None
    skin: int | None
    equad_id: int | None
    has_screen: bool
    battery_percent: int | None
    charging: bool | None
    voltage_mv: int | None
    config_version: int | None
    hub_config_version: int | None
    in_sync: bool | None
    sw_version: str | None
    last_seen_s: int | None
    battery_reported_at: datetime | None = None
    battery_restored: bool = False

    @classmethod
    def from_json(cls, data: JsonDict) -> Self:
        """Build from one item of `slots` in the RF status."""
        battery = _dict(data, "battery")
        link = _dict(data, "link")
        # The Hub reports 0 % at 0 mV until the remote has sent a battery report:
        # no reading yet, not an empty battery. Newer firmware says so with a null
        # reported_at.
        never_reported = "reported_at" in battery and battery["reported_at"] is None
        if never_reported or (
            not _opt_int(battery, "percent") and not _opt_int(battery, "voltage_mv")
        ):
            battery = {}
        return cls(
            slot=_int(data, "slot"),
            active=_bool(data, "active"),
            remote_id=_opt_str(data, "remote_id"),
            model=_str(data, "model"),
            model_name=_opt_str(data, "model_name"),
            skin=_opt_int(data, "skin"),
            equad_id=_opt_int(data, "equad_id"),
            has_screen=_bool(data, "has_screen"),
            battery_percent=_opt_int(battery, "percent"),
            charging=bool(battery["charging"]) if battery.get("charging") is not None else None,
            voltage_mv=_opt_int(battery, "voltage_mv"),
            config_version=_opt_int(data, "config_version"),
            hub_config_version=_opt_int(data, "hub_config_version"),
            in_sync=bool(data["in_sync"]) if data.get("in_sync") is not None else None,
            sw_version=_opt_str(data, "sw_version", "version", "firmware"),
            last_seen_s=_opt_int(link, "last_seen_s"),
            battery_reported_at=_opt_epoch(battery, "reported_at"),
            battery_restored=_bool(battery, "restored"),
        )

    @property
    def product_name(self) -> str | None:
        """Return the remote's product name when the Hub knows it for certain.

        Firmware that reads the remote's skin id reports `model_name`. Older
        firmware reports `elite` for every touchscreen remote, a guess that also
        covers the Ultimate family, so only the screenless models it identifies by
        EquadID are named without `model_name`.
        """
        return self.model_name or SCREENLESS_PRODUCT_NAMES.get(self.model)


@dataclass(frozen=True, slots=True)
class RfStatus:
    """State of the RF subsystem and its paired remotes."""

    running: bool
    connected: bool
    pairing_active: bool
    paired: bool
    slots: tuple[RfSlot, ...]

    @classmethod
    def from_json(cls, data: JsonDict) -> Self:
        """Build from `GET /api/rf/status`, an `rf_status` event or a snapshot."""
        return cls(
            running=_bool(data, "running"),
            connected=_bool(data, "connected"),
            pairing_active=_bool(data, "pairing_active"),
            paired=_bool(data, "paired"),
            slots=tuple(
                RfSlot.from_json(item) for item in _list(data, "slots") if isinstance(item, Mapping)
            ),
        )

    @property
    def active_slots(self) -> tuple[RfSlot, ...]:
        """Return the slots with a paired remote."""
        return tuple(slot for slot in self.slots if slot.active)

    def slot(self, number: int) -> RfSlot | None:
        """Return the slot with that number, or None."""
        return next((slot for slot in self.slots if slot.slot == number), None)


@dataclass(frozen=True, slots=True)
class BtHost:
    """A paired Bluetooth host."""

    bdaddr: str
    name: str
    connected: bool


@dataclass(frozen=True, slots=True)
class BtStatus:
    """State of the Bluetooth stack and its paired hosts."""

    running: bool
    connected: bool
    target: str | None
    hosts: tuple[BtHost, ...]

    @classmethod
    def from_json(cls, data: JsonDict) -> Self:
        """Build from `GET /api/bt-status`, a `bt_status` event or a snapshot.

        The Bluetooth daemon writes its status file with a `pid`, the active host
        under `host` and every host under `hosts`, each with `addr` and a
        `connected` flag of its own; its top-level `target` is the physical
        remote's address. It writes no top-level `running` or `connected`. The
        shape the API document describes has those two, `target` as the host and
        hosts without a flag, where a host counts as connected when the stack
        reports a connection and the host is the target.
        """
        active = data.get("host")
        active_host: Mapping[str, Any] = active if isinstance(active, Mapping) else {}
        items = [item for item in _list(data, "hosts", "devices") if isinstance(item, Mapping)]
        if "connected" in data:
            connected = _bool(data, "connected")
        elif "connected" in active_host:
            connected = _bool(active_host, "connected")
        else:
            connected = any(_bool(item, "connected") for item in items)
        if active_host:
            target = _opt_str(active_host, "addr") if connected else None
        else:
            target = _opt_str(data, "target")
        target_key = target.casefold() if target else None
        hosts: list[BtHost] = []
        for item in items:
            address = _str(item, "addr", "bdaddr")
            # A top-level flag, where there is one, still overrides the host's own
            host_connected = connected and (
                _bool(item, "connected")
                if item.get("connected") is not None
                else address.casefold() == target_key
            )
            hosts.append(BtHost(bdaddr=address, name=_str(item, "name"), connected=host_connected))
        running = _bool(data, "running") if "running" in data else _int(data, "pid") > 0
        return cls(running=running, connected=connected, target=target, hosts=tuple(hosts))


@dataclass(frozen=True, slots=True)
class RemoteButton:
    """A `button` event: a key on an RF remote, or a command the Hub sent to an MQTT-type device.

    `slot` is the RF remote's slot, 0 when the event names none.
    """

    slot: int
    button: str
    action: str
    device_id: str | None
    command: str | None
    source: str

    @classmethod
    def from_json(cls, data: JsonDict) -> Self:
        """Build from a `button` event."""
        return cls(
            # No slot: not a key of an RF remote (a command sent to an MQTT-type device, a
            # Bluetooth remote key); 0, never another remote's slot
            slot=_int(data, "slot"),
            button=_str(data, "button", "command"),
            action=_str(data, "action", default="press"),
            device_id=_opt_str(data, "deviceId", "device_id"),
            command=_opt_str(data, "command"),
            source=_str(data, "source"),
        )


@dataclass(frozen=True, slots=True)
class SleepTimer:
    """The activity sleep timer: the Hub powers off the running activity when it runs out.

    From `GET /api/sleep-timer`, the snapshot's `sleep_timer` and the `sleep_timer` event.
    One timer per Hub, in its RAM only.
    """

    active: bool
    activity_id: str | None
    minutes: int | None
    ends_at: datetime | None
    """`endsAt`, by the Hub's clock."""
    remaining_s: int | None
    reason: str | None = None
    """Why it changed (events only): started, cancelled, activity_changed, warning, expired."""

    @classmethod
    def from_json(cls, data: JsonDict) -> Self:
        """Build from the timer's state object."""
        active = _bool(data, "active")
        return cls(
            active=active,
            activity_id=_opt_str(data, "activity") if active else None,
            minutes=_opt_int(data, "minutes") if active else None,
            ends_at=_opt_epoch(data, "endsAt") if active else None,
            remaining_s=_opt_int(data, "remainingS") if active else None,
            reason=_opt_str(data, "reason"),
        )


@dataclass(frozen=True, slots=True)
class HaBridgeStatus:
    """The Home Assistant bridge as the Hub sees it (API.md 12.6)."""

    connected: bool
    instance: str | None
    name: str | None
    since: datetime | None
    devices: int
    not_exported: int

    @classmethod
    def from_json(cls, data: JsonDict) -> Self:
        """Build from `GET /api/ha-bridge`, the snapshot's `ha_bridge` or its event."""
        return cls(
            connected=_bool(data, "connected"),
            instance=_opt_str(data, "instance"),
            name=_opt_str(data, "name"),
            since=_opt_epoch(data, "since"),
            devices=_int(data, "devices"),
            not_exported=_int(data, "notExported"),
        )


@dataclass(frozen=True, slots=True)
class AuthInfo:
    """Who the Hub takes the caller for (`GET /api/auth/me`)."""

    auth_enabled: bool
    authenticated: bool
    username: str | None
    role: str | None

    @classmethod
    def from_json(cls, data: JsonDict) -> Self:
        """Build from the reply of `GET /api/auth/me`."""
        return cls(
            auth_enabled=_bool(data, "auth_enabled"),
            authenticated=_bool(data, "authenticated"),
            username=_opt_str(data, "username"),
            role=_opt_str(data, "role"),
        )

    @property
    def admin(self) -> bool:
        """Return whether the caller has the admin role."""
        return self.role == "admin"


POWER_ON: Final = "on"
POWER_OFF: Final = "off"
POWER_UNKNOWN: Final = "unknown"


@dataclass(frozen=True, slots=True)
class DeviceState:
    """The state the Hub keeps for a device with a state source (API.md 13.5).

    `power` is `on`, `off` or `unknown`; every other field is None while not known.
    The display fields (`volume` to `level`) exist for the `ha` and `plugin` sources only.
    """

    device: str
    source: str
    available: bool
    power: str
    input: str | None = None
    volume: float | None = None
    muted: bool | None = None
    playing: str | None = None
    app: str | None = None
    level: float | None = None
    since: datetime | None = None
    age: int | None = None

    @classmethod
    def from_json(cls, data: JsonDict) -> Self:
        """Build from one entry of `GET /api/device-state`, the event or the snapshot."""
        power = _str(data, "power")
        return cls(
            device=_str(data, "device"),
            source=_str(data, "source"),
            available=_bool(data, "available"),
            power=power if power in (POWER_ON, POWER_OFF) else POWER_UNKNOWN,
            input=_opt_str(data, "input"),
            volume=_opt_float(data, "volume"),
            muted=_opt_bool(data, "muted"),
            playing=_opt_str(data, "playing"),
            app=_opt_str(data, "app"),
            level=_opt_float(data, "level"),
            since=_opt_epoch(data, "since"),
            age=_opt_int(data, "age"),
        )


def device_states(data: Any) -> tuple[DeviceState, ...]:
    """Return the entries of a device state list, those without a device id left out."""
    if not isinstance(data, list):
        return ()
    return tuple(
        DeviceState.from_json(item)
        for item in data
        if isinstance(item, Mapping) and _str(item, "device") and not item.get("removed")
    )


@dataclass(frozen=True, slots=True)
class Snapshot:
    """Everything the Hub knows, sent after a WebSocket connect."""

    hub: HubStatus
    activity_state: ActivityState
    bt_status: BtStatus
    rf_status: RfStatus
    config_files: Mapping[str, int]
    seq: int
    gap: bool = False
    """True when events were missed since the previous connection."""
    sleep_timer: SleepTimer | None = None
    """The sleep timer's state; None on firmware without the timer (no `sleep_timer` key)."""
    ha_bridge: HaBridgeStatus | None = None
    """The Home Assistant bridge status; None on firmware without the bridge."""
    device_state: tuple[DeviceState, ...] | None = None
    """Every device with a state source (API.md 13.5); None on firmware without it."""

    @classmethod
    def from_json(cls, data: JsonDict) -> Self:
        """Build from a `snapshot` frame."""
        files = _dict(_dict(data, "config"), "files")
        hub = HubStatus.from_json(_dict(data, "hub"))
        # Over WebSocket the discovery setting comes with the MQTT client status
        ha_discovery = _opt_bool(_dict(data, "mqtt_status"), "haDiscovery")
        if ha_discovery is not None:
            hub = replace(hub, ha_discovery=ha_discovery)
        return cls(
            hub=hub,
            activity_state=ActivityState.from_json(_dict(data, "activity_state")),
            bt_status=BtStatus.from_json(_dict(data, "bt_status")),
            rf_status=RfStatus.from_json(_dict(data, "rf_status")),
            config_files={str(key): _int(files, key) for key in files},
            seq=_int(data, "seq"),
            # The key is there (null while the Hub cannot report it) on firmware with the timer
            sleep_timer=(
                SleepTimer.from_json(_dict(data, "sleep_timer")) if "sleep_timer" in data else None
            ),
            ha_bridge=(
                HaBridgeStatus.from_json(_dict(data, "ha_bridge")) if "ha_bridge" in data else None
            ),
            device_state=(device_states(data["device_state"]) if "device_state" in data else None),
        )

    def with_gap(self, gap: bool) -> Snapshot:
        """Return a copy with the gap flag set."""
        return replace(self, gap=gap)


@dataclass(frozen=True, slots=True)
class HelpDevice:
    """A device whose power is a toggle, listed by the Help feature."""

    id: str
    name: str
    command: str


@dataclass(frozen=True, slots=True)
class HelpResult:
    """What the Help feature re-sent and which devices it asks about."""

    activity_id: str
    toggle_devices: tuple[HelpDevice, ...]

    @classmethod
    def from_json(cls, data: JsonDict) -> Self:
        """Build from the reply of `POST /api/activity/help`."""
        return cls(
            activity_id=_str(data, "activity", default=POWER_OFF_ACTIVITY_ID),
            toggle_devices=tuple(
                HelpDevice(
                    id=_str(item, "id"), name=_str(item, "name"), command=_str(item, "command")
                )
                for item in _list(data, "toggleDevices")
                if isinstance(item, Mapping)
            ),
        )


@dataclass(frozen=True, slots=True)
class UpdateStatus:
    """Firmware versions and update state as the Hub's update endpoints report them.

    `update_available` is the Hub's own answer, also for installing the same version
    again (a repair) or a lower one; nobody else compares versions. A release with
    `ota_installable` false is shown but installs with the release bundle only.
    """

    current_version: str
    latest_version: str | None
    update_available: bool
    message: str
    ota_installable: bool = True
    release_url: str | None = None
    next_major_version: str | None = None
    channel: str | None = None
    state: UpdateState = UpdateState.IDLE
    step: str | None = None
    target: str | None = None
    error: str | None = None
    kernel_incomplete: bool = False
    run: str | None = None
    """The id of the apply the state belongs to (`update_run`); None without a record of one."""

    @property
    def updating(self) -> bool:
        """Return whether an update runs or the Hub services restart after it."""
        return self.state in (UpdateState.RUNNING, UpdateState.RESTARTING)

    @classmethod
    def from_json(cls, data: JsonDict) -> Self:
        """Build from `GET /api/update-status` or the reply of `/api/update-check`.

        Firmware before 3.1 has no `ota_installable` (every release installs) and
        no `update_state` (only `updating`).
        """
        latest = _opt_str(data, "remote_version", "latest_version")
        next_major = _opt_str(data, "next_major_version")
        state = _update_state(data) or UpdateState.IDLE
        return cls(
            current_version=_str(data, "current_version", "version").lstrip("vV"),
            latest_version=latest.lstrip("vV") if latest else None,
            update_available=_bool(data, "update_available", "has_update"),
            message=_str(data, "message"),
            ota_installable=_bool(data, "ota_installable", default=True),
            release_url=_opt_str(data, "release_url"),
            next_major_version=next_major.lstrip("vV") if next_major else None,
            channel=_opt_str(data, "channel"),
            state=state,
            step=_opt_str(data, "update_step"),
            target=_opt_version(data, "update_target"),
            error=_opt_str(data, "update_error"),
            kernel_incomplete=_bool(data, "kernel_incomplete"),
            run=_opt_str(data, "update_run"),
        )


@dataclass(frozen=True, slots=True)
class IrSignal:
    """An infrared signal the Hub captured: signed timings and the carrier."""

    timings: tuple[int, ...]
    modulation: int | None

    @classmethod
    def from_json(cls, data: JsonDict) -> Self:
        """Build from an `ir_received` event."""
        timings = tuple(int(v) for v in _list(data, "timings") if isinstance(v, int | float))
        return cls(timings=timings, modulation=_opt_int(data, "modulation", "frequency"))
