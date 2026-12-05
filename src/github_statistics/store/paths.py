# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 The Linux Foundation
"""Where a store lives under the cache directory."""

from __future__ import annotations

import re
from pathlib import Path

STORE_FILE = "stats.sqlite"
REPOS_DIR = "repos"

_UNSAFE = re.compile(r"[^A-Za-z0-9_.-]")


def path_component(text: str, what: str = "name") -> str:
    """``text`` reduced to a safe, lower-case path component; ``what`` names it in errors."""
    safe = _UNSAFE.sub("_", text.lower()).lstrip(".-")
    if not safe:
        raise ValueError(f"{what} {text!r} leaves no usable path component")
    return safe


def store_path(cache_dir: Path, api_host: str, owner: str) -> Path:
    """``<cache_dir>/<api_host>/<owner>/stats.sqlite``, both components sanitised.

    Each component keeps only ``[A-Za-z0-9_.-]``, lower-cased, with
    leading dots and dashes stripped, so no owner name can climb out of
    the cache directory; owners compare case-insensitively on GitHub, so
    ``Acme`` and ``acme`` share a store.
    """
    return (
        Path(cache_dir)
        / path_component(api_host, "API host")
        / path_component(owner, "owner")
        / STORE_FILE
    )


def repository_component(name: str) -> str:
    """``name`` as a collision-free, URL-safe path component (§8.5).

    Lower-cased, as GitHub compares repository names; ``[a-z0-9_.-]``
    stays, except a leading dot or dash, and every other byte becomes
    ``~xx`` in hex. ``~`` is never kept, so the mapping is one-to-one:
    ``.github`` gives ``~2egithub`` and ``github`` stays ``github``. A
    lone surrogate, which JSON can carry, has no UTF-8 bytes, so its
    ``surrogatepass`` encoding gives the bytes.
    """
    if not name:
        raise ValueError("repository name is empty")
    out: list[str] = []
    for index, char in enumerate(name.lower()):
        if _UNSAFE.match(char) or (index == 0 and char in ".-"):
            out.extend(f"~{byte:02x}" for byte in char.encode("utf-8", "surrogatepass"))
        else:
            out.append(char)
    return "".join(out)


def repository_dir(owner_dir: Path, repo: str) -> Path:
    """``<owner_dir>/repos/<name>``: the directory of ``repo``'s own page (§8.5).

    ``repo`` is ``owner/name``; the name part goes through
    `repository_component`, so two repositories never share a directory.
    """
    name = repo.rpartition("/")[2]
    return Path(owner_dir) / REPOS_DIR / repository_component(name)
