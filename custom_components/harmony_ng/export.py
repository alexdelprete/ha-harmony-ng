"""The catalog of the Home Assistant bridge: exported entities as Hub devices.

Harmony-NG docs/API.md section 12.2. One Hub device per exported entity, and one per
area for the entities with a single "run" action and no state (scenes, scripts,
buttons). The catalog is built from the entity registry, never from live states: at
startup a state may be missing or unavailable, and a catalog that shrank then would
make the Hub drop commands that key maps and activities name. What an entity offers
(its features, brightness, sources) is kept per entity in a profile, taken only while
the entity is available, and reused while it is not.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
import hashlib
import re
from typing import Any, Final, Self

from homeassistant.components.cover import CoverEntityFeature
from homeassistant.components.fan import FanEntityFeature
from homeassistant.components.light import brightness_supported
from homeassistant.components.media_player import MediaPlayerEntityFeature
from homeassistant.const import STATE_OFF, STATE_STANDBY, STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import HomeAssistant, State
from homeassistant.helpers import area_registry as ar, device_registry as dr, entity_registry as er

from .const import DOMAIN
from .pyharmonyng import MAX_ADMIN_FRAME, encode_frame

# Domains the options flow offers. The grouped ones become one Hub device per area.
EXPORT_DOMAINS: Final = (
    "button",
    "cover",
    "fan",
    "input_boolean",
    "light",
    "media_player",
    "scene",
    "script",
    "switch",
)
GROUPED_DOMAINS: Final = frozenset({"button", "scene", "script"})
GROUPED_GROUP: Final = "scene"

# Limits of 12.2
MAX_DEVICES: Final = 64
MAX_COMMANDS: Final = 24
MAX_OPTIONS: Final = 16
MAX_TEXT: Final = 63
MAX_OPTION: Final = 31
MAX_GROUP: Final = 32
MAX_KEY: Final = 64
MAX_FRAME: Final = MAX_ADMIN_FRAME
# The catalog's size is measured with the largest message id the listener will use
SIZE_MSG_ID: Final = 2**31 - 1

KIND_BUTTON: Final = "button"
KIND_SWITCH: Final = "switch"
KIND_SLIDER: Final = "slider"
KIND_SELECT: Final = "select"

_KEY = re.compile(r"[A-Za-z0-9._:\-]+")
_FORBIDDEN = re.compile(r"[<>\x00-\x1f\x7f]")


class CommandError(Exception):
    """A command the integration cannot run; its text is the `error` of the result."""


@dataclass(frozen=True, slots=True)
class _Spec:
    """One command an entity of a domain may offer."""

    key: str
    name: str
    label: str
    kind: str
    command_class: str
    service: str
    features: int = 0
    """Every one of these feature bits is needed."""
    any_features: int = 0
    """At least one of these feature bits is needed."""
    brightness: bool = False
    sources: bool = False
    state_field: str | None = None
    value_field: str | None = None
    scale: int | None = None
    """A slider's value (0 to 1) times this, rounded; None passes it on as it is."""
    toggle_attribute: str | None = None
    """A switch that sends the opposite of this state attribute in `value_field`."""
    fixed: Mapping[str, Any] = field(default_factory=dict)


def _power(*, on: int = 0, off: int = 0) -> tuple[_Spec, ...]:
    """Toggle, on and off; `on` and `off` are the feature bits each needs, if any."""
    return (
        _Spec("toggle", "PowerToggle", "Toggle", KIND_SWITCH, "power_toggle", "toggle",
              features=on | off),
        _Spec("on", "PowerOn", "On", KIND_BUTTON, "power_on", "turn_on", features=on),
        _Spec("off", "PowerOff", "Off", KIND_BUTTON, "power_off", "turn_off", features=off),
    )  # fmt: skip


_LIGHT: Final = (
    *_power(),
    _Spec("bright_up", "BrightnessUp", "Brightness +", KIND_BUTTON, "step", "turn_on",
          brightness=True, fixed={"brightness_step_pct": 10}),
    _Spec("bright_down", "BrightnessDown", "Brightness -", KIND_BUTTON, "step", "turn_on",
          brightness=True, fixed={"brightness_step_pct": -10}),
    _Spec("brightness", "Brightness", "Brightness", KIND_SLIDER, "action", "turn_on",
          brightness=True, state_field="level", value_field="brightness_pct", scale=100),
)  # fmt: skip

_FAN: Final = (
    *_power(on=FanEntityFeature.TURN_ON, off=FanEntityFeature.TURN_OFF),
    _Spec("speed_up", "SpeedUp", "Speed +", KIND_BUTTON, "step", "increase_speed",
          features=FanEntityFeature.SET_SPEED),
    _Spec("speed_down", "SpeedDown", "Speed -", KIND_BUTTON, "step", "decrease_speed",
          features=FanEntityFeature.SET_SPEED),
    _Spec("speed", "Speed", "Speed", KIND_SLIDER, "action", "set_percentage",
          features=FanEntityFeature.SET_SPEED, state_field="level", value_field="percentage",
          scale=100),
)  # fmt: skip

_COVER: Final = (
    _Spec("open", "Open", "Open", KIND_BUTTON, "action", "open_cover",
          features=CoverEntityFeature.OPEN),
    _Spec("close", "Close", "Close", KIND_BUTTON, "action", "close_cover",
          features=CoverEntityFeature.CLOSE),
    _Spec("stop", "Stop", "Stop", KIND_BUTTON, "action", "stop_cover",
          features=CoverEntityFeature.STOP),
    _Spec("position", "Position", "Position", KIND_SLIDER, "action", "set_cover_position",
          features=CoverEntityFeature.SET_POSITION, state_field="level", value_field="position",
          scale=100),
)  # fmt: skip

_MP = MediaPlayerEntityFeature
_MEDIA_PLAYER: Final = (
    *_power(on=_MP.TURN_ON, off=_MP.TURN_OFF),
    _Spec("volume_up", "VolumeUp", "Volume +", KIND_BUTTON, "step", "volume_up",
          any_features=_MP.VOLUME_STEP | _MP.VOLUME_SET),
    _Spec("volume_down", "VolumeDown", "Volume -", KIND_BUTTON, "step", "volume_down",
          any_features=_MP.VOLUME_STEP | _MP.VOLUME_SET),
    _Spec("mute", "Mute", "Mute", KIND_SWITCH, "toggle", "volume_mute",
          features=_MP.VOLUME_MUTE, state_field="muted", value_field="is_volume_muted",
          toggle_attribute="is_volume_muted"),
    _Spec("volume", "Volume", "Volume", KIND_SLIDER, "action", "volume_set",
          features=_MP.VOLUME_SET, state_field="volume", value_field="volume_level"),
    _Spec("play_pause", "PlayPause", "Play/Pause", KIND_BUTTON, "toggle", "media_play_pause",
          features=_MP.PLAY | _MP.PAUSE),
    _Spec("play", "Play", "Play", KIND_BUTTON, "action", "media_play", features=_MP.PLAY),
    _Spec("pause", "Pause", "Pause", KIND_BUTTON, "action", "media_pause", features=_MP.PAUSE),
    _Spec("stop", "Stop", "Stop", KIND_BUTTON, "action", "media_stop", features=_MP.STOP),
    _Spec("next", "SkipForward", "Next", KIND_BUTTON, "action", "media_next_track",
          features=_MP.NEXT_TRACK),
    _Spec("previous", "SkipBack", "Previous", KIND_BUTTON, "action", "media_previous_track",
          features=_MP.PREVIOUS_TRACK),
    _Spec("input", "Input", "Input", KIND_SELECT, "input", "select_source",
          features=_MP.SELECT_SOURCE, sources=True, state_field="input", value_field="source"),
)  # fmt: skip

_SPECS: Final[Mapping[str, tuple[_Spec, ...]]] = {
    "light": _LIGHT,
    "switch": _power(),
    "input_boolean": _power(),
    "fan": _FAN,
    "cover": _COVER,
    "media_player": _MEDIA_PLAYER,
}
_RUN_SERVICE: Final = {"scene": "turn_on", "script": "turn_on", "button": "press"}


@dataclass(frozen=True, slots=True)
class Profile:
    """What an entity offers, as the registry last showed it while the entity was available."""

    features: int = 0
    brightness: bool = False
    sources: tuple[str, ...] = ()

    @classmethod
    def from_entry(cls, entry: er.RegistryEntry) -> Self:
        """Read the profile from the registry entry."""
        capabilities = entry.capabilities or {}
        sources = capabilities.get("source_list") or ()
        return cls(
            features=entry.supported_features or 0,
            brightness=brightness_supported(capabilities.get("supported_color_modes")),
            sources=tuple(str(source) for source in sources),
        )

    @classmethod
    def from_json(cls, data: Mapping[str, Any]) -> Self:
        """Read a stored profile."""
        return cls(
            features=int(data.get("features", 0)),
            brightness=bool(data.get("brightness", False)),
            sources=tuple(str(source) for source in data.get("sources", ())),
        )

    def to_json(self) -> dict[str, Any]:
        """Return the stored form."""
        return {"features": self.features, "brightness": self.brightness,
                "sources": list(self.sources)}  # fmt: skip


@dataclass(frozen=True, slots=True)
class ExportCommand:
    """One command of an exported device, and the service call it makes."""

    key: str
    name: str
    label: str
    kind: str
    command_class: str
    entity_id: str
    domain: str
    service: str
    state_field: str | None = None
    options: tuple[str, ...] = ()
    value_field: str | None = None
    scale: int | None = None
    toggle_attribute: str | None = None
    fixed: Mapping[str, Any] = field(default_factory=dict)

    def to_json(self) -> dict[str, Any]:
        """Return the command as the catalog sends it (12.2)."""
        data: dict[str, Any] = {
            "key": self.key,
            "name": self.name,
            "label": self.label,
            "kind": self.kind,
            "class": self.command_class,
        }
        if self.options:
            data["options"] = list(self.options)
        if self.state_field is not None:
            data["stateField"] = self.state_field
        return data

    def service_data(self, value: Any, state: State | None) -> dict[str, Any]:
        """Return the service call's data for an `ha_command` with this `value` (12.4).

        Raises:
            CommandError: a slider value that is not a number from 0 to 1, or a select
                value that is not one of the options.
        """
        data: dict[str, Any] = {"entity_id": self.entity_id, **self.fixed}
        if self.value_field is None:
            return data
        if self.kind == KIND_SLIDER:
            if isinstance(value, bool) or not isinstance(value, int | float):
                raise CommandError("value out of range")
            if not 0 <= value <= 1:
                raise CommandError("value out of range")
            data[self.value_field] = round(value * self.scale) if self.scale else float(value)
        elif self.kind == KIND_SELECT:
            if not isinstance(value, str) or value not in self.options:
                raise CommandError("value out of range")
            data[self.value_field] = value
        else:
            # A switch with a value: the opposite of what the entity shows now
            current = state.attributes.get(self.toggle_attribute or "") if state else None
            data[self.value_field] = not current
        return data


@dataclass(frozen=True, slots=True)
class ExportDevice:
    """One Hub device of the catalog."""

    key: str
    name: str
    group: str
    area: str | None
    commands: tuple[ExportCommand, ...]
    state: bool = False
    """True when the integration reports the device's state (12.2, 13.4): per-entity devices
    on a Hub that takes reports; never for grouped devices."""

    def to_json(self) -> dict[str, Any]:
        """Return the device as the catalog sends it (12.2)."""
        return {
            "key": self.key,
            "name": self.name,
            "group": self.group,
            "area": self.area,
            "state": self.state,
            "commands": [command.to_json() for command in self.commands],
        }

    def command(self, key: str) -> ExportCommand | None:
        """Return the command with that key."""
        return next((command for command in self.commands if command.key == key), None)


@dataclass(frozen=True, slots=True)
class LeftOut:
    """An exported entity the catalog could not carry, and why."""

    entity: str
    reason: str


@dataclass(frozen=True, slots=True)
class Catalog:
    """The whole catalog: what it does not list is no longer exported (12.2)."""

    instance: str
    name: str
    devices: tuple[ExportDevice, ...]
    left_out: tuple[LeftOut, ...] = ()
    profiles: Mapping[str, Profile] = field(default_factory=dict)
    """The profile used for each exported entity, by registry id, to store."""

    def to_json(self) -> dict[str, Any]:
        """Return the members of the `ha_catalog` frame, without `action` and `msgId`."""
        return {
            "instance": self.instance,
            "name": self.name,
            "devices": [device.to_json() for device in self.devices],
        }

    @property
    def size(self) -> int:
        """Return the size in bytes of the frame as it is sent (12.2 Size)."""
        frame = {"action": "ha_catalog", "msgId": SIZE_MSG_ID, **self.to_json()}
        return len(encode_frame(frame).encode())

    def device(self, key: str) -> ExportDevice | None:
        """Return the device with that key."""
        return next((device for device in self.devices if device.key == key), None)

    def names(self) -> dict[str, dict[str, str]]:
        """Return the command names sent, by device key and command key."""
        return {
            device.key: {command.key: command.name for command in device.commands}
            for device in self.devices
        }


def clean_text(text: str, limit: int = MAX_TEXT) -> str:
    """Return `text` without `<`, `>` and control characters, cut to `limit` bytes (12.2)."""
    text = " ".join(_FORBIDDEN.sub(" ", text).split())
    # errors="ignore" also drops a lone surrogate, which is no UTF-8
    return text.encode(errors="ignore")[:limit].decode(errors="ignore").rstrip()


def reliable(state: State | None) -> bool:
    """Return whether the registry describes the entity as it is now.

    A missing, unavailable or unknown entity, and a media player that is off, may
    report fewer features or sources than it has.
    """
    if state is None or state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN):
        return False
    return state.domain != "media_player" or state.state not in (STATE_OFF, STATE_STANDBY)


def entity_name(hass: HomeAssistant, entry: er.RegistryEntry) -> str:
    """Return the entity's name as Home Assistant shows it, cleaned for the Hub."""
    name = clean_text(er.async_get_full_entity_name(hass, entry) or "")
    return name or clean_text(entry.original_name or "") or entry.entity_id.split(".", 1)[1]


def entity_area_id(hass: HomeAssistant, entry: er.RegistryEntry) -> str | None:
    """Return the entity's area, or its device's."""
    if entry.area_id is not None:
        return entry.area_id
    if entry.device_id is not None and (device := dr.async_get(hass).async_get(entry.device_id)):
        return device.area_id
    return None


def area_name(hass: HomeAssistant, area_id: str | None) -> str | None:
    """Return the area's name cleaned for the Hub, None without an area."""
    if area_id is None or (area := ar.async_get(hass).async_get_area(area_id)) is None:
        return None
    return clean_text(area.name) or None


def grouped_key(area_id: str | None) -> str:
    """Return the key of an area's grouped device: `area:<area id>:run`, `area:none:run`."""
    part = area_id or "none"
    if not _KEY.fullmatch(part) or len(f"area:{part}:run") > MAX_KEY:
        part = hashlib.sha256(part.encode()).hexdigest()[:16]
    return f"area:{part}:run"


def _unique(name: str, taken: set[str], *, extra: str | None = None) -> str:
    """Return `name`, or a variant of it, whose casefold is not in `taken`; take it."""
    candidates: list[str] = [name]
    if extra:
        candidates.append(f"{name} ({extra})")
    candidates.extend(f"{name} {number}" for number in range(2, 100))
    for candidate in candidates:
        if len(candidate.encode()) > MAX_TEXT:
            suffix = candidate[len(name) :]
            candidate = clean_text(name, MAX_TEXT - len(suffix.encode())) + suffix
        if candidate.casefold() not in taken:
            taken.add(candidate.casefold())
            return candidate
    raise ValueError(f"no free name for {name}")  # pragma: no cover


def _commands(
    domain: str,
    entity_id: str,
    profile: Profile,
    stored: Mapping[str, str],
) -> list[ExportCommand]:
    """Return an entity's commands: the domain's that its profile offers."""
    commands = []
    for spec in _SPECS[domain]:
        if spec.features and (profile.features & spec.features) != spec.features:
            continue
        if spec.any_features and not profile.features & spec.any_features:
            continue
        if spec.brightness and not profile.brightness:
            continue
        options: tuple[str, ...] = ()
        if spec.sources:
            options = _options(profile.sources)
            if not options:
                continue
        commands.append(
            ExportCommand(
                key=spec.key,
                name=stored.get(spec.key, spec.name),
                label=spec.label,
                kind=spec.kind,
                command_class=spec.command_class,
                entity_id=entity_id,
                domain=domain,
                service=spec.service,
                state_field=spec.state_field,
                options=options,
                value_field=spec.value_field,
                scale=spec.scale,
                toggle_attribute=spec.toggle_attribute,
                fixed=spec.fixed,
            )
        )
    return commands


def _options(sources: Iterable[str]) -> tuple[str, ...]:
    """Return the sources the Hub can take as options: 1 to 31 bytes, clean, distinct, 16.

    Each goes back unchanged to `select_source`, so one that is no UTF-8 (a lone
    surrogate) is left out rather than cleaned.
    """
    options: list[str] = []
    for source in sources:
        if (
            source
            and _utf8_size(source) <= MAX_OPTION
            and not _FORBIDDEN.search(source)
            and source not in options
        ):
            options.append(source)
    return tuple(options[:MAX_OPTIONS])


def _utf8_size(text: str) -> int:
    """Return the bytes of `text` in UTF-8; past any limit when it is no UTF-8."""
    try:
        return len(text.encode())
    except UnicodeEncodeError:
        return MAX_FRAME + 1


def build_catalog(
    hass: HomeAssistant,
    *,
    instance: str,
    export: Sequence[str],
    names: Mapping[str, Mapping[str, str]],
    profiles: Mapping[str, Profile],
    report_state: bool = False,
) -> Catalog:
    """Build the catalog of the exported entities.

    Args:
        hass: Home Assistant, for its registries and states.
        instance: the Home Assistant instance id (32 hex digits).
        export: the entity registry ids chosen in the options flow.
        names: the command names already stored on the Hub, by device and command key.
            A stored name wins over the one derived now (12.2: a command's name never
            changes).
        profiles: the stored profiles by registry id, used while an entity is not
            reliable (`reliable`).
        report_state: the Hub takes state reports (`device_state_reports`): each
            per-entity device says it will report (`state: true`, 12.2).
    """
    registry = er.async_get(hass)
    left_out: list[LeftOut] = []
    used_profiles: dict[str, Profile] = {}
    # Per-entity devices, and the grouped entities by area
    singles: list[tuple[er.RegistryEntry, str, str | None, list[ExportCommand]]] = []
    grouped: dict[str | None, list[er.RegistryEntry]] = {}
    for registry_id in dict.fromkeys(export):
        entry = registry.entities.get_entry(registry_id)
        if entry is None:
            left_out.append(LeftOut(registry_id, "not in the entity registry"))
            continue
        if entry.platform == DOMAIN or entry.domain not in EXPORT_DOMAINS:
            left_out.append(LeftOut(entry.entity_id, "cannot be exported"))
            continue
        if entry.disabled:
            left_out.append(LeftOut(entry.entity_id, "disabled"))
            continue
        area_id = entity_area_id(hass, entry)
        if entry.domain in GROUPED_DOMAINS:
            grouped.setdefault(area_id, []).append(entry)
            continue
        stored = profiles.get(entry.id)
        profile = Profile.from_entry(entry)
        if stored is not None and not reliable(hass.states.get(entry.entity_id)):
            profile = stored
        used_profiles[entry.id] = profile
        commands = _commands(entry.domain, entry.entity_id, profile, names.get(entry.id, {}))
        if not commands:
            left_out.append(LeftOut(entry.entity_id, "offers no command"))
            continue
        singles.append((entry, entity_name(hass, entry), area_name(hass, area_id), commands))

    devices: list[ExportDevice] = []
    taken: set[str] = set()
    for entry, name, area, commands in sorted(singles, key=lambda item: item[1].casefold()):
        devices.append(
            ExportDevice(
                key=entry.id,
                name=_unique(name, taken, extra=area),
                group=entry.domain,
                area=area,
                commands=tuple(commands),
                state=report_state,
            )
        )
    areas = sorted(grouped.items(), key=lambda item: (area_name(hass, item[0]) or "").casefold())
    for area_id, entries in areas:
        area = area_name(hass, area_id)
        key = grouped_key(area_id)
        devices.append(
            ExportDevice(
                key=key,
                name=_unique(f"Scenes {area}" if area else "Scenes", taken),
                group=GROUPED_GROUP,
                area=area,
                commands=_run_commands(hass, entries, names.get(key, {}), left_out),
            )
        )
    left_out.extend(
        LeftOut(device.key, f"more than {MAX_DEVICES} devices") for device in devices[MAX_DEVICES:]
    )
    return Catalog(
        instance=instance,
        name=clean_text(hass.config.location_name) or "Home Assistant",
        devices=tuple(devices[:MAX_DEVICES]),
        left_out=tuple(left_out),
        profiles=used_profiles,
    )


def _run_commands(
    hass: HomeAssistant,
    entries: list[er.RegistryEntry],
    stored: Mapping[str, str],
    left_out: list[LeftOut],
) -> tuple[ExportCommand, ...]:
    """Return one `action` command per scene, script or button of an area, 24 at most."""
    labelled = sorted(
        ((entry, entity_name(hass, entry)) for entry in entries),
        key=lambda item: (item[1].casefold(), item[0].entity_id),
    )
    for entry, _ in labelled[MAX_COMMANDS:]:
        left_out.append(LeftOut(entry.entity_id, f"more than {MAX_COMMANDS} in its area"))
    labelled = labelled[:MAX_COMMANDS]
    # The names the Hub keeps come first, also those of commands that left the export:
    # new ones may not take them (12.2)
    taken = {name.casefold() for name in stored.values()}
    commands = []
    for entry, label in labelled:
        name = stored.get(entry.id) or _unique(label, taken)
        commands.append(
            ExportCommand(
                key=entry.id,
                name=name,
                label=label,
                kind=KIND_BUTTON,
                command_class="action",
                entity_id=entry.entity_id,
                domain=entry.domain,
                service=_RUN_SERVICE[entry.domain],
            )
        )
    return tuple(commands)
