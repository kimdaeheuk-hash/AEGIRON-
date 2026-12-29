"""Minimal token auth with roles.

Users come from MAIOS_USERS as "user:role:token" entries separated by commas. The
defaults are demo accounts for local use only; set MAIOS_USERS in any deployment.
"""

from __future__ import annotations

import os
from dataclasses import dataclass

from maios.schema.models import Role

DEMO_USERS = "op1:operator:demo-operator,boss:supervisor:demo-supervisor,guest:viewer:demo-viewer"
ROLES: tuple[Role, ...] = ("viewer", "operator", "supervisor")


@dataclass(frozen=True)
class User:
    name: str
    role: Role


def load_users(spec: str | None = None) -> dict[str, User]:
    raw = spec if spec is not None else os.environ.get("MAIOS_USERS", DEMO_USERS)
    users: dict[str, User] = {}
    for entry in filter(None, (e.strip() for e in raw.split(","))):
        name, role, token = (entry.split(":", 2) + ["", ""])[:3]
        if role not in ROLES:
            raise ValueError(f"unknown role {role!r} for user {name!r}")
        if not token or token in users:  # an empty token would let anyone in
            raise ValueError(f"user {name!r} needs a token of its own")
        users[token] = User(name, role)
    return users


def at_least(user: User, role: Role) -> bool:
    return ROLES.index(user.role) >= ROLES.index(role)
