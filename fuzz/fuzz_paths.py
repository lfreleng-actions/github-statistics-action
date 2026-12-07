# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 The Linux Foundation
"""Fuzz cache and site paths: ``github_statistics.store.paths``.

Contracts checked, in the code's own words:

- ``path_component``: "``text`` reduced to a safe, lower-case path
  component", raising ``ValueError`` when it "leaves no usable path
  component". Here: a result is non-empty, matches ``[a-z0-9_.-]+``
  and starts with neither ``.`` nor ``-``, so it is never ``.`` or
  ``..``; a name already of that form is kept as it is; and it equals
  `expected_component`, derived apart from the code.
- ``store_path``: "``<cache_dir>/<api_host>/<owner>/stats.sqlite``"
  with components kept "so no owner name can climb out of the cache
  directory"; "``Acme`` and ``acme`` share a store". Here: the host
  and owner components are exactly `expected_component` of each, so
  no owner can land in another's store.
- ``repository_component``: "a collision-free, URL-safe path
  component", "one-to-one", ``ValueError`` for an empty name. Here:
  the result matches ``(?:[a-z0-9_.-]|~[0-9a-f]{2})+``, starts with
  neither ``.`` nor ``-``, and `decode_component`, written apart from
  the encoder, recovers ``name.lower()`` from it.
- ``repository_dir``: "``<owner_dir>/repos/<name>``", where "two
  repositories never share a directory": a direct child of
  ``owner_dir / "repos"`` that decodes back to the lower-cased name.

An input is UTF-8 text with lone surrogates kept, split at its first
two newlines into an API host, an owner and a repository; the whole
text is a component and a repository name too. No path is written.

Run from the repository root; with no input files it fuzzes from
``SEEDS``::

    python fuzz/fuzz_paths.py -max_total_time=60
"""

from __future__ import annotations

import os
import re
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from github_statistics.store.paths import (
    path_component,
    repository_component,
    repository_dir,
    store_path,
)

ROOT = Path("cache-root")
_SAFE = re.compile(r"[a-z0-9_.-]+")
_KEEP = frozenset("abcdefghijklmnopqrstuvwxyz0123456789_.-")
_KEPT = re.compile(r"[a-z0-9_][a-z0-9_.-]*")
_ENCODED = re.compile(r"(?:[a-z0-9_.-]|~[0-9a-f]{2})+")
_SWAP = str.maketrans(
    "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz",
    "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ",
)


class ContractBreach(Exception):
    """The code under test broke the contract this harness checks."""


def unusable(text: str) -> bool:
    """Whether ``text`` holds nothing but dots and dashes, which strip to nothing."""
    return all(char in ".-" for char in text)


def expected_component(text: str) -> str:
    """``text`` as ``store_path``'s docstring describes a component.

    Lower-cased, each character outside ``[a-z0-9_.-]`` replaced by
    ``_``, leading dots and dashes stripped; empty when nothing is left.
    The docstring says only that other characters go; ``_`` is the
    code's choice, pinned here because changing it moves existing stores.
    """
    return "".join(char if char in _KEEP else "_" for char in text.lower()).lstrip(".-")


def decode_component(encoded: str) -> str:
    """Invert ``~xx`` escapes: runs of escaped bytes are UTF-8, surrogates allowed."""
    out: list[str] = []
    pending = bytearray()
    index = 0
    while index < len(encoded):
        if encoded[index] == "~":
            pending.append(int(encoded[index + 1 : index + 3], 16))
            index += 3
            continue
        out.append(pending.decode("utf-8", "surrogatepass"))
        pending.clear()
        out.append(encoded[index])
        index += 1
    out.append(pending.decode("utf-8", "surrogatepass"))
    return "".join(out)


def _safe(component: str) -> bool:
    """Whether ``component`` matches ``[a-z0-9_.-]+`` without a leading dot or dash."""
    return _SAFE.fullmatch(component) is not None and not component.startswith(
        (".", "-")
    )


def require_path_component(
    text: str, outcome: str | ValueError, again: str | ValueError
) -> None:
    """``outcome`` is ``path_component(text)``; ``again`` is it applied to ``outcome``."""
    if isinstance(outcome, ValueError):
        if not unusable(text):
            raise ContractBreach(f"{text!r} refused: {outcome}")
        return
    if unusable(text):
        raise ContractBreach(f"{text!r} accepted as {outcome!r}")
    if not _safe(outcome):
        raise ContractBreach(f"{text!r} gave unsafe component {outcome!r}")
    if _KEPT.fullmatch(text) and outcome != text:
        raise ContractBreach(f"safe {text!r} changed to {outcome!r}")
    if outcome != expected_component(text):
        raise ContractBreach(
            f"{text!r} gave {outcome!r}, not {expected_component(text)!r}"
        )
    if again != outcome:
        raise ContractBreach(f"{outcome!r} is not stable: {again!r}")


def require_store_path(
    host: str, owner: str, outcome: Path | ValueError, swapped: Path | ValueError
) -> None:
    """``outcome`` is the store for ``host`` and ``owner``; ``swapped`` swaps its case."""
    if isinstance(outcome, ValueError):
        if not (unusable(host) or unusable(owner)):
            raise ContractBreach(f"{host!r}, {owner!r} refused: {outcome}")
        return
    if unusable(host) or unusable(owner):
        raise ContractBreach(f"{host!r}, {owner!r} accepted as {outcome}")
    parts = outcome.parts
    if (
        outcome.parent.parent.parent != ROOT
        or len(parts) != len(ROOT.parts) + 3
        or parts[-1] != "stats.sqlite"
        or not all(map(_safe, parts[-3:-1]))
    ):
        raise ContractBreach(f"{host!r}, {owner!r} gave {outcome}")
    if parts[-3:-1] != (expected_component(host), expected_component(owner)):
        raise ContractBreach(f"{host!r}, {owner!r} gave another store: {outcome}")
    if isinstance(swapped, ValueError) or swapped.parts != outcome.parts:
        # Compare parts: Windows paths compare case-insensitively.
        raise ContractBreach(f"owner case changed the store: {swapped} != {outcome}")


def require_repository_component(name: str, outcome: str | ValueError) -> None:
    """``outcome`` is ``repository_component(name)``."""
    if isinstance(outcome, ValueError):
        if name:
            raise ContractBreach(f"{name!r} refused: {outcome}")
        return
    if not name:
        raise ContractBreach(f"empty name accepted as {outcome!r}")
    if _ENCODED.fullmatch(outcome) is None or outcome.startswith((".", "-")):
        raise ContractBreach(f"{name!r} gave unsafe component {outcome!r}")
    try:
        decoded = decode_component(outcome)
    except UnicodeDecodeError as exc:
        raise ContractBreach(f"{outcome!r} escapes no UTF-8: {exc}") from None
    if decoded != name.lower():
        raise ContractBreach(f"{name!r} gave {outcome!r}, decoding to {decoded!r}")


def require_repository_dir(repo: str, outcome: Path | ValueError) -> None:
    """``outcome`` is ``repository_dir(ROOT, repo)``."""
    name = repo.rpartition("/")[2]
    if isinstance(outcome, ValueError):
        if name:
            raise ContractBreach(f"{repo!r} refused: {outcome}")
        return
    if outcome.parent != ROOT / "repos" or outcome.name in ("", ".", ".."):
        raise ContractBreach(f"{repo!r} gave {outcome}")
    require_repository_component(name, outcome.name)


def _component(text: str) -> str | ValueError:
    try:
        return path_component(text, "fuzzed")
    except ValueError as exc:
        return exc


def _store(host: str, owner: str) -> Path | ValueError:
    try:
        return store_path(ROOT, host, owner)
    except ValueError as exc:
        return exc


def _repository(name: str) -> str | ValueError:
    try:
        return repository_component(name)
    except ValueError as exc:
        return exc


def _repository_dir(repo: str) -> Path | ValueError:
    try:
        return repository_dir(ROOT, repo)
    except ValueError as exc:
        return exc


def check(data: bytes) -> None:
    """Run one input through all four functions and their oracles."""
    text = data.decode("utf-8", "surrogateescape")
    host, _, rest = text.partition("\n")
    owner, _, repo = rest.partition("\n")
    outcome = _component(text)
    again = _component(outcome) if isinstance(outcome, str) else outcome
    require_path_component(text, outcome, again)
    require_store_path(
        host, owner, _store(host, owner), _store(host, owner.translate(_SWAP))
    )
    require_repository_component(text, _repository(text))
    require_repository_dir(repo, _repository_dir(repo))


SEEDS: tuple[bytes, ...] = (
    b"api.github.com\nacme\nacme/widgets",
    b"api.github.com\nAcme\nAcme/.github",
    b"ghe.example.com\n..\nacme/..",
    b"..\n-\nacme/",
    b"api.github.com\n../../etc\nacme/../../etc/passwd",
    b"api.github.com\n.hidden\nacme/-dash",
    b"API.GITHUB.COM:443\nACME\\evil\nacme/a b~c",
    b"api.github.com\nacme\nacme/~2egithub",
    b"api.github.com\n\xc4\xb0stanbul\nacme/\xc4\xb0",
    b"api.github.com\nacme\nacme/a\xed\xa0\x80",
    b"api.github.com\nacme\nacme/\xff\xfe",
    b"api.github.com\nacme\nacme/\xf0\x9f\x98\x80",
    b"",
    b"...",
    b"-.-",
    b"widgets",
    b"api.github.com\nacme\n" + b"r" * 4096,
)


def _seed_directory() -> str:
    """Write `SEEDS` to a new temporary directory and return its path."""
    directory = tempfile.mkdtemp(prefix="fuzz-paths-seeds-")
    for index, seed in enumerate(SEEDS):
        Path(directory, f"seed-{index:03d}").write_bytes(seed)
    return directory


def main() -> None:
    """Fuzz `check`, from `SEEDS` unless an argument names an input file."""
    # Atheris is no dependency: the central fuzz job installs its own.
    # aislop-ignore-next-line hallucinated-import
    import atheris

    # aislop-ignore-next-line hallucinated-import
    from atheris.instrument_bytecode import instrument_all

    args = list(sys.argv)
    if not any(os.path.isfile(arg) for arg in args[1:]):
        args.append(_seed_directory())
    instrument_all()
    atheris.Setup(args, check)
    atheris.Fuzz()


if __name__ == "__main__":
    main()
