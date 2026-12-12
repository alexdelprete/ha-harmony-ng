"""Device state reports: the state of Home Assistant entities, reported to the Hub.

Harmony-NG docs/API.md 13.4 (roadmap 4.1, step 3 of discussion 351). Two kinds of Hub
devices take their state from Home Assistant: exported devices (section 12), whose state
is their entity's, and plain Hub devices whose `stateSource` the user set to `ha`, each
mapped in the options flow to the entity that tells its state.

One report holds every device; changes are gathered for 2 s, a report goes at least every
30 s and at most once a second, and at once after a connect. While a Home Assistant
instance is stored on the Hub, reports are taken only from the bridge's connection (13.4),
so then the bridge must have this connection first. Nothing runs without the capability
`device_state_reports` or without a device to report.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
import logging
import re
import time
from typing import Any, Final

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import STATE_UNAVAILABLE
from homeassistant.core import Event, EventStateChangedData, HomeAssistant, State, callback
from homeassistant.helpers import entity_registry as er, issue_registry as ir
from homeassistant.helpers.event import async_call_later, async_track_state_change_event

from .bridge import HaBridge
from .const import CONF_STATE_ENTITIES, DOMAIN, ISSUE_STATE_REPORTS_REFUSED
from .coordinator import HarmonyNgCoordinator
from .pyharmonyng import (
    CAP_DEVICE_STATE_REPORTS,
    MAX_ADMIN_FRAME,
    HarmonyNgError,
    HarmonyNgProtocolError,
)

_LOGGER = logging.getLogger(__name__)

REPORTER: Final = "ha"
COALESCE: Final = 2.0
"""Seconds to gather changes into one report (13.4 rule 6)."""
HEARTBEAT: Final = 30.0
"""Seconds between reports when nothing changes (13.4 rule 3)."""
MIN_INTERVAL: Final = 1.0
"""Seconds between two reports: the Hub takes at most one a second (429)."""
REPLY_WITHIN: Final = 10.0
RETRY: Final = 5.0
"""Seconds before sending again a report that got no answer while the socket stayed up."""
MAX_FRAME: Final = 4095
"""A WebSocket frame on a connection without an admin token while authentication is on."""
MAX_INPUT: Final = 63
MAX_APP: Final = 32

# 13.4: text without control characters U+0000 to U+001F and U+007F to U+009F
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]")
# The prompt's closed list (13.4): anything else is unknown, never invented
POWER_ON_STATES: Final = frozenset({"on", "idle", "playing", "paused"})
POWER_OFF_STATES: Final = frozenset({"off", "standby"})
PLAYING_STATES: Final = frozenset({"playing", "paused", "idle"})


def monotonic() -> float:
    """Return the reporter's clock; the tests replace it."""
    return time.monotonic()


def report_text(value: Any, limit: int) -> str | None:
    """Return `value` as report text, None when nothing is left.

    No control characters, at most `limit` bytes, cut on a character boundary (13.4). A
    lone surrogate (text an integration decoded badly) is no UTF-8: it goes too.
    """
    if not isinstance(value, str):
        return None
    text = _CONTROL.sub("", value).strip()
    text = text.encode("utf-8", "ignore")[:limit].decode("utf-8", "ignore").strip()
    return text or None


def _fraction(value: Any, scale: float) -> float | None:
    """Return `value / scale` when it is a number that gives 0 to 1, else None."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    result = value / scale
    return round(result, 3) if 0 <= result <= 1 else None


def state_entry(
    device_id: str, state: State | None, *, inputs: tuple[str, ...] | None = None
) -> dict[str, Any]:
    """Return a device's report entry from its entity's state (13.4).

    Args:
        device_id: the Hub device id.
        state: the entity's state, None when the entity does not exist.
        inputs: the names the Hub takes as `input`: the options of an exported device's
            Input select (12.2); None for a plain device, whose input names the Hub does
            not know (13.4, `input`).
    """
    if state is None or state.state == STATE_UNAVAILABLE:
        # Rule 2: an unavailable device has power unknown
        return {"device": device_id, "available": False, "power": "unknown"}
    value = state.state
    power = "on" if value in POWER_ON_STATES else "off" if value in POWER_OFF_STATES else "unknown"
    entry: dict[str, Any] = {"device": device_id, "available": True, "power": power}
    attributes = state.attributes
    fields: dict[str, Any] = {}
    if state.domain == "media_player":
        raw = attributes.get("source")
        if inputs is None:
            source = report_text(raw, MAX_INPUT)
        else:
            # An exported device's input is one of its select's options as the catalog sent
            # them, unchanged (12.2); one the Hub would refuse as text (a C1 control) is left out
            source = raw if raw in inputs and not _CONTROL.search(raw) else None
        fields["input"] = source
        fields["volume"] = _fraction(attributes.get("volume_level"), 1)
        muted = attributes.get("is_volume_muted")
        fields["muted"] = muted if isinstance(muted, bool) else None
        fields["playing"] = value if value in PLAYING_STATES else None
        fields["app"] = report_text(attributes.get("app_name"), MAX_APP) or report_text(
            attributes.get("media_title"), MAX_APP
        )
    elif state.domain == "light":
        fields["level"] = _fraction(attributes.get("brightness"), 255)
    elif state.domain == "fan":
        fields["level"] = _fraction(attributes.get("percentage"), 100)
    elif state.domain == "cover":
        fields["level"] = _fraction(attributes.get("current_position"), 100)
    entry.update((key, field) for key, field in fields.items() if field is not None)
    return entry


@callback
def _is_rename(data: er.EventEntityRegistryUpdatedData) -> bool:
    """Return whether the registry event is an entity id that changed."""
    return data["action"] == "update" and "old_entity_id" in data


@dataclass(frozen=True, slots=True)
class Source:
    """Where a reported Hub device takes its state from."""

    entity_id: str
    inputs: tuple[str, ...] | None = None


class StateReporter:
    """Reports the state of the mapped and the exported entities to the Hub."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        coordinator: HarmonyNgCoordinator,
        bridge: HaBridge,
    ) -> None:
        """Prepare the reporter; `async_setup` starts it when there is something to report."""
        self.hass = hass
        self.entry = entry
        self.coordinator = coordinator
        self.bridge = bridge
        self._mapping: dict[str, str] = dict(entry.options.get(CONF_STATE_ENTITIES, {}))
        self._clock: Callable[[], float] = monotonic
        self.session = int(time.time() * 1000)
        self.seq = 0
        self._last_sent: float | None = None
        self._unsub_timer: Callable[[], None] | None = None
        self._due: float | None = None
        self._unsub_states: Callable[[], None] | None = None
        self._entity_ids: frozenset[str] = frozenset()
        self._sending = False
        self._again = False
        self._stopped = False
        self._asked_bridge = False
        # The Hub's bridge status as last seen: the stored instance and the device counts
        self._bridge_seen: tuple[str | None, int, int] | None = None
        self._last_entries: dict[str, dict[str, Any]] = {}
        self.last_answer: dict[str, Any] | None = None
        self.rejected: tuple[Mapping[str, Any], ...] = ()

    @property
    def mapping(self) -> dict[str, str]:
        """Return the plain Hub devices mapped to entities: device id to registry id."""
        return dict(self._mapping)

    @property
    def capable(self) -> bool:
        """Return whether the Hub takes reports."""
        return CAP_DEVICE_STATE_REPORTS in self.coordinator.transport.capabilities

    @callback
    def async_setup(self) -> None:
        """Follow the sources from now on."""
        self.entry.async_on_unload(self.coordinator.async_add_listener(self._refresh))
        self.entry.async_on_unload(self.bridge.async_add_accepted_listener(self._accepted))
        # A renamed entity: its new entity id is followed at once, not at the next heartbeat
        self.entry.async_on_unload(
            self.hass.bus.async_listen(
                er.EVENT_ENTITY_REGISTRY_UPDATED, self._renamed, event_filter=_is_rename
            )
        )
        self.entry.async_on_unload(self._stop)
        self._refresh()

    @callback
    def async_set_mapping(self, mapping: Mapping[str, str]) -> None:
        """Use another mapping, chosen in the options flow, and report it at once."""
        self._mapping = dict(mapping)
        self._refresh()
        self._schedule(0)

    @callback
    def async_connected(self) -> None:
        """Report at once after a connect: a Hub that restarted knows no state (rule 5)."""
        self._asked_bridge = False
        self._last_entries = {}
        if self._wanted():
            self._schedule(0)

    # Sources

    def sources(self) -> dict[str, Source]:
        """Return every device to report, by Hub device id."""
        sources: dict[str, Source] = {}
        catalog = self.bridge.catalog
        if catalog is not None:
            for device in catalog.devices:
                hub_id = self.bridge.device_ids.get(device.key)
                if not device.state or hub_id is None or not device.commands:
                    continue
                selector = device.command("input")
                sources[hub_id] = Source(
                    device.commands[0].entity_id,
                    inputs=selector.options if selector is not None else (),
                )
        data = self.coordinator.data
        registry = er.async_get(self.hass)
        for hub_id, registry_id in self._mapping.items():
            device = data.inventory.device(hub_id) if data is not None else None
            entity = registry.entities.get_entry(registry_id)
            # 13.4: only a device whose stateSource is ha takes the report
            if device is None or device.state_source != REPORTER or entity is None:
                continue
            sources.setdefault(hub_id, Source(entity.entity_id))
        return sources

    def _wanted(self) -> bool:
        # With no source the reporter says nothing: the Hub's 90 s rule makes the devices it
        # reported unknown, as for a reporter that stops (13.4 rules 3 and 4)
        return self.capable and bool(self.sources())

    @callback
    def _refresh(self) -> None:
        """Follow the entities of the current sources; stop when there is nothing to do."""
        self._bridge_changed()
        sources = self.sources() if self.capable else {}
        entity_ids = frozenset(source.entity_id for source in sources.values())
        if entity_ids != self._entity_ids:
            if self._unsub_states is not None:
                self._unsub_states()
                self._unsub_states = None
            if entity_ids:
                self._unsub_states = async_track_state_change_event(
                    self.hass, list(entity_ids), self._state_changed
                )
            self._entity_ids = entity_ids
            self._schedule(COALESCE)
        if not self._wanted():
            self._cancel_timer()
            self.bridge.async_need_bridge(needed=False)
            # Nothing is sent any more, so no report can clear a refusal: it ends here
            self._clear_refusal()

    @callback
    def _bridge_changed(self) -> None:
        """Check again when the Hub's bridge status changes (12.6).

        A forget frees the place another instance held, or that exported devices this
        entry does not know kept: reports may go now, not only after the next change.
        """
        data = self.coordinator.data
        status = data.ha_bridge if data is not None else None
        seen = (status.instance, status.devices, status.not_exported) if status else None
        if seen == self._bridge_seen:
            return
        if (seen and seen[0]) != (self._bridge_seen and self._bridge_seen[0]):
            # Another stored instance: the bridge may be asked again
            self._asked_bridge = False
        self._bridge_seen = seen
        self._schedule(0)

    @callback
    def _state_changed(self, event: Event[EventStateChangedData]) -> None:
        """Report a change of what the Hub sees; a media player's position alone is none."""
        entity_id = event.data["entity_id"]
        for hub_id, source in self.sources().items():
            if source.entity_id != entity_id:
                continue
            entry = state_entry(hub_id, event.data["new_state"], inputs=source.inputs)
            if self._last_entries.get(hub_id) != entry:
                self._schedule(COALESCE)
                return

    @callback
    def _renamed(self, _event: Event[er.EventEntityRegistryUpdatedData]) -> None:
        self._refresh()

    @callback
    def _accepted(self) -> None:
        """The bridge's catalog was accepted: its device ids may be new, and reports may go."""
        self._refresh()
        if self._wanted():
            self._schedule(0)

    # Timing

    @callback
    def _schedule(self, delay: float) -> None:
        """Report in `delay` seconds, unless a report is already due sooner."""
        if self._stopped or not self._wanted():
            # Unloaded: a report on its way when the entry unloads arms nothing after it
            return
        due = self._clock() + delay
        if self._unsub_timer is not None and self._due is not None and self._due <= due:
            return
        self._cancel_timer()
        self._due = due
        self._unsub_timer = async_call_later(self.hass, delay, self._fire)

    @callback
    def _cancel_timer(self) -> None:
        if self._unsub_timer is not None:
            self._unsub_timer()
        self._unsub_timer = None
        self._due = None

    @callback
    def _fire(self, _now: Any) -> None:
        self._unsub_timer = None
        self._due = None
        self.entry.async_create_background_task(self.hass, self._send(), f"{DOMAIN} report")

    @callback
    def _stop(self) -> None:
        self._stopped = True
        self._cancel_timer()
        if self._unsub_states is not None:
            self._unsub_states()
            self._unsub_states = None

    # Sending

    async def _send(self) -> None:
        if self._sending:
            # Due while one is on its way: after its answer
            self._again = True
            return
        if not self._wanted():
            return
        transport = self.coordinator.transport
        if not transport.connected:
            return
        if (
            self._last_sent is not None
            and (wait := self._last_sent + MIN_INTERVAL - self._clock()) > 0
        ):
            self._schedule(wait)
            return
        status = self.coordinator.data.ha_bridge if self.coordinator.data else None
        stored = status.instance.lower() if status is not None and status.instance else None
        if status is not None and stored is not None:
            if stored != (await self.bridge.async_instance()).lower():
                # 13.4: another instance is the bridge; it alone may report as ha
                self._refused(f"Home Assistant instance {status.name} ({stored}) is the bridge")
                return
            if not self.bridge.is_bridge:
                if unknown := self.bridge.unknown_exported:
                    # The empty catalog that makes this connection the bridge would take
                    # them out of the export (12.2)
                    devices = "1 device" if unknown == 1 else f"{unknown} devices"
                    self._refused(
                        f"the Hub keeps {devices} this Home Assistant exported that this"
                        " entry does not export; export them again, or forget this"
                        " instance on the Hub"
                    )
                    return
                # This connection must become the bridge first: the bridge sends its catalog
                # (empty if nothing is exported) and calls back once it is accepted. Asked
                # once per connection, so a refused catalog is not sent again on every change
                if not self._asked_bridge:
                    self._asked_bridge = True
                    self.bridge.async_need_bridge()
                return
        sources = self.sources()
        states = [
            state_entry(hub_id, self.hass.states.get(source.entity_id), inputs=source.inputs)
            for hub_id, source in sorted(sources.items())
        ]
        self.seq += 1
        report = {"reporter": REPORTER, "session": self.session, "seq": self.seq, "states": states}
        # 65535 bytes only on the bridge's connection, which has an admin token while
        # authentication is on (12.1); anywhere else 4095, and REST above that (13.4).
        # The bridge's own ack says so: the status event may come after it
        admin_frames = self.bridge.is_bridge
        sent_at = self._clock()
        self._sending = True
        try:
            try:
                reply = await transport.bridge_request(
                    "device_state",
                    report,
                    reply_within=REPLY_WITHIN,
                    max_bytes=MAX_ADMIN_FRAME if admin_frames else MAX_FRAME,
                )
            except HarmonyNgProtocolError:
                # Larger than a frame here: without a stored instance REST takes it (13.4)
                reply = await transport.post_device_state(report)
        except HarmonyNgError as err:
            _LOGGER.debug("Device state report not answered: %s", err)
            if transport.connected:
                # No answer while the socket stays up: the Hub's 90 s rule must not run out.
                # It may have taken the report, so the second counts from now
                self._last_sent = self._clock()
                self._schedule(RETRY)
            # Otherwise the next connect reports again
            return
        finally:
            self._sending = False
            if self._again:
                self._again = False
                self._schedule(0)
        self._answer(states, reply, sent_at)

    @callback
    def _answer(
        self, states: list[dict[str, Any]], reply: Mapping[str, Any], sent_at: float
    ) -> None:
        """Handle every answer of 13.4; `sent_at` is when the report went."""
        self.last_answer = {
            key: reply.get(key)
            for key in (
                "ok",
                "code",
                "error",
                "accepted",
                "last_seq",
                "last_session",
                "retry_after",
            )
        }
        if reply.get("ok") is True:
            # The Hub counts its second from accepted reports only: after a 409 the next
            # report goes at once (device_state.c)
            self._last_sent = self._clock()
            self._last_entries = {entry["device"]: entry for entry in states}
            rejected = tuple(
                item for item in reply.get("rejected") or () if isinstance(item, Mapping)
            )
            if rejected != self.rejected:
                for item in rejected:
                    _LOGGER.warning(
                        "The Hub did not take the state of device %s: %s",
                        item.get("device"),
                        item.get("error"),
                    )
            self.rejected = rejected
            self._clear_refusal()
            # Rule 3: at least every 30 s, so counted from the send, not the answer
            self._schedule(max(0.0, sent_at + HEARTBEAT - self._clock()))
            return
        code = reply.get("code")
        if code == 409 and isinstance(reply.get("last_session"), int):
            # A report of an older session: go on at once above the Hub's (13.4)
            self.session = int(reply["last_session"]) + 1
            self.seq = 0
            self._schedule(0)
            return
        if code == 409 and isinstance(reply.get("last_seq"), int):
            self.seq = max(self.seq, int(reply["last_seq"]))
            self._schedule(0)
            return
        if code == 429:
            retry = reply.get("retry_after")
            self._cancel_timer()
            self._schedule(float(retry) if isinstance(retry, int | float) else MIN_INTERVAL)
            return
        self._refused(f"{code}: {reply.get('error') or 'refused'}")
        if code == 500:
            # Nothing applied (out of memory on the Hub): the reporter sends it again
            self._schedule(RETRY)

    @callback
    def _clear_refusal(self) -> None:
        with ir.async_refresh_issues(
            self.hass,
            DOMAIN,
            issue_ids=[ISSUE_STATE_REPORTS_REFUSED],
            config_entry_id=self.entry.entry_id,
        ):
            pass

    @callback
    def _refused(self, error: str) -> None:
        """Show why the Hub takes no report; the next change or connect tries again."""
        with ir.async_refresh_issues(
            self.hass,
            DOMAIN,
            issue_ids=[ISSUE_STATE_REPORTS_REFUSED],
            config_entry_id=self.entry.entry_id,
        ):
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                ISSUE_STATE_REPORTS_REFUSED,
                config_entry_id=self.entry.entry_id,
                is_fixable=False,
                severity=ir.IssueSeverity.WARNING,
                translation_key=ISSUE_STATE_REPORTS_REFUSED,
                translation_placeholders={"name": self.entry.title, "error": error},
            )
