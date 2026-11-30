# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 The Linux Foundation
"""Coverage that stays degraded over consecutive runs (design §9.2).

Each ``collect`` logs what it found lagging: the repositories it could
not read, those whose item sync stopped short, and the recent days not
complete. A trigger fires when the same repository or day is in every
one of its configured number of newest logged runs, so a cold start,
which fills the newest days first, does not fire, and neither does a
one-off outage.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field

from github_statistics.config.models import Degraded
from github_statistics.config.schema import DEGRADED_MAX_RUNS
from github_statistics.store import RunLogEntry, Store

UNREADABLE = "unreadable"
UNFINISHED = "mid-sync"
PARTIAL = "recent days partial"


@dataclass(frozen=True)
class Trigger:
    """One kind of degradation: what it names and over how many runs."""

    kind: str
    runs: int
    names: tuple[str, ...]

    @property
    def label(self) -> str:
        """The kind and its streak, as ``unreadable on 2 consecutive runs``."""
        return f"{self.kind} on {self.runs} consecutive runs"


@dataclass(frozen=True)
class Degradation:
    """The triggers that fired for one target; none when coverage is healthy."""

    triggers: tuple[Trigger, ...] = field(default=())

    @property
    def degraded(self) -> bool:
        """Whether any trigger fired."""
        return bool(self.triggers)


def _in_every(
    log: Sequence[RunLogEntry], runs: int, pick: Callable[[RunLogEntry], Iterable[str]]
) -> tuple[str, ...]:
    """What ``pick`` names in each of the newest ``runs`` of ``log``, sorted.

    Names compare without case, as store keys do, and keep the newest
    run's spelling.
    """
    if len(log) < runs:
        return ()
    newest = {name.lower(): name for name in pick(log[0])}
    common = set(newest)
    for entry in log[1:runs]:
        common &= {name.lower() for name in pick(entry)}
    return tuple(sorted(newest[name] for name in common))


def assess(log: Sequence[RunLogEntry], thresholds: Degraded) -> Degradation:
    """The triggers ``log``, newest run first, fires under ``thresholds``."""
    checks = (
        (UNREADABLE, thresholds.unreadable_runs, lambda e: e.unreadable),
        (UNFINISHED, thresholds.unfinished_runs, lambda e: e.unfinished),
        (
            PARTIAL,
            thresholds.partial_runs,
            lambda e: (day.isoformat() for day in e.partial_days),
        ),
    )
    triggers = []
    for kind, runs, pick in checks:
        names = _in_every(log, runs, pick)
        if names:
            triggers.append(Trigger(kind, runs, names))
    return Degradation(tuple(triggers))


def record(
    store: Store, entry: RunLogEntry | None, thresholds: Degraded
) -> Degradation:
    """Log ``entry`` in ``store``, keeping the newest runs, and assess the log.

    With no ``entry``, a run that read nothing, the log stays as it was.
    """
    if entry is not None:
        store.log_run(entry, keep=DEGRADED_MAX_RUNS)
    return assess(store.run_log(), thresholds)


def scope_failed(store: Store, owner: str) -> tuple[str, ...]:
    """What a run whose scope read failed logs as unreadable.

    No repository was read, so each the previous run logged unreadable
    stays unreadable, and ``owner`` itself is unreadable under its own
    name, so repeated outages fire even with nothing stored.
    """
    log = store.run_log()
    previous = log[0].unreadable if log else ()
    return tuple(sorted({key.lower(): key for key in (*previous, owner)}.values()))


def carried(
    store: Store,
    unreadable: Iterable[str],
    scope: Iterable[str],
    read: Iterable[str],
) -> tuple[str, ...]:
    """What a run whose scope resolved logs as unreadable.

    Each repository in ``unreadable``, and each the previous run logged
    unreadable that is still in ``scope`` and not among ``read``, the
    repositories every enabled read finished cleanly this run: a budget
    stop or a step an outage cut short leaves its state unknown, so its
    streak holds. A repository that left the scope drops out.
    """
    log = store.run_log()
    previous = log[0].unreadable if log else ()
    in_scope = {key.lower() for key in scope}
    done = {key.lower() for key in read}
    kept = [k for k in previous if k.lower() in in_scope and k.lower() not in done]
    return tuple(sorted({key.lower(): key for key in (*kept, *unreadable)}.values()))
