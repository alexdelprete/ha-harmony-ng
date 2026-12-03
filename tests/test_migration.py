"""Entries from before version 1.2, when the integration still had an MQTT transport."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from pytest_homeassistant.common import MockConfigEntry

from custom_components.harmony_ng import async_remove_config_entry_device
from custom_components.harmony_ng.const import (
    CONF_TOKEN,
    DOMAIN,
    ISSUE_HOST_MISSING,
    SERVICE_ACTIVITY_CANCEL,
)
from custom_components.harmony_ng.diagnostics import async_get_config_entry_diagnostics
from custom_components.harmony_ng.pyharmonyng import HubStatus
from homeassistant.config_entries import SOURCE_ZEROCONF, ConfigEntryState
from homeassistant.const import ATTR_DEVICE_ID, CONF_HOST, CONF_PORT
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import device_registry as dr, entity_registry as er, issue_registry as ir

from .conftest import HOST, HUB_ID, FakeTransport
from .pyharmonyng.conftest import load_json
from .test_config_flow import zeroconf_info

MQTT_DATA = {
    CONF_HOST: HOST,
    CONF_PORT: 8089,
    CONF_TOKEN: "pat_secret",
    "transport": "mqtt",
    "mqtt_base_topic": "harmony/hub",
}


def old_entry(data: dict[str, Any]) -> MockConfigEntry:
    """Return an entry as version 1.1 stored it."""
    return MockConfigEntry(
        domain=DOMAIN,
        unique_id=HUB_ID,
        title="Living Room Hub",
        data=data,
        version=1,
        minor_version=1,
    )


def registry_identity(hass: HomeAssistant, entry_id: str) -> dict[str, tuple[Any, ...]]:
    """Return every entity of the entry with its unique id and device."""
    return {
        entity.entity_id: (entity.unique_id, entity.device_id, entity.disabled_by)
        for entity in er.async_entries_for_config_entry(er.async_get(hass), entry_id)
    }


def device_identity(hass: HomeAssistant, entry_id: str) -> dict[str, frozenset[Any]]:
    """Return every device of the entry with its identifiers."""
    return {
        device.id: frozenset(device.identifiers)
        for device in dr.async_entries_for_config_entry(dr.async_get(hass), entry_id)
    }


async def test_mqtt_entry_becomes_an_api_entry_with_the_same_entities(
    hass: HomeAssistant, mock_config_entry: MockConfigEntry, fake_transport: FakeTransport
) -> None:
    """The entities an MQTT entry had are the ones it has after the migration."""
    entry = mock_config_entry
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    entities = registry_identity(hass, entry.entry_id)
    devices = device_identity(hass, entry.entry_id)
    assert entities
    await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()

    # The same entry as an MQTT entry of version 1.1 left it
    hass.config_entries.async_update_entry(entry, data=MQTT_DATA, minor_version=1)
    removed: list[str] = []
    with patch.object(
        er.EntityRegistry, "async_remove", side_effect=removed.append, autospec=False
    ):
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.LOADED
    assert (entry.version, entry.minor_version) == (1, 2)
    assert dict(entry.data) == {CONF_HOST: HOST, CONF_PORT: 8089, CONF_TOKEN: "pat_secret"}
    assert registry_identity(hass, entry.entry_id) == entities
    assert device_identity(hass, entry.entry_id) == devices
    assert removed == []
    assert ir.async_get(hass).async_get_issue(DOMAIN, ISSUE_HOST_MISSING) is None


async def test_api_entry_drops_the_transport_keys(
    hass: HomeAssistant, fake_transport: FakeTransport
) -> None:
    entry = old_entry(
        {
            CONF_HOST: HOST,
            CONF_PORT: 8089,
            CONF_TOKEN: None,
            "transport": "api",
            "mqtt_base_topic": None,
        }
    )
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    assert entry.minor_version == 2
    assert dict(entry.data) == {CONF_HOST: HOST, CONF_PORT: 8089, CONF_TOKEN: None}


async def test_newer_major_version_is_refused(
    hass: HomeAssistant, fake_transport: FakeTransport
) -> None:
    """An entry from a newer release with another major version is left as it is."""
    entry = MockConfigEntry(
        domain=DOMAIN, unique_id=HUB_ID, data={CONF_HOST: HOST}, version=2, minor_version=1
    )
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.MIGRATION_ERROR
    assert ("connect", ()) not in fake_transport.calls


async def test_newer_minor_version_is_kept(
    hass: HomeAssistant, fake_transport: FakeTransport
) -> None:
    """A downgrade within the same major version: the entry is used as it is."""
    data = {CONF_HOST: HOST, CONF_PORT: 8089, CONF_TOKEN: None, "added_later": 1}
    entry = MockConfigEntry(domain=DOMAIN, unique_id=HUB_ID, data=data, version=1, minor_version=3)
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    assert (entry.minor_version, dict(entry.data)) == (3, data)


@pytest.fixture
def mock_client() -> AsyncMock:
    """Replace the REST client used by the reconfigure probe."""
    status = HubStatus.from_json(load_json("status"))
    with patch("custom_components.harmony_ng.config_flow.HarmonyNgClient") as client_class:
        instance = MagicMock()
        instance.get_status = AsyncMock(return_value=status)
        client_class.return_value = instance
        yield instance.get_status


async def test_entry_without_a_host_asks_for_reconfigure(
    hass: HomeAssistant, fake_transport: FakeTransport, mock_client: AsyncMock
) -> None:
    """Loaded with a repair, no connection; Reconfigure with a host sets it up."""
    data = {key: value for key, value in MQTT_DATA.items() if key != CONF_HOST}
    entry = old_entry(data)
    entry.add_to_hass(hass)
    # A device kept from when it worked over MQTT
    device = dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={(DOMAIN, HUB_ID)}
    )
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.LOADED
    assert entry.minor_version == 2
    assert "transport" not in entry.data
    assert fake_transport.calls == []
    issue = ir.async_get(hass).async_get_issue(DOMAIN, ISSUE_HOST_MISSING)
    assert issue is not None
    assert issue.config_entry_id == entry.entry_id
    assert issue.severity is ir.IssueSeverity.ERROR
    assert not issue.is_fixable
    assert issue.translation_placeholders == {"name": "Living Room Hub"}

    # Nothing to act on until it has a host
    diagnostics = await async_get_config_entry_diagnostics(hass, entry)
    assert diagnostics["state"] is None
    assert diagnostics["entry"]["data"][CONF_TOKEN] == "**REDACTED**"
    assert await async_remove_config_entry_device(hass, entry, device) is False
    with pytest.raises(ServiceValidationError, match="is not loaded"):
        await hass.services.async_call(
            DOMAIN, SERVICE_ACTIVITY_CANCEL, {ATTR_DEVICE_ID: device.id}, blocking=True
        )

    result = await entry.start_reconfigure_flow(hass)
    assert result["type"] is FlowResultType.FORM
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_HOST: HOST, CONF_PORT: 8089, CONF_TOKEN: "pat_secret"}
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.LOADED
    assert entry.data[CONF_HOST] == HOST
    assert ("connect", ()) in fake_transport.calls
    assert entry.runtime_data.coordinator.data is not None
    assert ir.async_get(hass).async_get_issue(DOMAIN, ISSUE_HOST_MISSING) is None


async def test_unload_entry_without_a_host(
    hass: HomeAssistant, fake_transport: FakeTransport
) -> None:
    entry = old_entry({CONF_PORT: 8089, CONF_TOKEN: None, "transport": "mqtt"})
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert await hass.config_entries.async_unload(entry.entry_id)
    assert entry.state is ConfigEntryState.NOT_LOADED


async def test_rediscovery_gives_an_entry_without_a_host_its_address(
    hass: HomeAssistant, fake_transport: FakeTransport
) -> None:
    """The Hub found over mDNS fills the address in: the entry reloads and connects."""
    entry = old_entry({key: value for key, value in MQTT_DATA.items() if key != CONF_HOST})
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert ir.async_get(hass).async_get_issue(DOMAIN, ISSUE_HOST_MISSING) is not None

    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_ZEROCONF}, data=zeroconf_info()
    )
    await hass.async_block_till_done()
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"
    assert entry.data[CONF_HOST] == HOST
    assert entry.state is ConfigEntryState.LOADED
    assert ("connect", ()) in fake_transport.calls
    assert ir.async_get(hass).async_get_issue(DOMAIN, ISSUE_HOST_MISSING) is None
