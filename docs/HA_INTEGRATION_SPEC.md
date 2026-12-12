# Implementation specification for the Harmony NG integration and pyharmonyng

Version 1.3, 2026-12-06 (1.2: 2026-12-03, 1.1: 2026-11-09, 1.0: 2026-11-06). Companion to
`docs/HA_INTEGRATION_ARCHITECTURE.md` (the design and its reasoning) and to `docs/HA_INTEGRATION_FIRMWARE_SPEC.md`
(what the firmware provides). This document pins what the integration and its library implement, entity by entity
and call by call, so that the two integration and the firmware side know which flag unlocks what.

Version 1.1 records what was built, up to integration release 0.1.7 and firmware specification 1.1. Where the
implementation differs from version 1.0 the text says so ("As built"); section 7 lists what was added beyond it.

Version 1.2 describes the integration as WebSocket only, from release 0.1.13: the API transport (REST plus the
WebSocket) is the only one. Section 7.1 records why the MQTT transport was removed and how entries were migrated.

Version 1.3 adds section 7.2: the integration side of the Home Assistant bridge (Harmony-NG `docs/API.md` section 12,
roadmap 4.5 step 1), built against a fake Hub before any firmware has it.

## 0. Scope and delivery

Two components, one repository for now:

- **pyharmonyng**, a typed asyncio client for the Hub's REST and WebSocket API. No Home Assistant
  imports, its own tests replaying the fixtures the firmware repository records. During the
  implementation it lives vendored inside the integration at
  `custom_components/harmony_ng/pyharmonyng/`, so Home Assistant can import it without a PyPI
  release; its tests live in `tests/pyharmonyng/`. At the end of the implementation it moves to
  its own repository and to PyPI (the name was free on 2026-11-06), the vendored copy is deleted
  and `manifest.json` pins the released version. The package keeps the discipline of a separate
  library from day one: no imports from the integration, relative imports only inside the package.
- **ha-harmony-ng**, this repository: the custom integration.

Milestones, each one pull request per repository, aligned with the firmware ones:

<!-- pyml disable md013 -->

| Milestone | Needs firmware | Content |
| --- | --- | --- |
| L1 library 0.1 | milestone 1 fixtures | REST models, WebSocket listener, exceptions, capability helpers, fixture replay tests; vendored in the integration |
| I1 integration 0.1 | milestone 1 on the Hub (milestone 2 for discovery) | API transport, config flow with zeroconf, all first-release entities, services, repairs, diagnostics, quality scale rules except the MQTT-specific ones |
| I2 integration 0.2 | milestone 3 | MQTT transport, transport step in the config flow, transport switch in reconfigure, parity tests (all removed in 0.1.13), orphaned discovery entity repair |
| I3 integration 0.3 | milestone 1 (capture), milestone 3 (MQTT actions) | Update entity, infrared receiver, child devices with a remote per configured device |

<!-- pyml enable md013 -->

Rules that apply throughout: the repository's CLAUDE.md (pre-commit before every commit, tests in
CI only, 97 percent coverage, `translations/en.json` as the string source, no `strings.json`);
Home Assistant minimum 2026.8.0; Python 3.14; no personal data in fixtures or docs.

**As built**: the Home Assistant minimum is 2026.11.0 (raised by the shared scaffolding). The library is still vendored
and `manifest.json` lists no requirements; the move to PyPI stays at the end of the implementation.

## 1. Library: pyharmonyng

### 1.1 Layout

```text
custom_components/harmony_ng/pyharmonyng/   (moves to its own repository at the end)
  __init__.py        public exports and __version__
  client.py          HarmonyNgClient (REST)
  listener.py        HarmonyNgListener (WebSocket)
  models.py          frozen dataclasses
  events.py          event parsing into models
  exceptions.py
  capabilities.py    flag names and MIN_API_VERSION
  py.typed
tests/pyharmonyng/
  fixtures/          copied from the firmware repository tests/fixtures/ha
  test_client.py, test_listener.py, test_models.py, test_events.py
```

Requires Python 3.13 or newer, `aiohttp` only. Strict typing (ty in this repository, mypy strict
once it has its own), `py.typed` shipped. Semantic versions; once released, the integration pins
an exact version in `manifest.json`. While vendored, `ApiTransport` imports it relatively.

### 1.2 Client

```python
class HarmonyNgClient:
    def __init__(self, host: str, session: aiohttp.ClientSession, *, port: int = 8089,
                 token: str | None = None, request_timeout: float = 10.0) -> None: ...
    async def get_status(self) -> HubStatus
    async def get_inventory(self) -> Inventory          # devices with command names only
    async def get_activities(self) -> tuple[Activity, ...]
    async def get_activity_state(self) -> ActivityState
    async def get_rf_status(self) -> RfStatus
    async def get_bt_status(self) -> BtStatus
    async def start_activity(self, activity_id: str) -> None
    async def power_off(self) -> None
    async def cancel_activity(self) -> None
    async def send_command(self, device_id: str, command: str, *,
                           port: int | None = None, repeats: int = 1) -> None   # one tap
    async def ir_raw(self, frequency: int, timings: Sequence[int], *, port: int = 7,
                     repeats: int = 1) -> None
    async def bt_key(self, key: str, *, action: KeyAction = KeyAction.TAP,
                     target: str | None = None) -> None
    async def rf_wake(self, slot: int) -> None
    async def rf_sleep(self, slot: int) -> None
    async def push_config(self) -> None                  # "sync remotes"
    async def activity_help(self) -> HelpResult
    async def activity_help_answer(self, device_id: str, *, on: bool) -> None
```

- Press, hold and release are not on the REST API (`/api/ir-send` sends a tap); they go through
  the listener's `send_command`, which uses the WebSocket `cmdAction` field.
- The session is injected and never closed by the library (Platinum `inject-websession`).
- Every call maps HTTP errors to exceptions (1.5). A `409` becomes `HarmonyNgBusyError`. A `401`
  or `403` becomes `HarmonyNgAuthError`. Connection and timeout errors become
  `HarmonyNgConnectionError`. Any other non-2xx, or a 2xx body whose `ok` or `success` is false,
  becomes `HarmonyNgApiError` with the Hub's `error` string and the status code.
- **As built**: firmware with the activity request queue (harmony-ng PR #105) no longer refuses an activity start or
  power off during a transition. REST answers 200 with `state` `queued`, and the WebSocket and MQTT acknowledgements
  carry the same `state`; the Hub runs the latest request when the transition completes. The library treats it as
  any success. The waiting request is `queued` in `GET /api/activity`, the `activity_state` event (sent also when
  only the queue changes), the snapshot and the retained MQTT `activity_state`: the id, `-1` for power off, `null`
  when none. `ActivityState.queued` holds it (`None` also on firmware without the queue), and the Hub's remote shows
  it as `activity_queued` (2.7). Firmware without the queue still answers `409`, which stays `HarmonyNgBusyError`.
- `get_status` raises `HarmonyNgUnsupportedError` when the reply has no `hub_id` or an `api_version`
  below `MIN_API_VERSION` (firmware before milestone 1) and exposes `HubStatus.capabilities` as a
  frozenset of strings.
- No retries in the library. The coordinator decides.

### 1.3 Listener

```python
class HarmonyNgListener:
    def __init__(self, host: str, session: aiohttp.ClientSession, *, port: int = 8089,
                 token: str | None = None, on_event: Callable[[HubEvent], None],
                 on_connection: Callable[[bool], None],
                 on_snapshot: Callable[[Snapshot], None] | None = None) -> None: ...
    async def start(self) -> Snapshot        # connects, returns the first snapshot
    async def stop(self) -> None
    async def request_snapshot(self) -> Snapshot
    async def send_action(self, action: str, **fields) -> Mapping[str, Any]   # awaits the ack
    async def start_activity(self, activity_id: str) -> None
    async def power_off(self) -> None
    async def cancel_activity(self) -> None
    async def send_command(self, device_id: str, command: str, *,
                           action: CommandAction = CommandAction.TAP) -> None
    async def bt_key(self, key: str, *, action: KeyAction = KeyAction.TAP,
                     target: str | None = None) -> None
    @property
    def connected(self) -> bool
    @property
    def last_seq(self) -> int
```

- Connects to `ws://host:port/ws?token=...` when a token is set, otherwise without the query.
- The first frame must be a `snapshot`; anything else is a protocol error that closes the socket.
- Every subsequent frame is parsed by `events.parse` into a `HubEvent` subclass
  (`ActivityStateEvent`, `ActivityProgressEvent`, `ConfigChangedEvent`, `BtStatusEvent`,
  `RfStatusEvent`, `ButtonEvent`) or ignored with a debug log when unknown.
- Reconnects on any error with backoff 1, 2, 4, 8, 16, 30 s, forever, until `stop`. After a
  reconnect it compares the new snapshot's `seq` with `last_seq` and sets
  `Snapshot.gap = True` when events were missed, so the coordinator refetches inventory.
- Answers server pings (aiohttp does) and treats 45 s of silence as a dead socket (the server
  pings every 30 s).
- `on_connection(False)` fires on loss, `on_connection(True)` after the snapshot of a reconnect,
  which is delivered through `on_snapshot` (as is any unsolicited snapshot the Hub sends).
- Requests over the socket carry a `msgId`; the matching acknowledgement resolves them. An
  acknowledgement with `ok` false raises `HarmonyNgBusyError` when its error mentions busy,
  otherwise `HarmonyNgApiError`; no acknowledgement within 10 s raises `HarmonyNgConnectionError`.
  Pending requests fail when the socket drops.

### 1.4 Models

Frozen dataclasses with `from_json` classmethods; unknown keys ignored, missing optional keys
default to `None` so an older firmware never raises in parsing:

`HubStatus` (hub_id, hub_name, version, api_version, capabilities, auth_enabled, uptime_sec,
legacy_enabled, mdns_enabled, mqtt: MqttInfo | None), `ActivityState` (activity_id, state:
ActivityStatus enum idle, starting, running, stopping, busy, sending), `Activity` (id, name,
type, order), `Device` (id, name, type, manufacturer, model, control_port, commands:
tuple[str, ...], mqtt), `Inventory` (devices), `RfSlot` (slot, active, remote_id, model,
has_screen, battery_percent, charging, voltage_mv, config_version, hub_config_version, in_sync,
sw_version, last_seen_s), `RfStatus` (running, connected, pairing_active, slots), `BtHost` (bdaddr,
name, connected), `BtStatus` (running, connected, target, hosts), `ButtonEvent` (slot, 0 when
the event names none, button, action, device_id, command, source, ts), `Snapshot` (hub, activity_state, bt_status, rf_status,
config_files: Mapping[str, int], seq, gap, sleep_timer), `SleepTimer` (active, activity_id, minutes,
ends_at, remaining_s, reason; 0.1.15), `HelpResult`.

**As built**: `HubStatus` also has `commit`, `firmware`, `boot_time` (Unix time from the Hub, `None` until its clock
is set), `ir_capture` and `ir_capture_error` (present only while the receiver has a problem). `RfSlot` also has
`model_name` (`None` while the Hub does not know the product), `skin`, `equad_id`, `battery_reported_at` (Unix time or
`None`) and `battery_restored` (true for a report `hub_rf` restored after a restart). `IrCaptureEvent` and
`IrReceivedEvent` join the event classes.

### 1.5 Exceptions and capabilities

```python
class HarmonyNgError(Exception)
class HarmonyNgConnectionError(HarmonyNgError)
class HarmonyNgAuthError(HarmonyNgError)
class HarmonyNgBusyError(HarmonyNgError)
class HarmonyNgApiError(HarmonyNgError)        # .code, .message
class HarmonyNgUnsupportedError(HarmonyNgError)  # firmware too old
```

`capabilities.py` defines the flag names of the firmware spec as constants and `MIN_API_VERSION =
2`. Firmware version strings are never compared; they are shown to the user only. Release numbers
belong to upstream, so a gate on them would break on the fork.

### 1.6 Tests

Fixtures are the JSON and NDJSON files recorded by the firmware repository (its spec, section 7).
`test_client.py` serves them from an aiohttp test server and checks every model; `test_listener.py`
replays `ws_activity_switch.ndjson` and the other frame files through a test WebSocket and checks
the event sequence, the gap detection and the reconnect backoff with a fake clock. Coverage 100
percent on `models.py` and `events.py`, 95 percent overall.

## 2. Integration

### 2.1 Layout

```text
custom_components/harmony_ng/
  __init__.py        setup, unload, migration, services registration call
  config_flow.py     user, zeroconf, auth, reauth, reconfigure, options
  const.py           DOMAIN, VERSION, keys, capability names, MIN_API_VERSION
  coordinator.py     HarmonyNgCoordinator, HubState
  entity.py          HarmonyNgEntity base, device helpers, remote identity migration
  transport/
    __init__.py      HarmonyNgTransport protocol, TransportEvent
    api.py           ApiTransport (pyharmonyng)
  remote.py select.py sensor.py binary_sensor.py button.py event.py infrared.py
  services.py        integration-level services
  repairs.py         issue creation and fix flows
  diagnostics.py
  icons.json translations/en.json quality_scale.yaml manifest.json services.yaml
  brand/             icon and logo
tests/               one module per source module, snapshot tests per platform, fixtures/
```

`manifest.json`: `integration_type` `hub`, `iot_class` `local_push`, `requirements`
`["pyharmonyng==0.1.0"]`, `zeroconf`
`[{"type": "_harmony-ng._tcp.local."}]`, `quality_scale` `platinum`, `version` as per CLAUDE.md.

### 2.2 Transport interface

```python
class HarmonyNgTransport(Protocol):
    capabilities: frozenset[str]
    hub_id: str
    async def connect(self) -> Snapshot
    async def disconnect(self) -> None
    async def fetch_inventory(self) -> Inventory
    async def fetch_activities(self) -> tuple[Activity, ...]
    async def start_activity(self, activity_id: str) -> None
    async def power_off(self) -> None
    async def cancel_activity(self) -> None
    async def send_command(self, device_id: str, command: str, action: CommandAction, repeats: int) -> None
    async def ir_send(self, device_id: str, command: str, port: int, repeats: int) -> None
    async def ir_raw(self, frequency: int, timings: Sequence[int], port: int, repeats: int) -> None
    async def bt_key(self, key: str, action: KeyAction, target: str | None) -> None
    async def rf_wake(self, slot: int) -> None
    async def rf_sleep(self, slot: int) -> None
    async def push_config(self) -> None
    async def activity_help(self) -> HelpResult
    async def activity_help_answer(self, device_id: str, on: bool) -> None
    async def update_check(self) -> UpdateStatus
    async def update_status(self) -> UpdateStatus
    async def update_apply(self) -> None
    async def ir_capture(self, enabled: bool) -> None
    def set_callbacks(self, on_event: Callable[[HubEvent], None], on_connection: Callable[[bool], None]) -> None
```

The implementation raises the library exceptions; tests replace it with a `FakeTransport` at this
boundary.

**ApiTransport** wraps `HarmonyNgClient` and `HarmonyNgListener` with the session from
`async_get_clientsession`. `connect` validates the status (hub id, version, capabilities), starts
the listener and returns its snapshot.

### 2.3 Coordinator and state

`HarmonyNgCoordinator(DataUpdateCoordinator[HubState])` with `update_interval=None`.

```python
@dataclass(frozen=True)
class HubState:
    hub: HubStatus
    activity: ActivityState
    activities: tuple[Activity, ...]
    inventory: Inventory
    rf: RfStatus
    bt: BtStatus
    last_activity_id: str | None
    last_button: ButtonEvent | None
    connected: bool
    received_at: datetime
    sleep_timer: SleepTimer | None         # 0.1.15; None on firmware without the timer
    sleep_timer_ends_at: datetime | None   # arrival time plus remainingS while one runs
```

- `_async_setup`: `transport.connect()`, then `fetch_activities` and `fetch_inventory`, build the
  first `HubState`. Exceptions map: `HarmonyNgAuthError` to `ConfigEntryAuthFailed`,
  `HarmonyNgUnsupportedError` to `ConfigEntryNotReady` plus the `firmware_too_old` repair, anything
  else to `ConfigEntryNotReady`. No manual logging of these.
- Every `HubEvent` produces a new `HubState` through `async_set_updated_data`. `ConfigChangedEvent`
  with `activities` or `devices` in `files`, and a reconnect snapshot with `gap`, schedule a refetch
  of activities and inventory (debounced 2 s).
- `on_connection(False)` sets `connected=False` and reports the loss through
  `async_set_update_error`, so every entity turns unavailable and Home Assistant logs the loss
  once; the snapshot of the reconnect restores the state through `async_set_updated_data`, which
  logs the recovery (`log-when-unavailable`, no manual logging).
- `last_activity_id` is kept across power off for the remote entity's `last_activity` attribute
  and the `previous activity` option.
- **As built** (0.1.7): the Hub lists PowerOff (id `-1`) with the activities, as the Logitech configuration does. The
  coordinator leaves it out of `activities`, as the core integration does, so it is not an activity name in the
  remote, the select, the activity buttons or the options.
- **As built** (0.1.6): firmware without the A4 fix reports a remote's product as unknown after a `hub_rf` restart,
  until the remote reboots. When a slot's `product_name` turns `None` while its `remote_id` is unchanged, the
  coordinator keeps the model fields it had for that remote (`keep_known_products`); at setup it takes the model from
  the device registry. Another remote has another unit id and inherits nothing.
- Button events are not state: the coordinator hands each one to at most one owner, whose event entity
  registered a listener in `async_added_to_hass` (0.1.14): an event with a slot to that remote; an event
  without a slot, with source `api` and a device id (a command the Hub sent to that device) to the device's
  Commands entity when the inventory marks it MQTT-type, and to nobody otherwise; every other event
  without a slot (a Bluetooth remote's key, a button press posted without a slot or device) to the Hub's
  Button entity. A remote key bound to an MQTT-type device sends both events, and each owner sees its own.
- When a remote's unit id first appears, the coordinator re-keys the device and entity registry
  entries (2.6) and schedules a reload of the entry so the live entities pick up the new keys.

### 2.4 Capability handling

<!-- pyml disable md013 -->

| Condition | Behaviour |
| --- | --- |
| `hub_id` missing or `api_version` below 2 | setup fails with `ConfigEntryNotReady`; repair `firmware_too_old` bound to the entry, showing the version string seen and the firmware milestone needed |
| `ir_raw` absent | the three infrared entities are registered and unavailable |
| `rf_wake` absent | the wake buttons are registered and unavailable |
| `legacy` present and `legacy_enabled` true | repair `legacy_enabled` (informational): the core Harmony integration sees the same Hub, entities may exist twice |
| remote `remote_id` absent | the remote device is keyed by slot (2.6) until the id arrives |

<!-- pyml enable md013 -->

Capabilities are read once at connect. A capability never removes an entity: entities missing
their feature stay registered and unavailable, as the architecture doc requires.

### 2.5 Config flow

Entry data: `host`, `port`, `token` (optional). Entry unique id: `hub_id`. Entry title: the Hub name from the
status. Options: `default_activity` (an activity name or `previous`), `delay_secs` (float, default 0.4). Version 1.2
(entries of version 1.1 are migrated, 7.1).

<!-- pyml disable md013 -->

| Step | Shown when | Fields | Validation and errors |
| --- | --- | --- | --- |
| `user` | manual start | `host`, `port` (default 8089) | status call without token; `cannot_connect`, `not_harmony_ng` (no `hub_id`), `unsupported_firmware`; then `auth`, or the entry is created |
| `zeroconf` | mDNS record found | none | reads TXT `id`, `name`, `auth`, `api`; sets unique id `id`; `_abort_if_unique_id_configured(updates={host, port})` updates a known Hub's address; `unsupported_firmware` abort when TXT `api` is below the minimum; then `confirm` |
| `confirm` | discovery | none, shows name and host | continues to `auth` when TXT `auth` is `1`, else creates the entry after a status call |
| `auth` | the Hub reports `auth_enabled` | `token` | status call with the token; `invalid_auth`; then the entry is created |
| `reauth_confirm` | `ConfigEntryAuthFailed` | `token` | as `auth`, then `async_update_reload_and_abort` |
| `reconfigure` | user request | `host`, `port`, `token` | validates as above against the same `hub_id`; `hub_mismatch` otherwise; `async_update_reload_and_abort` |
| options | user request | `default_activity`, `delay_secs` | `OptionsFlowWithReload`; activity list from the coordinator |

<!-- pyml enable md013 -->

Abort reasons translated by core (`already_configured`, `already_in_progress`, `reauth_successful`,
`reconfigure_successful`) are not duplicated in `en.json`. Every form result passes `step_id`.

### 2.6 Devices and identity

<!-- pyml disable md013 -->

| Device | Identifiers | Fields | Notes |
| --- | --- | --- | --- |
| Hub | `(DOMAIN, hub_id)` | manufacturer Logitech, model Harmony Hub, model_id from `skin` when exposed, sw_version `version`, hw_version Logitech base firmware, serial_number `hub_id`, configuration_url `http://host:8089` | root device of the entry |
| Remote | `(DOMAIN, remote_id)` | manufacturer Logitech, model from the slot (`Harmony Ultimate`, `Harmony Elite`, ...), sw_version remote firmware, serial_number `remote_id`, via_device_id the Hub's registry id | one per active slot; the slot number is an attribute of its entities. As built: the model is the slot's `model_name`, or the product name for a screenless model, kept across a `hub_rf` restart (2.3) |
| Remote without id | `(DOMAIN, f"{hub_id}:slot{n}")` | as above, no serial | fallback for a remote running firmware that does not report its unit id |
| Configured device | `(DOMAIN, f"{hub_id}:device:{id}")`, a child device (`ChildDeviceInfo`, parent = the Hub's registry id) | name from the inventory | one per inventory device, added as the inventory changes; removable from the device page once it left the inventory |

<!-- pyml enable md013 -->

Identity migration: when an `RfStatusEvent` first carries `remote_id` for a slot whose device
exists under the fallback identifier, `entity.py` updates the device's identifiers and every
entity unique id of that slot from `{hub_id}:slot{n}` to `{remote_id}` through the device and
entity registries, once, before the state is applied. A slot that becomes inactive leaves its
device in place (`stale-devices`: the user removes it through the device page, which the
integration allows via `async_remove_config_entry_device` when the slot is not active).

**As built** (0.1.10): a remote swapped into a slot (`remote_id` A to B on an active slot) was not
followed, because the dynamic entities were keyed by slot number and only the fallback-to-unit-id
migration re-keyed a device. Remote entities are now keyed by the remote's identity (`remote_id`, or
`{hub_id}:slot{n}` while the Hub has none), so a new identity gets a device and entities on the
update that reports it, and an entity whose slot now holds another remote is unavailable. The
coordinator removes, with their entities, the remote devices whose identity no active slot reports,
the child devices of configured devices the inventory no longer lists, the Bluetooth host sensors
of hosts the Hub no longer lists and the command buttons of removed commands. It does so on every
change of those lists and once after setup, for what changed while Home Assistant was down, and
only from a complete report: remotes while the RF status says `running`, hosts while the Bluetooth
status says running, devices from a fetched inventory. The fallback-to-unit-id migration re-keys
without a reload since 0.1.17 (roadmap 4.8): the live entities take the unit id first, then the device
identifier and the unique ids move in the registry, all before stale devices are looked for, so the remote
keeps its device, entities and entity ids and never shows as gone. Setup runs the same
migration before the platforms, so a unit id that arrived while Home Assistant was down re-keys the
slot's device instead of leaving it to be removed as stale. A dynamic key whose
entities are gone from the registry is forgotten, so a remote, host or device that comes back gets
new entities, and Home Assistant restores the entity ids, names and areas of the removed entries.
`async_remove_config_entry_device` stays for anything the Hub cannot report. Activity buttons are
unchanged: unavailable once the activity is deleted.

**As built** (0.1.11): device info applied only when entities were added, so the Hub's
`sw_version` and `hw_version` after a firmware update, a remote's `sw_version` and a configured
device renamed on the Hub stayed stale until a reload. On every change of the hub object, the RF
status or the inventory the coordinator writes the current `sw_version` and `hw_version` of the
Hub, the `model`, `name`, `sw_version` and `serial_number` of each remote, and the name of each
configured device's child device. A value the Hub does not report (a product still unknown, a
missing version) leaves the registry as it is, so the remote model kept since 0.1.6 is not
blanked; `name_by_user` is never touched.

### 2.7 Entity catalogue

All entities set `has_entity_name=True`, take `translation_key` = key, use the coordinator, and are
unavailable while `connected` is false. Unique id = `{owner_id}_{key}` where `owner_id` is `hub_id`
or `remote_id` (or its fallback). Per-Bluetooth-host entities use `{hub_id}_bt_host_{bdaddr}` with
the address lowercased and colons removed.

<!-- pyml disable md013 -->

| Platform | Key | Owner | Category | Device class / options | Value and attributes | Availability beyond connected |
| --- | --- | --- | --- | --- | --- | --- |
| remote | `remote` (name None) | Hub | none | `RemoteEntityFeature.ACTIVITY` | `is_on` = activity not `-1`; attributes `current_activity` (name; `PowerOff` while off, as core), `activity_list` (without PowerOff), `last_activity`, `activity_starting`, `activity_queued` (as built: the activity the Hub starts when the running transition completes, `PowerOff` for a power off, null when none), `devices_list`; `turn_on` with `activity` by name or id, else the default activity; `turn_off` = power off; `send_command` runs each command as press, hold `hold_secs`, release, `num_repeats` times, `delay_secs` between | always |
| select | `activity` | Hub | none | options `PowerOff` plus activity names, as core (the Hub's own PowerOff entry left out) | current activity; selecting `PowerOff` powers off | always |
| sensor | `activity_state` | Hub | diagnostic | enum `idle`, `starting`, `running`, `stopping` | `ActivityState.state` | always |
| sensor | `firmware` | Hub | diagnostic | none | `version` | always |
| sensor | `sleep_timer` | Hub | none | timestamp | when the running sleep timer powers the activity off: the snapshot's `sleep_timer` and the `sleep_timer` event, the end taken as arrival time plus `remainingS` (the Hub's `endsAt` only without it, its clock may not be set); unknown while none runs; attributes `activity`, `activity_id`, `minutes`, `reason` (0.1.15) | the Hub reports `sleep_timer` (firmware with the timer has the key in the snapshot) |
| sensor | `uptime` (named Last boot) | Hub | diagnostic, disabled | timestamp | as built: the Hub's `boot_time`; on firmware without it, or before its clock is set, `received_at - uptime_sec` once per snapshot | always |
| binary_sensor | `busy` | Hub | diagnostic | running | `busy or sending` | always |
| binary_sensor | `bt_host_{bdaddr}` | Hub | diagnostic | connectivity | host connected; attributes `name`, `bdaddr` | created and removed dynamically with the paired host list |
| button | `power_off` | Hub | none | none | power off | always |
| button | `sync_remotes` | Hub | config | none | push config | always |
| button | `cancel_activity` | Hub | config | none | cancel | always |
| sensor | `battery` | Remote | diagnostic | battery, percent | `battery_percent` | slot active |
| sensor | `battery_voltage` | Remote | diagnostic, disabled | voltage, mV; as built shown in V with 2 decimals | `voltage_mv` | slot active |
| sensor | `battery_reported_at` (as built) | Remote | diagnostic | timestamp | `battery_reported_at` | slot active |
| binary_sensor | `charging` | Remote | diagnostic | battery_charging | `charging` | slot active |
| binary_sensor | `config_out_of_sync` | Remote | diagnostic | problem | `not in_sync` | slot active |
| button | `wake` | Remote | config | none | `rf_wake(slot)` | `rf_wake` capability |
| button | `sleep` | Remote | config | none | `rf_sleep(slot)` | slot active |
| event | `button` | Remote | none | event types `press`, `release`; device class button | fired on `ButtonEvent` for the slot; attributes `button`, `device_id`, `command`, `source` | slot active |
| event | `hub_button` | Hub | none | event types `press`, `release`; device class button | fired on every `ButtonEvent` without a slot that is a key, not a command to a device (source `api` with a device id): a Bluetooth remote's keys, a button press posted without a slot (0.1.14); same attributes | always |
| event | `commands` | MQTT-type configured device (child device) | none | event types `press`, `release`; device class button | fired on a `ButtonEvent` without a slot, with source `api` and the device's id: the command the Hub sent to the device (0.1.14) | device in the inventory and MQTT-type |
| infrared | `ir_front`, `ir_jack1`, `ir_jack2` | Hub | none | emitter; jacks disabled by default | `InfraredEmitterEntity.async_send_command`: `ir_raw(command.modulation, command.get_raw_timings(), port, command.repeat_count)` with port 1, 2, 4 | `ir_raw` capability |
| infrared | `ir_receiver` | Hub | none | receiver; disabled by default | turns the Hub's capture on in `async_added_to_hass` and off on removal; every `ir_received` event becomes `InfraredReceivedSignal(timings, modulation)`. As built: the mode is off after every Hub start, so the receiver turns it on again when the Hub comes back or a new hub object reports it off, follows the `ir_capture` event, and retries a failed start every 30 s while the Hub does not report it on (0.1.5) | `ir_capture` capability |
| update | `firmware_update` | Hub | config | firmware; `INSTALL` | installed = `hub.version`; latest from the Hub's release check, polled every 24 h and run on add, after an install and when the Hub comes back with a new version; `install` calls `update_apply`. As built (0.1.12): follows the Hub's `update_available` and `ota_installable`, reports progress, see the paragraph after this table | always |
| remote | `remote` of each configured device | child device | none | assumed state, no activity feature | `send_command` without naming the device; `turn_on` sends PowerOn else PowerToggle, `turn_off` PowerOff else PowerToggle; attributes commands, manufacturer, model, type | device still in the inventory |

<!-- pyml enable md013 -->

**As built** (0.1.12, firmware 3.1 and later): the update entity takes the Hub's `update_available` as the answer and
never compares versions, since the Hub may offer the version it runs (a repair after a failed kernel write, or the
kernel step not run) or a lower one. Home Assistant shows no update and refuses to install while the latest version
equals the installed one, so a repair's latest version reads `<version> (repair)`; `has_update` returns
`update_available`. A release with `ota_installable` false is shown with its `release_url` and without the `INSTALL`
feature; `next_major_version` is an attribute, with the release summary and the release page of that version while
nothing else is offered. The entity declares `PROGRESS`: `in_progress` is true from the install request until the
update ended; an update a release check finds `running` or `restarting` (started elsewhere) is followed the same way,
so its progress ends with it. The platform has no `PARALLEL_UPDATES` semaphore: with one, a second install would wait
for the first and then start the update again instead of being refused as in progress. `async_install` posts
`update_apply` (a `409` with `status` `busy` means an update runs already and is followed; one with `status`
`activity_switch` is the translated error `update_activity_switch`), then reads `update-status` every 3 s for up to 10
minutes, connection errors during the restart included. It ends at a state that is not `running` or `restarting` once
it has seen one of those or a connection loss (or after 30 s, for a Hub that reports no state), then runs one release
check; `failed` raises `update_failed` with `update_error`. `update_step`, `update_error`, `update_state` and
`channel` are attributes. `kernel_incomplete` raises the error-level repair issue `kernel_incomplete`, in a refresh
set of its own, until a check reports it false.

With capability `update_state` (firmware PR #326, from v4) the hub object carries `updating`, `update_state`,
`update_target` (while `restarting`) and `update_error` (when `failed`): in `GET /api/status` and the snapshot's
`hub`; the WebSocket also sends the event `update_state`. `HubStatus` holds the fields and `UpdateStateEvent` applies
them. With the capability, `in_progress`, the state and the error come from the pushed hub object, an update started
elsewhere ends by itself (and a check runs when it does), and an install is followed by push, without `update-status`
reads: `failed` ends it once the update was seen running or the connection lost (the hub object can still hold an
earlier failure when the request returns), `idle` ends it once a restart was seen (`restarting`, or the connection
lost and back) or the version changed. Before #328 a same-version repair showed no `restarting` (the firmware reported
it only for a newer target), and an `update.sh` from an older release shows a short `idle` before `failed`, so `idle`
alone is not the end. Without a change for 30 s (a retry that failed the same way pushes nothing), the state as it is
counts. With `update_run` (#328, 0.1.16) the integration notes the run the Hub reports before it asks for the install
and the runs it sees running or restarting after that: a `failed` state of a new run seen running ends the install at
once, also when it repeats the last error. The install request's answer carries no run id, so a new run never seen
running (another client's, or this one failing within a second) and the run before are decided at the settle time by
one `GET /api/update-status`: running goes on, anything else ends the follow, and a failure counts only when it is not
the run before. An install that was refused as busy follows whatever run the Hub reports. The result is taken when the
follow ends, before the release check that follows it. The read-only `update_status` action is not used: it is admin
only, while the pushed fields reach every role.

`parallel_updates`: 0 on sensor, binary_sensor and event; 1 on remote, select, button and
infrared, because the Hub serialises commands and a 409 would otherwise surface as an error.

### 2.8 Services

Entity services on the remote entity, registered in `async_setup_entry` of the remote platform
with `async_register_platform_entity_service`: `remote.send_command` and `remote.turn_on` /
`turn_off` as in core, plus `harmony_ng.sync` (push config to the remotes).

Integration services, registered in `async_setup` (`action-setup`), all with a `device_id`
selector resolving to one Hub entry, raising `ServiceValidationError` for a bad target and
`HomeAssistantError` with a translation key for Hub errors (`action-exceptions`):

<!-- pyml disable md013 -->

| Service | Fields | Behaviour |
| --- | --- | --- |
| `harmony_ng.ir_send` | `device` (inventory device name or id), `command`, `port` (`front`, `jack1`, `jack2`, `all`; default all), `repeats` (1 to 10) | `transport.ir_send`; a command name not in the inventory raises `ServiceValidationError` |
| `harmony_ng.bt_key` | `key`, `action` (`tap`, `press`, `release`), `target` (optional bdaddr) | `transport.bt_key` |
| `harmony_ng.activity_help` | none | returns the Help result as response data (devices and the question asked) |
| `harmony_ng.activity_help_answer` | `device`, `on` | answers one device of the last Help |
| `harmony_ng.activity_cancel` | none | cancel |
| `harmony_ng.sleep_timer` | `minutes` (0 to 240) | `POST /api/sleep-timer`: starts the timer for the running activity or moves its end, `0` cancels it; `ServiceValidationError` when the firmware has no timer (`sleep_timer_unsupported`) or the Hub answers `409`, no activity running (`sleep_timer_no_activity`) (0.1.16) |

<!-- pyml enable md013 -->

`services.yaml` documents every field; `en.json` holds the names, descriptions and the exception
messages (`exception-translations`).

### 2.9 Repairs and diagnostics

<!-- pyml disable md013 -->

| Issue id | Severity | Fixable | Trigger and content |
| --- | --- | --- | --- |
| `firmware_too_old` | error | no | status without `hub_id` or version below the minimum; placeholders version and minimum; cleared on a successful setup |
| `host_missing` | error | no | an entry migrated from the MQTT transport without a stored host (7.1); asks for Reconfigure, the entry loads without connecting; cleared on the setup that follows |
| `legacy_enabled` | warning | no | the Hub reports `legacy_enabled`; explains the duplicate entity risk with the core integration |
| `mqtt_discovery_orphans` | warning | yes | an `mqtt` device still holds the Hub's old discovery entities (recognised by the `_ir_devices` and `_ir_commands` unique id suffixes the old firmware used together); the fix flow names the devices and removes them with their entities on confirm |

<!-- pyml enable md013 -->

Issues are created with the entry's id and refreshed with `async_refresh_issues` on every setup.

**As built**: the firmware keeps Home Assistant MQTT discovery (firmware specification 5.4), rebuilt on the v2 topics
with the same object ids, so both sets of entities exist when a user enables discovery on the Hub and also sets up
this integration. Since 0.1.8 `mqtt_discovery_orphans` is raised only while the Hub reports discovery off:
`haDiscovery` in the WebSocket snapshot's `mqtt_status` and in the `mqtt_status` event. A missing setting is unknown
and raises nothing. The check matches only the `mqtt` device whose identifiers carry `harmony-ng-<hub_id>`, and the
coordinator refreshes the issue whenever the reported setting changes. The Hub clears its discovery configs itself
when discovery is turned off, so the repair only catches a device left behind while Home Assistant was not listening.

Diagnostics return the entry data with `host` and `token` redacted, the options, the last `HubState` as a dict with
Bluetooth addresses redacted, the connection flag and the capabilities. An entry loaded without a host returns the
entry only.

### 2.10 Base entity and naming

`HarmonyNgEntity(CoordinatorEntity[HarmonyNgCoordinator])` holds the owner device, the key and the
unique id, implements `async_entity_id_changed` for in-place entity id changes, and exposes
`available` as `coordinator.last_update_success and self._owner_available()`. Names come from
`translations/en.json` `entity.<platform>.<key>.name`; the remote entity has `name=None`. Icons
live in `icons.json` per key, with state icons for `activity_state`, `charging` and
`config_out_of_sync`.

## 3. Quality scale mapping

The tier is self-declared; `quality_scale.yaml` tracks every rule and `manifest.json` declares the
highest tier with every rule done or exempt: `platinum`, since every Gold and Platinum rule is met
in code and the Hub announces itself over mDNS since firmware milestone 2. The non-obvious ones:

<!-- pyml disable md013 -->

| Rule | Where it is satisfied |
| --- | --- |
| `appropriate-polling` | no polling: `update_interval=None`, push through events; exempt comment says so |
| `test-before-configure`, `test-before-setup` | status call in every flow step; `_async_setup` of the coordinator |
| `unique-config-entry` | unique id `hub_id` on every path |
| `entity-event-setup` | callbacks registered in `async_added_to_hass`, removed in `async_will_remove_from_hass` (event entity, Bluetooth host entities) |
| `action-setup`, `action-exceptions` | 2.8 |
| `entity-unavailable`, `log-when-unavailable` | 2.3; no manual logging |
| `parallel-updates` | 2.7 |
| `reauthentication-flow`, `reconfiguration-flow` | 2.5 |
| `discovery`, `discovery-update-info` | zeroconf step with address update; `done`, the firmware announces `_harmony-ng._tcp` since milestone 2 |
| `dynamic-devices`, `stale-devices` | remote devices appear when a slot activates; Bluetooth host entities follow the paired list; `async_remove_config_entry_device` for inactive slots. As built (0.1.10): remotes keyed by identity, so a swap is followed; remotes, hosts, configured devices and commands the Hub drops are removed automatically (2.6) |
| `entity-category`, `entity-device-class`, `entity-disabled-by-default`, `entity-translations`, `icon-translations`, `exception-translations` | 2.7, 2.8, 2.10 |
| `repair-issues`, `diagnostics` | 2.9 |
| `docs-*` (twelve rules) | README sections in the order the rules list them: description, supported devices, installation, configuration parameters, actions, triggers, conditions, examples, data update, known limitations, troubleshooting, removal; written in I1 |
| `async-dependency`, `strict-typing`, `inject-websession` | pyharmonyng (1.2) |

<!-- pyml enable md013 -->

## 4. Tests

- **Fixtures**: the firmware repository's `tests/fixtures/ha/` copied into `tests/fixtures/` of both
  repositories by a script that records the source commit; never hand-edited.
- **Library**: 1.6.
- **Integration**: the library is mocked at the transport boundary with a `FakeTransport` that
  replays fixture events, so tests run without sockets. Per platform a snapshot test of every
  entity's state and attributes after the snapshot and after `ws_activity_switch.ndjson`. Config
  flow tests for every step and error in 2.5, including discovery address update. Migration
  tests for 7.1. Coordinator tests for reconnect, gap refetch and unavailability. Repair tests for each
  issue and the fix flow. Diagnostics snapshot. Services tests for validation and Hub errors.
- Coverage 97 percent or higher, enforced by the CI rule in CLAUDE.md.

## 5. Definition of done per milestone

- **L1**: package importable from the integration, strict typing passes, fixtures replay, no
  import of anything outside the package. PyPI publication is deferred to the end of the
  implementation.
- **I1**: every row of 2.7 except the MQTT-only behaviour; flows of 2.5 without the transport
  choice; services, repairs, diagnostics; README sections; `quality_scale.yaml` with every rule
  `done` except `discovery`, `discovery-update-info` (until firmware milestone 2) and the
  MQTT-specific exemptions; coverage 97; verified on the owner's Hub running firmware milestone 1.
- **I2**: MQTT transport, transport step and switch, parity tests, orphan repair; verified with
  firmware milestone 3 against the owner's broker; a transport switch on the live entry keeps every
  entity id and history. Removed in 0.1.13 except the orphan repair.
- **I3**: update entity, infrared receiver and child devices, written before the firmware's
  capture item exists; the receiver stays unavailable until the Hub lists `ir_capture`.

## 6. Decisions taken in this document

1. The library owns the WebSocket listener and the reconnect policy; the coordinator only reacts.
2. No retries in the library; `ConfigEntryNotReady` and Home Assistant's own retry handle setup,
   and command errors surface to the user.
3. Inventory in the library carries command names only; raw codes never leave the Hub.
4. MQTT commands time out after 10 s and map `code` to the same exceptions as HTTP status codes. (Removed in
   0.1.13 with the MQTT transport.)
5. Entity unique ids use the remote's unit id, with a slot fallback and a one-time registry
   migration when the id first appears.
6. The infrared jack entities are disabled by default; the front blaster is enabled.
7. `config_out_of_sync` is the key of the inverted sync sensor, so the problem device class reads
   naturally.
8. `activity_help` returns response data instead of creating entities for the Help dialogue.
9. The `legacy_enabled` repair is informational only; the user decides whether both integrations
   coexist.
10. Options keep the two names core users know, `default_activity` and `delay_secs`, so automations
    port with a rename of the entity id only.

## 7. As built: additions beyond version 1.0

- **Activity buttons**: one `start_activity` button per activity (`Start {activity}`), unique id
  `{hub_id}_activity_{activity id}`, unavailable once the activity is deleted on the Hub. 0.1.7 removes the button
  earlier releases made for the Hub's PowerOff entry.
- **Device command buttons**: one `device_command` button per command of each configured device, on the child
  device, disabled by default.
- **Last battery report**: the `battery_reported_at` sensor per remote (1.4).
- **Remote model kept** across a `hub_rf` restart (2.3, 0.1.6).
- **Infrared capture kept on** after every Hub start, with a 30 s retry (2.7, 0.1.4 and 0.1.5).
- **Bluetooth hosts**: after a `hub_btstack` restart every host that was connected comes back, the activity's host
  first (firmware PR #101). Since upstream 506794a, power-off no longer disconnects the hosts and nothing reconnects
  while the activity is off, so the connectivity sensors can show hosts connected for a while after power-off.

### 7.1 WebSocket only (0.1.13)

Release 0.1.13 removed the MQTT transport, as decided in
[Harmony-NG discussion 351](https://github.com/iranl/harmony-ng/discussions/351): one path to build and test, the
Home Assistant bridge of the firmware's roadmap 4.3 runs over the WebSocket only, and the Hub sees at once when a
WebSocket drops. Until then a second transport read the Hub's retained MQTT topics and sent commands on `<base>/cmd`
through the Home Assistant MQTT integration, with parity tests that held both transports to the same entities. What
changed:

- Config entry version 1.2. `async_migrate_entry` drops `transport` and `mqtt_base_topic` from every entry of
  version 1.1 and keeps `host`, `port` and `token`. An MQTT entry becomes an API entry on the host the flow probed
  when it was added (every release stored it). The unique ids never depended on the transport, so entities, devices
  and their ids stay as they are. A minor bump: 0.1.12 reads the three remaining keys with defaults, so a downgrade
  still loads the migrated entry; Home Assistant refuses an entry of a higher major version by itself.
- An entry without a host loads without connecting and raises `host_missing` (2.9). Reconfigure with a host reloads
  it and clears the issue. Until then unload, diagnostics, device removal and the services treat it as not set up.
- An entry without a token on a Hub with authentication fails setup with `ConfigEntryAuthFailed`, which starts
  reauth, as for any entry.
- Removed: the transport step and the MQTT probe of the flow, their errors and strings, `transport/mqtt.py`,
  `after_dependencies` `["mqtt"]`, the transport name in diagnostics, the install follow for a transport without an
  update state read (2.7), and the library's read of `ha_discovery` from the hub object (2.9).
- Kept: discovery over zeroconf `_harmony-ng._tcp.local.` (MQTT never took part in finding the Hub) and the
  `mqtt_discovery_orphans` repair, which reads the setting from the WebSocket.

### 7.2 Home Assistant bridge, step 1 (0.1.17)

The integration side of Harmony-NG `docs/API.md` section 12: entities exported to the Hub as devices, their commands
run as service calls. State reports (12.5, step 3) and the remote's part (step 2) are not in it.

- **Where.** `export.py` builds the catalog (12.2); `bridge.py` sends it and runs `ha_command` (12.4); the options
  flow has an "Export to Harmony-NG" step. The library has the capability `ha_bridge`, the `ha_bridge` status (event
  and snapshot field, 12.6), `GET /api/auth/me`, a `request` that returns a refusal whole and a size limit, and
  `send_frame` for the result, which gets no reply.
- **No new connection.** The entry's WebSocket becomes the bridge with its first accepted catalog (12.1). With an
  empty export and no device on the Hub (stored), nothing runs: no listener, no request, no catalog.
- **Catalog from the registry.** Names, areas, features and capabilities come from the entity, device and area
  registries, never from states, so a catalog sent at startup is complete. What an entity offers is stored as a
  profile while the entity is available (a media player only while it is on) and reused while it is not, so a
  catalog never drops commands that bindings name. Commands carry an explicit `class`; sliders and the Input select
  their `stateField`. `state` is `false` for every device until state reports exist.
- **Domains.** One device per light, switch, input boolean, fan, cover and media player; one per area, keyed
  `area:<area id>:run`, for scenes, scripts and buttons, with one `action` command each keyed by the entity's
  registry id. A media player's sources become the options of one Input select: those of 1 to 31 bytes without `<`,
  `>` or control characters, distinct, the first 16.
- **Names.** Device names follow Home Assistant, cleaned and cut to 63 bytes; two equal names get the area or a
  number. Command names are derived once and stored; a name the Hub kept (`keptNames`) is used from then on.
- **Sending.** At every connect and after a registry change (gathered for 1 s). A changed catalog waits 5 s after
  the previous changed one; `429` is sent again after `retry_after`, `409` with `"reason": "applying"` after 2 s, and
  a catalog without an answer after 30 s, 5 s later, while the socket is up. `403`, `409` with `"reason":
  "instance"`, `400` (with the clashes), `413`, `500`, a `409` without a known reason and a frame over 65535 bytes
  raise one of three repairs (`bridge_not_admin`, `bridge_other_instance`, `bridge_refused`) until a catalog passes.
  The two `409`s are told apart by `reason` only (`docs/API.md` at upstream 0c4b0a3a). When the Hub's status shows
  its instance forgotten, the catalog is sent again.
- **Commands.** One queue per device: commands run in the order received. Each gets one result, within 1.5 s of its
  arrival, "still running" after that while the call goes on. A `step` command still queued when its 1.5 s end is
  answered "device busy" and never runs: the Hub sends a held key's next tick once the previous one is answered, so
  ticks queued behind a slow device would keep stepping after the release. Errors: "value out of range", "device
  ... is not exported", "command ... is not exported", "Entity ... not found", "Entity ... is unavailable", or Home
  Assistant's own error.
- **Options flow.** The step aborts without the capability, without a token, with authentication off or a non-admin
  token. It refuses what the Hub would: no unique id, this integration's entities, what the catalog leaves out, a
  frame too large, names of Hub devices. It saves registry ids and does not reload the entry.
- **Inventory.** Devices with `ha.key` are left out of the coordinator's inventory: they get no Home Assistant device
  or entity.
- **Tests.** `tests/bridge_hub.py` is a fake Hub with the Hub side of section 12 (capability, admin auth, the one
  instance rule, every catalog rule and refusal, `ha_command` out, the result in, the status); `test_bridge_hub.py`
  pins it to the section's example frames. `test_bridge.py` runs the real transport against it.

### 7.3 Power switch and input select per configured device (roadmap 4.7)

Each configured device the Hub's activity engine can power on and off has a Power switch, and each
device with input commands an Input select. Both are disabled by default, are created and removed
with the inventory, and are fed by the device state the Hub publishes (Harmony-NG `docs/API.md`
13.5: the snapshot's `device_state` and the `device_state` event), never by polling.

- **State.** The switch is on or off when the Hub's entry for the device says `on` or `off` and the
  device is `available`; otherwise its state is assumed (`assumed_state`, no state). The select's
  current option is the reported `input` when it is, without case, the name of one of its input
  commands, else none: the Hub keeps no list of a device's inputs yet (13.4, `input`), and a
  Home Assistant source name such as "HDMI 2" is not a command name. A list per device (a name
  and its command) is agreed in Harmony-NG #452 as roadmap 3.14, announced by the capability
  `device_inputs`; with it, the options become the input names, and the integration maps Home
  Assistant's sources to them or reports no input (a name not in the list refuses the entry).
- **Power.** `power.py` replays `orch_build_steps` of the firmware's `orchestrator_queue.c` and
  `execute_step` of `orchestrator.c`: the device's `powerOnSequence` (`powerOffSequence`) when it
  has steps, else `PowerOn` (`PowerOff`), else the first command named `PowerToggle` or `Power` in
  the device's own order; a device with `isPowerAlwaysOn`, or without a way to power both on and
  off, gets no switch. A command step goes out on the socket with its `commandId`, `transport` and
  `plugin` (a `PowerOn`, `PowerOff` or toggle step with the command's `id`), and with its `hold`,
  cut to 10 s, as `hold_secs`: the Hub keeps the key down itself. A `BTCommand` step named
  `CONNECT`, `RECONNECT` or `bt_connect` connects the default Bluetooth host (`POST
  /api/bt-connect`), `DISCONNECT` closes every host link, any other name is a key tap; in a power
  sequence a Bluetooth step has no device, so the default host is the Hub's choice too. A step
  waits its hold and then its `delay` (250 ms for a command, 50 ms for a `Delay`, none after the
  last step). A step that fails does not stop the others, as in the activity engine; the call
  fails at the end, naming the steps. A lost connection stops it at once.
- **Toggles.** The toggle fallback (`PowerToggle` or `Power`, no sequence) is sent only when the
  known state differs (design section 5.3); with an unknown state it is sent, as the Hub does. A
  toggle inside a power sequence is always sent, as the activity engine sends a sequence whole.
  A toggle just sent counts as the device's power until the Hub shows the result, for 10 s at
  most, so a second call meanwhile does not toggle the device back. Calls on one switch run one
  after the other; different devices power up side by side (`PARALLEL_UPDATES = 0`).
- **Differences from the Hub.** There is no API route that powers one device yet, so the
  integration sends the steps itself, and: it does not close the device's Bluetooth link after
  powering it off, as the activity engine does; the `interDeviceDelay` and the warm-up
  (`powerOnDelay`) are not waited, as nothing follows the power step; and the toggle fallback is
  skipped when the state is known, which the activity engine does only with roadmap 3.6.
  Harmony-NG roadmap 3.13 adds a route that powers one device with the Hub's own steps, announced
  by the capability `device_power`; once a Hub has it, the switch can call it and drop the replay.
- **Inputs.** The select's options are the device's commands named `Input<Name>` (design
  section 6); a bare `Input` command (a key that cycles inputs) is not one. Choosing an option sends
  that command.
