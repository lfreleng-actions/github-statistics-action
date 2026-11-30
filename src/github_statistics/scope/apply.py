# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 The Linux Foundation
"""Record a resolved scope in the store (design §5, §6.1).

Store keys are ``owner/name``. A repository dropped as ``not public``
or ``not found`` is purged: a token that cannot see a private
repository gets a ``404`` for it, so ``not found`` cannot be told apart
from a repository that turned private. A repository out of scope whose
history is incomplete is purged too: no run reads it again, so every
day it was in scope would stay partial. Before it is graded, the scope
interval it left by ends at its last read day instead, when no more
than `TRIM_BOUND` days follow that day: the run that saw it leave
comes at least a day after the last run that read it.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, timedelta

from github_statistics.store import Store

from .resolver import NOT_FOUND, NOT_PUBLIC, ResolvedScope

log = logging.getLogger(__name__)

PURGED_REASONS = frozenset({NOT_PUBLIC, NOT_FOUND})
LEFT_INCOMPLETE = "left incomplete"
# The longest unread run of days a departure may trim from its end.
TRIM_BOUND = 7
DAY = timedelta(days=1)


@dataclass(frozen=True)
class ScopeChanges:
    """What `apply_scope` did, each as sorted ``owner/name`` keys.

    ``untouched`` holds repositories in scope before whose fate the
    resolver could not determine; they stay as they were. ``reasons``
    maps each of ``purged`` to why: its drop reason, or
    `LEFT_INCOMPLETE`.
    """

    entered: tuple[str, ...]
    left: tuple[str, ...]
    purged: tuple[str, ...]
    untouched: tuple[str, ...]
    reasons: Mapping[str, str] = field(default_factory=dict)


def _in_scope_days(store: Store, repo: str, first: date, last: date) -> list[date]:
    """The days from ``first`` to ``last`` on which ``repo`` was in scope."""
    days: set[date] = set()
    for from_day, to_day in store.scope_intervals(repo):
        day = max(from_day, first)
        end = last if to_day is None else min(last, to_day - DAY)
        while day <= end:
            days.add(day)
            day += DAY
    return sorted(days)


def _trailing_days(store: Store, repo: str) -> list[date]:
    """The last days of the last closed scope interval of ``repo``, in order.

    At most `TRIM_BOUND` plus one days, enough to tell whether its
    trailing unread run exceeds the bound and to grade the day before
    it, whatever the window graded for the purge.
    """
    intervals = store.scope_intervals(repo)
    from_day, to_day = intervals[-1] if intervals else (date.min, None)
    if to_day is None:
        return []
    day = max(from_day, to_day - DAY * (TRIM_BOUND + 1))
    days: list[date] = []
    while day < to_day:
        days.append(day)
        day += DAY
    return days


def _short_days(
    store: Store, owner: str, metrics: Sequence[str], repos: Mapping[str, list[date]]
) -> tuple[set[tuple[date, str]], set[tuple[date, str]]]:
    """Each day of each of ``repos`` graded short, and each one left unread.

    Each of ``repos`` maps to the days to grade it on. Every one of
    ``metrics`` counts, graded by `daily_coverage` as if each repository
    were alone in scope (§7.3); days before the owner's runs horizon are
    covered for no repository, so they count as short for no run metric.
    Unread days are the short ones plus those excused days the
    repository's own coverage of the metric does not reach: an excused
    day is not short, but it is no proof of a read either. One
    `daily_coverage` call grades every repository, so the owner's run
    history and unread job counts are read once per pass.
    """
    # Imported here: the series package imports collect, which imports this one.
    from github_statistics.collect import runs_horizon
    from github_statistics.render.model import Coverage
    from github_statistics.series.coverage import (
        COVERAGE_METRIC,
        WORKFLOW_OUTCOMES,
        WORKFLOWS,
        daily_coverage,
    )

    entries = sorted((day, repo) for repo, days in repos.items() for day in days)
    if not entries or not metrics:
        return set(), set()
    run_metrics = {WORKFLOWS, WORKFLOW_OUTCOMES}
    horizon = runs_horizon(store, owner) if run_metrics & set(metrics) else None
    grades = daily_coverage(
        store, owner, metrics, [day for day, _ in entries], [[r] for _, r in entries]
    )
    short: set[tuple[date, str]] = set()
    unread: set[tuple[date, str]] = set()
    for metric, values in grades.items():
        excused = horizon if metric in run_metrics else None
        ranges = {repo: store.coverage(repo, COVERAGE_METRIC[metric]) for repo in repos}
        for entry, grade in zip(entries, values, strict=True):
            day, repo = entry
            if excused is not None and day < excused:
                if not any(r.from_day <= day <= r.to_day for r in ranges[repo]):
                    unread.add(entry)
                continue
            if grade is not Coverage.COMPLETE:
                short.add(entry)
                unread.add(entry)
    return short, unread


def _trim(
    store: Store,
    repo: str,
    tail: list[date],
    short: set[tuple[date, str]],
    unread: set[tuple[date, str]],
) -> None:
    """End the last interval of ``repo`` at its last read day, within the bound.

    ``tail`` holds the interval's last days (`_trailing_days`). When the
    run of them ending its last day that ``short`` grades short is no
    longer than `TRIM_BOUND` and follows a day of ``tail`` not in
    ``unread``, the interval closes at the run's first day. A longer
    run, or one with no read day before it, leaves it alone.
    """
    run = 0
    for day in reversed(tail):
        if (day, repo) not in short:
            break
        run += 1
    if (
        0 < run <= TRIM_BOUND
        and run < len(tail)
        and (tail[-run - 1], repo) not in unread
    ):
        end = tail[-run]
        store.trim_scope(repo, end)
        log.info("trimmed %s: out of scope from %s", repo, end)


def _purge_incomplete(
    store: Store,
    scope: ResolvedScope,
    metrics: Sequence[str],
    *,
    today: date,
    first: date,
    last: date,
) -> list[str]:
    """Purge each departed repository of ``scope.owner`` left incomplete.

    Departed means stored, out of scope ``today`` and not among
    ``scope.unresolved``. `_trim` first ends its last interval at its
    last read day; it is then incomplete when `_short_days` grades it
    short on a day from ``first`` to ``last`` it was still in scope.
    Every departed repository is graded before the first purge, so the
    outcome does not depend on order. Every spelling of its name goes;
    returns the purged keys.
    """
    owner = scope.owner
    names = {key.lower(): key for key in (f"{owner}/{d.name}" for d in scope.dropped)}
    skipped = {f"{owner}/{name}".lower() for name in scope.unresolved}
    skipped.update(repo.lower() for repo in store.in_scope(today))
    departed: dict[str, set[str]] = {}
    for repo in store.stored_repositories():
        lowered = repo.lower()
        if lowered.startswith(f"{owner.lower()}/") and lowered not in skipped:
            departed.setdefault(lowered, set()).add(repo)
    repos = [repo for stored in departed.values() for repo in stored]
    tails = {repo: _trailing_days(store, repo) for repo in repos}
    graded = {
        repo: sorted({*_in_scope_days(store, repo, first, last), *tails[repo]})
        for repo in repos
    }
    days, unread = _short_days(store, owner, metrics, graded)
    for repo in repos:
        _trim(store, repo, tails[repo], days, unread)
    short = {
        repo
        for repo in repos
        if any((day, repo) in days for day in _in_scope_days(store, repo, first, last))
    }
    incomplete = [
        (lowered, stored)
        for lowered, stored in sorted(departed.items())
        if short & stored
    ]
    purged: list[str] = []
    for lowered, stored in incomplete:
        for spelling in sorted(stored):
            store.purge_repository(spelling)
        key = names.get(lowered, min(stored))
        log.info("purged %s: %s", key, LEFT_INCOMPLETE)
        purged.append(key)
    return purged


def apply_scope(
    store: Store,
    scope: ResolvedScope,
    *,
    today: date,
    window_start: date,
    window_end: date | None = None,
    metrics: Sequence[str] = (),
) -> ScopeChanges:
    """Bring the store's scope table in line with ``scope``.

    A repository never seen before enters from ``window_start`` or its
    creation day, whichever is later, so its backfilled history counts;
    one that returns enters from ``today``. One in scope before that
    ``scope`` drops leaves from ``today`` and keeps its history, unless
    it is dropped as ``not public`` or ``not found``: then every row it
    has is purged, under every spelling of its name the store holds,
    since names compare without case. One in scope before
    that ``scope`` neither keeps nor drops is left untouched and
    reported. Then every stored repository of the owner out of scope
    ``today``, whether it left now or on an earlier run, and not left
    unresolved, has its last interval end at its last read day when
    at most `TRIM_BOUND` unread days follow it. It is then purged under
    every spelling when some day it was still in scope, from
    ``window_start`` to ``window_end`` (by default the day before
    ``today``), is not complete for one of the charted ``metrics`` by
    the rule the coverage export grades by; with no ``metrics`` none
    is, and none is trimmed. Pass
    ``store.stored_repositories()`` to ``resolve_scope(known=...)`` so
    it accounts for each.
    """
    owner = scope.owner
    current = {repo.lower(): repo for repo in store.in_scope(today)}
    spellings: dict[str, set[str]] = {}
    for repo in store.stored_repositories():
        spellings.setdefault(repo.lower(), set()).add(repo)
    entered: list[str] = []
    kept: set[str] = set()
    for repository in scope.repositories:
        key = f"{owner}/{repository.name}"
        kept.add(key.lower())
        if key.lower() in current:
            continue
        created = date.fromisoformat(repository.created_at[:10])
        start = today if key.lower() in spellings else max(window_start, created)
        store.enter_scope(key, start)
        entered.append(key)

    reasons = {f"{owner}/{drop.name}".lower(): drop.reason for drop in scope.dropped}
    purged: list[str] = []
    for drop in scope.dropped:
        if drop.reason in PURGED_REASONS:
            key = f"{owner}/{drop.name}"
            for spelling in sorted(spellings.get(key.lower(), set()) | {key}):
                store.purge_repository(spelling)
            purged.append(key)

    left: list[str] = []
    untouched: list[str] = []
    for lowered, key in current.items():
        if lowered in kept:
            continue
        reason = reasons.get(lowered)
        if reason is None:
            untouched.append(key)
        elif reason not in PURGED_REASONS:
            store.leave_scope(key, today)
            left.append(key)
    why = {key: reasons[key.lower()] for key in purged}
    last = today - DAY if window_end is None else window_end
    for key in _purge_incomplete(
        store, scope, metrics, today=today, first=window_start, last=last
    ):
        purged.append(key)
        why[key] = LEFT_INCOMPLETE
        left = [repo for repo in left if repo.lower() != key.lower()]
    return ScopeChanges(
        entered=tuple(sorted(entered)),
        left=tuple(sorted(left)),
        purged=tuple(sorted(purged)),
        untouched=tuple(sorted(untouched)),
        reasons=dict(sorted(why.items())),
    )
