"""The Home Assistant bridge end to end: the real transport against the fake bridge Hub.

Every rule of Harmony-NG docs/API.md section 12 that the integration must follow has a
test here; the catalog's fields are tested in test_export.py.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import replace
from datetime import timedelta
import importlib
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from pytest_homeassistant.common import MockConfigEntry, async_fire_time_changed, async_mock_service

from custom_components.harmony_ng.bridge import HaBridge
from custom_components.harmony_ng.const import (
    CONF_EXPORT,
    CONF_TOKEN,
    DOMAIN,
    ISSUE_BRIDGE_NOT_ADMIN,
    ISSUE_BRIDGE_OTHER_INSTANCE,
    ISSUE_BRIDGE_REFUSED,
)
from custom_components.harmony_ng.diagnostics import async_get_config_entry_diagnostics
from custom_components.harmony_ng.export import _RUN_SERVICE, _SPECS
from custom_components.harmony_ng.pyharmonyng import AuthInfo, HarmonyNgConnectionError
from homeassistant.components.media_player import MediaPlayerEntityFeature as Feature
from homeassistant.const import CONF_HOST, CONF_PORT
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import ConfigEntryNotReady, HomeAssistantError
from homeassistant.helpers import (
    area_registry as ar,
    device_registry as dr,
    entity_registry as er,
    issue_registry as ir,
)
from homeassistant.util import dt as dt_util
from homeassistant.util.yaml import load_yaml_dict

from .bridge_hub import ADMIN_TOKEN, USER_TOKEN, FakeBridgeHub
from .conftest import HUB_ID, FakeTransport
from .test_export import add

OTHER = "0123456789abcdef0123456789abcdef"
WAIT = 5.0


async def until(condition: Callable[[], Any]) -> None:
    """Wait for something the Hub or the integration does on the socket."""
    async with asyncio.timeout(WAIT):
        while not condition():  # noqa: ASYNC110
            await asyncio.sleep(0.01)


def later(hass: HomeAssistant, seconds: float) -> None:
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=seconds))


async def set_up(
    hass: HomeAssistant,
    hub: FakeBridgeHub,
    *exported: er.RegistryEntry,
    token: str | None = ADMIN_TOKEN,
) -> MockConfigEntry:
    """Add an entry for the fake Hub exporting `exported`, and set it up."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=HUB_ID,
        title="Living Room Hub",
        data={CONF_HOST: hub.host, CONF_PORT: hub.port, CONF_TOKEN: token},
        options={CONF_EXPORT: [e.id for e in exported]} if exported else {},
        version=1,
        minor_version=2,
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


def bridge(entry: MockConfigEntry) -> HaBridge:
    return entry.runtime_data.bridge


async def acked(entry: MockConfigEntry) -> None:
    """Wait until the integration has read the Hub's answer to its first catalog."""
    await until(lambda: bridge(entry).last_answer is not None)


def allow_change(entry: MockConfigEntry, hub: FakeBridgeHub) -> None:
    """Let the next changed catalog through at once: 5 s have passed on both sides."""
    bridge(entry)._last_changed = None
    hub.last_changed_at = None


def issues(hass: HomeAssistant) -> set[str]:
    return {issue_id for (domain, issue_id) in ir.async_get(hass).issues if domain == DOMAIN} & {
        ISSUE_BRIDGE_NOT_ADMIN,
        ISSUE_BRIDGE_OTHER_INSTANCE,
        ISSUE_BRIDGE_REFUSED,
    }


@pytest.fixture
def lamp(hass: HomeAssistant) -> er.RegistryEntry:
    area = ar.async_get(hass).async_create("Living room")
    return add(
        hass,
        "light.lamp",
        name="Lamp",
        area_id=area.id,
        capabilities={"supported_color_modes": ["brightness"]},
    )


# Nothing changes for users who do not export


async def test_nothing_without_an_export(
    hass: HomeAssistant, bridge_hub: FakeBridgeHub, lamp: er.RegistryEntry
) -> None:
    """No catalog, no request, no new connection, no new entity or device."""
    entry = await set_up(hass, bridge_hub)
    await asyncio.sleep(0.05)
    later(hass, 10)
    await hass.async_block_till_done()
    assert bridge_hub.catalogs == []
    assert bridge_hub.connections == 1
    assert not [r for r in bridge_hub.requests if r[1] == "/api/auth/me"]
    assert not bridge(entry).active
    assert bridge(entry)._unsub_listeners == []
    # An empty export where the Hub holds nothing stays idle
    bridge(entry).async_set_export([])
    assert bridge(entry)._unsub_timer is None
    # The Hub's status still reaches the state, for diagnostics
    assert entry.runtime_data.coordinator.data.ha_bridge is not None
    await hass.config_entries.async_unload(entry.entry_id)


async def test_no_catalog_without_the_capability(
    hass: HomeAssistant, lamp: er.RegistryEntry, socket_enabled: None
) -> None:
    """12: firmware without `ha_bridge` gets no catalog, whatever is exported."""
    hub = FakeBridgeHub(capability=False)
    await hub.start()
    try:
        entry = await set_up(hass, hub, lamp)
        await asyncio.sleep(0.05)
        assert hub.catalogs == []
        assert entry.runtime_data.coordinator.data.ha_bridge is None
        await hass.config_entries.async_unload(entry.entry_id)
    finally:
        await hub.close()


# 12.1 and 12.2: the catalog


async def test_catalog_at_every_connect(
    hass: HomeAssistant, bridge_hub: FakeBridgeHub, lamp: er.RegistryEntry
) -> None:
    """12.2: sent at every connect; 12.1: the reconnected socket takes the place back."""
    entry = await set_up(hass, bridge_hub, lamp)
    await acked(entry)
    assert bridge_hub.answers[0]["ok"] is True
    catalog = bridge_hub.catalogs[0]
    assert catalog["instance"] == await bridge(entry).async_instance()
    assert [d["key"] for d in catalog["devices"]] == [lamp.id]
    await until(lambda: bridge(entry).device_ids)
    assert bridge(entry).device_ids == {lamp.id: bridge_hub.ha_devices[lamp.id]["id"]}
    # 12.6: the status event reaches the state
    await until(lambda: (s := entry.runtime_data.coordinator.data.ha_bridge) and s.connected)
    assert entry.runtime_data.coordinator.data.ha_bridge.devices == 1
    first = bridge_hub.bridge
    await bridge_hub.drop_clients()
    await until(lambda: len(bridge_hub.catalogs) == 2)
    await until(lambda: bridge_hub.bridge is not None and bridge_hub.bridge is not first)
    assert bridge_hub.answers[1]["changed"] is False
    await hass.config_entries.async_unload(entry.entry_id)


async def test_a_change_sends_a_new_catalog(
    hass: HomeAssistant, bridge_hub: FakeBridgeHub, lamp: er.RegistryEntry
) -> None:
    """A rename is sent once, gathered; an entity id change only moves the commands."""
    entry = await set_up(hass, bridge_hub, lamp)
    await acked(entry)
    allow_change(entry, bridge_hub)
    registry = er.async_get(hass)
    registry.async_update_entity(lamp.entity_id, name="Reading lamp")
    registry.async_update_entity(lamp.entity_id, name="Reading light")
    await hass.async_block_till_done()
    later(hass, 1.1)
    await until(lambda: len(bridge_hub.catalogs) == 2)
    assert bridge_hub.catalogs[1]["devices"][0]["name"] == "Reading light"
    # A new entity id changes nothing the Hub sees
    registry.async_update_entity(lamp.entity_id, new_entity_id="light.reading")
    hass.states.async_set("light.reading", "on")
    await hass.async_block_till_done()
    later(hass, 1.1)
    await until(lambda: bridge(entry).catalog.devices[0].commands[0].entity_id == "light.reading")
    assert len(bridge_hub.catalogs) == 2
    await hass.config_entries.async_unload(entry.entry_id)


async def test_at_most_one_changed_catalog_every_5_seconds(
    hass: HomeAssistant, bridge_hub: FakeBridgeHub, lamp: er.RegistryEntry
) -> None:
    """12.1: a change within 5 s of the last one waits; a 429 is retried after retry_after."""
    entry = await set_up(hass, bridge_hub, lamp)
    await acked(entry)
    bridge_hub.last_changed_at = None
    now = [1000.0]
    bridge(entry)._clock = lambda: now[0]
    bridge(entry)._last_changed = now[0]
    er.async_get(hass).async_update_entity(lamp.entity_id, name="Desk lamp")
    later(hass, 1.1)
    await hass.async_block_till_done()
    await asyncio.sleep(0.05)
    assert len(bridge_hub.catalogs) == 1  # waits for the rest of the 5 s
    now[0] += 5
    later(hass, 6)
    await until(lambda: len(bridge_hub.catalogs) == 2)
    assert bridge_hub.answers[-1]["changed"] is True
    # The Hub's own clock says it is too soon: 429 with retry_after, then again
    bridge(entry)._last_changed = None
    bridge_hub.last_changed_at = bridge_hub.clock()
    er.async_get(hass).async_update_entity(lamp.entity_id, name="Desk light")
    later(hass, 7.5)
    await until(lambda: len(bridge_hub.answers) == 3)
    assert bridge_hub.answers[-1]["code"] == 429
    assert bridge(entry).last_answer["code"] == 429
    bridge_hub.last_changed_at = None
    later(hass, 7.5 + bridge_hub.answers[-1]["retry_after"] + 0.1)
    await until(lambda: len(bridge_hub.answers) == 4)
    assert bridge_hub.answers[-1]["ok"] is True
    await hass.config_entries.async_unload(entry.entry_id)


async def test_catalog_being_applied(
    hass: HomeAssistant, bridge_hub: FakeBridgeHub, lamp: er.RegistryEntry
) -> None:
    """12.1: 409 with reason "applying" is sent again 2 s later, no repair."""
    bridge_hub.applying = True
    entry = await set_up(hass, bridge_hub, lamp)
    await acked(entry)
    assert bridge_hub.answers[0]["code"] == 409
    assert issues(hass) == set()
    bridge_hub.applying = False
    later(hass, 2.1)
    await until(lambda: len(bridge_hub.answers) == 2)
    assert bridge_hub.answers[1]["ok"] is True
    await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.parametrize("token", [USER_TOKEN, None])
async def test_not_an_admin(
    hass: HomeAssistant, bridge_hub: FakeBridgeHub, lamp: er.RegistryEntry, token: str | None
) -> None:
    """12.1: 403 for a user token or none; a repair says so."""
    entry = await set_up(hass, bridge_hub, lamp, token=token)
    await acked(entry)
    await until(lambda: issues(hass))
    assert issues(hass) == {ISSUE_BRIDGE_NOT_ADMIN}
    await hass.config_entries.async_unload(entry.entry_id)


async def test_auth_turned_off(
    hass: HomeAssistant, bridge_hub: FakeBridgeHub, lamp: er.RegistryEntry
) -> None:
    """12.1: any catalog while authentication is off is refused 403."""
    bridge_hub.auth_enabled = False
    entry = await set_up(hass, bridge_hub, lamp)
    await until(lambda: issues(hass))
    assert issues(hass) == {ISSUE_BRIDGE_NOT_ADMIN}
    await hass.config_entries.async_unload(entry.entry_id)


async def test_another_instance_holds_the_hub(
    hass: HomeAssistant, bridge_hub: FakeBridgeHub, lamp: er.RegistryEntry
) -> None:
    """12.1: 409 with reason "instance" and the stored one; after a forget the catalog passes."""
    bridge_hub.instance, bridge_hub.instance_name = OTHER, "Cottage"
    old = {"name": "Old", "group": "light", "area": None, "commands": []}
    bridge_hub.ha_devices = {"x": {"id": "900", "names": {}, "entry": old}}
    bridge_hub._refresh_snapshot()
    entry = await set_up(hass, bridge_hub, lamp)
    await until(lambda: issues(hass))
    assert issues(hass) == {ISSUE_BRIDGE_OTHER_INSTANCE}
    issue = ir.async_get(hass).async_get_issue(DOMAIN, ISSUE_BRIDGE_OTHER_INSTANCE)
    assert issue is not None
    assert issue.translation_placeholders["stored"] == f"Cottage ({OTHER})"
    assert bridge_hub.answers[0]["reason"] == "instance"
    await bridge_hub.forget()
    await until(lambda: bridge_hub.answers[-1].get("ok") is True)
    await until(lambda: not issues(hass))
    await hass.config_entries.async_unload(entry.entry_id)


async def test_refusals_raise_a_repair_until_a_catalog_passes(
    hass: HomeAssistant, bridge_hub: FakeBridgeHub
) -> None:
    """12.2: 400 with every clash, 413 and 500; the repair goes with the next accepted one."""
    tv = add(hass, "switch.tv", name="lg oled tv")
    entry = await set_up(hass, bridge_hub, tv)
    await until(lambda: issues(hass))
    issue = ir.async_get(hass).async_get_issue(DOMAIN, ISSUE_BRIDGE_REFUSED)
    assert issue is not None
    assert "LG OLED TV" not in issue.translation_placeholders["error"]
    assert "lg oled tv (Hub device 70321456)" in issue.translation_placeholders["error"]
    for flag, code in (("store_too_large", 413), ("store_full", 500)):
        setattr(bridge_hub, flag, True)
        allow_change(entry, bridge_hub)
        er.async_get(hass).async_update_entity(tv.entity_id, name=f"Telly {code}")
        later(hass, 1.1)
        await until(lambda code=code: bridge_hub.answers[-1].get("code") == code)
        await until(
            lambda code=code: (
                str(code)
                in ir.async_get(hass)
                .async_get_issue(DOMAIN, ISSUE_BRIDGE_REFUSED)
                .translation_placeholders["error"]
            )
        )
        setattr(bridge_hub, flag, False)
    allow_change(entry, bridge_hub)
    er.async_get(hass).async_update_entity(tv.entity_id, name="Telly")
    later(hass, 1.1)
    await until(lambda: bridge_hub.answers[-1].get("ok") is True)
    await until(lambda: not issues(hass))
    await hass.config_entries.async_unload(entry.entry_id)


async def test_a_clash_with_a_new_device(hass: HomeAssistant, bridge_hub: FakeBridgeHub) -> None:
    """12.2: a name equal to the id a new entry will get; that clash's device is null."""
    first = bridge_hub.next_id
    # In the catalog's order the three are new devices `first`, `first + 1` and `first + 2`
    number = add(hass, "switch.number", name=str(first + 2))
    radio = add(hass, "switch.radio", name="Radio")
    zed = add(hass, "switch.zed", name="Zed")
    entry = await set_up(hass, bridge_hub, number, radio, zed)
    await until(lambda: issues(hass))
    assert bridge_hub.answers[-1]["clashes"] == [
        {"key": number.id, "name": str(first + 2), "device": None}
    ]
    issue = ir.async_get(hass).async_get_issue(DOMAIN, ISSUE_BRIDGE_REFUSED)
    assert issue is not None
    assert f"{first + 2} (the id of a new device)" in issue.translation_placeholders["error"]
    assert "None" not in issue.translation_placeholders["error"]
    await hass.config_entries.async_unload(entry.entry_id)


async def test_never_a_frame_too_large(
    hass: HomeAssistant, bridge_hub: FakeBridgeHub, lamp: er.RegistryEntry
) -> None:
    """12.2 Size: a catalog over the limit is not sent; a repair says why."""
    with patch("custom_components.harmony_ng.bridge.MAX_FRAME", 100):
        entry = await set_up(hass, bridge_hub, lamp)
        await until(lambda: issues(hass))
    assert issues(hass) == {ISSUE_BRIDGE_REFUSED}
    assert bridge_hub.catalogs == []
    assert bridge_hub.connections == 1
    await hass.config_entries.async_unload(entry.entry_id)


async def test_kept_names(
    hass: HomeAssistant, bridge_hub: FakeBridgeHub, lamp: er.RegistryEntry
) -> None:
    """12.2: a name the Hub kept is used from then on, and stored."""
    entry = await set_up(hass, bridge_hub, lamp)
    await acked(entry)
    await hass.config_entries.async_unload(entry.entry_id)
    # As if the Hub had stored another name first (a restored backup, 12.2)
    bridge_hub.ha_devices[lamp.id]["names"]["toggle"] = "Toggle"
    await hass.config_entries.async_setup(entry.entry_id)
    await until(lambda: len(bridge_hub.answers) == 2)
    assert bridge_hub.answers[1]["keptNames"] == [
        {"key": lamp.id, "command": "toggle", "name": "Toggle", "sent": "PowerToggle"}
    ]
    await until(lambda: bridge(entry).catalog.devices[0].commands[0].name == "Toggle")
    await hass.config_entries.async_unload(entry.entry_id)
    await hass.config_entries.async_setup(entry.entry_id)
    await until(lambda: len(bridge_hub.answers) == 3)
    assert bridge_hub.catalogs[2]["devices"][0]["commands"][0]["name"] == "Toggle"
    assert bridge_hub.answers[2]["keptNames"] == []
    await hass.config_entries.async_unload(entry.entry_id)


async def test_an_empty_export_takes_everything_out(
    hass: HomeAssistant, bridge_hub: FakeBridgeHub, lamp: er.RegistryEntry
) -> None:
    """12.2: an empty list takes every entry out; after that the bridge is idle again."""
    entry = await set_up(hass, bridge_hub, lamp)
    await acked(entry)
    allow_change(entry, bridge_hub)
    # As the options flow does: the options, then the bridge
    hass.config_entries.async_update_entry(entry, options={CONF_EXPORT: []})
    bridge(entry).async_set_export([])
    await until(lambda: len(bridge_hub.answers) == 2)
    assert bridge_hub.catalogs[1]["devices"] == []
    assert bridge_hub.ha_devices == {}
    await until(lambda: not bridge(entry).active)
    await bridge_hub.drop_clients()
    await until(lambda: bridge_hub.connections == 2)
    await asyncio.sleep(0.05)
    assert len(bridge_hub.catalogs) == 2
    await hass.config_entries.async_unload(entry.entry_id)
    # Stored: a restart stays idle too
    await hass.config_entries.async_setup(entry.entry_id)
    await asyncio.sleep(0.05)
    assert len(bridge_hub.catalogs) == 2
    await hass.config_entries.async_unload(entry.entry_id)


async def test_exported_devices_are_not_hub_devices_here(
    hass: HomeAssistant, bridge_hub: FakeBridgeHub, lamp: er.RegistryEntry
) -> None:
    """12.3: the Hub lists them in its inventory; they get no device or entity here."""
    entry = await set_up(hass, bridge_hub, lamp)
    await acked(entry)
    coordinator = entry.runtime_data.coordinator
    await coordinator.async_refresh()
    device_id = bridge_hub.ha_devices[lamp.id]["id"]
    assert coordinator.data.inventory.device(device_id) is None
    assert coordinator.data.inventory.devices
    assert (
        dr.async_get(hass).async_get_device_by_identifier(
            (DOMAIN, coordinator.child_identifier(device_id)), entry.entry_id
        )
        is None
    )
    await hass.config_entries.async_unload(entry.entry_id)


# 12.4: commands


async def test_commands_call_services(
    hass: HomeAssistant, bridge_hub: FakeBridgeHub, lamp: er.RegistryEntry
) -> None:
    """Every kind: a button, a switch, a slider value, a select value, a grouped scene."""
    tv = add(
        hass,
        "media_player.tv",
        features=Feature.TURN_ON | Feature.SELECT_SOURCE | Feature.VOLUME_MUTE,
        capabilities={"source_list": ["HDMI 1", "HDMI 2"]},
    )
    movie = add(hass, "scene.movie", name="Movie", state="unknown")
    hass.states.async_set("media_player.tv", "on", {"is_volume_muted": False})
    calls: dict[str, list[ServiceCall]] = {
        f"{domain}.{service}": async_mock_service(hass, domain, service)
        for domain, service in (
            ("light", "toggle"),
            ("light", "turn_on"),
            ("media_player", "select_source"),
            ("media_player", "volume_mute"),
            ("scene", "turn_on"),
        )
    }
    entry = await set_up(hass, bridge_hub, lamp, tv, movie)
    await acked(entry)
    assert (await bridge_hub.command(lamp.id, "toggle")) == {
        "action": "ha_command_result",
        "requestId": bridge_hub.results[-1]["requestId"],
        "ok": True,
    }
    assert calls["light.toggle"][0].data == {"entity_id": "light.lamp"}
    assert (await bridge_hub.command(lamp.id, "brightness", value=0.6))["ok"] is True
    assert calls["light.turn_on"][0].data["brightness_pct"] == 60
    assert (await bridge_hub.command(tv.id, "input", value="HDMI 2"))["ok"] is True
    assert calls["media_player.select_source"][0].data["source"] == "HDMI 2"
    assert (await bridge_hub.command(tv.id, "mute"))["ok"] is True
    assert calls["media_player.volume_mute"][0].data["is_volume_muted"] is True
    scenes = next(key for key in bridge_hub.ha_devices if key.startswith("area:"))
    assert (await bridge_hub.command(scenes, movie.id, origin="remote"))["ok"] is True
    assert calls["scene.turn_on"][0].data == {"entity_id": "scene.movie"}
    await hass.config_entries.async_unload(entry.entry_id)


async def test_command_errors(
    hass: HomeAssistant, bridge_hub: FakeBridgeHub, lamp: er.RegistryEntry
) -> None:
    """12.4: ok false with an error; every command gets its one answer."""
    async_mock_service(hass, "light", "turn_on", raise_exception=HomeAssistantError("bulb gone"))
    entry = await set_up(hass, bridge_hub, lamp)
    await acked(entry)

    async def error(device: str, command: str, value: Any = None) -> str:
        if device not in bridge_hub.ha_devices:
            bridge_hub.ha_devices[device] = {"id": "999", "names": {}, "entry": {}}
        result = await bridge_hub.command(device, command, value=value)
        assert result is not None
        assert result["ok"] is False
        return result["error"]

    assert await error(lamp.id, "on") == "bulb gone"
    assert await error(lamp.id, "brightness", 7) == "value out of range"
    assert await error(lamp.id, "brightness") == "value out of range"
    assert await error(lamp.id, "nope") == "command nope of Lamp is not exported"
    assert await error("ghost", "on") == "device ghost is not exported"
    # No toggle service registered: Home Assistant's own error
    assert "light.toggle" in await error(lamp.id, "toggle")
    hass.states.async_set("light.lamp", "unavailable")
    assert await error(lamp.id, "on") == "Entity light.lamp is unavailable"
    hass.states.async_remove("light.lamp")
    assert await error(lamp.id, "on") == "Entity light.lamp not found"
    assert len(bridge_hub.results) == 8
    assert bridge_hub.late_results == []
    await hass.config_entries.async_unload(entry.entry_id)


async def test_one_device_in_order_answered_within_1_5_s(
    hass: HomeAssistant, bridge_hub: FakeBridgeHub, lamp: er.RegistryEntry
) -> None:
    """12.4: a device's commands run one after the other; a slow one answers "still running"."""
    desk = add(hass, "switch.desk")
    release = asyncio.Event()
    order: list[str] = []

    async def slow(call: ServiceCall) -> None:
        order.append(f"start {call.service}")
        await release.wait()
        order.append(f"end {call.service}")

    async def quick(call: ServiceCall) -> None:
        order.append(f"{call.domain} {call.service}")

    hass.services.async_register("light", "turn_on", slow)
    hass.services.async_register("light", "turn_off", quick)
    entry = await set_up(hass, bridge_hub, lamp, desk)
    # After setup: the integration loads the switch component, which registers its own
    hass.services.async_register("switch", "turn_on", quick)
    await acked(entry)
    # The fake waits longer than the Hub's 2 s: time is moved by hand below
    first = asyncio.create_task(bridge_hub.command(lamp.id, "on", wait=30))
    await until(lambda: order == ["start turn_on"])
    # Another device does not wait
    assert (await bridge_hub.command(desk.id, "on"))["ok"] is True
    assert order == ["start turn_on", "switch turn_on"]
    later(hass, 1.6)
    late = await first
    assert late is not None
    assert (late["ok"], late["error"]) == (False, "still running")
    # The call goes on; the device's next command waits for it
    second = asyncio.create_task(bridge_hub.command(lamp.id, "off", wait=30))
    third = asyncio.create_task(bridge_hub.command(lamp.id, "off", wait=30))
    await asyncio.sleep(0.05)
    assert order == ["start turn_on", "switch turn_on"]
    release.set()
    assert (await second)["ok"] is True
    assert (await third)["ok"] is True
    assert order == [
        "start turn_on",
        "switch turn_on",
        "end turn_on",
        "light turn_off",
        "light turn_off",
    ]
    # A command waiting behind a slow one is answered within 1.5 s of its arrival too
    release.clear()
    slow_again = asyncio.create_task(bridge_hub.command(lamp.id, "on", wait=30))
    queued = asyncio.create_task(bridge_hub.command(lamp.id, "off", wait=30))
    await until(lambda: order[-1] == "start turn_on")
    await asyncio.sleep(0.05)
    later(hass, 1.6)
    assert (await slow_again)["error"] == "still running"
    assert (await queued)["error"] == "still running"
    release.set()
    await until(lambda: order[-1] == "light turn_off")
    # The slow call's own result is never sent: one answer per command
    assert bridge_hub.late_results == []
    await hass.config_entries.async_unload(entry.entry_id)


async def test_a_result_for_a_bridge_that_left(
    hass: HomeAssistant, bridge_hub: FakeBridgeHub, lamp: er.RegistryEntry
) -> None:
    """12.5: the Hub answers 503 itself; the late result is dropped quietly."""
    release = asyncio.Event()

    async def slow(_: ServiceCall) -> None:
        await release.wait()

    hass.services.async_register("light", "turn_on", slow)
    entry = await set_up(hass, bridge_hub, lamp)
    await acked(entry)
    waiting = asyncio.create_task(bridge_hub.command(lamp.id, "on"))
    await asyncio.sleep(0.05)
    await bridge_hub.drop_clients()
    assert (await waiting)["code"] == 503
    later(hass, 1.6)
    release.set()
    await hass.async_block_till_done()
    await hass.config_entries.async_unload(entry.entry_id)


async def test_frames_after_unload_are_ignored(
    hass: HomeAssistant, bridge_hub: FakeBridgeHub, lamp: er.RegistryEntry
) -> None:
    """Unloading stops the bridge: no handler, no timer, no listener."""
    entry = await set_up(hass, bridge_hub, lamp)
    await acked(entry)
    the_bridge = bridge(entry)
    await hass.config_entries.async_unload(entry.entry_id)
    assert the_bridge._unsub_listeners == []
    the_bridge._handle_frame({"type": "ha_command"})
    the_bridge._handle_frame({"type": "other"})


async def test_removing_the_entry_drops_the_store(
    hass: HomeAssistant, bridge_hub: FakeBridgeHub, lamp: er.RegistryEntry, hass_storage: dict
) -> None:
    entry = await set_up(hass, bridge_hub, lamp)
    await acked(entry)
    key = f"{DOMAIN}.bridge.{entry.entry_id}"
    await until(lambda: key in hass_storage)
    assert hass_storage[key]["data"]["hub_holds"] is True
    await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()
    assert key not in hass_storage


# The same bridge on the fake transport: answers a real Hub does not give easily


@pytest.fixture
def bridge_transport(fake_transport: FakeTransport) -> FakeTransport:
    """The fake transport of a Hub with the `ha_bridge` capability."""
    hub = fake_transport.snapshot.hub
    fake_transport.snapshot = replace(
        fake_transport.snapshot, hub=replace(hub, capabilities=hub.capabilities | {"ha_bridge"})
    )
    return fake_transport


async def set_up_fake(
    hass: HomeAssistant, entry: MockConfigEntry, *exported: str
) -> MockConfigEntry:
    entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(entry, options={CONF_EXPORT: list(exported)})
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


async def test_connection_lost_while_sending(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    bridge_transport: FakeTransport,
    lamp: er.RegistryEntry,
) -> None:
    """No answer: nothing is stored and no repair; the next connect sends it again."""
    # No reply in time, the socket still up: sent again 5 s later
    bridge_transport.bridge_replies = [
        HarmonyNgConnectionError("ha_catalog: no reply within 30.0 s"),
        HarmonyNgConnectionError("down"),
    ]
    entry = await set_up_fake(hass, mock_config_entry, lamp.id)
    await until(lambda: bridge_transport.bridge_requests)
    assert bridge(entry).last_answer is None
    assert issues(hass) == set()
    later(hass, 5.1)
    await until(lambda: len(bridge_transport.bridge_requests) == 2)
    # The socket dropped: nothing until the next connect
    bridge_transport.drop()
    await hass.async_block_till_done()
    later(hass, 5.1)
    await hass.async_block_till_done()
    assert len(bridge_transport.bridge_requests) == 2
    bridge_transport.restore()
    await until(lambda: len(bridge_transport.bridge_requests) == 3)
    await until(lambda: bridge(entry).catalog is not None)
    await hass.config_entries.async_unload(entry.entry_id)


async def test_odd_answers(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    bridge_transport: FakeTransport,
    lamp: er.RegistryEntry,
) -> None:
    """A 429 without retry_after waits 5 s; malformed kept names are skipped."""
    bridge_transport.bridge_replies = [
        {"type": "ack", "ok": False, "code": 429, "error": "too soon"},
        {
            "type": "ack",
            "ok": True,
            "changed": True,
            "devices": [{"key": lamp.id, "deviceId": "21"}, {"key": "no id"}],
            "keptNames": [{"key": "ghost", "command": "on", "name": "X"}, "junk"],
        },
    ]
    entry = await set_up_fake(hass, mock_config_entry, lamp.id)
    await until(lambda: bridge(entry).last_answer)
    later(hass, 5.1)
    await until(lambda: bridge(entry).catalog is not None)
    assert bridge(entry).device_ids == {lamp.id: "21"}
    assert "ghost" not in bridge(entry)._names
    await hass.config_entries.async_unload(entry.entry_id)


async def test_entities_left_out(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    bridge_transport: FakeTransport,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """An export of nothing the Hub can take sends nothing while the Hub holds nothing."""
    entry = await set_up_fake(hass, mock_config_entry, "0" * 32)
    await until(lambda: bridge(entry).left_out)
    assert "is not exported to the Hub: not in the entity registry" in caplog.text
    assert bridge_transport.bridge_requests == []
    with pytest.raises(RuntimeError):
        HaBridge(hass, entry, bridge_transport).build()
    await hass.config_entries.async_unload(entry.entry_id)


async def test_unload_with_a_command_running(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    bridge_transport: FakeTransport,
    lamp: er.RegistryEntry,
) -> None:
    """Unloading cancels the running command and its 1.5 s timer; nothing is sent after."""
    release = asyncio.Event()

    async def slow(_: ServiceCall) -> None:
        await release.wait()

    hass.services.async_register("light", "turn_on", slow)
    entry = await set_up_fake(hass, mock_config_entry, lamp.id)
    await until(lambda: bridge(entry).catalog is not None)
    bridge_transport.on_bridge_frame(
        {"type": "ha_command", "requestId": "abcd1234", "deviceKey": lamp.id, "commandKey": "on"}
    )
    bridge_transport.on_bridge_frame({"type": "ha_command", "deviceKey": lamp.id})
    await asyncio.sleep(0.01)
    await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert bridge_transport.bridge_sent == []


# The options step "Export to Harmony-NG"


async def open_export(hass: HomeAssistant, entry: MockConfigEntry) -> dict[str, Any]:
    result = await hass.config_entries.options.async_init(entry.entry_id)
    return await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "export"}
    )


@pytest.fixture
def admin_entry(mock_config_entry: MockConfigEntry) -> MockConfigEntry:
    """The fixture Hub's entry, with a token."""
    return MockConfigEntry(
        domain=DOMAIN,
        unique_id=mock_config_entry.unique_id,
        title=mock_config_entry.title,
        data={**mock_config_entry.data, CONF_TOKEN: ADMIN_TOKEN},
        version=1,
        minor_version=2,
    )


async def test_export_step_needs_firmware_and_an_admin(
    hass: HomeAssistant,
    admin_entry: MockConfigEntry,
    mock_config_entry: MockConfigEntry,
    fake_transport: FakeTransport,
) -> None:
    """12.1: the firmware must have the bridge; the token must be an admin's, auth on."""
    # Not loaded
    admin_entry.add_to_hass(hass)
    assert (await open_export(hass, admin_entry))["reason"] == "not_loaded"
    assert await hass.config_entries.async_setup(admin_entry.entry_id)
    await hass.async_block_till_done()
    # Firmware without the bridge
    assert (await open_export(hass, admin_entry))["reason"] == "bridge_firmware_too_old"
    await hass.config_entries.async_unload(admin_entry.entry_id)


@pytest.mark.parametrize(
    ("token", "auth", "reason"),
    [
        (None, None, "bridge_needs_admin"),
        (ADMIN_TOKEN, AuthInfo(auth_enabled=False, authenticated=False, username=None, role="admin"), "bridge_auth_off"),
        (ADMIN_TOKEN, AuthInfo(auth_enabled=True, authenticated=True, username="u", role="user"), "bridge_needs_admin"),
        (ADMIN_TOKEN, HarmonyNgConnectionError("down"), "cannot_connect"),
    ],
)  # fmt: skip
async def test_export_step_refused(
    hass: HomeAssistant,
    admin_entry: MockConfigEntry,
    bridge_transport: FakeTransport,
    token: str | None,
    auth: AuthInfo | Exception | None,
    reason: str,
) -> None:
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=admin_entry.unique_id,
        title=admin_entry.title,
        data={**admin_entry.data, CONF_TOKEN: token},
        version=1,
        minor_version=2,
    )
    entry = await set_up_fake(hass, entry)
    if isinstance(auth, Exception):
        bridge_transport.errors["auth_me"] = auth
    elif auth is not None:
        bridge_transport.auth = auth
    result = await open_export(hass, entry)
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == reason
    await hass.config_entries.async_unload(entry.entry_id)


async def test_export_step_checks_what_the_hub_would_refuse(
    hass: HomeAssistant,
    admin_entry: MockConfigEntry,
    bridge_transport: FakeTransport,
    lamp: er.RegistryEntry,
) -> None:
    """No unique id, this integration's own entities, what cannot be exported, size, names."""
    entry = await set_up_fake(hass, admin_entry)
    hass.states.async_set("light.yaml_only", "on")
    own = next(
        e.entity_id
        for e in er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)
        if e.domain == "button"
    )
    clash = add(hass, "switch.soundbar", name="SOUNDBAR")
    bare = add(hass, "cover.bare")

    async def problems(*entity_ids: str) -> str:
        result = await open_export(hass, entry)
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {CONF_EXPORT: list(entity_ids)}
        )
        assert result["type"] is FlowResultType.FORM
        assert result["errors"] == {"base": "export_refused"}
        return result["description_placeholders"]["problems"]

    assert "light.yaml_only has no unique id" in await problems("light.yaml_only")
    assert f"{own} belongs to this integration" in await problems(own)
    assert await problems(bare.entity_id) == "cover.bare: offers no command"
    assert await problems(clash.entity_id) == "SOUNDBAR is already a Hub device (Soundbar)"
    with patch("custom_components.harmony_ng.config_flow.MAX_FRAME", 100):
        assert "more than the 100 the Hub takes" in await problems(lamp.entity_id)
    assert bridge_transport.bridge_requests == []
    assert entry.options == {CONF_EXPORT: []}
    await hass.config_entries.async_unload(entry.entry_id)


async def test_export_step_sends_the_catalog_without_a_reload(
    hass: HomeAssistant, bridge_hub: FakeBridgeHub, lamp: er.RegistryEntry
) -> None:
    """The chosen entities reach the Hub on the same connection; removing them takes them out."""
    entry = await set_up(hass, bridge_hub)
    runtime = entry.runtime_data
    result = await open_export(hass, entry)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "export"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_EXPORT: [lamp.entity_id]}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options == {CONF_EXPORT: [lamp.id]}
    await until(lambda: bridge_hub.answers)
    assert bridge_hub.answers[0]["ok"] is True
    await hass.async_block_till_done()
    assert entry.runtime_data is runtime
    assert bridge_hub.connections == 1
    # The form shows the current export
    result = await open_export(hass, entry)
    schema = result["data_schema"]
    assert schema is not None
    (key,) = schema.schema
    assert key.description == {"suggested_value": [lamp.entity_id]}
    # An emptied selector may send no value at all: that is an empty export
    allow_change(entry, bridge_hub)
    result = await hass.config_entries.options.async_configure(result["flow_id"], {})
    assert entry.options == {CONF_EXPORT: []}
    await until(lambda: len(bridge_hub.answers) == 2)
    assert bridge_hub.ha_devices == {}
    await hass.config_entries.async_unload(entry.entry_id)


async def test_held_step_keys_never_step_after_the_release(
    hass: HomeAssistant, bridge_hub: FakeBridgeHub, lamp: er.RegistryEntry
) -> None:
    """12.4 Held keys: ticks queued behind a slow step are dropped, the running one finishes."""
    release = asyncio.Event()
    steps: list[int] = []

    async def slow(call: ServiceCall) -> None:
        steps.append(call.data["brightness_step_pct"])
        await release.wait()

    hass.services.async_register("light", "turn_on", slow)
    entry = await set_up(hass, bridge_hub, lamp)
    await acked(entry)
    first = asyncio.create_task(bridge_hub.command(lamp.id, "bright_up", wait=30))
    await until(lambda: steps == [10])
    # The Hub sends the next tick only when the previous one is answered; here the
    # remote's ticks arrive while the first is still running
    ticks = [
        asyncio.create_task(bridge_hub.command(lamp.id, "bright_up", wait=30)) for _ in range(3)
    ]
    await asyncio.sleep(0.05)
    later(hass, 1.6)
    assert (await first)["error"] == "still running"
    assert [(await tick)["error"] for tick in ticks] == ["device busy"] * 3
    release.set()
    await hass.async_block_till_done()
    # Only the step that had started ran
    assert steps == [10]
    # A command that is not a step still runs after its "still running"
    release.clear()
    toggles: list[str] = []

    async def toggle(call: ServiceCall) -> None:
        toggles.append(call.service)

    hass.services.async_register("light", "toggle", toggle)
    first = asyncio.create_task(bridge_hub.command(lamp.id, "bright_down", wait=30))
    await until(lambda: steps == [10, -10])
    queued = asyncio.create_task(bridge_hub.command(lamp.id, "toggle", wait=30))
    await asyncio.sleep(0.05)
    later(hass, 1.6)
    assert (await first)["error"] == "still running"
    assert (await queued)["error"] == "still running"
    release.set()
    await until(lambda: toggles == ["toggle"])
    await hass.config_entries.async_unload(entry.entry_id)


async def test_bridge_status_in_diagnostics(
    hass: HomeAssistant, bridge_hub: FakeBridgeHub, lamp: er.RegistryEntry
) -> None:
    """12.6 on the Hub's side, the export and the last answer on the integration's."""
    entry = await set_up(hass, bridge_hub, lamp)
    await acked(entry)
    await until(lambda: (s := entry.runtime_data.coordinator.data.ha_bridge) and s.connected)
    data = await async_get_config_entry_diagnostics(hass, entry)
    status = data["state"]["ha_bridge"]
    assert status["connected"] is True
    assert status["instance"] == await bridge(entry).async_instance()
    assert status["devices"] == 1
    assert data["bridge"]["exported"] == 1
    assert data["bridge"]["devices"] == 1
    assert data["bridge"]["device_ids"] == {lamp.id: bridge_hub.ha_devices[lamp.id]["id"]}
    assert data["bridge"]["last_answer"]["ok"] is True
    await hass.config_entries.async_unload(entry.entry_id)


async def test_profiles_survive_a_restart(hass: HomeAssistant, bridge_hub: FakeBridgeHub) -> None:
    """A media player off or not loaded after a restart keeps its commands on the Hub."""
    tv = add(
        hass,
        "media_player.tv",
        features=Feature.TURN_ON | Feature.TURN_OFF | Feature.SELECT_SOURCE,
        capabilities={"source_list": ["HDMI 1", "HDMI 2"]},
    )
    entry = await set_up(hass, bridge_hub, tv)
    await acked(entry)
    first = bridge_hub.catalogs[0]
    await hass.config_entries.async_unload(entry.entry_id)
    # Restarted: the integration behind the TV has not loaded it yet, and then it is off
    er.async_get(hass).async_update_entity(
        tv.entity_id, supported_features=int(Feature.TURN_ON), capabilities=None
    )
    hass.states.async_set("media_player.tv", "unavailable")
    bridge_hub.last_changed_at = None
    await hass.config_entries.async_setup(entry.entry_id)
    await until(lambda: len(bridge_hub.answers) == 2)
    assert bridge_hub.catalogs[1]["devices"] == first["devices"]
    assert bridge_hub.answers[1]["changed"] is False
    await hass.config_entries.async_unload(entry.entry_id)


def test_every_command_names_a_real_service() -> None:
    """The service of every command is one its domain declares (its services.yaml)."""
    declared: dict[str, set[str]] = {}
    for domain in (*_SPECS, *_RUN_SERVICE):
        component = importlib.import_module(f"homeassistant.components.{domain}")
        path = Path(component.__file__).parent / "services.yaml"
        declared[domain] = set(load_yaml_dict(str(path)))
    for domain, specs in _SPECS.items():
        for spec in specs:
            assert spec.service in declared[domain], (domain, spec.service)
    for domain, service in _RUN_SERVICE.items():
        assert service in declared[domain], (domain, service)


async def test_a_retry_waits_for_retry_after(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    bridge_transport: FakeTransport,
    lamp: er.RegistryEntry,
) -> None:
    """A change planned before a 429 waits for retry_after too, so no second 429 comes."""
    entry = await set_up_fake(hass, mock_config_entry, lamp.id)
    await until(lambda: bridge(entry).catalog is not None)
    the_bridge = bridge(entry)
    # The Hub's retry_after is the only wait here, not the bridge's own 5 s
    the_bridge._last_changed = None
    the_bridge._schedule(1.0)
    catalog = the_bridge.catalog
    assert catalog is not None
    await the_bridge._answer(
        catalog, catalog.to_json(), {"ok": False, "code": 429, "retry_after": 4}
    )
    sent = len(bridge_transport.bridge_requests)
    er.async_get(hass).async_update_entity(lamp.entity_id, name="Desk lamp")
    later(hass, 1.1)
    await hass.async_block_till_done()
    assert len(bridge_transport.bridge_requests) == sent
    later(hass, 4.1)
    await until(lambda: len(bridge_transport.bridge_requests) == sent + 1)
    await hass.config_entries.async_unload(entry.entry_id)


async def test_names_of_commands_that_left_stay_taken(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    bridge_transport: FakeTransport,
) -> None:
    """12.2: the Hub may keep a removed command and its name; a new one gets another name."""
    movie = add(hass, "scene.movie", name="Movie", state="unknown")
    film = add(hass, "script.film", name="Movie", state="off")
    entry = await set_up_fake(hass, mock_config_entry, movie.id)
    await until(lambda: bridge(entry).catalog is not None)
    hass.config_entries.async_update_entry(entry, options={CONF_EXPORT: [film.id]})
    bridge(entry)._last_changed = None
    bridge(entry).async_set_export([film.id])
    await until(lambda: len(bridge_transport.bridge_requests) == 2)
    (device,) = bridge_transport.bridge_requests[1][1]["devices"]
    assert [c["name"] for c in device["commands"]] == ["Movie 2"]
    await until(lambda: bridge(entry)._names["area:none:run"].get(film.id) == "Movie 2")
    assert bridge(entry)._names["area:none:run"][movie.id] == "Movie"
    await hass.config_entries.async_unload(entry.entry_id)


async def test_a_failed_setup_stops_the_bridge(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    bridge_transport: FakeTransport,
    lamp: er.RegistryEntry,
) -> None:
    """The bridge's listeners go with a setup that fails after the bridge started."""
    started: list[HaBridge] = []
    setup = HaBridge.async_setup

    async def keep(self: HaBridge) -> None:
        started.append(self)
        await setup(self)

    mock_config_entry.add_to_hass(hass)
    hass.config_entries.async_update_entry(mock_config_entry, options={CONF_EXPORT: [lamp.id]})
    with (
        patch.object(HaBridge, "async_setup", keep),
        patch.object(
            hass.config_entries,
            "async_forward_entry_setups",
            side_effect=ConfigEntryNotReady("platforms"),
        ),
    ):
        await hass.config_entries.async_setup(mock_config_entry.entry_id)
        await hass.async_block_till_done()
    (the_bridge,) = started
    assert the_bridge._unsub_listeners == []
    assert bridge_transport.on_bridge_frame is None


async def test_a_hung_call_does_not_block_the_device(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    bridge_transport: FakeTransport,
    lamp: er.RegistryEntry,
) -> None:
    """A command waits at most 10 s for the device's previous one."""
    release = asyncio.Event()
    calls: list[str] = []

    async def hung(call: ServiceCall) -> None:
        calls.append(call.service)
        await release.wait()

    async def quick(call: ServiceCall) -> None:
        calls.append(call.service)

    hass.services.async_register("light", "turn_on", hung)
    hass.services.async_register("light", "turn_off", quick)
    entry = await set_up_fake(hass, mock_config_entry, lamp.id)
    await until(lambda: bridge(entry).catalog is not None)
    for request_id, command in (("aaaa1111", "on"), ("bbbb2222", "off")):
        bridge_transport.on_bridge_frame(
            {"type": "ha_command", "requestId": request_id, "deviceKey": lamp.id,
             "commandKey": command}
        )  # fmt: skip
    await until(lambda: calls == ["turn_on"])
    later(hass, 1.6)
    await until(lambda: len(bridge_transport.bridge_sent) == 2)
    assert {f["error"] for f in bridge_transport.bridge_sent} == {"still running"}
    later(hass, 10.1)
    await until(lambda: calls == ["turn_on", "turn_off"])
    release.set()
    await hass.config_entries.async_unload(entry.entry_id)


async def test_a_409_is_read_by_its_reason(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    bridge_transport: FakeTransport,
    lamp: er.RegistryEntry,
) -> None:
    """12.2: the reason tells the two 409s apart, never the error text."""
    bridge_transport.bridge_replies = [
        {"type": "ack", "ok": False, "code": 409, "error": "catalog being applied"},
    ]
    entry = await set_up_fake(hass, mock_config_entry, lamp.id)
    await until(lambda: issues(hass))
    # Without a reason it is no retry, whatever the text says: a repair shows it
    assert issues(hass) == {ISSUE_BRIDGE_REFUSED}
    issue = ir.async_get(hass).async_get_issue(DOMAIN, ISSUE_BRIDGE_REFUSED)
    assert issue is not None
    assert issue.translation_placeholders["error"] == "409: catalog being applied"
    later(hass, 2.1)
    await hass.async_block_till_done()
    assert len(bridge_transport.bridge_requests) == 1
    await hass.config_entries.async_unload(entry.entry_id)
