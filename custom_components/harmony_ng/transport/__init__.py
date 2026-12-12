"""What the coordinator needs from the connection to the Hub.

The API transport (REST plus the WebSocket) is the only implementation since the
MQTT transport was removed in 0.1.13; tests replace it with a fake. It raises the
library's exceptions and feeds the library's event objects.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from typing import Any, Protocol

from custom_components.harmony_ng.pyharmonyng import (
    Activity,
    AuthInfo,
    CommandAction,
    HelpResult,
    HubEvent,
    Inventory,
    KeyAction,
    Snapshot,
    UpdateStatus,
)

type EventCallback = Callable[[HubEvent], None]
type ConnectionCallback = Callable[[bool], None]
type SnapshotCallback = Callable[[Snapshot], None]
type BridgeFrameCallback = Callable[[Mapping[str, Any]], None]


class HarmonyNgTransport(Protocol):
    """What the coordinator needs from a backend."""

    @property
    def hub_id(self) -> str | None:
        """Return the Hub id once connected."""

    @property
    def capabilities(self) -> frozenset[str]:
        """Return the capability flags read at connect."""

    @property
    def connected(self) -> bool:
        """Return whether the push channel is up."""

    def set_callbacks(
        self,
        *,
        on_event: EventCallback,
        on_connection: ConnectionCallback,
        on_snapshot: SnapshotCallback,
    ) -> None:
        """Register the coordinator's callbacks before `connect`."""

    def set_token(self, token: str | None) -> None:
        """Use another credential from now on."""

    def set_bridge_handler(self, handler: BridgeFrameCallback | None) -> None:
        """Receive the frames the Hub sends only to the bridge (`ha_command`, API.md 12.4)."""

    async def auth_me(self) -> AuthInfo:
        """Return who the credential is and whether authentication is on."""

    async def bridge_request(
        self, action: str, fields: Mapping[str, Any], *, reply_within: float, max_bytes: int
    ) -> Mapping[str, Any]:
        """Send a bridge request on the socket and return the Hub's reply, a refusal included."""

    async def bridge_send(self, frame: Mapping[str, Any]) -> None:
        """Send a frame the Hub does not answer (`ha_command_result`)."""

    async def connect(self) -> Snapshot:
        """Validate the Hub, open the push channel and return the first snapshot."""

    async def disconnect(self) -> None:
        """Close everything."""

    async def fetch_inventory(self) -> Inventory:
        """Return every configured device."""

    async def fetch_activities(self) -> tuple[Activity, ...]:
        """Return the configured activities."""

    async def start_activity(self, activity_id: str) -> None:
        """Start an activity."""

    async def power_off(self) -> None:
        """Stop the running activity."""

    async def cancel_activity(self) -> None:
        """Clear a stuck activity change."""

    async def set_sleep_timer(self, minutes: int) -> None:
        """Start the sleep timer for the running activity; 0 cancels it."""

    async def send_command(
        self, device_id: str, command: str, action: CommandAction, repeats: int
    ) -> None:
        """Send a device command as a tap, press, hold or release."""

    async def ir_send(self, device_id: str, command: str, port: int, repeats: int) -> None:
        """Send a device command on given outputs."""

    async def ir_raw(self, frequency: int, timings: Sequence[int], port: int, repeats: int) -> None:
        """Send raw infrared timings."""

    async def send_step(
        self,
        device_id: str,
        command: str,
        *,
        command_id: str | None,
        transport: str | None,
        plugin: str | None,
        hold_secs: float,
    ) -> None:
        """Send one command step of a device's power sequence, as the activity engine does."""

    async def bt_connect(self) -> None:
        """Connect the default Bluetooth host."""

    async def bt_disconnect(self) -> None:
        """Close every Bluetooth host link."""

    async def bt_key(self, key: str, action: KeyAction, target: str | None) -> None:
        """Send a Bluetooth HID key."""

    async def rf_wake(self, slot: int) -> None:
        """Wake the remote in a slot."""

    async def rf_sleep(self, slot: int) -> None:
        """Put the remote in a slot to sleep."""

    async def push_config(self) -> None:
        """Push the configuration to the remotes."""

    async def activity_help(self) -> HelpResult:
        """Run Help on the current activity."""

    async def activity_help_answer(self, device_id: str, on: bool) -> None:
        """Answer the Help question for one device."""

    async def update_check(self) -> UpdateStatus:
        """Ask the Hub for a release check and return the versions."""

    async def update_status(self) -> UpdateStatus:
        """Read the update state without a release check."""

    async def update_apply(self) -> None:
        """Install the available release."""

    async def ir_capture(self, enabled: bool) -> None:
        """Start or stop infrared capture."""
