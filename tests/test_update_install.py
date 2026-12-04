"""The firmware update entity with the update fields of firmware 3.1 and later."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from typing import Any
from unittest.mock import patch

import pytest
from pytest_homeassistant.common import MockConfigEntry

from custom_components.harmony_ng.const import DOMAIN, ISSUE_KERNEL_INCOMPLETE
from custom_components.harmony_ng.pyharmonyng import (
    HarmonyNgBusyError,
    HarmonyNgConnectionError,
    UpdateState,
    UpdateStatus,
)
from homeassistant.components.update import (
    DOMAIN as UPDATE_DOMAIN,
    SERVICE_INSTALL,
    UpdateEntityFeature,
)
from homeassistant.const import ATTR_ENTITY_ID, Platform
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import issue_registry as ir
from homeassistant.setup import async_setup_component

from .conftest import FakeTransport

ENTITY = "update.living_room_hub_firmware"
INSTALLED = "2.2.0"
BASE = UpdateStatus(INSTALLED, "2.3.0", True, "A newer release is available (v2.3.0).")


@pytest.fixture(autouse=True)
def only_update() -> None:
    with patch("custom_components.harmony_ng.PLATFORMS", [Platform.UPDATE]):
        yield


@pytest.fixture(autouse=True)
def fast_install() -> None:
    """Follow an install without the real waits."""
    with (
        patch("custom_components.harmony_ng.update.POLL_INTERVAL", 0),
        patch("custom_components.harmony_ng.update.SETTLE_TIME", 0),
    ):
        yield


async def setup(
    hass: HomeAssistant, entry: MockConfigEntry, fake_transport: FakeTransport, **status: Any
) -> dict[str, Any]:
    """Set the integration up with the Hub reporting this status; return the attributes."""
    fake_transport.release_status = replace(BASE, **status)
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    return dict(hass.states.get(ENTITY).attributes)


async def install(hass: HomeAssistant) -> None:
    """Call the install action and wait for it."""
    await hass.services.async_call(
        UPDATE_DOMAIN, SERVICE_INSTALL, {ATTR_ENTITY_ID: ENTITY}, blocking=True
    )


async def test_same_version_repair_is_offered(
    hass: HomeAssistant, mock_config_entry: MockConfigEntry, fake_transport: FakeTransport
) -> None:
    """The Hub offers the version it runs again (a failed kernel write): installable."""
    attributes = await setup(
        hass, mock_config_entry, fake_transport, latest_version=INSTALLED, kernel_incomplete=True
    )
    assert hass.states.get(ENTITY).state == "on"
    assert attributes["latest_version"] == f"{INSTALLED} (repair)"
    assert "do not restart the Hub" in attributes["release_summary"]
    assert attributes["kernel_incomplete"] is True
    issue = ir.async_get(hass).async_get_issue(DOMAIN, ISSUE_KERNEL_INCOMPLETE)
    assert issue is not None
    assert issue.severity is ir.IssueSeverity.ERROR

    # The repair runs and writes the kernel: the issue goes
    fake_transport.release_status = replace(BASE, latest_version=INSTALLED, update_available=False)
    await install(hass)
    assert ("update_apply", ()) in fake_transport.commands()
    assert hass.states.get(ENTITY).state == "off"
    assert ir.async_get(hass).async_get_issue(DOMAIN, ISSUE_KERNEL_INCOMPLETE) is None


async def test_kernel_retry_without_incomplete_kernel(
    hass: HomeAssistant, mock_config_entry: MockConfigEntry, fake_transport: FakeTransport
) -> None:
    """The kernel step did not run, the old system is whole: offered, no repair issue."""
    attributes = await setup(hass, mock_config_entry, fake_transport, latest_version=INSTALLED)
    assert attributes["latest_version"] == f"{INSTALLED} (repair)"
    assert attributes["release_summary"] == "Run the update again to finish the previous one."
    assert ir.async_get(hass).async_get_issue(DOMAIN, ISSUE_KERNEL_INCOMPLETE) is None


async def test_lower_version_follows_the_hub(
    hass: HomeAssistant, mock_config_entry: MockConfigEntry, fake_transport: FakeTransport
) -> None:
    """Back to stable from a newer build: the Hub's answer counts, not the comparison."""
    await setup(hass, mock_config_entry, fake_transport, latest_version="2.1.9")
    assert hass.states.get(ENTITY).state == "on"
    await install(hass)
    assert ("update_apply", ()) in fake_transport.commands()


async def test_newer_version_the_hub_does_not_offer(
    hass: HomeAssistant, mock_config_entry: MockConfigEntry, fake_transport: FakeTransport
) -> None:
    """No update according to the Hub: up to date, nothing to install."""
    attributes = await setup(hass, mock_config_entry, fake_transport, update_available=False)
    assert hass.states.get(ENTITY).state == "off"
    assert attributes["latest_version"] == INSTALLED
    with pytest.raises(HomeAssistantError):
        await install(hass)


async def test_release_not_installable_online(
    hass: HomeAssistant, mock_config_entry: MockConfigEntry, fake_transport: FakeTransport
) -> None:
    """Shown with its release page, without Install."""
    url = "https://github.com/iranl/harmony-ng/releases/tag/v3.0.0"
    attributes = await setup(
        hass,
        mock_config_entry,
        fake_transport,
        latest_version="3.0.0",
        ota_installable=False,
        release_url=url,
    )
    assert hass.states.get(ENTITY).state == "on"
    assert not attributes["supported_features"] & UpdateEntityFeature.INSTALL
    assert attributes["release_url"] == url
    assert "release bundle" in attributes["release_summary"]
    with pytest.raises(HomeAssistantError):
        await install(hass)
    assert ("update_apply", ()) not in fake_transport.commands()


async def test_next_major_version_is_a_notice(
    hass: HomeAssistant, mock_config_entry: MockConfigEntry, fake_transport: FakeTransport
) -> None:
    """Up to date on v3 with v4 named: a notice and its release page, no update."""
    attributes = await setup(
        hass,
        mock_config_entry,
        fake_transport,
        latest_version=INSTALLED,
        update_available=False,
        next_major_version="4.0.0",
        channel="stable",
    )
    assert hass.states.get(ENTITY).state == "off"
    assert attributes["next_major_version"] == "4.0.0"
    assert attributes["channel"] == "stable"
    assert attributes["release_url"] == "https://github.com/iranl/harmony-ng/releases/tag/v4.0.0"
    assert "4.0.0 is available" in attributes["release_summary"]


async def test_install_reports_progress_until_the_restart_ended(
    hass: HomeAssistant, mock_config_entry: MockConfigEntry, fake_transport: FakeTransport
) -> None:
    """Running, the restart (no answer, then restarting), then idle on the new version."""
    await setup(hass, mock_config_entry, fake_transport)
    seen: list[bool] = []
    steps: list[str | None] = []

    def watch(status: UpdateStatus | Exception) -> UpdateStatus | Exception:
        attributes = hass.states.get(ENTITY).attributes
        seen.append(attributes["in_progress"])
        steps.append(attributes.get("update_step"))
        return status

    fake_transport.progress = [
        replace(BASE, state=UpdateState.RUNNING, step="[*] Downloading"),
        HarmonyNgConnectionError("restarting"),
        replace(BASE, state=UpdateState.RESTARTING, target="2.3.0"),
        replace(BASE, current_version="2.3.0", latest_version="2.3.0", update_available=False),
    ]
    real = fake_transport.update_status

    async def recording() -> UpdateStatus | None:
        if fake_transport.progress:
            watch(fake_transport.progress[0])
        return await real()

    with patch.object(fake_transport, "update_status", recording):
        await install(hass)
    # In progress from the install request on, with the Hub's step while it runs
    assert seen == [True, True, True, True]
    assert "[*] Downloading" in steps
    state = hass.states.get(ENTITY)
    assert state.attributes["in_progress"] is False


async def test_failed_install_raises_the_hub_error(
    hass: HomeAssistant, mock_config_entry: MockConfigEntry, fake_transport: FakeTransport
) -> None:
    await setup(hass, mock_config_entry, fake_transport)
    failed = replace(BASE, state=UpdateState.FAILED, error="[-] Could not write busybox.new")
    fake_transport.progress = [replace(BASE, state=UpdateState.RUNNING), failed]
    fake_transport.release_status = failed
    with pytest.raises(HomeAssistantError, match=r"Could not write busybox\.new"):
        await install(hass)
    attributes = hass.states.get(ENTITY).attributes
    assert attributes["in_progress"] is False
    assert attributes["update_error"] == "[-] Could not write busybox.new"


async def test_update_already_running_is_followed(
    hass: HomeAssistant, mock_config_entry: MockConfigEntry, fake_transport: FakeTransport
) -> None:
    """A second click, or an update started elsewhere: followed, not an error."""
    await setup(hass, mock_config_entry, fake_transport)
    fake_transport.errors["update_apply"] = HarmonyNgBusyError("already running", status="busy")
    fake_transport.progress = [replace(BASE, state=UpdateState.RUNNING)]
    await install(hass)
    assert ("update_status", ()) in fake_transport.calls


async def test_update_during_an_activity_switch(
    hass: HomeAssistant, mock_config_entry: MockConfigEntry, fake_transport: FakeTransport
) -> None:
    await setup(hass, mock_config_entry, fake_transport)
    fake_transport.errors["update_apply"] = HarmonyNgBusyError(
        "An activity switch is running", status="activity_switch"
    )
    with pytest.raises(HomeAssistantError, match="switching activities"):
        await install(hass)
    assert ("update_status", ()) not in fake_transport.calls


async def test_update_running_elsewhere_is_followed(
    hass: HomeAssistant, mock_config_entry: MockConfigEntry, fake_transport: FakeTransport
) -> None:
    """A check finds an update the web UI started: in progress until it ends, then cleared."""
    assert await async_setup_component(hass, "homeassistant", {})
    await setup(hass, mock_config_entry, fake_transport)
    fake_transport.release_status = replace(BASE, state=UpdateState.RUNNING)
    fake_transport.progress = [replace(BASE, state=UpdateState.RUNNING)] * 3
    await hass.services.async_call(
        "homeassistant", "update_entity", {ATTR_ENTITY_ID: ENTITY}, blocking=True
    )
    assert hass.states.get(ENTITY).attributes["in_progress"] is True
    # Install is held back while it runs
    with pytest.raises(HomeAssistantError):
        await install(hass)
    assert ("update_apply", ()) not in fake_transport.commands()

    done = replace(BASE, current_version="2.3.0", latest_version="2.3.0", update_available=False)
    fake_transport.release_status = done
    fake_transport.progress.append(done)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert hass.states.get(ENTITY).attributes["in_progress"] is False


async def test_second_click_during_an_install_is_refused(
    hass: HomeAssistant, mock_config_entry: MockConfigEntry, fake_transport: FakeTransport
) -> None:
    """Refused at once as in progress, not queued to start the update again."""
    await setup(hass, mock_config_entry, fake_transport)
    fake_transport.progress = [replace(BASE, state=UpdateState.RUNNING)] * 10000
    first = hass.async_create_background_task(install(hass), "first install")
    for _ in range(10):
        await asyncio.sleep(0)
    assert hass.states.get(ENTITY).attributes["in_progress"] is True
    async with asyncio.timeout(1):
        with pytest.raises(HomeAssistantError):
            await install(hass)
    assert [c for c in fake_transport.commands() if c[0] == "update_apply"] == [
        ("update_apply", ())
    ]
    done = replace(BASE, current_version="2.3.0", latest_version="2.3.0", update_available=False)
    fake_transport.release_status = done
    fake_transport.progress = [done]
    await first
    assert hass.states.get(ENTITY).attributes["in_progress"] is False


async def test_terminal_state_before_the_update_started_does_not_end_it(
    hass: HomeAssistant, mock_config_entry: MockConfigEntry, fake_transport: FakeTransport
) -> None:
    """A failed state left from an earlier run is not the end of this one."""
    await setup(hass, mock_config_entry, fake_transport)
    fake_transport.progress = [
        replace(BASE, state=UpdateState.FAILED, error="[-] an earlier run"),
        replace(BASE, state=UpdateState.RUNNING),
        replace(BASE, current_version="2.3.0", latest_version="2.3.0", update_available=False),
    ]
    fake_transport.release_status = replace(
        BASE, current_version="2.3.0", latest_version="2.3.0", update_available=False
    )
    with patch("custom_components.harmony_ng.update.SETTLE_TIME", 60):
        await install(hass)
    assert [c[0] for c in fake_transport.calls].count("update_status") == 3
    assert fake_transport.progress == []


async def test_install_that_never_ends(
    hass: HomeAssistant, mock_config_entry: MockConfigEntry, fake_transport: FakeTransport
) -> None:
    """Still running after the time an update may take: the entity stops following."""
    await setup(hass, mock_config_entry, fake_transport)
    fake_transport.progress = [replace(BASE, state=UpdateState.RUNNING)] * 1000
    with patch("custom_components.harmony_ng.update.INSTALL_TIMEOUT", 0.05):
        await install(hass)
    assert hass.states.get(ENTITY).attributes["in_progress"] is False


async def test_install_request_fails(
    hass: HomeAssistant, mock_config_entry: MockConfigEntry, fake_transport: FakeTransport
) -> None:
    """The Hub cannot be reached: an error, nothing followed."""
    await setup(hass, mock_config_entry, fake_transport)
    fake_transport.errors["update_apply"] = HarmonyNgConnectionError("down")
    with pytest.raises(HomeAssistantError, match="Cannot reach the Hub"):
        await install(hass)
    assert ("update_status", ()) not in fake_transport.calls
    assert hass.states.get(ENTITY).attributes["in_progress"] is False


async def test_runs_told_apart_over_rest(
    hass: HomeAssistant, mock_config_entry: MockConfigEntry, fake_transport: FakeTransport
) -> None:
    """Read over REST: the run before is not the end; this run's failure ends it at once."""
    await setup(
        hass,
        mock_config_entry,
        fake_transport,
        state=UpdateState.FAILED,
        error="[-] old",
        run="run-a",
    )
    fake_transport.progress = [
        replace(BASE, state=UpdateState.FAILED, error="[-] old", run="run-a"),
        replace(BASE, state=UpdateState.FAILED, error="[-] new", run="run-b"),
    ]
    # The check after the follow reports the Hub as it is then
    fake_transport.release_status = replace(
        BASE, state=UpdateState.FAILED, error="[-] new", run="run-b"
    )
    with pytest.raises(HomeAssistantError, match="new"):
        await install(hass)
    assert fake_transport.progress == []
