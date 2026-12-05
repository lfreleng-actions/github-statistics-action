# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 The Linux Foundation
"""Fuzz configuration loading: ``github_statistics.config.loader.loads``.

Contracts checked, in the code's own words:

- ``loads``: "Load a configuration from raw JSON or base64 of JSON;
  raise `ConfigError`". It returns a ``Config`` or raises that; any
  other exception, or any other result, is a breach.
- ``dump``: "the result loads back to an equal model", printed the way
  ``config show`` prints it, on a strict UTF-8 stream.
- design Appendix A: ``--config-data``, ``config`` and ``$GHS_CONFIG``
  "hold the document itself, as JSON or base64 of JSON", so both forms
  load to the same model.
- The schema's limits, for planted documents: an owner matches
  ``^[A-Za-z0-9][A-Za-z0-9-]*$``, ``scan_forks`` is a boolean,
  ``window.days`` is 7 to 730, and per design Appendix A "each
  ``*_runs`` key takes 1 to 14 runs, and ``recent_days`` 1 to 730
  days" and "``partial_runs`` must not exceed ``recent_days`` or
  ``window.days``".

An input starting ``P`` plants values in a document (`plan`); any other
is raw configuration text, decoded as UTF-8 with lone surrogates kept.

Run from the repository root; with no input files it fuzzes from
``SEEDS``::

    python fuzz/fuzz_config.py -max_total_time=60
"""

from __future__ import annotations

import base64
import io
import json
import logging
import os
import re
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from github_statistics.config.loader import dump, loads
from github_statistics.config.models import Config
from github_statistics.config.schema import ConfigError

_OWNER = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]*")
# The JSON values a planted ``scan_forks`` takes; only the booleans are valid.
FLAGS: tuple[Any, ...] = (True, False, 0, 1, "yes", None)
_HEADER = 6


class ContractBreach(Exception):
    """The code under test broke the contract this harness checks."""


@dataclass(frozen=True)
class Plan:
    """The values planted in a document."""

    owner: str
    scan_forks: Any
    days: int
    partial_runs: int
    recent_days: int

    def document(self) -> str:
        """The planted configuration as JSON text."""
        return json.dumps(
            {
                "targets": [{"owner": self.owner, "scan_forks": self.scan_forks}],
                "window": {"days": self.days},
                "notify": {
                    "degraded": {
                        "partial_runs": self.partial_runs,
                        "recent_days": self.recent_days,
                    }
                },
            }
        )

    def valid(self) -> bool:
        """Whether the documented limits accept every planted value."""
        return (
            _OWNER.fullmatch(self.owner) is not None
            and type(self.scan_forks) is bool
            and 7 <= self.days <= 730
            and 1 <= self.partial_runs <= 14
            and 1 <= self.recent_days <= 730
            and self.partial_runs <= min(self.recent_days, self.days)
        )


def plan(data: bytes) -> Plan:
    """Read a `Plan` from bytes: a flag, three signed integers, then the owner."""
    head = data[:_HEADER].ljust(_HEADER, b"\0")
    return Plan(
        owner=data[_HEADER:].decode("utf-8", "surrogateescape"),
        scan_forks=FLAGS[head[0] % len(FLAGS)],
        days=int.from_bytes(head[1:3], "big", signed=True),
        partial_runs=int.from_bytes(head[3:4], "big", signed=True),
        recent_days=int.from_bytes(head[4:6], "big", signed=True),
    )


def _emit(text: str) -> None:
    """Write ``text`` as the command line does, to a strict UTF-8 stream."""
    stream = io.TextIOWrapper(io.BytesIO(), encoding="utf-8", errors="strict")
    try:
        stream.write(text)
        stream.flush()
    except UnicodeEncodeError as exc:
        raise ContractBreach(f"output cannot be written as UTF-8: {exc}") from None


def require_printable_error(error: ConfigError) -> None:
    """A refusal prints as ``config check`` prints it, ``error: <reason>``."""
    _emit(f"error: {error}\n")


def require_model(outcome: object) -> None:
    """What ``loads`` returned, when it raised nothing, is a `Config`."""
    if type(outcome) is not Config:
        raise ContractBreach(f"loads returned {outcome!r}, not a Config")


def require_round_trip(config: Config, shown: str) -> None:
    """``shown``, the dump of ``config``, prints and loads back to an equal model."""
    _emit(shown)
    try:
        again = loads(shown)
    except ConfigError as exc:
        raise ContractBreach(f"a dumped configuration does not load: {exc}") from None
    if again != config:
        raise ContractBreach(f"dump does not round-trip: {again!r} != {config!r}")


def require_same_model(config: Config, other: Config | ConfigError) -> None:
    """The base64 of an accepted JSON document loads to an equal model."""
    if isinstance(other, ConfigError):
        raise ContractBreach(f"base64 of an accepted document refused: {other}")
    if other != config:
        raise ContractBreach(f"base64 loads differently: {other!r} != {config!r}")


def require_planted(chosen: Plan, outcome: Config | ConfigError) -> None:
    """A planted document is refused exactly when it breaks a documented limit.

    An accepted one carries exactly the planted values, with their types.
    """
    if isinstance(outcome, ConfigError):
        if chosen.valid():
            raise ContractBreach(f"valid {chosen!r} refused: {outcome}")
        return
    if not chosen.valid():
        raise ContractBreach(f"invalid {chosen!r} accepted")
    owners = [(target.owner, target.scan_forks) for target in outcome.targets]
    got = (
        owners,
        outcome.window.days,
        outcome.notify.degraded.partial_runs,
        outcome.notify.degraded.recent_days,
    )
    want = (
        [(chosen.owner, chosen.scan_forks)],
        chosen.days,
        chosen.partial_runs,
        chosen.recent_days,
    )
    if repr(got) != repr(want) or got != want:
        raise ContractBreach(f"planted {want!r}, loaded {got!r}")


def _load(raw: str) -> Config | ConfigError:
    """``loads(raw)``, or the documented `ConfigError` it raised."""
    try:
        outcome = loads(raw)
    except ConfigError as exc:
        return exc
    require_model(outcome)
    return outcome


def check(data: bytes) -> None:
    """Run one input through `loads` and every oracle that applies to it.

    A planted document, once judged against its plan, goes through the
    same round-trip and base64 checks as raw text.
    """
    if data[:1] == b"P":
        chosen = plan(data[1:])
        text = chosen.document()
        outcome = _load(text)
        require_planted(chosen, outcome)
    else:
        text = data.decode("utf-8", "surrogateescape")
        outcome = _load(text)
    if isinstance(outcome, ConfigError):
        require_printable_error(outcome)
        return
    require_round_trip(outcome, json.dumps(dump(outcome), indent=2))
    try:
        json.loads(text)
        encoded = base64.encodebytes(text.encode("utf-8")).decode("ascii")
    except (json.JSONDecodeError, UnicodeEncodeError):
        # Already base64, or JSON text holding a lone surrogate, which
        # no UTF-8, and so no base64 of it, can carry.
        return
    require_same_model(outcome, _load(encoded))


def _readme_example() -> dict[str, Any]:
    """The complete example from the README ``## Configuration`` section."""
    return {
        "version": 1,
        "identities": {
            "org_bots": [
                "lf-releng-issues-triage-bot[bot]",
                "lf-releng-code-monkey-bot[bot]",
                "lf-releng-code-review-bot[bot]",
            ],
            "external_bots": [
                "dependabot[bot]",
                "pre-commit-ci[bot]",
                "copilot-pull-request-reviewer[bot]",
                "Copilot",
                "github-actions[bot]",
                "sonarqubecloud[bot]",
            ],
            "members": [],
            "member_orgs": [],
            "ignore_logins": [],
        },
        "targets": [
            {
                "owner": "lfreleng-actions",
                "token_env": "GITHUB_TOKEN",
                "exclude": ["test-tags-*"],
                "scan_archived": False,
                "scan_forks": False,
                "scan_templates": True,
                "identities": {},
            }
        ],
        "window": {"days": 365},
        "metrics": {
            "pull_requests": True,
            "issues": True,
            "workflows": True,
            "workflow_outcomes": False,
        },
        "classes": ["all", "member", "external", "org_bot", "external_bot"],
        "render": {
            "width": 3840,
            "height": 2160,
            "derivatives": [1920],
            "svg": False,
            "palette": {},
            "back_on_tie": {
                "pull_requests": "closed",
                "issues": "closed",
                "workflows": "jobs",
            },
        },
        "contributors": {"top_n": 100, "columns": []},
        "budget": {"rest": 3000, "graphql_points": 1500, "reserve": 500},
        "output": {"directory": "site"},
        "site": {"repository_pages": False},
        "cache": {"directory": None},
        "notify": {
            "degraded": {
                "unreadable_runs": 2,
                "unfinished_runs": 3,
                "partial_runs": 3,
                "recent_days": 7,
            }
        },
    }


def planted(flag: int, days: int, partial: int, recent: int, owner: bytes) -> bytes:
    """A ``P`` input planting the given values; ``flag`` indexes `FLAGS`."""
    return (
        b"P"
        + bytes([flag])
        + days.to_bytes(2, "big", signed=True)
        + partial.to_bytes(1, "big", signed=True)
        + recent.to_bytes(2, "big", signed=True)
        + owner
    )


_README = json.dumps(_readme_example(), indent=2).encode()
_NESTED = b"[" * 600 + b"]" * 600

SEEDS: tuple[bytes, ...] = (
    _README,
    base64.b64encode(_README),
    base64.encodebytes(_README),
    b'{"targets": [{"owner": "acme"}]}',
    b'{"targets": [{"owner": "acme", "include": ["\\ud800"]}]}',
    b'{"targets": [{"owner": "acme", "token_env": "ghp_abc"}]}',
    b'{"targets": [{"owner": "a"}, {"owner": "A"}]}',
    b'{"targets": [{"owner": "acme"}], "render": {"width": 2.0}}',
    b'{"targets": [{"owner": "acme"}], "render": {"palette": {"opened": "#000000\\n"}}}',
    b'{"targets": [{"owner": "acme\\n"}]}',
    b"[" * 2000 + b"]" * 2000,
    b'{"targets": [{"owner": "acme"}], "render": {"width": ' + b"9" * 5000 + b"}}",
    b'{"targets": [{"owner": "acme"}], "classes": [' + _NESTED + b"," + _NESTED + b"]}",
    b"\xff\xfe{",
    b'{"targets": [{"owner": "acme", "include": ["\\ud801\xff"]}]}',
    planted(0, 365, 3, 7, b"acme"),
    planted(1, 7, 1, 1, b"a-1"),
    planted(0, 730, 14, 730, b"Z"),
    planted(2, 365, 3, 7, b"acme"),
    planted(3, 365, 3, 7, b"acme"),
    planted(0, 6, 3, 7, b"acme"),
    planted(0, 731, 3, 7, b"acme"),
    planted(0, 365, 15, 730, b"acme"),
    planted(0, 365, 8, 7, b"acme"),
    planted(0, 365, 0, 7, b"acme"),
    planted(0, 365, 3, 7, b"-acme"),
    planted(0, 365, 3, 7, b"acme\n"),
    planted(0, 365, 3, 7, b"\xed\xa0\x80"),
)


def _seed_directory() -> str:
    """Write `SEEDS` to a new temporary directory and return its path."""
    directory = tempfile.mkdtemp(prefix="fuzz-config-seeds-")
    for index, seed in enumerate(SEEDS):
        Path(directory, f"seed-{index:03d}").write_bytes(seed)
    return directory


def silence_logs() -> None:
    """Silence the package's loggers, descendants included.

    `loads` warns about token-shaped `token_env` values through
    `github_statistics.config.loader`; under fuzzing that is noise. A
    parent's `disabled` flag does not stop a child's records, but the
    level does, since every child logger inherits it.
    """
    logging.getLogger("github_statistics").setLevel(logging.CRITICAL + 1)


def main() -> None:
    """Fuzz `check`, from `SEEDS` unless an argument names an input file."""
    # Atheris is no dependency: the central fuzz job installs its own.
    # aislop-ignore-next-line hallucinated-import
    import atheris

    # aislop-ignore-next-line hallucinated-import
    from atheris.instrument_bytecode import instrument_all

    silence_logs()
    args = list(sys.argv)
    if not any(os.path.isfile(arg) for arg in args[1:]):
        args.append(_seed_directory())
    instrument_all()
    atheris.Setup(args, check)
    atheris.Fuzz()


if __name__ == "__main__":
    main()
