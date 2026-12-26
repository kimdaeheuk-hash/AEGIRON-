"""Who may decide what. Shared by the command gate (M4) and by replay."""

from __future__ import annotations

from maios.schema.models import RiskLevel, Role

# Roles allowed to approve or reject a proposal of each risk level.
DECIDERS: dict[RiskLevel, frozenset[Role]] = {
    "L0": frozenset({"operator", "supervisor"}),
    "L1": frozenset({"operator", "supervisor"}),
    "L2": frozenset({"operator", "supervisor"}),
    "L3": frozenset({"supervisor"}),
}


def can_decide(role: Role, risk: RiskLevel) -> bool:
    return role in DECIDERS[risk]
