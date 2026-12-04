"""Update entity: the Hub's harmony-ng firmware."""

from __future__ import annotations

import asyncio
import contextlib
from datetime import timedelta
import logging
import time
from typing import Any

from homeassistant.components.update import (
    UpdateDeviceClass,
    UpdateEntity,
    UpdateEntityDescription,
    UpdateEntityFeature,
)
from homeassistant.const import EntityCategory
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.event import async_call_later

from . import HarmonyNgConfigEntry
from .const import DOMAIN, ISSUE_KERNEL_INCOMPLETE, RELEASE_URL, UPDATE_CHECK_INTERVAL_HOURS
from .coordinator import HarmonyNgCoordinator
from .entity import HarmonyNgEntity
from .helpers import hub_error
from .pyharmonyng import (
    CAP_UPDATE_STATE,
    HarmonyNgBusyError,
    HarmonyNgError,
    UpdateState,
    UpdateStatus,
)

_LOGGER = logging.getLogger(__name__)

SCAN_INTERVAL = timedelta(hours=UPDATE_CHECK_INTERVAL_HOURS)
# A failed check (often right after the Hub boots, before it reaches the internet) is
# retried after this, instead of waiting for the next daily check
RETRY_AFTER = timedelta(minutes=15)
# An install is followed for minutes; with a semaphore a second click would wait for
# it and then start the update again, instead of being refused as in progress
PARALLEL_UPDATES = 0

# An install runs 30 to 60 s, then the Hub services restart; the Hub ends a restart
# that never finishes after 10 minutes
POLL_INTERVAL = 3.0
INSTALL_TIMEOUT = 600.0
# The Hub writes "running" before it answers the install request; an older Hub may
# never report a state, so its idle counts as the end after this
SETTLE_TIME = 30.0
# Hub replies to an install request that it refused with 409
BUSY_UPDATING = "busy"
BUSY_ACTIVITY_SWITCH = "activity_switch"

FIRMWARE_DESCRIPTION = UpdateEntityDescription(
    key="firmware_update",
    device_class=UpdateDeviceClass.FIRMWARE,
    entity_category=EntityCategory.CONFIG,
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: HarmonyNgConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the firmware update entity."""
    async_add_entities([HarmonyNgFirmwareUpdate(entry.runtime_data.coordinator)])


class HarmonyNgFirmwareUpdate(HarmonyNgEntity, UpdateEntity):
    """The Hub's harmony-ng release, checked once a day and installable from here.

    The installed version comes from the coordinator's state. Whether an update is
    available, and whether it installs online, is the Hub's own answer from its
    release check, which this entity polls since the Hub does not push it. The Hub
    may offer the version it runs (a repair after a failed kernel write) or a lower
    one, so versions are never compared here.
    """

    _attr_title = "harmony-ng"

    def __init__(self, coordinator: HarmonyNgCoordinator) -> None:
        """Create the update entity of the Hub."""
        super().__init__(coordinator, FIRMWARE_DESCRIPTION)
        self._status: UpdateStatus | None = None
        self._checked_version: str | None = None
        self._failing = False
        self._was_available = True
        self._retry_unsub: CALLBACK_TYPE | None = None
        self._installing = False
        # Following an install by push: a hub object changed, and what it showed so far
        self._hub_changed = asyncio.Event()
        self._seen_active = False
        self._seen_restart = False
        self._pushed_updating = False
        # An install started here: the update_run the Hub showed before it, so a state of an
        # earlier run is told from one of this run (firmware with update_run, #328)
        self._own_run = False
        self._run_before: str | None = None
        # The runs seen running or restarting since the follow started
        self._active_runs: set[str] = set()

    @property
    def should_poll(self) -> bool:
        """Poll the Hub's release check; everything else arrives by push."""
        return True

    @property
    def supported_features(self) -> UpdateEntityFeature:
        """Offer Install only for a release the Hub installs online."""
        features = UpdateEntityFeature.PROGRESS
        if self._status is None or self._status.ota_installable:
            features |= UpdateEntityFeature.INSTALL
        return features

    @property
    def installed_version(self) -> str | None:
        """Return the running firmware version."""
        return self.state_data.hub.version or None

    @property
    def latest_version(self) -> str | None:
        """Return the release the Hub offers, the installed one when it offers none.

        Home Assistant shows no update, and refuses to install, while the latest
        version equals the installed one, so a repair of the same version gets a
        version string of its own.
        """
        status = self._status
        installed = self.installed_version
        if status is None:
            return None
        if not status.update_available:
            return installed
        latest = status.latest_version
        if latest is not None and latest == installed:
            return f"{latest} (repair)"
        # No version string from a Hub that offers an update: unknown
        return latest

    @property
    def has_update(self) -> bool:
        """Follow the Hub, which may also offer the same or a lower version."""
        return self._status is not None and self._status.update_available

    @property
    def _pushed_state(self) -> UpdateState | None:
        """Return the update state the Hub pushes in its hub object; None without it."""
        hub = self.state_data.hub
        return hub.update_state if hub.has(CAP_UPDATE_STATE) else None

    @property
    def in_progress(self) -> bool:
        """Return whether an update runs, started here or anywhere else.

        From the pushed hub object when the Hub sends it, else from the last check.
        """
        if self._installing:
            return True
        pushed = self._pushed_state
        if pushed is not None:
            return pushed in (UpdateState.RUNNING, UpdateState.RESTARTING)
        return self._status is not None and self._status.updating

    @property
    def release_url(self) -> str:
        """Return the release page the Hub names, the next major release's, or the list."""
        status = self._status
        if status is None:
            return RELEASE_URL
        if not status.update_available and status.next_major_version:
            return f"{RELEASE_URL}/tag/v{status.next_major_version}"
        return status.release_url or RELEASE_URL

    @property
    def release_summary(self) -> str | None:
        """Say what the user has to do when Install is not the way."""
        status = self._status
        if status is None:
            return None
        if status.kernel_incomplete:
            return (
                "The last update could not write the system kernel. Run the update again "
                "and do not restart the Hub before it has finished."
            )
        if status.update_available and not status.ota_installable:
            return "This release installs with the release bundle, not as an online update."
        if status.update_available and status.latest_version == self.installed_version:
            return "Run the update again to finish the previous one."
        if status.next_major_version:
            return (
                f"harmony-ng {status.next_major_version} is available. It is a new system "
                "and installs with the release bundle, not as an online update."
            )
        return None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Expose the Hub's message about the check and the state of an update."""
        status = self._status
        if status is None:
            return {}
        pushed = self._pushed_state
        hub = self.state_data.hub
        state = pushed or status.state
        error = (hub.update_error if pushed is not None else status.error) or None
        attributes: dict[str, Any] = {"message": status.message, "update_state": state.value}
        if status.channel:
            attributes["channel"] = status.channel
        if status.next_major_version:
            attributes["next_major_version"] = status.next_major_version
        if status.step and state is UpdateState.RUNNING:
            attributes["update_step"] = status.step
        if pushed is UpdateState.RESTARTING and hub.update_target:
            attributes["update_target"] = hub.update_target
        if error and state is UpdateState.FAILED:
            attributes["update_error"] = error
        if status.kernel_incomplete:
            attributes["kernel_incomplete"] = True
        return attributes

    async def async_added_to_hass(self) -> None:
        """Run the first release check without holding the platform setup."""
        await super().async_added_to_hass()
        self._start_check()

    async def async_will_remove_from_hass(self) -> None:
        """Cancel a pending retry."""
        self._cancel_retry()
        await super().async_will_remove_from_hass()

    async def _async_first_check(self) -> None:
        await self.async_update()
        self.async_write_ha_state()

    def _start_check(self) -> None:
        self.coordinator.config_entry.async_create_background_task(
            self.hass, self._async_first_check(), "harmony_ng release check"
        )

    async def async_update(self) -> None:
        """Ask the Hub to check for a release; retry soon when the check fails."""
        if self._installing:
            # The install follows the update itself and checks when it ends
            return
        self._checked_version = self.installed_version
        try:
            status = await self.coordinator.transport.update_check()
        except HarmonyNgError as err:
            if not self._failing:
                _LOGGER.info("The Hub's release check failed, retrying in %s: %s", RETRY_AFTER, err)
            self._failing = True
            self._schedule_retry()
            return
        if self._failing:
            _LOGGER.info("The Hub's release check works again")
        self._failing = False
        self._cancel_retry()
        self._set_status(status)
        if status.updating and self._pushed_state is None:
            # Started elsewhere (the web UI, another client): follow it, so the
            # progress ends with the update and not with the next daily check (a Hub
            # that pushes its update state ends it by itself)
            self.coordinator.config_entry.async_create_background_task(
                self.hass, self._async_follow_running(), "harmony_ng update follow"
            )

    def _set_status(self, status: UpdateStatus) -> None:
        self._status = status
        self._refresh_kernel_issue(status.kernel_incomplete)

    def _refresh_kernel_issue(self, incomplete: bool) -> None:
        """Raise the repair while the Hub's kernel partition holds no bootable kernel."""
        entry = self.coordinator.config_entry
        with ir.async_refresh_issues(
            self.hass, DOMAIN, issue_ids=[ISSUE_KERNEL_INCOMPLETE], config_entry_id=entry.entry_id
        ):
            if incomplete:
                ir.async_create_issue(
                    self.hass,
                    DOMAIN,
                    ISSUE_KERNEL_INCOMPLETE,
                    config_entry_id=entry.entry_id,
                    is_fixable=False,
                    severity=ir.IssueSeverity.ERROR,
                    translation_key=ISSUE_KERNEL_INCOMPLETE,
                    translation_placeholders={"name": entry.title},
                )

    def _schedule_retry(self) -> None:
        self._cancel_retry()
        self._retry_unsub = async_call_later(self.hass, RETRY_AFTER, self._async_retry)

    @callback
    def _async_retry(self, _now: object) -> None:
        self._retry_unsub = None
        self._start_check()

    def _cancel_retry(self) -> None:
        if self._retry_unsub is not None:
            self._retry_unsub()
            self._retry_unsub = None

    async def async_install(self, version: str | None, backup: bool, **kwargs: object) -> None:
        """Start the update on the Hub and follow it until it has ended.

        The Hub answers at once and installs in the background for 30 to 60 s, then
        restarts its services. An update that runs already (another client, an
        earlier click) is followed the same way.
        """
        self._run_before = self._current_run()
        self._own_run = True
        try:
            await self.coordinator.transport.update_apply()
        except HarmonyNgBusyError as err:
            if err.status == BUSY_ACTIVITY_SWITCH:
                raise HomeAssistantError(
                    translation_domain=DOMAIN, translation_key="update_activity_switch"
                ) from err
            if err.status != BUSY_UPDATING:
                raise hub_error(err) from err
            _LOGGER.debug("An update runs on the Hub already; following it")
            # Not started here: whatever run the Hub reports is the one followed
            self._own_run = False
        except HarmonyNgError as err:
            raise hub_error(err) from err
        if (error := await self._async_follow_to_the_end()) is not None:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="update_failed",
                translation_placeholders={"error": error},
            )

    def _current_run(self) -> str | None:
        """Return the update_run the Hub reports now: pushed, else from the last read."""
        if self._pushed_state is not None:
            return self.state_data.hub.update_run
        return self._status.run if self._status is not None else None

    def _earlier_run(self, run: str | None) -> bool:
        """Return whether a state belongs to a run before the install started here."""
        return self._own_run and run is not None and run == self._run_before

    def _seen_this_run(self, run: str | None) -> bool:
        """Return whether a state belongs to this install's run, seen running since the click.

        The install request's answer carries no run id, so a run another client started
        and that failed just before the click could pass for this one until it is seen
        running after the click.
        """
        return (
            self._own_run
            and run is not None
            and run != self._run_before
            and run in self._active_runs
        )

    def _pushed_error(self) -> str:
        return self.state_data.hub.update_error or "the Hub reports no error line"

    def _status_failure(self, status: UpdateStatus | None) -> str | None:
        """Return the failure a read state reports, unless it is the run before this install."""
        if status is None or status.state is not UpdateState.FAILED:
            return None
        if self._earlier_run(status.run):
            return None
        return status.error or status.message

    async def _async_follow_to_the_end(self) -> str | None:
        """Follow the running update, then check: fresh versions; return why it failed.

        The result is taken when the follow ends, before the check, so a run another
        client starts during the check is not this one's.
        """
        self._installing = True
        pushed = self._pushed_state
        # An update already running when the follow starts (busy, or started elsewhere)
        self._seen_active = pushed in (UpdateState.RUNNING, UpdateState.RESTARTING)
        self._seen_restart = pushed is UpdateState.RESTARTING
        self._active_runs = set()
        if self._seen_active and (run := self.state_data.hub.update_run) is not None:
            self._active_runs.add(run)
        self.async_write_ha_state()
        try:
            if pushed is not None:
                failure = await self._async_follow_by_push()
            else:
                failure = await self._async_follow_update()
        finally:
            self._installing = False
        await self.async_update()
        return failure

    async def _async_follow_running(self) -> None:
        if self._installing:
            return
        # Started elsewhere: whatever run the Hub reports is the one followed
        self._own_run = False
        await self._async_follow_to_the_end()
        self.async_write_ha_state()

    async def _async_follow_by_push(self) -> str | None:
        """Follow the pushed update state to the end; return why it failed, None if it did not.

        A good update goes running, restarting, then the new daemon starts at idle. A
        failed one goes running, failed. When the install request returns, the hub
        object may still hold a failed state from an earlier run, and an update.sh from
        an older release shows a short idle before failed: so failed counts once the
        update was seen running, and idle once a restart was seen (restarting, or the
        Hub gone and back) or the version changed. With update_run (#328) failed counts
        at once for this install's run once it was seen running. What is still open
        after the settle time (a failed run never seen running, or the run before) is
        decided by one read of the Hub's update state over REST.
        """
        started = time.monotonic()
        version = self.installed_version
        while (elapsed := time.monotonic() - started) < INSTALL_TIMEOUT:
            pushed = self._pushed_state
            if self.available:
                settled = elapsed >= SETTLE_TIME
                run = self.state_data.hub.update_run
                if pushed is UpdateState.FAILED:
                    if self._seen_this_run(run):
                        return self._pushed_error()
                    if (not self._own_run or run is None) and (self._seen_active or settled):
                        # Followed, not started here, or firmware without update_run
                        return self._pushed_error()
                    if settled:
                        decided, failure = await self._async_read_the_end()
                        if decided:
                            return failure
                if pushed is UpdateState.IDLE and (
                    self._seen_restart
                    or self.installed_version != version
                    or (settled and not self._seen_active)
                ):
                    return None
            self._hub_changed.clear()
            with contextlib.suppress(TimeoutError):
                async with asyncio.timeout(min(POLL_INTERVAL, INSTALL_TIMEOUT - elapsed)):
                    await self._hub_changed.wait()
        _LOGGER.warning("The Hub's update did not end within %s s", INSTALL_TIMEOUT)
        return None

    async def _async_read_the_end(self) -> tuple[bool, str | None]:
        """Read the update state over REST when the pushed one does not tell.

        Returns whether the update has ended, and why it failed.
        """
        try:
            status = await self.coordinator.transport.update_status()
        except HarmonyNgError:
            # Unreadable: keep following, the push or the next read will tell
            return False, None
        self._set_status(status)
        if status.updating:
            if status.run is not None:
                self._active_runs.add(status.run)
            self._seen_active = True
            return False, None
        if self._earlier_run(status.run):
            _LOGGER.warning("The Hub still reports the update before this install; none started")
        return True, self._status_failure(status)

    async def _async_follow_update(self) -> str | None:
        """Read the update state over REST until the update ended; return why it failed."""
        transport = self.coordinator.transport
        started = time.monotonic()
        seen_active = False
        while time.monotonic() - started < INSTALL_TIMEOUT:
            await asyncio.sleep(POLL_INTERVAL)
            try:
                status = await transport.update_status()
            except HarmonyNgError:
                # The Hub services restart: expected, keep asking
                seen_active = True
                continue
            self._set_status(status)
            self.async_write_ha_state()
            if status.updating:
                seen_active = True
            elif seen_active or time.monotonic() - started >= SETTLE_TIME:
                return self._status_failure(status)
        _LOGGER.warning("The Hub's update did not end within %s s", INSTALL_TIMEOUT)
        return None

    @callback
    def _handle_coordinator_update(self) -> None:
        """Check again when the Hub comes back, or runs a different version."""
        available = self.available
        came_back = available and not self._was_available
        self._was_available = available
        pushed = self._pushed_state
        updating = pushed in (UpdateState.RUNNING, UpdateState.RESTARTING)
        if self._installing:
            if not available or pushed is UpdateState.RESTARTING:
                self._seen_restart = True
            if updating or not available:
                self._seen_active = True
            if updating and (run := self.state_data.hub.update_run) is not None:
                self._active_runs.add(run)
            self._hub_changed.set()
            self._pushed_updating = updating
            super()._handle_coordinator_update()
            return
        if self._pushed_updating and not updating and available:
            # An update started elsewhere ended: fresh versions and its result
            self._pushed_updating = False
            self._start_check()
            super()._handle_coordinator_update()
            return
        self._pushed_updating = updating
        version_changed = (
            self._checked_version is not None and self.installed_version != self._checked_version
        )
        if available and (came_back or version_changed):
            self._checked_version = self.installed_version
            self._start_check()
        super()._handle_coordinator_update()
