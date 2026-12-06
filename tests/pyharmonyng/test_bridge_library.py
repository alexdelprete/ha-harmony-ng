"""The library's part of the Home Assistant bridge (harmony-ng docs/API.md section 12)."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from typing import Any

import aiohttp
import pytest

from custom_components.harmony_ng.pyharmonyng import (
    CAP_HA_BRIDGE,
    EVENT_TYPES,
    MAX_ADMIN_FRAME,
    AuthInfo,
    Device,
    HaBridgeEvent,
    HaBridgeStatus,
    HarmonyNgClient,
    HarmonyNgConnectionError,
    HarmonyNgListener,
    HarmonyNgProtocolError,
    Snapshot,
    encode_frame,
    parse,
)

from .conftest import FakeHub, load_frames, load_json

WAIT = 5.0


def test_capability_and_event_type() -> None:
    assert CAP_HA_BRIDGE == "ha_bridge"
    assert "ha_bridge" in EVENT_TYPES
    assert "ha_command" not in EVENT_TYPES


def test_bridge_status_event() -> None:
    """12.6: the event, the snapshot field and GET /api/ha-bridge share one object."""
    (frame,) = load_frames("bridge/ws_ha_bridge")
    event = parse(frame)
    assert isinstance(event, HaBridgeEvent)
    assert event.seq == 88
    assert event.status == HaBridgeStatus(
        connected=True,
        instance="8a0c5bd3e2c14b8f9d7e6a5b4c3d2e1f",
        name="Home",
        since=datetime.fromtimestamp(1764769000, UTC),
        devices=12,
        not_exported=1,
    )
    # No instance stored yet: null fields
    empty = HaBridgeStatus.from_json(
        {"connected": False, "instance": None, "name": None, "since": None, "devices": 0}
    )
    assert (empty.instance, empty.since, empty.not_exported) == (None, None, 0)


def test_snapshot_bridge_field() -> None:
    data = load_json("snapshot")
    assert Snapshot.from_json(data).ha_bridge is None
    (frame,) = load_frames("bridge/ws_ha_bridge")
    snapshot = Snapshot.from_json({**data, "ha_bridge": frame})
    assert snapshot.ha_bridge is not None
    assert snapshot.ha_bridge.devices == 12


def test_device_ha_key() -> None:
    """12.3: an exported device names its catalog entry in `ha.key`."""
    exported = Device.from_json(
        {"id": "21", "name": "Living lights", "type": "HomeAssistant", "ha": {"key": "abc"}}
    )
    assert exported.ha_key == "abc"
    assert Device.from_json({"id": "1", "name": "TV"}).ha_key is None


def test_auth_info() -> None:
    admin = AuthInfo.from_json(
        {"ok": True, "auth_enabled": True, "authenticated": True, "username": "a", "role": "admin"}
    )
    assert admin.admin
    assert not AuthInfo.from_json({"auth_enabled": True, "role": "user"}).admin
    assert not AuthInfo.from_json({}).auth_enabled


async def test_get_auth_me(client: HarmonyNgClient, hub: FakeHub) -> None:
    hub.responses["/api/auth/me"] = (
        200,
        {
            "ok": True,
            "auth_enabled": True,
            "authenticated": True,
            "username": "ha",
            "role": "admin",
        },
    )
    info = await client.get_auth_me()
    assert info.admin
    assert info.username == "ha"


def test_encode_frame_is_what_is_sent() -> None:
    """Compact, UTF-8 left alone: the length in bytes is the frame's size (12.2 Size)."""
    frame = encode_frame({"action": "x", "name": "Küche"})
    assert frame == '{"action":"x","name":"Küche"}'
    assert len(frame.encode()) == 30
    assert MAX_ADMIN_FRAME == 65535


class BridgeRecorder:
    def __init__(self) -> None:
        self.frames: asyncio.Queue[Any] = asyncio.Queue()
        self.events: list[Any] = []


async def start_listener(
    hub: FakeHub, session: aiohttp.ClientSession, recorder: BridgeRecorder
) -> HarmonyNgListener:
    listener = HarmonyNgListener(
        hub.host,
        session,
        port=hub.port,
        on_event=recorder.events.append,
        on_connection=lambda _: None,
        on_snapshot=lambda _: None,
        on_bridge_frame=recorder.frames.put_nowait,
        backoff=(0.01,),
    )
    await listener.start()
    return listener


async def test_ha_command_reaches_the_bridge_callback(
    hub: FakeHub, session: aiohttp.ClientSession
) -> None:
    """12.4: not a bus event, no seq; the last seq stays as it was."""
    recorder = BridgeRecorder()
    listener = await start_listener(hub, session, recorder)
    try:
        (command,) = load_frames("bridge/ha_command")
        await hub.push(command)
        frame = await asyncio.wait_for(recorder.frames.get(), WAIT)
        assert frame["requestId"] == "4f1c9a07"
        assert recorder.events == []
        assert listener.last_seq == 42
    finally:
        await listener.stop()


async def test_ha_command_without_a_bridge_callback(
    hub: FakeHub, session: aiohttp.ClientSession
) -> None:
    events: list[Any] = []
    listener = HarmonyNgListener(
        hub.host,
        session,
        port=hub.port,
        on_event=events.append,
        on_connection=lambda _: None,
        on_snapshot=lambda _: None,
    )
    await listener.start()
    try:
        (command,) = load_frames("bridge/ha_command")
        await hub.push(command)
        await hub.push({"type": "config_changed", "files": [], "seq": 43, "ts": 0})
        async with asyncio.timeout(WAIT):
            while not events:  # noqa: ASYNC110
                await asyncio.sleep(0.01)
        assert [event.type for event in events] == ["config_changed"]
    finally:
        await listener.stop()


async def test_request_returns_a_refusal_whole(
    hub: FakeHub, session: aiohttp.ClientSession
) -> None:
    """12.2: a refused catalog keeps its code, retry_after and clashes."""
    recorder = BridgeRecorder()
    listener = await start_listener(hub, session, recorder)
    try:
        hub.ack_error = "too soon"
        hub.ack_error_fields = True
        hub.ack_fields = {"code": 429, "retry_after": 3}
        catalog = load_json("bridge/catalog")
        fields = {k: v for k, v in catalog.items() if k not in ("action", "msgId")}
        reply = await listener.request("ha_catalog", fields, reply_within=2, max_bytes=65535)
        assert (reply["ok"], reply["code"], reply["retry_after"]) == (False, 429, 3)
        sent = hub.actions[-1]
        assert sent["devices"] == catalog["devices"]
    finally:
        await listener.stop()


async def test_request_refuses_a_frame_too_large(
    hub: FakeHub, session: aiohttp.ClientSession
) -> None:
    """12.2 Size: never send a frame the Hub would close the connection for."""
    recorder = BridgeRecorder()
    listener = await start_listener(hub, session, recorder)
    try:
        with pytest.raises(HarmonyNgProtocolError, match="more than the 100 allowed"):
            await listener.request("ha_catalog", {"name": "x" * 200}, max_bytes=100)
        assert hub.actions == []
    finally:
        await listener.stop()


async def test_send_frame_waits_for_nothing(hub: FakeHub, session: aiohttp.ClientSession) -> None:
    """12.4: ha_command_result gets no ack."""
    recorder = BridgeRecorder()
    listener = await start_listener(hub, session, recorder)
    try:
        hub.silent_acks = True
        result, _ = load_frames("bridge/ha_command_result")
        await listener.send_frame(result)
        async with asyncio.timeout(WAIT):
            while not hub.actions:  # noqa: ASYNC110
                await asyncio.sleep(0.01)
        assert hub.actions == [result]
    finally:
        await listener.stop()
    with pytest.raises(HarmonyNgConnectionError):
        await listener.send_frame({"action": "ha_command_result"})
    with pytest.raises(HarmonyNgConnectionError):
        await listener.request("ha_catalog", {})


async def test_send_errors_become_connection_errors(
    hub: FakeHub, session: aiohttp.ClientSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    recorder = BridgeRecorder()
    listener = await start_listener(hub, session, recorder)
    try:
        ws = listener._ws
        assert ws is not None

        async def broken(_: str) -> None:
            raise ConnectionResetError("reset")

        monkeypatch.setattr(ws, "send_str", broken)
        with pytest.raises(HarmonyNgConnectionError, match="reset"):
            await listener.send_frame({"action": "ha_command_result"})
        with pytest.raises(HarmonyNgConnectionError, match="reset"):
            await listener.request("ha_catalog", {})
    finally:
        await listener.stop()
