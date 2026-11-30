# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 The Linux Foundation
"""How much of the window the store holds, by metric and grade (§7.3)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta

from github_statistics.store import Store

from .runs import RUNS_METRIC, runs_horizon

DAY = timedelta(days=1)
# The values of the series coverage grades (`render.model.Coverage`).
COMPLETE, PARTIAL, NONE = "complete", "partial", "none"


@dataclass(frozen=True)
class MetricCoverage:
    """How many days of the window one charted metric has, by grade (§7.3)."""

    complete: int
    partial: int
    missing: int


def window_coverage(
    store: Store, owner: str, metrics: list[str], start: date, end: date
) -> tuple[dict[str, MetricCoverage], int]:
    """Each metric's days from ``start`` to ``end`` by grade; the gap days.

    A gap day is one on which any of ``metrics`` is not complete.
    """
    # Imported here: the series package imports this one, and loads render.
    from github_statistics.series.coverage import daily_coverage

    days = [start + DAY * offset for offset in range((end - start).days + 1)]
    scope = [store.in_scope(day) for day in days]
    grades = daily_coverage(store, owner, metrics, days, scope)
    coverage = {
        metric: MetricCoverage(
            complete=values.count(COMPLETE),
            partial=values.count(PARTIAL),
            missing=values.count(NONE),
        )
        for metric, values in grades.items()
    }
    gaps = sum(
        any(grades[metric][index] != COMPLETE for metric in metrics)
        for index in range(len(days))
    )
    return coverage, gaps


def lagging_days(
    store: Store, owner: str, metrics: list[str], start: date, end: date, count: int
) -> tuple[date, ...]:
    """The days among the newest ``count`` from ``start`` to ``end`` not complete.

    Only days with a repository in scope count: a day with none is no
    sign of a failing read. A day before the owner's runs horizon, which
    can never be complete, counts for a run metric only when some
    repository's own runs coverage misses it.
    """
    from github_statistics.series.coverage import (
        WORKFLOW_OUTCOMES,
        WORKFLOWS,
        daily_coverage,
    )

    first = max(start, end - DAY * (count - 1))
    days = [first + DAY * offset for offset in range((end - first).days + 1)]
    scope = [store.in_scope(day) for day in days]
    grades = daily_coverage(store, owner, metrics, days, scope)
    horizon = runs_horizon(store, owner)
    runs = {repo: store.coverage(repo, RUNS_METRIC) for repo in set().union(*scope)}

    def short(metric: str, index: int) -> bool:
        day = days[index]
        if metric in (WORKFLOWS, WORKFLOW_OUTCOMES) and horizon and day < horizon:
            return not all(
                any(r.from_day <= day <= r.to_day for r in runs[repo])
                for repo in scope[index]
            )
        return grades[metric][index] != COMPLETE

    return tuple(
        day
        for index, day in enumerate(days)
        if scope[index] and any(short(metric, index) for metric in metrics)
    )
