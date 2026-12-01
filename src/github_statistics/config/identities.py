# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 The Linux Foundation
"""Read, resolve and dump the identity settings (design §7.2)."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from .models import Config, Identities, ResolvedIdentities, ResolvedList, Target
from .schema import IDENTITY_KEYS


def identities_from(data: Mapping[str, Any] | None) -> Identities:
    """Build an `Identities`, keeping absent keys as ``None``."""
    data = data or {}
    return Identities(**{key: tuple(data[key]) for key in IDENTITY_KEYS if key in data})


def resolve_identities(
    target: Target, config: Config, cli: Identities | None = None
) -> ResolvedIdentities:
    """Resolve each identity list for ``target`` (design §7.2).

    Per key, the highest level that sets it wins and replaces the lists
    below: the command line, the target's ``identities``, the top-level
    ``identities``, then the default. Lists default to empty;
    ``member_orgs`` defaults to, and when empty means, the target owner.
    """
    levels = (
        ("cli", cli or Identities()),
        ("target", target.identities),
        ("config", config.identities),
    )
    resolved: dict[str, ResolvedList] = {}
    for key in IDENTITY_KEYS:
        values: tuple[str, ...] = ()
        source = "default"
        for name, identities in levels:
            value = getattr(identities, key)
            if value is not None:
                values, source = value, name
                break
        if key == "member_orgs" and not values:
            values = (target.owner,)
        resolved[key] = ResolvedList(tuple(values), source)
    return ResolvedIdentities(**resolved)


def dump_identities(value: Identities) -> dict[str, Any]:
    """The keys ``value`` sets, as plain JSON data; keys left alone are omitted."""
    return {
        key: list(getattr(value, key))
        for key in IDENTITY_KEYS
        if getattr(value, key) is not None
    }
