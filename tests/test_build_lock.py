# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 The Linux Foundation
"""The locked ``build`` group matches the build backend the project names."""

from __future__ import annotations

import tomllib
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent


def _toml(name: str) -> dict[str, Any]:
    """The parsed TOML file ``name`` at the repository root."""
    with (ROOT / name).open("rb") as handle:
        return tomllib.load(handle)


def test_build_group_mirrors_build_system_requires() -> None:
    """The action builds against the ``build`` group, so it must name the backend."""
    pyproject = _toml("pyproject.toml")

    assert set(pyproject["dependency-groups"]["build"]) == set(
        pyproject["build-system"]["requires"]
    )


def test_lock_holds_the_build_backend() -> None:
    """``uv.lock`` pins the backend the action installs."""
    locked = {package["name"] for package in _toml("uv.lock")["package"]}

    assert {"hatchling", "hatch-vcs"} <= locked
