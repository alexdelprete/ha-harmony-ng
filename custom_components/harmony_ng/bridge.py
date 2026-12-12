"""The Home Assistant bridge: entities exported to the Hub, and the Hub's commands for them.

Harmony-NG docs/API.md section 12. The entry's own WebSocket is the bridge: the first
catalog the Hub accepts on it makes it so (12.1), so the bridge opens no connection of
its own. Nothing here runs for an entry whose export is empty and whose Hub holds none
of its devices: no listener, no catalog, no request.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping
import logging
import time
from typing import Any, Final

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EVENT_CORE_CONFIG_UPDATE, STATE_UNAVAILABLE
from homeassistant.core import Event, EventStateChangedData, HomeAssistant, callback
from homeassistant.helpers import (
    area_registry as ar,
    device_registry as dr,
    entity_registry as er,
    instance_id,
    issue_registry as ir,
)
from homeassistant.helpers.event import async_call_later, async_track_state_change_event
from homeassistant.helpers.storage import Store

from .const import (
    CONF_EXPORT,
    DOMAIN,
    ISSUE_BRIDGE_NOT_ADMIN,
    ISSUE_BRIDGE_OTHER_INSTANCE,
    ISSUE_BRIDGE_REFUSED,
)
from .export import MAX_FRAME, Catalog, CommandError, LeftOut, Profile, build_catalog, reliable
from .pyharmonyng import (
    CAP_DEVICE_STATE_REPORTS,
    CAP_HA_BRIDGE,
    HaBridgeStatus,
    HarmonyNgError,
    HarmonyNgProtocolError,
)
from .transport import HarmonyNgTransport

_LOGGER = logging.getLogger(__name__)

STORE_VERSION: Final = 1
CATALOG_INTERVAL: Final = 5.0
"""Seconds between two catalogs that change something (12.1)."""
CHANGE_DELAY: Final = 1.0
"""Seconds to gather registry changes into one catalog."""
APPLYING_RETRY: Final = 2.0
"""Seconds before sending again after 409 with `"reason": "applying"`."""
CATALOG_REPLY_WITHIN: Final = 30.0
"""Seconds to wait for the catalog's ack: the Hub answers once the catalog is applied."""
QUEUE_WAIT: Final = 10.0
"""Seconds a command waits for the device's previous one; a hung call does not block the rest."""
ANSWER_WITHIN: Final = 1.5
"""Seconds from an `ha_command`'s arrival to its result (12.4); the Hub waits 2 s."""
STILL_RUNNING: Final = "still running"
BUSY: Final = "device busy"
"""The error of a step command dropped before it started (held keys, 12.4)."""
BRIDGE_ISSUES: Final = (ISSUE_BRIDGE_NOT_ADMIN, ISSUE_BRIDGE_OTHER_INSTANCE, ISSUE_BRIDGE_REFUSED)


class HaBridge:
    """Send the catalog when it changes and at every connect; run `ha_command`."""

    def __init__(
        self, hass: HomeAssistant, entry: ConfigEntry, transport: HarmonyNgTransport
    ) -> None:
        """Prepare the bridge; `async_setup` loads what it stored."""
        self.hass = hass
        self.entry = entry
        self.transport = transport
        self._store: Store[dict[str, Any]] = Store(
            hass, STORE_VERSION, f"{DOMAIN}.bridge.{entry.entry_id}"
        )
        self._export: tuple[str, ...] = tuple(entry.options.get(CONF_EXPORT, ()))
        self._names: dict[str, dict[str, str]] = {}
        self._profiles: dict[str, Profile] = {}
        self._hub_holds = False
        self._instance: str | None = None
        self._hub_instance: str | None = None
        # The exported devices the Hub keeps for the stored instance (12.6 devices - notExported)
        self._hub_exported = 0
        # The catalog the Hub acknowledged last, and its body; None until one is
        self.catalog: Catalog | None = None
        self._hub_body: dict[str, Any] | None = None
        self._acked_here = False
        self._last_changed: float | None = None
        self.device_ids: dict[str, str] = {}
        self.last_answer: dict[str, Any] | None = None
        self.left_out: tuple[LeftOut, ...] = ()
        self._clock: Callable[[], float] = time.monotonic
        self._lock = asyncio.Lock()
        self._unsub_timer: Callable[[], None] | None = None
        self._unsub_listeners: list[Callable[[], None]] = []
        self._tails: dict[str, asyncio.Task[None]] = {}
        self._results: set[_Result] = set()
        # The state reporter needs this connection to be the bridge (13.4)
        self._needed = False
        self._accepted_listeners: list[Callable[[], None]] = []

    @property
    def active(self) -> bool:
        """Return whether there is anything to tell the Hub."""
        return bool(self._export) or self._hub_holds or self._needed

    @property
    def is_bridge(self) -> bool:
        """Return whether the Hub accepted a catalog on this connection: it is the bridge."""
        return self._acked_here

    @callback
    def async_add_accepted_listener(self, listener: Callable[[], None]) -> Callable[[], None]:
        """Call `listener` after every catalog the Hub accepts, and when it is rebuilt.

        A catalog rebuilt to the same body (an entity id renamed) is not sent, but its
        entities changed.
        """
        self._accepted_listeners.append(listener)

        @callback
        def remove() -> None:
            self._accepted_listeners.remove(listener)

        return remove

    @property
    def unknown_exported(self) -> int:
        """Return the exported devices the Hub keeps that this entry does not know.

        The Hub holds them for this instance, but the entry neither stored that it holds
        devices (its store went with a removed entry) nor exports anything. An empty catalog
        would take them out of the export (12.2), so the bridge never sends one over them.
        """
        return 0 if self._hub_holds or self._export else self._hub_exported

    def stores_us(self, instance: str | None) -> bool:
        """Return whether `instance`, the one the Hub stores, is this Home Assistant."""
        return (
            instance is not None
            and self._instance is not None
            and instance.lower() == self._instance.lower()
        )

    @callback
    def async_need_bridge(self, *, needed: bool = True) -> None:
        """Make this connection the bridge for the state reporter, or stop needing it.

        While the Hub stores this instance, reports are taken only from the bridge's
        connection (API.md 13.4), so a catalog goes first, an empty one if nothing is
        exported.
        """
        if needed == self._needed:
            # A retry already planned (a 429, a catalog being applied) keeps its time
            if needed and not self._acked_here and self._unsub_timer is None:
                self._schedule(0)
            return
        self._needed = needed
        self._listen()
        if needed:
            self._schedule(0)

    @property
    def export(self) -> tuple[str, ...]:
        """Return the exported entity registry ids."""
        return self._export

    async def async_setup(self) -> None:
        """Load the stored names and profiles; listen when something is exported."""
        data = await self._store.async_load() or {}
        self._names = {
            str(key): {str(k): str(v) for k, v in commands.items()}
            for key, commands in data.get("names", {}).items()
        }
        self._profiles = {
            str(key): Profile.from_json(profile)
            for key, profile in data.get("profiles", {}).items()
        }
        self._hub_holds = bool(data.get("hub_holds", False))
        self.transport.set_bridge_handler(self._handle_frame)
        self._listen()

    @callback
    def async_stop(self) -> None:
        """Stop listening and sending; running commands are cancelled with the entry."""
        self.transport.set_bridge_handler(None)
        if self._unsub_timer is not None:
            self._unsub_timer()
            self._unsub_timer = None
        self._unlisten()
        for result in list(self._results):
            result.cancel()

    @callback
    def async_set_export(self, export: list[str]) -> None:
        """Use another export, chosen in the options flow, and send its catalog."""
        self._export = tuple(export)
        self._listen()
        if self.active:
            self._schedule(0)

    @callback
    def async_connected(self) -> None:
        """Send the catalog after a connect (12.2: at every connect)."""
        self._acked_here = False
        if self.active:
            self._schedule(0)

    @callback
    def async_status(self, status: HaBridgeStatus | None) -> None:
        """Follow the Hub's bridge status (12.6).

        When the Hub forgets its stored instance (`POST /api/ha-bridge/forget`), a
        catalog it refused with 409 for another instance can take the place: send it.
        The state reporter needs this connection only while the Hub stores this
        instance (13.4): with none stored any admin client reports, so a forget is not
        undone by an empty catalog.
        """
        instance = status.instance if status is not None else None
        previous, self._hub_instance = self._hub_instance, instance
        self._hub_exported = status.devices - status.not_exported if status is not None else 0
        if self._needed and not self.stores_us(instance):
            self._needed = False
            self._listen()
        if previous is not None and instance is None and self.active:
            self._schedule(0)

    # Listening for changes

    @callback
    def _listen(self) -> None:
        self._unlisten()
        if not self.active:
            return
        hass = self.hass
        self._unsub_listeners = [
            hass.bus.async_listen(er.EVENT_ENTITY_REGISTRY_UPDATED, self._registry_changed),
            hass.bus.async_listen(dr.EVENT_DEVICE_REGISTRY_UPDATED, self._registry_changed),
            hass.bus.async_listen(ar.EVENT_AREA_REGISTRY_UPDATED, self._registry_changed),
            hass.bus.async_listen(EVENT_CORE_CONFIG_UPDATE, self._registry_changed),
        ]
        registry = er.async_get(hass)
        entity_ids = [
            entry.entity_id
            for registry_id in self._export
            if (entry := registry.entities.get_entry(registry_id)) is not None
        ]
        if entity_ids:
            self._unsub_listeners.append(
                async_track_state_change_event(hass, entity_ids, self._state_changed)
            )

    @callback
    def _unlisten(self) -> None:
        for unsub in self._unsub_listeners:
            unsub()
        self._unsub_listeners = []

    @callback
    def _registry_changed(self, _event: Event[Any]) -> None:
        # A rename, an area, a capability or a new entity id: the next catalog tells.
        # An entity id that changed needs a new state listener too.
        self._listen()
        self._schedule(CHANGE_DELAY)

    @callback
    def _state_changed(self, event: Event[EventStateChangedData]) -> None:
        # Only a change of what the registry can be trusted for (export.reliable)
        if reliable(event.data["old_state"]) != reliable(event.data["new_state"]):
            self._schedule(CHANGE_DELAY)

    # Sending the catalog

    @callback
    def _schedule(self, delay: float) -> None:
        """Send the catalog after `delay` seconds; a sooner send already planned stays."""
        if self._unsub_timer is not None:
            if delay > 0:
                return
            self._unsub_timer()
        self._unsub_timer = async_call_later(self.hass, delay, self._fire)

    @callback
    def _fire(self, _now: Any) -> None:
        self._unsub_timer = None
        self.entry.async_create_background_task(
            self.hass, self._async_send(), f"{DOMAIN} catalog", eager_start=True
        )

    def build(self, export: list[str] | tuple[str, ...] | None = None) -> Catalog:
        """Build the catalog of `export`, the current export if None."""
        if self._instance is None:
            raise RuntimeError("the instance id is read when the bridge first sends")
        return build_catalog(
            self.hass,
            instance=self._instance,
            export=self._export if export is None else export,
            names=self._names,
            profiles=self._profiles,
            report_state=CAP_DEVICE_STATE_REPORTS in self.transport.capabilities,
        )

    async def async_instance(self) -> str:
        """Return the Home Assistant instance id (32 hex digits)."""
        if self._instance is None:
            self._instance = await instance_id.async_get(self.hass)
        return self._instance

    async def _async_send(self) -> None:
        async with self._lock:
            if not self.transport.connected or CAP_HA_BRIDGE not in self.transport.capabilities:
                return
            await self.async_instance()
            catalog = self.build()
            if catalog.left_out != self.left_out:
                for left in catalog.left_out:
                    _LOGGER.warning("%s is not exported to the Hub: %s", left.entity, left.reason)
                self.left_out = catalog.left_out
            body = catalog.to_json()
            if (
                not catalog.devices
                and not self._hub_holds
                and (not self._needed or self._hub_exported)
            ):
                # Nothing exported, nothing held, no reporter waiting: nothing to say. Nor
                # an empty catalog for the reporter over exported devices this entry does
                # not know: it would take them out of the export (12.2)
                return
            if self._acked_here and body == self._hub_body:
                # Unchanged (a rename of an entity id, a state that came back): the
                # commands use the new catalog, the Hub needs nothing. The reporter
                # follows a renamed entity
                previous, self.catalog = self.catalog, catalog
                if catalog != previous:
                    self._notify_accepted()
                return
            if body != self._hub_body and (wait := self._interval_left()) > 0:
                self._schedule(wait)
                return
            try:
                reply = await self.transport.bridge_request(
                    "ha_catalog", body, reply_within=CATALOG_REPLY_WITHIN, max_bytes=MAX_FRAME
                )
            except HarmonyNgProtocolError as err:
                self._refused(ISSUE_BRIDGE_REFUSED, {"error": str(err)})
                return
            except HarmonyNgError as err:
                _LOGGER.debug("Catalog not answered: %s", err)
                if self.transport.connected:
                    # No reply but the socket is up (an ack later than the wait): the
                    # Hub may already take this connection as the bridge, so send again
                    self._retry_in(CATALOG_INTERVAL)
                # Otherwise the next connect sends it
                return
            await self._answer(catalog, body, reply)

    @callback
    def _retry_in(self, delay: float) -> None:
        """Send again in `delay` seconds, not sooner: a change planned meanwhile waits too."""
        if self._unsub_timer is not None:
            self._unsub_timer()
            self._unsub_timer = None
        self._schedule(delay)

    def _interval_left(self) -> float:
        if self._last_changed is None:
            return 0
        return max(0.0, self._last_changed + CATALOG_INTERVAL - self._clock())

    async def _answer(
        self, catalog: Catalog, body: dict[str, Any], reply: Mapping[str, Any]
    ) -> None:
        """Handle every answer of 12.2."""
        self.last_answer = {
            key: reply.get(key) for key in ("ok", "code", "error", "changed", "retry_after")
        }
        if reply.get("ok") is True:
            await self._accepted(catalog, body, reply)
            return
        code = reply.get("code")
        error = str(reply.get("error") or "")
        if code == 429:
            retry = reply.get("retry_after")
            self._retry_in(float(retry) if isinstance(retry, int | float) else CATALOG_INTERVAL)
            return
        # 12.2: the two kinds of 409 are told apart by `reason`, never by the error text
        reason = reply.get("reason")
        if code == 409 and reason == "applying":
            self._retry_in(APPLYING_RETRY)
            return
        if code == 403:
            self._refused(ISSUE_BRIDGE_NOT_ADMIN, {})
        elif code == 409 and reason == "instance":
            stored = f"{reply.get('name')} ({reply.get('instance')})"
            self._refused(ISSUE_BRIDGE_OTHER_INSTANCE, {"stored": stored})
        else:
            # 400 (with clashes), 413, 500 and anything else: shown until a catalog passes.
            # A clash's device is null when it is a new entry of the same catalog (12.2)
            clashes = ", ".join(
                f"{clash.get('name')} (Hub device {clash['device']})"
                if clash.get("device") is not None
                else f"{clash.get('name')} (the id of a new device)"
                for clash in reply.get("clashes") or ()
                if isinstance(clash, Mapping)
            )
            text = f"{code}: {error}" + (f" ({clashes})" if clashes else "")
            self._refused(ISSUE_BRIDGE_REFUSED, {"error": text})

    async def _accepted(
        self, catalog: Catalog, body: dict[str, Any], reply: Mapping[str, Any]
    ) -> None:
        if reply.get("changed") is True:
            self._last_changed = self._clock()
        self.catalog = catalog
        self._hub_body = body
        self._acked_here = True
        self.device_ids = {
            str(item["key"]): str(item["deviceId"])
            for item in reply.get("devices") or ()
            if isinstance(item, Mapping) and "key" in item and "deviceId" in item
        }
        # 12.2: the Hub keeps a command's first name; use it from now on. The names of
        # commands that left the export stay too: the Hub may keep those commands
        # (exported: false), and their names may not be taken by another command
        names = {key: dict(commands) for key, commands in self._names.items()}
        for key, commands in catalog.names().items():
            names.setdefault(key, {}).update(commands)
        for kept in reply.get("keptNames") or ():
            if isinstance(kept, Mapping) and kept.get("key") in names:
                names[str(kept["key"])][str(kept.get("command"))] = str(kept.get("name"))
        self._names = names
        self._profiles = dict(catalog.profiles)
        self._hub_holds = bool(catalog.devices)
        await self._store.async_save(
            {
                "names": self._names,
                "profiles": {key: p.to_json() for key, p in self._profiles.items()},
                "hub_holds": self._hub_holds,
            }
        )
        if reply.get("keptNames"):
            # The next catalog sends the kept names, so the catalog matches the Hub
            self.catalog = self.build()
        with ir.async_refresh_issues(
            self.hass, DOMAIN, issue_ids=BRIDGE_ISSUES, config_entry_id=self.entry.entry_id
        ):
            pass
        if not self._hub_holds:
            # The Hub dropped every device: nothing to do until something is exported
            self._listen()
        self._notify_accepted()

    @callback
    def _notify_accepted(self) -> None:
        for listener in list(self._accepted_listeners):
            listener()

    @callback
    def _refused(self, issue: str, placeholders: dict[str, str]) -> None:
        with ir.async_refresh_issues(
            self.hass, DOMAIN, issue_ids=BRIDGE_ISSUES, config_entry_id=self.entry.entry_id
        ):
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                issue,
                config_entry_id=self.entry.entry_id,
                is_fixable=False,
                severity=ir.IssueSeverity.ERROR,
                translation_key=issue,
                translation_placeholders={"name": self.entry.title, **placeholders},
            )

    # Commands (12.4)

    @callback
    def _handle_frame(self, frame: Mapping[str, Any]) -> None:
        if frame.get("type") != "ha_command":
            return
        request_id = frame.get("requestId")
        if not isinstance(request_id, str) or not request_id:
            _LOGGER.debug("ha_command without a requestId: %s", frame)
            return
        device_key = str(frame.get("deviceKey") or "")
        device = self.catalog.device(device_key) if self.catalog else None
        command = device.command(str(frame.get("commandKey"))) if device else None
        result = _Result(
            self, request_id, step=command is not None and command.command_class == "step"
        )
        previous = self._tails.get(device_key)
        task = self.entry.async_create_background_task(
            self.hass, self._run(frame, previous, result), f"{DOMAIN} ha_command {request_id}"
        )
        self._tails[device_key] = task

        def done(finished: asyncio.Task[None]) -> None:
            if self._tails.get(device_key) is finished:
                del self._tails[device_key]

        task.add_done_callback(done)

    async def _run(
        self, frame: Mapping[str, Any], previous: asyncio.Task[None] | None, result: _Result
    ) -> None:
        """Run one command after the device's previous one (12.4: in the order received)."""
        if previous is not None:
            await asyncio.wait([previous], timeout=QUEUE_WAIT)
        if result.dropped:
            return
        result.started = True
        try:
            domain, service, data = self._service_call(frame)
            await self.hass.services.async_call(domain, service, data, blocking=True)
        except CommandError as err:
            result.send(ok=False, error=str(err))
        except Exception as err:  # noqa: BLE001 - every failure must still answer the Hub
            result.send(ok=False, error=str(err) or type(err).__name__)
        else:
            result.send(ok=True)

    def _service_call(self, frame: Mapping[str, Any]) -> tuple[str, str, dict[str, Any]]:
        device_key = str(frame.get("deviceKey"))
        command_key = str(frame.get("commandKey"))
        device = self.catalog.device(device_key) if self.catalog else None
        if device is None:
            raise CommandError(f"device {device_key} is not exported")
        command = device.command(command_key)
        if command is None:
            raise CommandError(f"command {command_key} of {device.name} is not exported")
        state = self.hass.states.get(command.entity_id)
        if state is None:
            raise CommandError(f"Entity {command.entity_id} not found")
        if state.state == STATE_UNAVAILABLE:
            raise CommandError(f"Entity {command.entity_id} is unavailable")
        return command.domain, command.service, command.service_data(frame.get("value"), state)


class _Result:
    """The one `ha_command_result` of a command: its own, or one sent after 1.5 s.

    After 1.5 s a call that runs is answered "still running" and goes on (12.4). A step
    command that has not started yet is answered "device busy" and never runs: the Hub
    sends a held key's next tick as soon as the previous one is answered (12.4 Held
    keys), and ticks queued behind a slow device would keep stepping after the release.
    """

    def __init__(self, bridge: HaBridge, request_id: str, *, step: bool) -> None:
        self._bridge = bridge
        self._request_id = request_id
        self._step = step
        self._sent = False
        self.started = False
        self.dropped = False
        bridge._results.add(self)  # noqa: SLF001
        self._unsub = async_call_later(bridge.hass, ANSWER_WITHIN, self._late)

    @callback
    def _late(self, _now: Any) -> None:
        self._unsub = None
        if self._step and not self.started:
            # A held key's next tick comes once this is answered: a step still queued
            # behind a slow call is dropped, so nothing keeps stepping after the release
            self.dropped = True
            self.send(ok=False, error=BUSY)
            return
        # The call is allowed to finish; its own result is not sent any more
        self.send(ok=False, error=STILL_RUNNING)

    @callback
    def cancel(self) -> None:
        if self._unsub is not None:
            self._unsub()
            self._unsub = None
        self._bridge._results.discard(self)  # noqa: SLF001

    @callback
    def send(self, *, ok: bool, error: str | None = None) -> None:
        if self._sent:
            return
        self._sent = True
        self.cancel()
        frame: dict[str, Any] = {
            "action": "ha_command_result",
            "requestId": self._request_id,
            "ok": ok,
        }
        if error is not None:
            frame["error"] = error
        bridge = self._bridge
        bridge.entry.async_create_background_task(
            bridge.hass, _send(bridge.transport, frame), f"{DOMAIN} ha_command_result"
        )


async def _send(transport: HarmonyNgTransport, frame: Mapping[str, Any]) -> None:
    try:
        await transport.bridge_send(frame)
    except HarmonyNgError as err:
        # The bridge left: the Hub answered the command 503 itself (12.5)
        _LOGGER.debug("Result %s not sent: %s", frame.get("requestId"), err)
