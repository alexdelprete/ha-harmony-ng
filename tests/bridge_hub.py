"""A fake Hub that speaks the Hub's side of the Home Assistant bridge.

harmony-ng docs/API.md section 12 (upstream main): who may be the bridge and the one
instance rule (12.1), the catalog and its answers (12.2), the exported devices it keeps
(12.3), `ha_command` out and `ha_command_result` in (12.4), the bridge status (12.6).
Only what the integration can see is modelled: no references, no remotes, no activity
engine. The messages follow the section's examples, which are also the fixtures under
`tests/pyharmonyng/fixtures/bridge`, so a fake bridge on the Hub side can be checked
against the same frames.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping
import json
import math
import re
import secrets
import time
from typing import Any

import aiohttp
from aiohttp import web

from .pyharmonyng.conftest import FakeHub, load_json

ADMIN_TOKEN = "pat_admin"  # noqa: S105
USER_TOKEN = "pat_user"  # noqa: S105

MAX_ADMIN_FRAME = 65535
MAX_FRAME = 4095
MAX_DEVICES = 64
MAX_COMMANDS = 24
CATALOG_INTERVAL = 5.0
RESULT_WAIT = 2.0
# What a sender gets for a command whose bridge left before its result (12.1, 12.5)
NOT_CONNECTED = {"code": 503, "error": "Home Assistant not connected"}
KINDS = {"button", "switch", "slider", "select"}
CLASSES = {"power_on", "power_off", "power_toggle", "input", "wake", "toggle", "step", "action"}
STATE_FIELDS = {"power", "muted", "level", "volume", "input"}
KEY = re.compile(r"[A-Za-z0-9._:\-]{1,64}")
GROUP = re.compile(r"[A-Za-z0-9._:\-]{1,32}")
INSTANCE = re.compile(r"[0-9a-f]{32}")
FORBIDDEN = re.compile(r"[<>\x00-\x1f\x7f]")


class CatalogError(Exception):
    """A refusal of 12.2, with its code and extra answer fields."""

    def __init__(self, code: int, error: str, **fields: Any) -> None:
        super().__init__(error)
        self.code = code
        self.error = error
        self.fields = fields


def _text(value: Any, what: str, *, limit: int = 63, nullable: bool = False) -> None:
    if value is None and nullable:
        return
    if not isinstance(value, str) or not 1 <= len(value.encode()) <= limit:
        raise CatalogError(400, f"{what}: 1 to {limit} bytes")
    if FORBIDDEN.search(value):
        raise CatalogError(400, f"{what}: no <, > or control characters")


class FakeBridgeHub(FakeHub):
    """The fake Hub of the library tests, with the bridge of section 12 on top."""

    def __init__(self, *, capability: bool = True) -> None:
        super().__init__()
        self.capability = capability
        self.auth_enabled = True
        self.tokens: dict[str, str] = {ADMIN_TOKEN: "admin", USER_TOKEN: "user"}
        # Plain devices of the Hub (the inventory fixture), whose names a catalog may not take
        self.plain_devices: list[dict[str, Any]] = list(load_json("inventory")["devices"])
        # Exported devices by entry key: id, the stored entry and the stored command names
        self.ha_devices: dict[str, dict[str, Any]] = {}
        self.instance: str | None = None
        self.instance_name: str | None = None
        self.since: int | None = None
        self.next_id = max(int(d["id"]) for d in self.plain_devices) + 1000
        self.bridge: web.WebSocketResponse | None = None
        self.roles: dict[web.WebSocketResponse, str | None] = {}
        self.clock: Callable[[], float] = time.monotonic
        self.last_changed_at: float | None = None
        self.applying = False
        self.store_full = False
        self.store_too_large = False
        self.catalogs: list[dict[str, Any]] = []
        self.answers: list[dict[str, Any]] = []
        self.results: list[dict[str, Any]] = []
        self.late_results: list[dict[str, Any]] = []
        self._waiting: dict[str, asyncio.Future[dict[str, Any]]] = {}
        self._seq = 500
        self.status_events: list[dict[str, Any]] = []
        self._refresh_snapshot()

    # Status

    def bridge_status(self) -> dict[str, Any]:
        """Return the object of 12.6."""
        return {
            "connected": self.bridge is not None,
            "instance": self.instance,
            "name": self.instance_name,
            "since": self.since,
            "devices": len(self.ha_devices),
            "notExported": 0,
        }

    def _refresh_snapshot(self) -> None:
        hub = dict(self.snapshot["hub"])
        caps = [c for c in hub.get("capabilities", []) if c != "ha_bridge"]
        if self.capability:
            caps.append("ha_bridge")
        hub["capabilities"] = caps
        hub["auth_enabled"] = self.auth_enabled
        self.snapshot = {**self.snapshot, "hub": hub}
        if self.capability:
            self.snapshot["ha_bridge"] = self.bridge_status()
        else:
            self.snapshot.pop("ha_bridge", None)

    async def _status_changed(self) -> None:
        self._refresh_snapshot()
        if not self.capability:
            return
        self._seq += 1
        event = {"type": "ha_bridge", "seq": self._seq, "ts": 0, **self.bridge_status()}
        self.status_events.append(event)
        await self.push(event)

    # HTTP

    async def _http(self, request: web.Request) -> web.StreamResponse:
        if request.path == "/api/auth/me":
            token = request.headers.get("Authorization", "").removeprefix("Bearer ")
            role = self.tokens.get(token)
            return web.json_response(
                {
                    "ok": True,
                    "auth_enabled": self.auth_enabled,
                    "authenticated": role is not None,
                    "username": role,
                    "role": role or "admin",
                }
                if self.auth_enabled
                else {"ok": True, "auth_enabled": False, "authenticated": False, "role": "admin"}
            )
        if request.path == "/api/status" and request.method == "GET":
            status = dict(load_json("status"))
            status["capabilities"] = self.snapshot["hub"]["capabilities"]
            status["auth_enabled"] = self.auth_enabled
            return web.json_response(status)
        if request.path == "/api/inventory" and request.method == "GET":
            return web.json_response({"devices": self.plain_devices + self.inventory_devices()})
        return await super()._http(request)

    def inventory_devices(self) -> list[dict[str, Any]]:
        """Return the exported devices as GET /api/inventory shows them (12.3)."""
        devices = []
        for key, stored in self.ha_devices.items():
            entry = stored["entry"]
            devices.append(
                {
                    "id": stored["id"],
                    "name": entry["name"],
                    "type": "HomeAssistant",
                    "source": "ha",
                    "group": entry["group"],
                    "area": entry["area"],
                    "ha": {"key": key, "exported": True},
                    "commands": [
                        {
                            "name": stored["names"][cmd["key"]],
                            "label": cmd["label"],
                            "transport": "ha",
                            "kind": cmd["kind"],
                            "ha": {"key": cmd["key"], "exported": True},
                        }
                        for cmd in entry["commands"]
                    ],
                }
            )
        return devices

    # WebSocket

    async def _ws(self, request: web.Request) -> web.StreamResponse:
        token = request.query.get("token")
        if self.auth_enabled and token is not None and token not in self.tokens:
            return web.Response(status=401, text="unauthorized")
        role = self.tokens.get(token or "") if self.auth_enabled else None
        # 12.1 Frame size: 65535 bytes only from an admin connection while auth is on
        limit = MAX_ADMIN_FRAME if role == "admin" else MAX_FRAME
        ws = web.WebSocketResponse(max_msg_size=limit)
        await ws.prepare(request)
        self.connections += 1
        self.clients.append(ws)
        self.roles[ws] = role
        try:
            await ws.send_json(self.snapshot)
            async for message in ws:
                if message.type is not aiohttp.WSMsgType.TEXT:
                    continue
                await self._handle_action(ws, json.loads(message.data))
        finally:
            self.clients.remove(ws)
            self.roles.pop(ws, None)
            if ws is self.bridge:
                await self._bridge_left()
        return ws

    async def _bridge_left(self) -> None:
        """12.1 Leaving: the place is free; waiting commands are answered 503 (12.5)."""
        self.bridge = None
        self.since = int(time.time())
        self._not_connected()
        await self._status_changed()

    def _not_connected(self) -> None:
        """Answer every command still waiting for a result as its sender would see it: 503."""
        for future in self._waiting.values():
            if not future.done():
                future.set_result(dict(NOT_CONNECTED))
        self._waiting.clear()

    async def _handle_action(self, ws: web.WebSocketResponse, request: dict[str, Any]) -> None:
        action = request.get("action")
        if action == "ha_command_result":
            # 12.4: no ack; taken only from the bridge, for a waiting requestId
            self.actions.append(request)
            future = self._waiting.pop(str(request.get("requestId")), None)
            if ws is not self.bridge or future is None or future.done():
                self.late_results.append(request)
                return
            self.results.append(request)
            future.set_result(request)
            return
        if action == "ha_catalog":
            self.actions.append(request)
            await self._catalog(ws, request)
            return
        await super()._handle_action(ws, request)

    # 12.2 Catalog

    async def _catalog(self, ws: web.WebSocketResponse, catalog: dict[str, Any]) -> None:
        self.catalogs.append(catalog)
        answer: dict[str, Any] = {
            "type": "ack",
            "action": "ha_catalog",
            "msgId": catalog.get("msgId"),
        }
        try:
            extra = await self._apply(ws, catalog)
        except CatalogError as err:
            answer.update({"ok": False, "code": err.code, "error": err.error, **err.fields})
        else:
            answer.update({"ok": True, **extra})
        self.answers.append(answer)
        await ws.send_json(answer)

    async def _apply(self, ws: web.WebSocketResponse, catalog: dict[str, Any]) -> dict[str, Any]:
        # 12.1 Who may be the bridge
        if not self.auth_enabled or self.roles.get(ws) != "admin":
            raise CatalogError(403, "the bridge needs an admin token while authentication is on")
        if self.applying:
            raise CatalogError(409, "catalog being applied", reason="applying")
        instance = catalog.get("instance")
        if not isinstance(instance, str) or not INSTANCE.fullmatch(instance):
            raise CatalogError(400, "instance: 32 hex digits")
        _text(catalog.get("name"), "name")
        # 12.1 One instance
        if self.instance is not None and self.ha_devices and instance != self.instance:
            raise CatalogError(
                409,
                f"Home Assistant instance {self.instance_name} ({self.instance}) is stored",
                reason="instance",
                instance=self.instance,
                name=self.instance_name,
            )
        devices = catalog.get("devices")
        if not isinstance(devices, list) or len(devices) > MAX_DEVICES:
            raise CatalogError(400, f"devices: 0 to {MAX_DEVICES} entries")
        self._validate(devices)
        if self.store_too_large:
            raise CatalogError(413, "devices.json would reach 1000000 bytes")
        changed = self._changes(catalog["name"], devices)
        now = self.clock()
        if (
            changed
            and self.last_changed_at is not None
            and now - self.last_changed_at < CATALOG_INTERVAL
        ):
            wait = math.ceil(CATALOG_INTERVAL - (now - self.last_changed_at))
            raise CatalogError(429, "too soon after the last catalog", retry_after=wait)
        if changed and self.store_full:
            raise CatalogError(500, "devices.json could not be written")
        kept = self._store(instance, catalog["name"], devices)
        if changed:
            self.last_changed_at = now
        # 12.1 The same instance again: this connection takes the place
        old = self.bridge
        became = ws is not self.bridge
        self.bridge = ws
        if became:
            self.since = int(time.time())
            if old is not None:
                # 12.1 The same instance again: the old connection's waiting commands get 503
                self._not_connected()
                await old.close()
        if became or changed:
            await self._status_changed()
        return {
            "changed": changed,
            "devices": [
                {"key": d["key"], "deviceId": self.ha_devices[d["key"]]["id"]} for d in devices
            ],
            "keptNames": kept,
        }

    def _validate(self, devices: list[Any]) -> None:
        keys: set[str] = set()
        clashes = []
        others = {(d.get("name") or "").casefold(): d["id"] for d in self.plain_devices} | {
            d["id"].casefold(): d["id"] for d in self.plain_devices
        }
        # 12.2 The other entries of the catalog: their names, and their ids, those the new
        # ones will get included; the clash names the entry's device, null for a new one
        entries: list[tuple[str, set[str]]] = []
        next_id = self.next_id
        for device in devices:
            if not isinstance(device, dict) or not isinstance(device.get("key"), str):
                continue
            stored = self.ha_devices.get(device["key"])
            if stored is None:
                own, next_id = str(next_id), next_id + 1
            else:
                own = stored["id"]
            entries.append((device["key"], {str(device.get("name")).casefold(), own.casefold()}))
        for device in devices:
            if not isinstance(device, dict):
                raise CatalogError(400, "devices: objects")
            key = device.get("key")
            if not isinstance(key, str) or not KEY.fullmatch(key):
                raise CatalogError(400, f"device key {key!r}: 1 to 64 of the key set")
            if key in keys:
                raise CatalogError(400, f"device key {key}: twice")
            keys.add(key)
            _text(device.get("name"), f"{key}: name")
            if (clash := others.get(device["name"].casefold())) is not None:
                clashes.append({"key": key, "name": device["name"], "device": clash})
            elif other_key := next(
                (k for k, taken in entries if k != key and device["name"].casefold() in taken),
                None,
            ):
                other = self.ha_devices.get(other_key)
                clashes.append(
                    {"key": key, "name": device["name"], "device": other and other["id"]}
                )
            group = device.get("group")
            if not isinstance(group, str) or not GROUP.fullmatch(group):
                raise CatalogError(400, f"{key}: group")
            _text(device.get("area"), f"{key}: area", nullable=True)
            if not isinstance(device.get("state"), bool):
                raise CatalogError(400, f"{key}: state")
            commands = device.get("commands")
            if not isinstance(commands, list) or not 1 <= len(commands) <= MAX_COMMANDS:
                raise CatalogError(400, f"{key}: 1 to {MAX_COMMANDS} commands")
            self._validate_commands(key, commands)
        if clashes:
            raise CatalogError(400, "device names already in use", clashes=clashes)

    def _validate_commands(self, key: str, commands: list[Any]) -> None:
        command_keys: set[str] = set()
        names: set[str] = set()
        stored = self.ha_devices.get(key, {}).get("names", {})
        for command in commands:
            ckey = command.get("key") if isinstance(command, dict) else None
            if not isinstance(ckey, str) or not KEY.fullmatch(ckey):
                raise CatalogError(400, f"{key}: command key {ckey!r}")
            if ckey in command_keys:
                raise CatalogError(400, f"{key}: command key {ckey} twice")
            command_keys.add(ckey)
            _text(command.get("name"), f"{key}/{ckey}: name")
            _text(command.get("label"), f"{key}/{ckey}: label")
            name = stored.get(ckey, command["name"]).casefold()
            if name in names:
                raise CatalogError(400, f"{key}/{ckey}: name taken by another command")
            names.add(name)
            kind = command.get("kind")
            if kind not in KINDS:
                raise CatalogError(400, f"{key}/{ckey}: kind {kind!r}")
            options = command.get("options")
            if kind == "select":
                if (
                    not isinstance(options, list)
                    or not 1 <= len(options) <= 16
                    or len(set(options)) != len(options)
                ):
                    raise CatalogError(400, f"{key}/{ckey}: options, 1 to 16 distinct strings")
                for option in options:
                    _text(option, f"{key}/{ckey}: option", limit=31)
            elif options is not None:
                raise CatalogError(400, f"{key}/{ckey}: options only for select")
            if "class" in command and command["class"] not in CLASSES:
                raise CatalogError(400, f"{key}/{ckey}: class {command['class']!r}")
            if "stateField" in command and command["stateField"] not in STATE_FIELDS:
                raise CatalogError(400, f"{key}/{ckey}: stateField {command['stateField']!r}")

    def _changes(self, name: str, devices: list[dict[str, Any]]) -> bool:
        """12.2 `changed`: compared by key, order of entries not counted, kept names not counted."""
        if name != self.instance_name or {d["key"] for d in devices} != set(self.ha_devices):
            return True
        for device in devices:
            stored = self.ha_devices[device["key"]]
            if _normal(device, stored["names"]) != _normal(stored["entry"], stored["names"]):
                return True
        return False

    def _store(
        self, instance: str, name: str, devices: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        kept = []
        stored_devices: dict[str, dict[str, Any]] = {}
        for device in devices:
            key = device["key"]
            stored = self.ha_devices.get(key)
            if stored is None:
                stored = {"id": str(self.next_id), "names": {}}
                self.next_id += 1
            names = dict(stored["names"])
            for command in device["commands"]:
                old = names.get(command["key"])
                if old is None:
                    names[command["key"]] = command["name"]
                elif old != command["name"]:
                    kept.append(
                        {
                            "key": key,
                            "command": command["key"],
                            "name": old,
                            "sent": command["name"],
                        }
                    )
            stored_devices[key] = {"id": stored["id"], "names": names, "entry": device}
        # Not listed any more: removed (nothing refers to them in this fake)
        self.ha_devices = stored_devices
        self.instance = instance
        self.instance_name = name
        return kept

    # 12.4 Commands

    async def command(
        self,
        device_key: str,
        command_key: str,
        *,
        value: Any = None,
        origin: str = "api",
        wait: float = RESULT_WAIT,
    ) -> dict[str, Any] | None:
        """Send an `ha_command` to the bridge and return its result.

        None when no result came within `wait` seconds (the sender's 504), NOT_CONNECTED
        when the bridge left or was replaced meanwhile.
        """
        if self.bridge is None:
            raise AssertionError("503 Home Assistant not connected")
        stored = self.ha_devices[device_key]
        request_id = secrets.token_hex(4)
        frame: dict[str, Any] = {
            "type": "ha_command",
            "requestId": request_id,
            "ts": int(time.time()),
            "device": stored["id"],
            "deviceKey": device_key,
            "command": stored["names"].get(command_key, command_key),
            "commandKey": command_key,
            "origin": origin,
        }
        if value is not None:
            frame["value"] = value
        if origin == "remote":
            frame["slot"] = 1
        future: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self._waiting[request_id] = future
        await self.bridge.send_json(frame)
        try:
            async with asyncio.timeout(wait):
                return await future
        except TimeoutError:
            self._waiting.pop(request_id, None)
            return None

    # 12.6 Forget

    async def forget(self) -> None:
        """POST /api/ha-bridge/forget: forget the instance and close the bridge."""
        self.instance = None
        self.instance_name = None
        self.since = None
        self.ha_devices = {}
        if self.bridge is not None:
            # Its leaving sends the status
            await self.bridge.close()
        else:
            await self._status_changed()


def _normal(device: Mapping[str, Any], names: Mapping[str, str]) -> Any:
    """The fields 12.2 compares, with the stored command names in place of those sent."""
    return (
        device["name"],
        device["group"],
        device["area"],
        device["state"],
        [
            (
                c["key"],
                names.get(c["key"], c["name"]),
                c["label"],
                c["kind"],
                tuple(c.get("options") or ()),
                c.get("class"),
                c.get("stateField"),
            )
            for c in device["commands"]
        ],
    )
