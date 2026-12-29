"""Platform adapter contract. Every vehicle source, simulated or real, implements it."""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Literal, Protocol

from pydantic import BaseModel, ConfigDict

from maios.schema.models import Command, Observation


class DeliveryResult(BaseModel):
    model_config = ConfigDict(frozen=True)
    command_id: str
    status: Literal["SENT", "UNREACHABLE", "FAILED", "EXPIRED"]
    t: float
    detail: str = ""
    permanent: bool = False  # FAILED for good (e.g. unsupported): trying again cannot help


class Capabilities(BaseModel):
    model_config = ConfigDict(frozen=True)
    command_types: list[str]
    observation_kinds: list[str]


class CommandLink(Protocol):
    """Synchronous delivery attempt, used by the dispatcher at the moment of contact."""

    def send_now(self, cmd: Command) -> DeliveryResult: ...


class PlatformAdapter(Protocol):
    adapter_id: str

    async def connect(self) -> None: ...

    def observations(self) -> AsyncIterator[Observation]: ...

    async def send(self, cmd: Command) -> DeliveryResult: ...

    def capabilities(self) -> Capabilities: ...
