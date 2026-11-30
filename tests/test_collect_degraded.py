# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 The Linux Foundation
"""Tests for coverage that stays degraded over consecutive runs (design §9.2)."""

from __future__ import annotations

from datetime import UTC, date, datetime
from typing import Any

import pytest

DAY = date(2026, 3, 9)


def _entry(
    unreadable: tuple[str, ...] = (),
    unfinished: tuple[str, ...] = (),
    days: tuple[date, ...] = (),
) -> Any:
    """One logged run with the given findings."""
    from github_statistics.store import RunLogEntry

    return RunLogEntry(datetime(2026, 3, 10, tzinfo=UTC), unreadable, unfinished, days)


def test_a_repository_unreadable_on_two_consecutive_runs_fires() -> None:
    """Only the repository in both newest runs is named."""
    from github_statistics.collect.degraded import Trigger, assess
    from github_statistics.config.models import Degraded

    log = [_entry(unreadable=("acme/a", "acme/b")), _entry(unreadable=("acme/a",))]

    degradation = assess(log, Degraded())

    assert degradation.degraded
    assert degradation.triggers == (Trigger("unreadable", 2, ("acme/a",)),)
    assert degradation.triggers[0].label == "unreadable on 2 consecutive runs"


@pytest.mark.parametrize(
    "runs",
    [
        [{"unreadable": ("acme/a",)}],
        [{"unreadable": ("acme/a",)}, {}, {"unreadable": ("acme/a",)}],
        [{"unfinished": ("acme/a",), "days": (DAY,)}] * 2,
    ],
    ids=["too-few-runs", "broken-streak", "below-threshold"],
)
def test_a_short_or_broken_streak_does_not_fire(runs: list[dict[str, Any]]) -> None:
    """Fewer runs than the threshold, or a gap in the streak, is healthy."""
    from github_statistics.collect.degraded import assess
    from github_statistics.config.models import Degraded

    log = [_entry(**run) for run in runs]

    assert not assess(log, Degraded()).degraded


def test_mid_sync_and_partial_days_fire_on_three_runs() -> None:
    """A repository mid-sync and a recent day partial on three runs fire."""
    from github_statistics.collect.degraded import Trigger, assess
    from github_statistics.config.models import Degraded

    log = [_entry(unfinished=("acme/a",), days=(DAY,))] * 3

    assert assess(log, Degraded()).triggers == (
        Trigger("mid-sync", 3, ("acme/a",)),
        Trigger("recent days partial", 3, ("2026-03-09",)),
    )


def test_thresholds_come_from_the_configuration() -> None:
    """A threshold of one run fires on the newest run alone."""
    from github_statistics.collect.degraded import assess
    from github_statistics.config.models import Degraded

    log = [_entry(unreadable=("acme/a",))]

    assert assess(log, Degraded(unreadable_runs=1)).degraded


def test_a_streak_matches_names_without_case() -> None:
    """Two spellings of one key extend a streak; the newest spelling is named."""
    from github_statistics.collect.degraded import Trigger, assess
    from github_statistics.config.models import Degraded

    log = [_entry(unreadable=("acme/Repo",)), _entry(unreadable=("acme/repo",))]

    assert assess(log, Degraded()).triggers == (
        Trigger("unreadable", 2, ("acme/Repo",)),
    )
