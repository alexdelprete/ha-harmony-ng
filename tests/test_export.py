"""The catalog builder of the Home Assistant bridge (Harmony-NG docs/API.md section 12.2)."""

from __future__ import annotations

from typing import Any

import pytest
from pytest_homeassistant.common import MockConfigEntry

from custom_components.harmony_ng.const import DOMAIN
from custom_components.harmony_ng.export import (
    MAX_FRAME,
    CommandError,
    Profile,
    _options,
    build_catalog,
    clean_text,
    grouped_key,
    reliable,
)
from homeassistant.components.cover import CoverEntityFeature
from homeassistant.components.fan import FanEntityFeature
from homeassistant.components.media_player import MediaPlayerEntityFeature
from homeassistant.core import HomeAssistant, State
from homeassistant.helpers import area_registry as ar, device_registry as dr, entity_registry as er

from .pyharmonyng.conftest import load_json

INSTANCE = "8a0c5bd3e2c14b8f9d7e6a5b4c3d2e1f"
MP = MediaPlayerEntityFeature
TV_FEATURES = (
    MP.TURN_ON
    | MP.TURN_OFF
    | MP.VOLUME_STEP
    | MP.VOLUME_SET
    | MP.VOLUME_MUTE
    | MP.PLAY
    | MP.PAUSE
    | MP.STOP
    | MP.NEXT_TRACK
    | MP.PREVIOUS_TRACK
    | MP.SELECT_SOURCE
)


def add(
    hass: HomeAssistant,
    entity_id: str,
    *,
    name: str | None = None,
    area_id: str | None = None,
    features: int = 0,
    capabilities: dict[str, Any] | None = None,
    platform: str = "demo",
    state: str | None = "on",
) -> er.RegistryEntry:
    """Register an entity as an integration would, and give it a state."""
    domain, object_id = entity_id.split(".")
    entry = er.async_get(hass).async_get_or_create(
        domain,
        platform,
        object_id,
        suggested_object_id=object_id,
        original_name=name or object_id.replace("_", " ").title(),
        supported_features=features,
        capabilities=capabilities,
    )
    if area_id is not None:
        entry = er.async_get(hass).async_update_entity(entry.entity_id, area_id=area_id)
    if state is not None:
        hass.states.async_set(entry.entity_id, state)
    return entry


def build(hass: HomeAssistant, *entries: er.RegistryEntry, **kwargs: Any):
    return build_catalog(
        hass,
        instance=INSTANCE,
        export=[entry.id for entry in entries],
        names=kwargs.get("names", {}),
        profiles=kwargs.get("profiles", {}),
    )


async def test_a_light_as_the_section_shows_it(hass: HomeAssistant) -> None:
    """12.2 example: a dimmable light, its keys, names, kinds, class and stateField."""
    area = ar.async_get(hass).async_create("Living room")
    light = add(
        hass,
        "light.living",
        name="Living lights",
        area_id=area.id,
        capabilities={"supported_color_modes": ["brightness"]},
    )
    catalog = build(hass, light)
    assert catalog.instance == INSTANCE
    assert catalog.name == hass.config.location_name
    (device,) = catalog.to_json()["devices"]
    example = load_json("bridge/catalog")["devices"][0]
    assert {k: device[k] for k in ("name", "group", "area")} == {
        k: example[k] for k in ("name", "group", "area")
    }
    assert device["key"] == light.id
    # State reports come with step 3: no device says it will report yet
    assert device["state"] is False
    sent = {command["key"]: command for command in device["commands"]}
    for command in example["commands"]:
        mine = sent[command["key"]]
        assert {k: mine[k] for k in command if k != "label"} == {
            k: v for k, v in command.items() if k != "label"
        }
    assert list(sent) == ["toggle", "on", "off", "bright_up", "bright_down", "brightness"]
    # Every command names its class, so the Hub never guesses it from the name
    assert {command["class"] for command in device["commands"]} >= {"power_toggle", "step"}


async def test_commands_follow_the_profile(hass: HomeAssistant) -> None:
    """Only what the entity offers becomes a command; an entity offering nothing stays out."""
    plain = add(hass, "light.plain", capabilities={"supported_color_modes": ["onoff"]})
    switch = add(hass, "switch.kettle")
    toggle = add(hass, "input_boolean.guest_mode")
    fan = add(
        hass,
        "fan.ceiling",
        features=FanEntityFeature.SET_SPEED | FanEntityFeature.TURN_ON | FanEntityFeature.TURN_OFF,
    )
    cover = add(
        hass,
        "cover.blind",
        features=CoverEntityFeature.OPEN
        | CoverEntityFeature.CLOSE
        | CoverEntityFeature.SET_POSITION,
    )
    bare = add(hass, "cover.bare")
    catalog = build(hass, plain, switch, toggle, fan, cover, bare)
    keys = {d.key: [c.key for c in d.commands] for d in catalog.devices}
    assert keys[plain.id] == ["toggle", "on", "off"]
    assert keys[switch.id] == ["toggle", "on", "off"]
    assert keys[toggle.id] == ["toggle", "on", "off"]
    assert keys[fan.id] == ["toggle", "on", "off", "speed_up", "speed_down", "speed"]
    assert keys[cover.id] == ["open", "close", "position"]
    assert bare.id not in keys
    assert [(o.entity, o.reason) for o in catalog.left_out] == [("cover.bare", "offers no command")]
    device = catalog.device(cover.id)
    assert device is not None
    assert device.group == "cover"


async def test_a_media_player(hass: HomeAssistant) -> None:
    """Power, steps, mute, volume, transport keys and Input as a select of the sources."""
    sources = ["HDMI 1", "HDMI 2", "HDMI 1", "", "x" * 32, "Bad <tag>"] + [
        f"App {n}" for n in range(20)
    ]
    tv = add(hass, "media_player.tv", features=TV_FEATURES, capabilities={"source_list": sources})
    (device,) = build(hass, tv).devices
    assert [c.key for c in device.commands] == [
        "toggle",
        "on",
        "off",
        "volume_up",
        "volume_down",
        "mute",
        "volume",
        "play_pause",
        "play",
        "pause",
        "stop",
        "next",
        "previous",
        "input",
    ]
    names = [c.name for c in device.commands]
    assert names[:6] == ["PowerToggle", "PowerOn", "PowerOff", "VolumeUp", "VolumeDown", "Mute"]
    mute = device.command("mute")
    assert mute is not None
    assert mute.to_json() == {
        "key": "mute",
        "name": "Mute",
        "label": "Mute",
        "kind": "switch",
        "class": "toggle",
        "stateField": "muted",
    }
    # Options: 1 to 31 bytes of UTF-8, no < or >, distinct, 16 at most, in the source list's order
    source = device.command("input")
    assert source is not None
    assert source.options[:3] == ("HDMI 1", "HDMI 2", "App 0")
    assert len(source.options) == 16
    assert source.to_json()["class"] == "input"
    assert source.to_json()["stateField"] == "input"
    # Sources none of which the Hub can take: no Input command
    radio = add(
        hass, "media_player.radio", features=MP.SELECT_SOURCE, capabilities={"source_list": [""]}
    )
    assert [o.entity for o in build(hass, radio).left_out] == ["media_player.radio"]


async def test_service_data(hass: HomeAssistant) -> None:
    """12.4: a slider's value from 0 to 1, a select's value among the options, mute toggles."""
    tv = add(
        hass, "media_player.tv", features=TV_FEATURES, capabilities={"source_list": ["HDMI 1"]}
    )
    light = add(hass, "light.desk", capabilities={"supported_color_modes": ["brightness"]})
    catalog = build(hass, tv, light)
    tv_device = catalog.device(tv.id)
    light_device = catalog.device(light.id)
    assert tv_device is not None and light_device is not None
    volume = tv_device.command("volume")
    source = tv_device.command("input")
    mute = tv_device.command("mute")
    brightness = light_device.command("brightness")
    step = light_device.command("bright_down")
    assert volume and source and mute and brightness and step
    assert volume.service_data(0.25, None) == {"entity_id": "media_player.tv", "volume_level": 0.25}
    assert brightness.service_data(0.6, None) == {"entity_id": "light.desk", "brightness_pct": 60}
    assert step.service_data(None, None) == {"entity_id": "light.desk", "brightness_step_pct": -10}
    assert source.service_data("HDMI 1", None)["source"] == "HDMI 1"
    muted = State("media_player.tv", "on", {"is_volume_muted": True})
    assert mute.service_data(None, muted)["is_volume_muted"] is False
    assert mute.service_data(None, None)["is_volume_muted"] is True
    for bad in (1.5, -0.1, True, "0.5", None):
        with pytest.raises(CommandError, match="value out of range"):
            volume.service_data(bad, None)
    for bad in ("HDMI 9", 1, None):
        with pytest.raises(CommandError, match="value out of range"):
            source.service_data(bad, None)


async def test_profile_kept_while_not_reliable(hass: HomeAssistant) -> None:
    """A media player that is off or unavailable keeps the commands it had (advisor point 1)."""
    tv = add(hass, "media_player.tv", features=TV_FEATURES, capabilities={"source_list": ["A"]})
    first = build(hass, tv)
    stored = first.profiles[tv.id]
    assert stored == Profile(features=TV_FEATURES, brightness=False, sources=("A",))
    assert Profile.from_json(stored.to_json()) == stored
    # Off: the integration drops its sources and most features
    entry = er.async_get(hass).async_update_entity(
        tv.entity_id, supported_features=int(MP.TURN_ON), capabilities=None
    )
    for state in ("off", "standby", "unavailable", "unknown", None):
        if state is None:
            hass.states.async_remove(tv.entity_id)
        else:
            hass.states.async_set(tv.entity_id, state)
        again = build(hass, entry, profiles={tv.id: stored})
        assert again.to_json() == first.to_json(), state
    # On again with fewer sources: the registry wins
    hass.states.async_set(tv.entity_id, "on")
    later = build(hass, entry, profiles={tv.id: stored})
    assert [c.key for c in later.devices[0].commands] == ["on"]
    # Without a stored profile the registry is all there is
    hass.states.async_set(tv.entity_id, "off")
    assert [c.key for c in build(hass, entry).devices[0].commands] == ["on"]


def test_reliable() -> None:
    assert reliable(State("light.a", "off"))
    assert reliable(State("media_player.tv", "playing"))
    assert not reliable(State("media_player.tv", "off"))
    assert not reliable(State("light.a", "unavailable"))
    assert not reliable(None)


async def test_scenes_scripts_and_buttons_per_area(hass: HomeAssistant) -> None:
    """12.2: one device per area, one `action` command each, keyed by registry id."""
    living = ar.async_get(hass).async_create("Living room")
    movie = add(hass, "scene.movie", name="Movie", area_id=living.id)
    dinner = add(hass, "script.dinner", name="Dinner", area_id=living.id)
    doorbell = add(hass, "button.doorbell", name="Ring", state=None)
    catalog = build(hass, movie, dinner, doorbell)
    living_device = catalog.device(f"area:{living.id}:run")
    other = catalog.device("area:none:run")
    assert living_device is not None and other is not None
    assert (living_device.name, living_device.group, living_device.area) == (
        "Scenes Living room",
        "scene",
        "Living room",
    )
    assert living_device.state is False
    assert [(c.key, c.name, c.label, c.command_class) for c in living_device.commands] == [
        (dinner.id, "Dinner", "Dinner", "action"),
        (movie.id, "Movie", "Movie", "action"),
    ]
    assert [(c.domain, c.service) for c in living_device.commands] == [
        ("script", "turn_on"),
        ("scene", "turn_on"),
    ]
    assert (other.name, other.area) == ("Scenes", None)
    assert other.commands[0].service == "press"


async def test_area_from_the_device(hass: HomeAssistant) -> None:
    """An entity without its own area is in its device's area."""
    kitchen = ar.async_get(hass).async_create("Kitchen")
    entry = MockConfigEntry(domain="demo")
    entry.add_to_hass(hass)
    device = dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={("demo", "kettle")}, name="Kettle"
    )
    dr.async_get(hass).async_update_device(device.id, area_id=kitchen.id)
    switch = er.async_get(hass).async_get_or_create(
        "switch", "demo", "kettle", device_id=device.id, original_name="Kettle"
    )
    (built,) = build(hass, switch).devices
    assert built.area == "Kitchen"


async def test_stored_names_win(hass: HomeAssistant) -> None:
    """12.2: a command's name never changes; a new one may not take a stored one."""
    movie = add(hass, "scene.movie", name="Film")
    party = add(hass, "scene.party", name="Movie")
    key = "area:none:run"
    catalog = build(hass, movie, party, names={key: {movie.id: "Movie"}})
    device = catalog.device(key)
    assert device is not None
    assert {(c.key, c.name, c.label) for c in device.commands} == {
        (movie.id, "Movie", "Film"),
        (party.id, "Movie 2", "Movie"),
    }
    # A name kept for a command that left the export stays taken
    catalog = build(hass, party, names={key: {"0" * 32: "Movie"}})
    device = catalog.device(key)
    assert device is not None
    assert [c.name for c in device.commands] == ["Movie 2"]
    light = add(hass, "light.lamp")
    catalog = build(hass, light, names={light.id: {"toggle": "Toggle"}})
    command = catalog.devices[0].command("toggle")
    assert command is not None
    assert command.name == "Toggle"
    assert catalog.names()[light.id]["on"] == "PowerOn"


async def test_device_names(hass: HomeAssistant) -> None:
    """Names follow Home Assistant, cleaned; one name per device, the area tells them apart."""
    bedroom = ar.async_get(hass).async_create("Bedroom")
    first = add(hass, "light.lamp_1", name="Lamp")
    second = add(hass, "light.lamp_2", name="lamp", area_id=bedroom.id)
    third = add(hass, "light.lamp_3", name="Lamp")
    odd = add(hass, "switch.odd", name="  <Odd>\tswitch  ")
    long = add(hass, "switch.long", name="é" * 40)
    long_too = add(hass, "switch.long_too", name="é" * 40)
    devices = build(hass, first, second, third, odd, long, long_too).devices
    names = {d.key: d.name for d in devices}
    assert names[long_too.id] == "é" * 30 + " 2"
    assert sorted(names[e.id] for e in (first, second, third)) == [
        "Lamp",
        "Lamp 2",
        "lamp (Bedroom)",
    ]
    assert names[odd.id] == "Odd switch"
    assert names[long.id] == "é" * 31
    assert len(names[long.id].encode()) <= 63


def test_clean_text_and_keys() -> None:
    assert clean_text("a\x00b\x7fc") == "a b c"
    assert clean_text("x" * 70) == "x" * 63
    assert clean_text("€" * 30, 31) == "€" * 10
    # A lone surrogate is no UTF-8: cleaned out of a name, never an option
    assert clean_text("TV \udcff") == "TV"
    assert _options(["HDMI \udcff", "HDMI 1"]) == ("HDMI 1",)
    assert grouped_key("living_room") == "area:living_room:run"
    assert grouped_key(None) == "area:none:run"
    long = grouped_key("a" * 60)
    assert long.startswith("area:") and len(long) == len("area::run") + 16


async def test_what_cannot_be_exported(hass: HomeAssistant) -> None:
    """Unknown ids, this integration's own entities, other domains and disabled entities."""
    own = add(hass, "switch.hub_thing", platform=DOMAIN)
    sensor = add(hass, "sensor.temperature")
    disabled = add(hass, "switch.off_duty")
    er.async_get(hass).async_update_entity(
        disabled.entity_id, disabled_by=er.RegistryEntryDisabler.USER
    )
    catalog = build_catalog(
        hass,
        instance=INSTANCE,
        export=["0" * 32, own.id, sensor.id, disabled.id, own.id],
        names={},
        profiles={},
    )
    assert catalog.devices == ()
    assert [(o.entity, o.reason) for o in catalog.left_out] == [
        ("0" * 32, "not in the entity registry"),
        ("switch.hub_thing", "cannot be exported"),
        ("sensor.temperature", "cannot be exported"),
        ("switch.off_duty", "disabled"),
    ]


async def test_limits(hass: HomeAssistant) -> None:
    """64 devices, 24 commands per grouped device; the size as sent."""
    switches = [add(hass, f"switch.s{n:02}", name=f"Switch {n:02}") for n in range(66)]
    catalog = build(hass, *switches)
    assert len(catalog.devices) == 64
    assert [o.reason for o in catalog.left_out] == ["more than 64 devices"] * 2
    scenes = [add(hass, f"scene.s{n:02}", name=f"Scene {n:02}") for n in range(26)]
    catalog = build(hass, *scenes)
    assert len(catalog.devices[0].commands) == 24
    assert [o.entity for o in catalog.left_out] == ["scene.s24", "scene.s25"]
    # Measured with this format (12.2 Size): well under the frame limit
    assert build(hass, *switches[:64]).size < MAX_FRAME
