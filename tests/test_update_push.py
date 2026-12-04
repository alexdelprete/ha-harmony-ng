"""The firmware update followed by push, on firmware with capability update_state."""

from __future__ import annotations

import asyncio
from collections.abc import Coroutine
from dataclasses import replace
from typing import Any
from unittest.mock import patch

import pytest
from pytest_homeassistant.common import MockConfigEntry

from custom_components.harmony_ng.pyharmonyng import (
    CAP_UPDATE_STATE,
    HarmonyNgBusyError,
    HarmonyNgConnectionError,
    UpdateState,
    UpdateStatus,
)
from homeassistant.components.update import DOMAIN as UPDATE_DOMAIN, SERVICE_INSTALL
from homeassistant.const import ATTR_ENTITY_ID, Platform
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError

from .conftest import FakeTransport

ENTITY = "update.living_room_hub_firmware"
INSTALLED = "2.2.0"
OFFER = UpdateStatus(INSTALLED, "2.3.0", True, "A newer release is available (v2.3.0).")
DONE = UpdateStatus("2.3.0", "2.3.0", False, "Up to date")


@pytest.fixture(autouse=True)
def only_update() -> None:
    with patch("custom_components.harmony_ng.PLATFORMS", [Platform.UPDATE]):
        yield


@pytest.fixture(autouse=True)
def short_waits() -> None:
    """Keep the settle time, which these tests rely on, and wake often."""
    with (
        patch("custom_components.harmony_ng.update.POLL_INTERVAL", 0.01),
        patch("custom_components.harmony_ng.update.SETTLE_TIME", 60),
    ):
        yield


def pushing_hub(fake_transport: FakeTransport, **hub: Any) -> None:
    """Have the fake Hub report the capability and this update state in its hub object."""
    snapshot = fake_transport.snapshot
    fields = {"update_state": UpdateState.IDLE, **hub}
    fake_transport.snapshot = replace(
        snapshot,
        hub=replace(
            snapshot.hub, capabilities=snapshot.hub.capabilities | {CAP_UPDATE_STATE}, **fields
        ),
    )


def event(state: str, seq: int, **fields: Any) -> dict[str, Any]:
    """Return the Hub's update_state event."""
    updating = state in ("running", "restarting")
    return {
        "type": "update_state",
        "seq": seq,
        "ts": 0,
        "updating": updating,
        "update_state": state,
        **fields,
    }


async def setup(hass: HomeAssistant, entry: MockConfigEntry, fake_transport: FakeTransport) -> None:
    fake_transport.release_status = OFFER
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)


def start_install(hass: HomeAssistant) -> asyncio.Task[Any]:
    call: Coroutine[Any, Any, Any] = hass.services.async_call(
        UPDATE_DOMAIN, SERVICE_INSTALL, {ATTR_ENTITY_ID: ENTITY}, blocking=True
    )
    return hass.async_create_background_task(call, "install")


async def settle(hass: HomeAssistant) -> None:
    """Let the install and the pushed changes run; the install itself is still waiting."""
    for _ in range(20):
        await asyncio.sleep(0)


def restart(fake_transport: FakeTransport, version: str = INSTALLED) -> None:
    """The Hub services restart: the connection drops, the new daemon starts at idle."""
    fake_transport.drop()
    snapshot = fake_transport.snapshot
    fake_transport.restore(
        replace(
            snapshot,
            hub=replace(snapshot.hub, version=version, update_state=UpdateState.IDLE),
        )
    )


def in_progress(hass: HomeAssistant) -> bool:
    return hass.states.get(ENTITY).attributes["in_progress"]


async def test_successful_update(
    hass: HomeAssistant, mock_config_entry: MockConfigEntry, fake_transport: FakeTransport
) -> None:
    """Running, restarting, then the new daemon at idle: no polling at all."""
    pushing_hub(fake_transport)
    await setup(hass, mock_config_entry, fake_transport)
    task = start_install(hass)
    await settle(hass)
    fake_transport.push(event("running", 70))
    await settle(hass)
    assert in_progress(hass)
    fake_transport.push(event("restarting", 71, update_target="2.3.0"))
    await settle(hass)
    assert hass.states.get(ENTITY).attributes["update_target"] == "2.3.0"
    assert not task.done()

    fake_transport.release_status = DONE
    restart(fake_transport, "2.3.0")
    await task
    assert not in_progress(hass)
    assert hass.states.get(ENTITY).attributes["installed_version"] == "2.3.0"
    assert ("update_status", ()) not in fake_transport.calls


async def test_repair_without_restarting(
    hass: HomeAssistant, mock_config_entry: MockConfigEntry, fake_transport: FakeTransport
) -> None:
    """The same version again shows no restarting: idle before the restart is not the end."""
    pushing_hub(fake_transport)
    await setup(hass, mock_config_entry, fake_transport)
    task = start_install(hass)
    await settle(hass)
    fake_transport.push(event("running", 70))
    fake_transport.push(event("idle", 71))
    await settle(hass)
    assert not task.done()
    assert in_progress(hass)

    restart(fake_transport)
    await task
    assert not in_progress(hass)


async def test_failed_update(
    hass: HomeAssistant, mock_config_entry: MockConfigEntry, fake_transport: FakeTransport
) -> None:
    pushing_hub(fake_transport)
    await setup(hass, mock_config_entry, fake_transport)
    task = start_install(hass)
    await settle(hass)
    fake_transport.push(event("running", 70))
    fake_transport.push(event("failed", 71, update_error="[-] no valid release signature"))
    with pytest.raises(HomeAssistantError, match="no valid release signature"):
        await task
    attributes = hass.states.get(ENTITY).attributes
    assert attributes["in_progress"] is False
    assert attributes["update_error"] == "[-] no valid release signature"


async def test_failed_state_from_an_earlier_run(
    hass: HomeAssistant, mock_config_entry: MockConfigEntry, fake_transport: FakeTransport
) -> None:
    """The hub object still holds an earlier failure when the install request returns."""
    pushing_hub(fake_transport, update_state=UpdateState.FAILED, update_error="[-] last week")
    await setup(hass, mock_config_entry, fake_transport)
    task = start_install(hass)
    await settle(hass)
    assert not task.done()
    fake_transport.push(event("running", 70))
    fake_transport.push(event("failed", 71, update_error="[-] this time"))
    with pytest.raises(HomeAssistantError, match="this time"):
        await task


async def test_short_idle_before_failed(
    hass: HomeAssistant, mock_config_entry: MockConfigEntry, fake_transport: FakeTransport
) -> None:
    """An update.sh from an older release shows a short idle between running and failed."""
    pushing_hub(fake_transport)
    await setup(hass, mock_config_entry, fake_transport)
    task = start_install(hass)
    await settle(hass)
    fake_transport.push(event("running", 70))
    fake_transport.push(event("idle", 71))
    await settle(hass)
    assert not task.done()
    fake_transport.push(event("failed", 72, update_error="[-] flash full"))
    with pytest.raises(HomeAssistantError, match="flash full"):
        await task


async def test_nothing_pushed_ends_after_the_settle_time(
    hass: HomeAssistant, mock_config_entry: MockConfigEntry, fake_transport: FakeTransport
) -> None:
    """A retry that fails the same way within one tick pushes no change: the state counts."""
    pushing_hub(fake_transport, update_state=UpdateState.FAILED, update_error="[-] flash full")
    await setup(hass, mock_config_entry, fake_transport)
    with (
        patch("custom_components.harmony_ng.update.SETTLE_TIME", 0.05),
        pytest.raises(HomeAssistantError, match="flash full"),
    ):
        await start_install(hass)


async def test_update_started_elsewhere(
    hass: HomeAssistant, mock_config_entry: MockConfigEntry, fake_transport: FakeTransport
) -> None:
    """In progress from the push, cleared by the push, then a fresh check."""
    pushing_hub(fake_transport)
    await setup(hass, mock_config_entry, fake_transport)
    checks = [c[0] for c in fake_transport.calls].count("update_check")
    fake_transport.push(event("running", 70))
    await settle(hass)
    assert in_progress(hass)
    with pytest.raises(HomeAssistantError):
        await hass.services.async_call(
            UPDATE_DOMAIN, SERVICE_INSTALL, {ATTR_ENTITY_ID: ENTITY}, blocking=True
        )

    fake_transport.release_status = replace(OFFER, state=UpdateState.FAILED, error="[-] x")
    fake_transport.push(event("failed", 71, update_error="[-] x"))
    await hass.async_block_till_done(wait_background_tasks=True)
    assert not in_progress(hass)
    assert hass.states.get(ENTITY).attributes["update_error"] == "[-] x"
    assert [c[0] for c in fake_transport.calls].count("update_check") == checks + 1
    # No follow task holds the entity: a new install is accepted
    assert ("update_status", ()) not in fake_transport.calls


async def test_install_that_never_ends(
    hass: HomeAssistant, mock_config_entry: MockConfigEntry, fake_transport: FakeTransport
) -> None:
    pushing_hub(fake_transport)
    await setup(hass, mock_config_entry, fake_transport)
    task = start_install(hass)
    await settle(hass)
    fake_transport.push(event("running", 70))
    with patch("custom_components.harmony_ng.update.INSTALL_TIMEOUT", 0.05):
        await task
    # The install stopped following; the Hub still reports the update running
    assert hass.states.get(ENTITY).attributes["update_state"] == "running"
    assert in_progress(hass)


async def test_this_run_failing_ends_at_once(
    hass: HomeAssistant, mock_config_entry: MockConfigEntry, fake_transport: FakeTransport
) -> None:
    """With update_run, the failure of this install's run, seen running, ends it at once."""
    pushing_hub(
        fake_transport,
        update_state=UpdateState.FAILED,
        update_error="[-] flash full",
        update_run="run-a",
    )
    await setup(hass, mock_config_entry, fake_transport)
    task = start_install(hass)
    await settle(hass)
    fake_transport.push(event("running", 80, update_run="run-b"))
    fake_transport.push(event("failed", 81, update_error="[-] flash full", update_run="run-b"))
    async with asyncio.timeout(2):
        with pytest.raises(HomeAssistantError, match="flash full"):
            await task


async def test_run_failing_unseen_is_read_at_the_settle_time(
    hass: HomeAssistant, mock_config_entry: MockConfigEntry, fake_transport: FakeTransport
) -> None:
    """A run that failed before it was seen running: one REST read tells whose it is."""
    pushing_hub(
        fake_transport,
        update_state=UpdateState.FAILED,
        update_error="[-] flash full",
        update_run="run-a",
    )
    await setup(hass, mock_config_entry, fake_transport)
    fake_transport.progress = [
        replace(OFFER, state=UpdateState.FAILED, error="[-] flash full", run="run-b")
    ]
    with patch("custom_components.harmony_ng.update.SETTLE_TIME", 0.05):
        task = start_install(hass)
        await settle(hass)
        fake_transport.push(event("failed", 80, update_error="[-] flash full", update_run="run-b"))
        async with asyncio.timeout(2):
            with pytest.raises(HomeAssistantError, match="flash full"):
                await task
    assert ("update_status", ()) in fake_transport.calls


async def test_failure_of_another_client_is_not_this_install(
    hass: HomeAssistant, mock_config_entry: MockConfigEntry, fake_transport: FakeTransport
) -> None:
    """A run started elsewhere fails just after the click: the REST read shows ours running."""
    pushing_hub(fake_transport)
    await setup(hass, mock_config_entry, fake_transport)
    # The Hub reports this install's run running for as long as it is asked
    fake_transport.progress = [replace(OFFER, state=UpdateState.RUNNING, run="run-b")] * 500
    fake_transport.release_status = DONE
    with patch("custom_components.harmony_ng.update.SETTLE_TIME", 0.05):
        task = start_install(hass)
        await settle(hass)
        # The other client's run, never seen running here
        fake_transport.push(event("failed", 80, update_error="[-] theirs", update_run="run-a"))
        await asyncio.sleep(0.1)
        await settle(hass)
        assert not task.done()
        # This install's run goes on and ends well
        fake_transport.push(event("running", 81, update_run="run-b"))
        fake_transport.push(event("restarting", 82, update_target="2.3.0", update_run="run-b"))
        await settle(hass)
        restart(fake_transport, "2.3.0")
        async with asyncio.timeout(2):
            await task
    assert hass.states.get(ENTITY).attributes["installed_version"] == "2.3.0"


async def test_failure_of_the_run_before_ends_at_the_settle_time(
    hass: HomeAssistant, mock_config_entry: MockConfigEntry, fake_transport: FakeTransport
) -> None:
    """The run before failed and nothing else is pushed: one REST read ends it, no failure."""
    pushing_hub(
        fake_transport, update_state=UpdateState.FAILED, update_error="[-] old", update_run="run-a"
    )
    await setup(hass, mock_config_entry, fake_transport)
    fake_transport.progress = [
        replace(OFFER, state=UpdateState.FAILED, error="[-] old", run="run-a")
    ]
    with patch("custom_components.harmony_ng.update.SETTLE_TIME", 0.05):
        async with asyncio.timeout(2):
            await start_install(hass)
    assert ("update_status", ()) in fake_transport.calls


async def test_unreadable_state_keeps_following(
    hass: HomeAssistant, mock_config_entry: MockConfigEntry, fake_transport: FakeTransport
) -> None:
    """The REST read fails: the follow goes on until the push tells."""
    pushing_hub(
        fake_transport, update_state=UpdateState.FAILED, update_error="[-] old", update_run="run-a"
    )
    await setup(hass, mock_config_entry, fake_transport)
    fake_transport.progress = [HarmonyNgConnectionError("restarting")] * 500
    with patch("custom_components.harmony_ng.update.SETTLE_TIME", 0.05):
        task = start_install(hass)
        await asyncio.sleep(0.1)
        await settle(hass)
        assert not task.done()
        fake_transport.push(event("running", 81, update_run="run-b"))
        fake_transport.push(event("failed", 82, update_error="[-] new", update_run="run-b"))
        async with asyncio.timeout(2):
            with pytest.raises(HomeAssistantError, match="new"):
                await task


async def test_update_running_elsewhere_ends_on_its_failure(
    hass: HomeAssistant, mock_config_entry: MockConfigEntry, fake_transport: FakeTransport
) -> None:
    """Busy: the run already going is the one followed, even with the update_run seen before."""
    # The Hub still shows the record of run-a when the install is asked for
    pushing_hub(fake_transport, update_state=UpdateState.IDLE, update_run="run-a")
    await setup(hass, mock_config_entry, fake_transport)
    fake_transport.errors["update_apply"] = HarmonyNgBusyError("busy", status="busy")
    task = start_install(hass)
    await settle(hass)
    fake_transport.push(event("running", 90, update_run="run-a"))
    fake_transport.push(event("failed", 91, update_error="[-] theirs", update_run="run-a"))
    async with asyncio.timeout(2):
        with pytest.raises(HomeAssistantError, match="theirs"):
            await task


async def test_run_pushed_while_the_request_is_answered(
    hass: HomeAssistant, mock_config_entry: MockConfigEntry, fake_transport: FakeTransport
) -> None:
    """The new run's running state arrives before the install request returns."""
    pushing_hub(fake_transport, update_state=UpdateState.FAILED, update_run="run-a")
    await setup(hass, mock_config_entry, fake_transport)
    apply = fake_transport.update_apply

    async def apply_and_push() -> None:
        await apply()
        fake_transport.push(event("running", 95, update_run="run-b"))

    fake_transport.update_apply = apply_and_push  # type: ignore[method-assign]
    task = start_install(hass)
    await settle(hass)
    fake_transport.push(event("failed", 96, update_error="[-] at once", update_run="run-b"))
    async with asyncio.timeout(2):
        with pytest.raises(HomeAssistantError, match="at once"):
            await task
