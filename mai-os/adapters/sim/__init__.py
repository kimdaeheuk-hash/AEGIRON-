"""SimAdapter: the simulator seen through the same door as a real vehicle."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator

from maios.integration import Capabilities, DeliveryResult
from maios.schema.models import Command, Observation
from sim.scenario import Scenario


class SimAdapter:
    adapter_id = "sim"

    def __init__(self, scenario: Scenario) -> None:
        self.scenario = scenario
        self.world = scenario.world
        self._queue: asyncio.Queue[Observation] = asyncio.Queue()
        self._listening = False
        self._failures = list(scenario.failures)

    async def connect(self) -> None:
        return None

    def step(self, dt: float) -> list[Observation]:
        """Advance the simulation; apply scheduled failures; return arrived observations."""
        while self._failures and self._failures[0][0] <= self.world.t + dt:
            _, asset = self._failures.pop(0)
            self.world.inject_failure(asset)
        obs = self.world.step(dt)
        if self._listening:  # otherwise nobody would ever empty the queue
            for o in obs:
                self._queue.put_nowait(o)
        return obs

    async def observations(self) -> AsyncIterator[Observation]:
        self._listening = True
        while True:
            yield await self._queue.get()

    async def send(self, cmd: Command) -> DeliveryResult:
        return self.send_now(cmd)

    def send_now(self, cmd: Command) -> DeliveryResult:
        status = self.world.deliver(cmd)
        return DeliveryResult(command_id=str(cmd.command_id), status=status, t=self.world.t)

    def capabilities(self) -> Capabilities:
        return Capabilities(
            command_types=[
                "ASSIGN_TASK",
                "CANCEL_TASK",
                "SET_REPORT_INTERVAL",
                "RETURN_HOME",
                "HOLD",
                "RESUME",
            ],
            observation_kinds=[
                "position",
                "heading",
                "speed",
                "depth",
                "battery",
                "water_temp",
                "current",
                "task_progress",
                "ack",
            ],
        )
