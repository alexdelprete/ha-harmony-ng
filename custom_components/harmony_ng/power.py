"""Power a configured device on or off as the Hub's activity engine does.

The Hub has no route that powers one device, so this replays what `orch_build_steps` in
the firmware's `orchestrator_queue.c` does for a device that enters or leaves an
activity, with the calls the integration already makes:

- the device's `powerOnSequence` (`powerOffSequence`) when it has steps;
- else its `PowerOn` (`PowerOff`) command;
- else its `PowerToggle` or `Power` command;
- nothing for a device with `isPowerAlwaysOn`.

Each step waits its `delay` after it (250 ms for a command without one, 50 ms for a
`Delay` without one), and a command with a `hold` is pressed for that long. The
differences from the Hub are listed in `docs/HA_INTEGRATION_SPEC.md` 7.3.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Final

from .pyharmonyng import CommandAction, Device, KeyAction, PowerStep
from .transport import HarmonyNgTransport

COMMAND_DELAY: Final = 0.25
"""Seconds after a command step without a delay, as the activity engine waits."""
DELAY_STEP: Final = 0.05
"""Seconds of a `Delay` step without a delay."""
TOGGLE_NAMES: Final = ("PowerToggle", "Power")

type Sleep = Callable[[float], Awaitable[None]]


@dataclass(frozen=True, slots=True)
class PowerPlan:
    """The steps that power a device on or off."""

    steps: tuple[PowerStep, ...]
    toggle: bool
    """The plan is the device's power toggle: it turns the device off when it is on."""


def _own_command(device: Device, *names: str) -> str | None:
    """Return the device's own spelling of the first of `names` it has, ignoring case."""
    for name in names:
        wanted = name.casefold()
        for command in device.commands:
            if command.casefold() == wanted:
                return command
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
        return PowerPlan((PowerStep("IRCommand", discrete),), toggle=False)
    toggle = _own_command(device, *TOGGLE_NAMES)
    if toggle is not None:
        return PowerPlan((PowerStep("IRCommand", toggle),), toggle=True)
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
    """Send the plan's steps, waiting between them as the activity engine does."""
    sleep = sleep or asyncio.sleep
    for index, step in enumerate(plan.steps):
        last = index == len(plan.steps) - 1
        kind = step.type.casefold()
        if kind == "delay":
            if not last:
                await sleep(step.delay_ms / 1000 if step.delay_ms else DELAY_STEP)
            continue
        if kind == "btcommand":
            await transport.bt_key(step.command, KeyAction.TAP, None)
        elif step.hold_ms:
            await transport.send_command(device_id, step.command, CommandAction.PRESS, 1)
            await sleep(step.hold_ms / 1000)
            await transport.send_command(device_id, step.command, CommandAction.RELEASE, 1)
        else:
            await transport.send_command(device_id, step.command, CommandAction.TAP, 1)
        if not last:
            await sleep(step.delay_ms / 1000 if step.delay_ms else COMMAND_DELAY)
