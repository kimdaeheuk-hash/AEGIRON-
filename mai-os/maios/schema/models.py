"""Data contracts (schema version 1). See docs/mai-os/03-mvp-spec.md §4.

Units are SI and named in field suffixes. Positions are local ENU metres.
There are intentionally no weapon, targeting or engagement types here.
"""

from __future__ import annotations

from enum import StrEnum
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

SCHEMA_VERSION: Literal[1] = 1


class _Model(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class Freshness(StrEnum):
    LIVE = "LIVE"
    STALE = "STALE"
    OUT_OF_RANGE = "OUT_OF_RANGE"
    LOST_SUSPECT = "LOST_SUSPECT"


AssetKind = Literal["AUV", "ROV", "USV", "BUOY", "STATION"]
ObservationKind = Literal[
    "position",
    "heading",
    "speed",
    "depth",
    "battery",
    "water_temp",
    "current",
    "task_progress",
    "ack",
]
TaskStatus = Literal["PLANNED", "ASSIGNED", "ACTIVE", "DONE", "ORPHANED"]
RiskLevel = Literal["L0", "L1", "L2", "L3"]
ProposalStatus = Literal["OPEN", "APPROVED", "REJECTED", "EXPIRED"]
CommandType = Literal[
    "ASSIGN_TASK", "CANCEL_TASK", "SET_REPORT_INTERVAL", "RETURN_HOME", "HOLD", "RESUME"
]
DeliveryStatus = Literal["QUEUED", "SENT", "ACKED", "FAILED", "EXPIRED"]
Role = Literal["viewer", "operator", "supervisor"]

Vec3 = tuple[float, float, float]
Vec2 = tuple[float, float]


class Asset(_Model):
    schema_version: Literal[1] = SCHEMA_VERSION
    asset_id: str
    kind: AssetKind
    adapter_id: str
    capabilities: list[str] = Field(default_factory=list)


class Observation(_Model):
    schema_version: Literal[1] = SCHEMA_VERSION
    obs_id: UUID
    asset_id: str
    kind: ObservationKind
    value: dict[str, float | str]
    sigma: dict[str, float] = Field(default_factory=dict)
    t_observed: float
    t_received: float
    source: str


class StateEstimate(_Model):
    schema_version: Literal[1] = SCHEMA_VERSION
    asset_id: str
    t: float
    position_enu_m: Vec3
    radius95_m: float
    freshness: Freshness
    last_contact_t: float
    based_on_obs: list[UUID] = Field(default_factory=list)


class Task(_Model):
    schema_version: Literal[1] = SCHEMA_VERSION
    task_id: str
    mission_id: str
    assignee: str | None
    lane: list[Vec2]
    status: TaskStatus


class Command(_Model):
    schema_version: Literal[1] = SCHEMA_VERSION
    command_id: UUID
    target: str
    type: CommandType
    params: dict[str, Any] = Field(default_factory=dict)
    expires_t: float
    delivery: DeliveryStatus = "QUEUED"
    detail: str = ""  # why it FAILED or EXPIRED, for the operator


class Proposal(_Model):
    schema_version: Literal[1] = SCHEMA_VERSION
    proposal_id: UUID
    reason: str
    risk_level: RiskLevel
    commands: list[Command]
    status: ProposalStatus = "OPEN"


class Approval(_Model):
    schema_version: Literal[1] = SCHEMA_VERSION
    approval_id: UUID
    proposal_id: UUID
    user: str
    role: Role
    decision: Literal["APPROVE", "REJECT"]
    seen_state_ref: int


class Event(_Model):
    seq: int
    t: float
    type: str
    actor: str
    payload: dict[str, Any]


ALL_MODELS: dict[str, type[BaseModel]] = {
    m.__name__: m
    for m in (Asset, Observation, StateEstimate, Task, Command, Proposal, Approval, Event)
}
