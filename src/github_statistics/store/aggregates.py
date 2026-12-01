# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 The Linux Foundation
"""Read-only aggregate queries the series builder counts from (design §7.3).

Each query groups in SQL, by day and actor, so the caller classifies
the distinct ``(login, type)`` pairs rather than every row; an event
counts only on a day its repository was in scope.
"""

from __future__ import annotations

from datetime import date

from . import codec
from .activity import ActivityStore
from .base import marks
from .models import ActorDayCount, RunDayCount

_ITEM_KINDS = ("issue", "pr")
_ITEM_DAY_COLUMNS = ("created_at", "closed_at")
_ITEM_EVENT_COLUMNS = ("created_at", "closed_at", "merged_at")
_ITEM_ACTORS = {
    "author": "author_type",
    "merged_by": "merged_by_type",
    "closed_by": "closed_by_type",
}
# The day column and filter of each optional contributor-table act.
_OPTIONAL_ACTS = {
    "merged_by": ("merged_at", "kind = 'pr'"),
    "closed_by": ("closed_at", "1"),
}
SCHEDULE_EVENT = "schedule"
DYNAMIC_EVENT = "dynamic"
# Run events that are automation rather than a person's work (design §7.3):
# such a run is grouped with no actor and credited to no login.
AUTOMATION_EVENTS = (SCHEDULE_EVENT, DYNAMIC_EVENT)
_AUTOMATION = f"event IN ({marks(len(AUTOMATION_EVENTS))})"

# One actor's count: ``(login, type, count)``.
ActorCount = tuple[str | None, str | None, int]


def _in_scope(table: str, column: str) -> str:
    """SQL true when the row's repository was in scope on the day of ``column``."""
    return (
        "EXISTS (SELECT 1 FROM scope WHERE scope.repo = "
        f"{table}.repo AND scope.from_day <= substr({table}.{column}, 1, 10)"
        f" AND (scope.to_day IS NULL OR scope.to_day > substr({table}.{column}, 1, 10)))"
    )


def _only(table: str, repo: str | None) -> tuple[str, tuple[str, ...]]:
    """SQL and parameters keeping ``table``'s rows of ``repo``; none for ``None``."""
    return ("", ()) if repo is None else (f" AND {table}.repo = ?", (repo,))


class AggregateStore(ActivityStore):
    """Grouped, read-only counts over items and runs."""

    def item_day_counts(
        self,
        kind: str,
        column: str,
        from_day: date,
        to_day: date,
        *,
        repo: str | None = None,
    ) -> list[ActorDayCount]:
        """Items of ``kind`` per day of ``column`` and author, in scope that day.

        ``kind`` is ``"issue"`` or ``"pr"``; ``column`` is ``"created_at"``
        or ``"closed_at"``. Days run from ``from_day`` to ``to_day``. With
        ``repo``, as with each query here that takes it, only that
        repository's rows count.
        """
        if kind not in _ITEM_KINDS:
            raise ValueError(f"unknown item kind {kind!r}")
        if column not in _ITEM_DAY_COLUMNS:
            raise ValueError(f"cannot count items by {column!r}")
        low, high = codec.day_bounds(from_day, to_day)
        only, chosen = _only("items", repo)
        rows = self._connection.execute(
            f"SELECT substr({column}, 1, 10) AS day, author, author_type, COUNT(*)"
            f" FROM items WHERE kind = ? AND {column} >= ? AND {column} < ?"
            f" AND {_in_scope('items', column)}{only}"
            " GROUP BY day, author, author_type ORDER BY day, author, author_type",
            (kind, low, high, *chosen),
        )
        return [
            ActorDayCount(codec.parse_day(day), login, account_type, count)
            for day, login, account_type, count in rows
        ]

    def review_day_counts(
        self, state: str, from_day: date, to_day: date, *, repo: str | None = None
    ) -> list[ActorDayCount]:
        """Reviews in ``state`` per submitted day and reviewer, in scope that day."""
        low, high = codec.day_bounds(from_day, to_day)
        only, chosen = _only("reviews", repo)
        rows = self._connection.execute(
            "SELECT substr(submitted_at, 1, 10) AS day, reviewer, reviewer_type,"
            " COUNT(*) FROM reviews WHERE state = ?"
            " AND submitted_at >= ? AND submitted_at < ?"
            f" AND {_in_scope('reviews', 'submitted_at')}{only}"
            " GROUP BY day, reviewer, reviewer_type"
            " ORDER BY day, reviewer, reviewer_type",
            (state, low, high, *chosen),
        )
        return [
            ActorDayCount(codec.parse_day(day), login, account_type, count)
            for day, login, account_type, count in rows
        ]

    def run_day_counts(
        self, from_day: date, to_day: date, *, repo: str | None = None
    ) -> list[RunDayCount]:
        """Runs and summed jobs per creation day, actor and conclusion, in scope.

        A run of an automation event is grouped with no actor and its
        event as ``automation``: GitHub names whoever last edited a
        schedule, or whose action set off its own automation. A run
        without a job count adds nothing to ``jobs``.
        """
        low, high = codec.day_bounds(from_day, to_day)
        only, chosen = _only("runs", repo)
        rows = self._connection.execute(
            "SELECT substr(created_at, 1, 10) AS day,"
            f" CASE WHEN {_AUTOMATION} THEN NULL ELSE actor END AS login,"
            f" CASE WHEN {_AUTOMATION} THEN NULL ELSE actor_type END AS login_type,"
            f" CASE WHEN {_AUTOMATION} THEN event END AS automation, conclusion,"
            " COUNT(*), COALESCE(SUM(jobs), 0)"
            " FROM runs WHERE created_at >= ? AND created_at < ?"
            f" AND {_in_scope('runs', 'created_at')}{only}"
            " GROUP BY day, login, login_type, automation, conclusion"
            " ORDER BY day, login, login_type, automation, conclusion",
            (*(AUTOMATION_EVENTS * 3), low, high, *chosen),
        )
        return [
            RunDayCount(
                codec.parse_day(day),
                login,
                account_type,
                automation,
                conclusion,
                runs,
                jobs,
            )
            for day, login, account_type, automation, conclusion, runs, jobs in rows
        ]

    def days_missing_jobs(self, from_day: date, to_day: date) -> list[tuple[str, date]]:
        """``(repo, day)`` pairs with a concluded run whose job count is unread."""
        low, high = codec.day_bounds(from_day, to_day)
        rows = self._connection.execute(
            "SELECT DISTINCT repo, substr(created_at, 1, 10) AS day FROM runs"
            " WHERE jobs IS NULL AND conclusion IS NOT NULL"
            " AND created_at >= ? AND created_at < ? ORDER BY repo, day",
            (low, high),
        )
        return [(repo, codec.parse_day(day)) for repo, day in rows]

    def run_job_counts(
        self, from_day: date, to_day: date, *, repo: str | None = None
    ) -> list[tuple[str | None, str | None, str | None, int, int]]:
        """Concluded runs in scope, and those with a job count, per actor.

        Rows are ``(login, type, automation, counted, concluded)``; a run
        of an automation event carries no login, as in `run_day_counts`.
        Job counts are read only once a run concludes (design §6.4), so a
        run still in progress counts in neither.
        """
        low, high = codec.day_bounds(from_day, to_day)
        only, chosen = _only("runs", repo)
        rows = self._connection.execute(
            f"SELECT CASE WHEN {_AUTOMATION} THEN NULL ELSE actor END AS login,"
            f" CASE WHEN {_AUTOMATION} THEN NULL ELSE actor_type END AS login_type,"
            f" CASE WHEN {_AUTOMATION} THEN event END AS automation,"
            " COUNT(jobs), COUNT(*) FROM runs"
            " WHERE conclusion IS NOT NULL AND created_at >= ? AND created_at < ?"
            f" AND {_in_scope('runs', 'created_at')}{only}"
            " GROUP BY login, login_type, automation"
            " ORDER BY login, login_type, automation",
            (*(AUTOMATION_EVENTS * 3), low, high, *chosen),
        )
        return [
            (login, account_type, automation, counted, concluded)
            for login, account_type, automation, counted, concluded in rows
        ]

    def actors(self) -> list[tuple[str, str | None]]:
        """Every distinct ``(login, type)`` the store credits anything to, sorted.

        Authors, mergers, closers, reviewers and the actors of runs of
        no automation event; logins GitHub reported as missing are left out.
        """
        rows = self._connection.execute(
            "SELECT author, author_type FROM items"
            " UNION SELECT merged_by, merged_by_type FROM items"
            " UNION SELECT closed_by, closed_by_type FROM items"
            " UNION SELECT reviewer, reviewer_type FROM reviews"
            f" UNION SELECT actor, actor_type FROM runs WHERE NOT {_AUTOMATION}",
            AUTOMATION_EVENTS,
        )
        pairs = {(login, kind) for login, kind in rows if login is not None}
        return sorted(pairs, key=lambda pair: (pair[0], pair[1] or ""))

    def item_actor_counts(
        self,
        kind: str | None,
        column: str,
        from_day: date,
        to_day: date,
        *,
        actor: str = "author",
        unmerged: bool = False,
        repo: str | None = None,
    ) -> list[ActorCount]:
        """Items per ``actor`` whose ``column`` falls in the days, in scope that day.

        ``kind`` is ``"issue"``, ``"pr"`` or ``None`` for both; ``column``
        is ``created_at``, ``closed_at`` or ``merged_at``; ``actor`` is
        ``author``, ``merged_by`` or ``closed_by``. With ``unmerged`` only
        items never merged count. Rows are sorted by login and type.
        """
        if kind is not None and kind not in _ITEM_KINDS:
            raise ValueError(f"unknown item kind {kind!r}")
        if column not in _ITEM_EVENT_COLUMNS:
            raise ValueError(f"cannot count items by {column!r}")
        if actor not in _ITEM_ACTORS:
            raise ValueError(f"unknown item actor {actor!r}")
        actor_type = _ITEM_ACTORS[actor]
        low, high = codec.day_bounds(from_day, to_day)
        where = [f"{column} >= ?", f"{column} < ?", _in_scope("items", column)]
        params: list[str] = [low, high]
        if kind is not None:
            where.append("kind = ?")
            params.append(kind)
        if unmerged:
            where.append("merged_at IS NULL")
        if repo is not None:
            where.append("repo = ?")
            params.append(repo)
        rows = self._connection.execute(
            f"SELECT {actor}, {actor_type}, COUNT(*) FROM items"
            f" WHERE {' AND '.join(where)}"
            f" GROUP BY {actor}, {actor_type} ORDER BY {actor}, {actor_type}",
            params,
        )
        return [(login, account_type, count) for login, account_type, count in rows]

    def review_actor_counts(
        self, from_day: date, to_day: date, *, repo: str | None = None
    ) -> list[tuple[str | None, str | None, int, int, int]]:
        """Per reviewer: reviews, approvals and changes requested.

        Reviews submitted from ``from_day`` to ``to_day`` on a day their
        repository was in scope; rows are ``(login, type, reviews,
        approved, changes_requested)``, sorted by login.
        """
        low, high = codec.day_bounds(from_day, to_day)
        only, chosen = _only("reviews", repo)
        rows = self._connection.execute(
            "SELECT reviewer, reviewer_type, COUNT(*),"
            " SUM(state = 'APPROVED'), SUM(state = 'CHANGES_REQUESTED')"
            " FROM reviews WHERE submitted_at >= ? AND submitted_at < ?"
            f" AND {_in_scope('reviews', 'submitted_at')}{only}"
            " GROUP BY reviewer, reviewer_type ORDER BY reviewer, reviewer_type",
            (low, high, *chosen),
        )
        return [
            (login, account_type, reviews, approved, changes)
            for login, account_type, reviews, approved, changes in rows
        ]

    def reviewed_pull_requests(
        self, from_day: date, to_day: date, *, repo: str | None = None
    ) -> list[tuple[str | None, str | None, str, int]]:
        """The distinct pull requests each reviewer reviewed, in scope.

        Rows are ``(login, type, repo, number)``, sorted, so the caller
        can count distinct pull requests across the forms of one login.
        """
        low, high = codec.day_bounds(from_day, to_day)
        only, chosen = _only("reviews", repo)
        rows = self._connection.execute(
            "SELECT DISTINCT reviewer, reviewer_type, repo, number FROM reviews"
            " WHERE submitted_at >= ? AND submitted_at < ?"
            f" AND {_in_scope('reviews', 'submitted_at')}{only}"
            " ORDER BY reviewer, reviewer_type, repo, number",
            (low, high, *chosen),
        )
        return [
            (login, account_type, repo, number)
            for login, account_type, repo, number in rows
        ]

    def run_actor_counts(
        self, from_day: date, to_day: date, *, repo: str | None = None
    ) -> list[ActorCount]:
        """Runs per triggering actor in the days, in scope, automation left out."""
        low, high = codec.day_bounds(from_day, to_day)
        only, chosen = _only("runs", repo)
        rows = self._connection.execute(
            "SELECT actor, actor_type, COUNT(*) FROM runs"
            f" WHERE created_at >= ? AND created_at < ? AND NOT {_AUTOMATION}"
            f" AND {_in_scope('runs', 'created_at')}{only}"
            " GROUP BY actor, actor_type ORDER BY actor, actor_type",
            (low, high, *AUTOMATION_EVENTS, *chosen),
        )
        return [(login, account_type, count) for login, account_type, count in rows]

    def actor_day_counts(
        self,
        from_day: date,
        to_day: date,
        *,
        actors: tuple[str, ...] = (),
        repo: str | None = None,
    ) -> list[ActorDayCount]:
        """Every in-scope act per day and actor, for dated membership.

        Items count on the days their author opened and closed them,
        reviews on the day submitted and runs on the day created,
        automation left out. ``actors`` adds the optional acts the
        contributor table shows: ``merged_by`` on the day merged and
        ``closed_by`` on the day closed.
        """
        for actor in actors:
            if actor not in _OPTIONAL_ACTS:
                raise ValueError(f"unknown item actor {actor!r}")
        low, high = codec.day_bounds(from_day, to_day)
        acts: list[tuple[str, str, str, str, tuple[str, ...]]] = [
            ("items", "author", "created_at", "1", ()),
            ("items", "author", "closed_at", "1", ()),
            ("reviews", "reviewer", "submitted_at", "1", ()),
            ("runs", "actor", "created_at", f"NOT {_AUTOMATION}", AUTOMATION_EVENTS),
            *(("items", actor, *_OPTIONAL_ACTS[actor], ()) for actor in actors),
        ]
        parts = [
            f"SELECT substr({column}, 1, 10) AS day, {who} AS login,"
            f" {who}_type AS login_type FROM {table}"
            f" WHERE {column} >= ? AND {column} < ? AND {_in_scope(table, column)}"
            f" AND {extra}{_only(table, repo)[0]}"
            for table, who, column, extra, _ in acts
        ]
        chosen = _only("items", repo)[1]
        params = [value for *_, bound in acts for value in (low, high, *bound, *chosen)]
        rows = self._connection.execute(
            "SELECT day, login, login_type, COUNT(*) FROM ("
            + " UNION ALL ".join(parts)
            + ") GROUP BY day, login, login_type ORDER BY day, login, login_type",
            params,
        )
        return [
            ActorDayCount(codec.parse_day(day), login, account_type, count)
            for day, login, account_type, count in rows
        ]

    def item_repository_counts(
        self, kind: str, column: str, from_day: date, to_day: date
    ) -> list[tuple[str, str | None, str | None, int]]:
        """Items of ``kind`` per repository and author by ``column``, in scope.

        Rows are ``(repo, login, type, count)``, sorted, so the caller can
        leave out ignored logins as the series do.
        """
        if kind not in _ITEM_KINDS:
            raise ValueError(f"unknown item kind {kind!r}")
        if column not in _ITEM_DAY_COLUMNS:
            raise ValueError(f"cannot count items by {column!r}")
        low, high = codec.day_bounds(from_day, to_day)
        rows = self._connection.execute(
            "SELECT repo, author, author_type, COUNT(*) FROM items"
            f" WHERE kind = ? AND {column} >= ? AND {column} < ?"
            f" AND {_in_scope('items', column)}"
            " GROUP BY repo, author, author_type ORDER BY repo, author, author_type",
            (kind, low, high),
        )
        return [
            (repo, login, account_type, count)
            for repo, login, account_type, count in rows
        ]

    def run_repository_counts(
        self, from_day: date, to_day: date
    ) -> list[tuple[str, str | None, str | None, str | None, int, int]]:
        """Runs and summed jobs per repository and actor, in scope.

        Rows are ``(repo, login, type, automation, runs, jobs)``; a run
        of an automation event carries no login, as in `run_day_counts`.
        """
        low, high = codec.day_bounds(from_day, to_day)
        rows = self._connection.execute(
            "SELECT repo,"
            f" CASE WHEN {_AUTOMATION} THEN NULL ELSE actor END AS login,"
            f" CASE WHEN {_AUTOMATION} THEN NULL ELSE actor_type END AS login_type,"
            f" CASE WHEN {_AUTOMATION} THEN event END AS automation,"
            " COUNT(*), COALESCE(SUM(jobs), 0)"
            " FROM runs WHERE created_at >= ? AND created_at < ?"
            f" AND {_in_scope('runs', 'created_at')}"
            " GROUP BY repo, login, login_type, automation"
            " ORDER BY repo, login, login_type, automation",
            (*(AUTOMATION_EVENTS * 3), low, high),
        )
        return [
            (repo, login, account_type, automation, runs, jobs)
            for repo, login, account_type, automation, runs, jobs in rows
        ]
