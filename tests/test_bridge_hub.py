"""The fake bridge Hub against the example frames of harmony-ng docs/API.md section 12.

These pin the fake to the section, so the integration's bridge tests run against the Hub
the section describes, and a fake bridge on the Hub side can be checked against the same
frames.
"""

from __future__ import annotations

import asyncio
import copy
import json
from typing import Any

import aiohttp

from .bridge_hub import ADMIN_TOKEN, NOT_CONNECTED, USER_TOKEN, FakeBridgeHub
from .pyharmonyng.conftest import load_frames, load_json

OTHER = "0123456789abcdef0123456789abcdef"


async def connect(
    hub: FakeBridgeHub, session: aiohttp.ClientSession, token: str | None = ADMIN_TOKEN
) -> aiohttp.ClientWebSocketResponse:
    params = {"token": token} if token else None
    ws = await session.ws_connect(f"ws://{hub.host}:{hub.port}/ws", params=params)
    snapshot = await ws.receive_json()
    assert snapshot["type"] == "snapshot"
    return ws


async def send_catalog(
    ws: aiohttp.ClientWebSocketResponse, catalog: dict[str, Any]
) -> dict[str, Any]:
    await ws.send_str(json.dumps(catalog))
    while True:
        frame = await ws.receive_json()
        if frame.get("type") == "ack":
            return frame


def example() -> dict[str, Any]:
    return copy.deepcopy(load_json("bridge/catalog"))


async def test_example_catalog_gets_the_example_answer(bridge_hub: FakeBridgeHub) -> None:
    """12.2: the section's catalog, accepted from an admin, answered as the section shows."""
    async with aiohttp.ClientSession() as session:
        ws = await connect(bridge_hub, session)
        answer = await send_catalog(ws, example())
        expected = load_json("bridge/catalog_ack")
        assert answer.keys() == expected.keys()
        assert answer["ok"] is True and answer["changed"] is True
        assert [d["key"] for d in answer["devices"]] == [d["key"] for d in expected["devices"]]
        assert answer["keptNames"] == []
        # The same again changes nothing, whenever it comes
        again = await send_catalog(ws, example())
        assert (again["ok"], again["changed"]) == (True, False)
        status = bridge_hub.bridge_status()
        assert (status["connected"], status["devices"]) == (True, 2)
        await ws.close()


async def test_who_may_be_the_bridge(bridge_hub: FakeBridgeHub) -> None:
    """12.1: 403 without a token, for a user token, and while authentication is off."""
    async with aiohttp.ClientSession() as session:
        for token in (None, USER_TOKEN):
            ws = await connect(bridge_hub, session, token)
            assert (await send_catalog(ws, example()))["code"] == 403
            await ws.close()
        bridge_hub.auth_enabled = False
        ws = await connect(bridge_hub, session)
        assert (await send_catalog(ws, example()))["code"] == 403
        await ws.close()


async def test_one_instance(bridge_hub: FakeBridgeHub) -> None:
    """12.1: another instance gets 409 naming the stored one, also with no bridge connected."""
    async with aiohttp.ClientSession() as session:
        ws = await connect(bridge_hub, session)
        await send_catalog(ws, example())
        await ws.close()
        other = await connect(bridge_hub, session)
        answer = await send_catalog(other, {**example(), "instance": OTHER})
        # The 409 of 12.2, shaped as the section's example
        expected = load_json("bridge/catalog_refused_instance")
        assert answer.keys() == expected.keys()
        assert (answer["code"], answer["reason"]) == (409, "instance")
        assert (answer["instance"], answer["name"]) == (expected["instance"], expected["name"])
        await bridge_hub.forget()
        bridge_hub.last_changed_at = None  # 5 s later
        assert (await send_catalog(other, {**example(), "instance": OTHER}))["ok"] is True
        await other.close()


async def test_the_same_instance_takes_the_place_back(bridge_hub: FakeBridgeHub) -> None:
    """12.1: a catalog of the stored instance on a new connection closes the old one."""
    async with aiohttp.ClientSession() as session:
        first = await connect(bridge_hub, session)
        await send_catalog(first, example())
        key = example()["devices"][0]["key"]
        waiting = asyncio.create_task(bridge_hub.command(key, "toggle"))
        assert (await first.receive_json())["commandKey"] == "toggle"
        second = await connect(bridge_hub, session)
        assert (await send_catalog(second, example()))["ok"] is True
        assert await waiting == NOT_CONNECTED
        assert bridge_hub.bridge is not None
        message = await first.receive()
        assert message.type in (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSED)
        await second.close()


async def test_refusals(bridge_hub: FakeBridgeHub) -> None:
    """12.2 rules: 400 per rule, clashes listed at once, 409 applying, 413, 429, 500."""
    async with aiohttp.ClientSession() as session:
        ws = await connect(bridge_hub, session)
        bad = example()
        bad["devices"][1]["key"] = bad["devices"][0]["key"]
        assert (await send_catalog(ws, bad))["code"] == 400
        bad = example()
        bad["devices"][0]["commands"][0]["kind"] = "dial"
        assert (await send_catalog(ws, bad))["code"] == 400
        bad = example()
        bad["devices"][0]["commands"][1]["options"] = ["a"]
        assert (await send_catalog(ws, bad))["code"] == 400
        bad = example()
        bad["devices"][0]["name"] = "<b>"
        assert (await send_catalog(ws, bad))["code"] == 400
        bad = example()
        bad["devices"][0]["name"] = "lg oled tv"
        bad["devices"][1]["name"] = "Soundbar"
        answer = await send_catalog(ws, bad)
        assert answer["code"] == 400
        assert [c["key"] for c in answer["clashes"]] == [d["key"] for d in bad["devices"]]
        bridge_hub.applying = True
        applying = await send_catalog(ws, example())
        assert (applying["code"], applying["reason"]) == (409, "applying")
        bridge_hub.applying = False
        bridge_hub.store_too_large = True
        assert (await send_catalog(ws, example()))["code"] == 413
        bridge_hub.store_too_large = False
        bridge_hub.store_full = True
        assert (await send_catalog(ws, example()))["code"] == 500
        bridge_hub.store_full = False
        assert (await send_catalog(ws, example()))["ok"] is True
        changed = example()
        changed["devices"][0]["name"] = "Lights"
        answer = await send_catalog(ws, changed)
        assert answer["code"] == 429
        assert answer["retry_after"] >= 1
        await ws.close()


async def test_kept_names(bridge_hub: FakeBridgeHub) -> None:
    """12.2: a stored command name stays; the ack lists it."""
    async with aiohttp.ClientSession() as session:
        ws = await connect(bridge_hub, session)
        await send_catalog(ws, example())
        renamed = example()
        renamed["devices"][0]["commands"][0]["name"] = "Toggle"
        bridge_hub.last_changed_at = None
        answer = await send_catalog(ws, renamed)
        assert answer["changed"] is False
        assert answer["keptNames"] == [
            {
                "key": renamed["devices"][0]["key"],
                "command": "toggle",
                "name": "PowerToggle",
                "sent": "Toggle",
            }
        ]
        await ws.close()


async def test_frame_size(bridge_hub: FakeBridgeHub) -> None:
    """12.1: a frame over the limit closes the connection; 4095 bytes for a non-admin one."""
    async with aiohttp.ClientSession() as session:
        ws = await connect(bridge_hub, session, USER_TOKEN)
        await ws.send_str(json.dumps({"action": "ping", "pad": "x" * 5000}))
        message = await ws.receive()
        assert message.type in (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSED)
        await ws.close()


async def test_command_and_result(bridge_hub: FakeBridgeHub) -> None:
    """12.4: ha_command to the bridge only; its result taken from the bridge only, no ack."""
    async with aiohttp.ClientSession() as session:
        ws = await connect(bridge_hub, session)
        await send_catalog(ws, example())
        key = example()["devices"][0]["key"]

        async def answer() -> None:
            frame = await ws.receive_json()
            (shape,) = load_frames("bridge/ha_command")
            assert frame.keys() == (shape.keys() - {"slot"}) | {"value"}
            await ws.send_json(
                {"action": "ha_command_result", "requestId": frame["requestId"], "ok": True}
            )

        task = asyncio.create_task(answer())
        result = await bridge_hub.command(key, "brightness", value=0.6)
        await task
        assert result is not None
        assert result["ok"] is True
        # A result for an unknown request is ignored
        await ws.send_json({"action": "ha_command_result", "requestId": "nope", "ok": True})
        # A command whose bridge leaves before its result: 503
        waiting = asyncio.create_task(bridge_hub.command(key, "toggle"))
        assert (await ws.receive_json())["commandKey"] == "toggle"
        await ws.close()
        assert await waiting == NOT_CONNECTED


# 13.4 Reports


def plain_ha(hub: FakeBridgeHub, device_id: str = "70321456") -> None:
    for device in hub.plain_devices:
        if device["id"] == device_id:
            device["stateSource"] = "ha"


def report(seq: int, *states: dict[str, Any], session: int = 1764769912000) -> dict[str, Any]:
    return {"reporter": "ha", "session": session, "seq": seq, "states": list(states)}


async def send_report(
    ws: aiohttp.ClientWebSocketResponse,
    body: dict[str, Any],
    seen: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Send a report; return its ack, keeping the frames that came before it in `seen`."""
    await ws.send_str(json.dumps({"action": "device_state", "msgId": 44, **body}))
    while True:
        frame = await ws.receive_json()
        if frame.get("type") == "ack":
            return frame
        if seen is not None:
            seen.append(frame)


async def test_report_and_its_answer(bridge_hub: FakeBridgeHub) -> None:
    """13.4: the firmware's example shapes; a rejected entry; the event of what changed."""
    example = load_json("device_state/device_state_report")
    plain_ha(bridge_hub)
    tv = {**example["request"]["states"][0], "device": "70321456"}
    unknown = example["request"]["states"][1]
    probe = {"device": "70321457", "available": True, "power": "on"}
    async with aiohttp.ClientSession() as session:
        ws = await connect(bridge_hub, session)
        seen: list[dict[str, Any]] = []
        answer = await send_report(ws, report(17, tv, unknown, probe), seen)
        assert answer.keys() == example["ws_response"].keys()
        assert (answer["ok"], answer["accepted"]) == (True, 1)
        assert answer["rejected"] == [
            example["response"]["rejected"][0],
            {"device": "70321457", "error": "state source is assumed"},
        ]
        (event,) = seen
        assert event["type"] == "device_state"
        assert [e["device"] for e in event["devices"]] == ["70321456"]
        # 13.4 checks the 429 before the 409s: a second later the old seq is refused
        bridge_hub.last_report_at = None
        again = await send_report(ws, report(17, tv))
        assert again.keys() == example["ws_refused"].keys()
        assert (again["code"], again["error"], again["last_seq"]) == (409, "seq not newer", 17)
        await ws.close()


async def test_report_refusals(bridge_hub: FakeBridgeHub) -> None:
    """403 for a user first, then 400s, 403 (the bridge's place), 429, 409 session older."""
    plain_ha(bridge_hub)
    entry = {"device": "70321456", "available": True, "power": "on"}
    async with aiohttp.ClientSession() as session:
        ws = await connect(bridge_hub, session)
        for body, error in (
            ({**report(1, entry), "reporter": "plugin"}, "plugins report"),
            ({**report(1, entry), "seq": 1.5}, "seq"),
            ({k: v for k, v in report(1, entry).items() if k != "reporter"}, "reporter"),
            (report(1, entry, entry), "twice"),
            (report(1, *({"device": str(n)} for n in range(97))), "96"),
            (report(1, {"available": True}), "device"),
        ):
            answer = await send_report(ws, body)
            assert (answer["code"], error in answer["error"]) == (400, True), body
        user = await connect(bridge_hub, session, USER_TOKEN)
        # 11.4, 11.5: the role is checked first, a malformed report from a user gets 403 too
        for body in (report(1, entry), {**report(1, entry), "seq": 1.5}):
            answer = await send_report(user, body)
            assert (answer["code"], answer["error"]) == (403, "Forbidden: Admin access required")
        await user.close()
        assert (await send_report(ws, report(5, entry)))["ok"] is True
        too_soon = await send_report(ws, report(6, entry))
        assert (too_soon["code"], too_soon["retry_after"]) == (429, 1)
        bridge_hub.last_report_at = None
        older = await send_report(ws, report(7, entry, session=1))
        assert (older["code"], older["last_session"]) == (409, 1764769912000)
        # A stored instance: only the bridge reports, REST and other sockets get 403
        await send_catalog(ws, example())
        other = await connect(bridge_hub, session)
        refused = await send_report(other, report(8, entry))
        assert refused["error"] == "reporter ha is the Home Assistant bridge"
        await other.close()
        async with session.post(
            f"http://{bridge_hub.host}:{bridge_hub.port}/api/device-state",
            json=report(8, entry),
            headers={"Authorization": f"Bearer {ADMIN_TOKEN}"},
        ) as response:
            assert response.status == 403
        bridge_hub.last_report_at = None
        assert (await send_report(ws, report(8, entry)))["ok"] is True
        await ws.close()


async def test_report_over_rest(bridge_hub: FakeBridgeHub) -> None:
    """Without a stored instance REST takes a report; its answer carries the status."""
    plain_ha(bridge_hub)
    url = f"http://{bridge_hub.host}:{bridge_hub.port}/api/device-state"
    entry = {"device": "70321456", "available": False, "power": "on", "app": "\x07"}
    async with (
        aiohttp.ClientSession() as session,
        session.post(
            url, json=report(1, entry), headers={"Authorization": f"Bearer {ADMIN_TOKEN}"}
        ) as response,
    ):
        answer = await response.json()
    assert (response.status, answer["rejected"][0]["error"]) == (200, "app: 1 to 32 bytes of text")
    assert bridge_hub.reports[0]["via"] == "rest"
