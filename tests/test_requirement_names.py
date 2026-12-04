# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 The Linux Foundation
"""Every requirement in ``pyproject.toml`` names its package in lower case.

Dependabot's uv updater looks for the normalised, lower-case package name
when it rewrites a pinned requirement, and that search is case-sensitive.
A pin spelt in mixed case (``types-PyYAML``) is never found, so the update
fails with "Content did not change!" and the package is never bumped.
"""

from __future__ import annotations

import re
import tomllib
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
NAME = re.compile(r"[A-Za-z0-9._-]+")


def _requirements() -> list[str]:
    """Every requirement string ``pyproject.toml`` declares."""
    with (ROOT / "pyproject.toml").open("rb") as handle:
        pyproject: dict[str, Any] = tomllib.load(handle)

    lists: list[list[Any]] = [
        pyproject.get("build-system", {}).get("requires", []),
        pyproject.get("project", {}).get("dependencies", []),
        *pyproject.get("project", {}).get("optional-dependencies", {}).values(),
        *pyproject.get("dependency-groups", {}).values(),
    ]
    return [entry for group in lists for entry in group if isinstance(entry, str)]


def _name(requirement: str) -> str:
    """The package name at the start of ``requirement``."""
    match = NAME.match(requirement)
    return match.group() if match else ""


def test_requirements_are_found() -> None:
    """The collection sees each table, so the check below is not vacuous."""
    names = {_name(requirement) for requirement in _requirements()}

    assert {"hatchling", "httpx", "pytest"} <= names


def test_requirement_names_are_lower_case() -> None:
    """No requirement spells its package name with a capital letter."""
    offending = [
        requirement
        for requirement in _requirements()
        if _name(requirement) != _name(requirement).lower()
    ]

    assert not offending, f"Spell these requirement names in lower case: {offending}"
