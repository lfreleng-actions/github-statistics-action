# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 The Linux Foundation
"""How much of the window the store holds, by metric and grade (§7.3)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta

from github_statistics.store import Store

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
