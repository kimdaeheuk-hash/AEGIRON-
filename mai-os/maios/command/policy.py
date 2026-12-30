"""Who may decide what. Shared by the command gate (M4) and by replay."""

from __future__ import annotations

from maios.schema.models import CommandType, RiskLevel, Role

# Roles allowed to approve or reject a proposal of each risk level.
DECIDERS: dict[RiskLevel, frozenset[Role]] = {
    "L0": frozenset({"operator", "supervisor"}),
    "L1": frozenset({"operator", "supervisor"}),
    "L2": frozenset({"operator", "supervisor"}),
    "L3": frozenset({"supervisor"}),
}

# Orders an operator may give one vehicle directly. Stopping must never wait for a second
# person; calling a vehicle home ends its mission, so the supervisor decides. Resuming sets a
# vehicle in motion, so it needs an approval, which the operator may give.
ORDER_RISK: dict[CommandType, RiskLevel] = {"HOLD": "L1", "RETURN_HOME": "L3", "RESUME": "L2"}
STOPS: frozenset[CommandType] = frozenset({"HOLD", "RETURN_HOME"})


def can_decide(role: Role, risk: RiskLevel) -> bool:
    return role in DECIDERS[risk]
