"""Power a configured device on or off as the Hub's activity engine does.

The Hub has no route that powers one device yet (Harmony-NG roadmap 3.13), so this replays
what `orch_build_steps` in the firmware's `orchestrator_queue.c` does for a device that
enters or leaves an activity, and how `execute_step` in `orchestrator.c` sends each step:

- the device's `powerOnSequence` (`powerOffSequence`) when it has steps;
- else its `PowerOn` (`PowerOff`) command;
- else the first of its commands named `PowerToggle` or `Power`, in the device's order;
- nothing for a device with `isPowerAlwaysOn`.

A command step goes out with its `commandId`, `transport` and `plugin`, and with its `hold`
as `hold_secs`, so the Hub keeps the key down itself. A `BTCommand` step named `CONNECT`,
`RECONNECT` or `bt_connect` connects the Bluetooth host, `DISCONNECT` closes the link, any
other is a key tap. Each step waits its hold and its `delay` after it (250 ms for a command
without one, 50 ms for a `Delay` without one). A step that fails does not stop the others;
the failures are reported at the end. The differences from the Hub are listed in
`docs/HA_INTEGRATION_SPEC.md` 7.3.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Final

from .pyharmonyng import Device, HarmonyNgConnectionError, HarmonyNgError, KeyAction, PowerStep
from .transport import HarmonyNgTransport

COMMAND_DELAY: Final = 0.25
"""Seconds after a command step without a delay, as the activity engine waits."""
DELAY_STEP: Final = 0.05
"""Seconds of a `Delay` step without a delay."""
MAX_HOLD: Final = 10.0
"""Seconds a step's hold is cut to (`HW_HOLD_MAX_MS`, `step_hold_ms`)."""
TOGGLE_NAMES: Final = ("PowerToggle", "Power")
BT_CONNECT: Final = frozenset({"connect", "reconnect", "bt_connect"})
BT_DISCONNECT: Final = "disconnect"

type Sleep = Callable[[float], Awaitable[None]]


@dataclass(frozen=True, slots=True)
class PowerPlan:
    """The steps that power a device on or off."""

    steps: tuple[PowerStep, ...]
    toggle: bool
    """The plan is the device's power toggle fallback: it turns the device off when it is on.

    A toggle inside a power sequence does not count: the activity engine sends a sequence
    whole, whatever the device's state.
    """


def _own_command(device: Device, *names: str) -> PowerStep | None:
    """Return a step for the first of the device's commands named one of `names`.

    The device's own order decides, ignoring case, as `orch_build_steps` looks them up; the
    step carries the command's id.
    """
    wanted = {name.casefold() for name in names}
    for index, command in enumerate(device.commands):
        if command.casefold() in wanted:
            command_id = device.command_ids[index] if index < len(device.command_ids) else None
            return PowerStep("IRCommand", command, command_id=command_id)
    return None


def power_plan(device: Device, on: bool) -> PowerPlan | None:
    """Return how the activity engine powers the device on (or off); None when it does not."""
    if device.power_always_on:
        return None
    sequence = device.power_on_sequence if on else device.power_off_sequence
    if sequence:
        return PowerPlan(sequence, toggle=False)
    discrete = _own_command(device, "PowerOn" if on else "PowerOff")
    if discrete is not None:
        return PowerPlan((discrete,), toggle=False)
    toggle = _own_command(device, *TOGGLE_NAMES)
    if toggle is not None:
        return PowerPlan((toggle,), toggle=True)
    return None


def input_commands(device: Device) -> tuple[str, ...]:
    """Return the device's input commands, named `Input<Name>` as design section 6 has them.

    The Hub keeps no list of a device's inputs yet (API.md 13.4, `input`), so the names
    are the only guide.
    """
    return tuple(
        command
        for command in device.commands
        if len(command) > 5 and command[:5].casefold() == "input"
    )


def can_power(device: Device) -> bool:
    """Return whether the device can be powered both on and off."""
    return power_plan(device, True) is not None and power_plan(device, False) is not None


async def run_power(
    transport: HarmonyNgTransport,
    device_id: str,
    plan: PowerPlan,
    *,
    sleep: Sleep | None = None,
) -> None:
    """Send the plan's steps, waiting between them as the activity engine does.

    Raises:
        HarmonyNgConnectionError: the connection to the Hub was lost; the rest is not sent.
        HarmonyNgError: one or more steps failed; every other step was sent.
    """
    sleep = sleep or asyncio.sleep
    failed: list[str] = []
    for index, step in enumerate(plan.steps):
        last = index == len(plan.steps) - 1
        kind = step.type.casefold()
        if kind == "delay":
            if not last:
                await sleep(step.delay_ms / 1000 if step.delay_ms else DELAY_STEP)
            continue
        hold = 0.0
        try:
            if kind == "btcommand":
                # A Bluetooth step keeps no hold, and in a power sequence it has no device:
                # its host is the default one (orchestrator_queue.c, orchestrator.c)
                name = step.command.casefold()
                if name in BT_CONNECT:
                    await transport.bt_connect()
                elif name == BT_DISCONNECT:
                    await transport.bt_disconnect()
                elif step.command:
                    await transport.bt_key(step.command, KeyAction.TAP, None)
            else:
                hold = min(step.hold_ms / 1000, MAX_HOLD)
                await transport.send_step(
                    device_id,
                    step.command,
                    command_id=step.command_id,
                    transport=step.transport,
                    plugin=step.plugin,
                    hold_secs=hold,
                )
        except HarmonyNgConnectionError:
            raise
        except HarmonyNgError as err:
            # The activity engine counts a failed step and goes on (orchestrator.c)
            failed.append(f"{step.command}: {err}")
        if not last:
            # The delay runs from the end of the step, the hold included
            await sleep(hold + (step.delay_ms / 1000 if step.delay_ms else COMMAND_DELAY))
    if failed:
        raise HarmonyNgError(
            f"{len(failed)} of {len(plan.steps)} power steps were not sent: {'; '.join(failed)}"
        )
