# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 The Linux Foundation
"""Tests for the SQLite store."""

from __future__ import annotations

import sqlite3
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

MEMORY = Path(":memory:")


def _at(day: int, hour: int = 12) -> datetime:
    """A UTC timestamp on ``day`` March 2026."""
    return datetime(2026, 3, day, hour, tzinfo=UTC)


def _day(day: int) -> date:
    """``day`` March 2026."""
    return date(2026, 3, day)


def _item(repo: str = "acme/a", number: int = 1, **extra: Any) -> Any:
    """An issue or pull request record with sensible defaults."""
    from github_statistics.store import Item

    values: dict[str, Any] = {
        "repo": repo,
        "number": number,
        "node_id": f"I_{repo}_{number}",
        "kind": "pr",
        "created_at": _at(1),
        "closed_at": None,
        "merged_at": None,
        "author": "alice",
        "author_type": "User",
        "updated_at": _at(1),
    }
    values.update(extra)
    return Item(**values)


def _run(run_id: int = 1, repo: str = "acme/a", **extra: Any) -> Any:
    """A workflow run record with sensible defaults."""
    from github_statistics.store import Run

    values: dict[str, Any] = {
        "id": run_id,
        "node_id": f"WFR_{run_id}",
        "repo": repo,
        "workflow_path": ".github/workflows/ci.yaml",
        "event": "push",
        "status": "completed",
        "conclusion": "success",
        "created_at": _at(2),
        "actor": "alice",
        "actor_type": "User",
        "attempt": 1,
    }
    values.update(extra)
    return Run(**values)


def _review(review_id: int, repo: str = "acme/a", number: int = 1) -> Any:
    """A pull request review record."""
    from github_statistics.store import Review

    return Review(
        id=review_id,
        node_id=f"PRR_{review_id}",
        repo=repo,
        number=number,
        reviewer="bob",
        reviewer_type="User",
        state="APPROVED",
        submitted_at=_at(3),
    )


def _store() -> Any:
    """An in-memory store."""
    from github_statistics.store import Store

    return Store(MEMORY)


@pytest.mark.parametrize(
    ("owner", "expected"),
    [
        ("acme", "acme"),
        ("../x", "_x"),
        ("a/b\\c", "a_b_c"),
        ("-.-evil", "evil"),
        ("Acme Corp", "acme_corp"),
    ],
)
def test_store_path_sanitises_components(
    tmp_path: Path, owner: str, expected: str
) -> None:
    """Hostile owner names stay inside the cache directory."""
    from github_statistics.store import store_path

    path = store_path(tmp_path, "api.github.com", owner)

    assert path == tmp_path / "api.github.com" / expected / "stats.sqlite"
    assert path.resolve().is_relative_to(tmp_path.resolve())


@pytest.mark.parametrize("hostile", ["..", "...", "-", ""])
def test_store_path_rejects_names_that_sanitise_to_nothing(
    tmp_path: Path, hostile: str
) -> None:
    """A component with no safe characters left is an error."""
    from github_statistics.store import store_path

    with pytest.raises(ValueError):
        store_path(tmp_path, hostile, "acme")
    with pytest.raises(ValueError):
        store_path(tmp_path, "api.github.com", hostile)


def test_repository_dir_keeps_distinct_names_apart(tmp_path: Path) -> None:
    """Leading punctuation and odd characters never merge two repositories."""
    from github_statistics.store import repository_dir

    names = [".github", "github", "-github", "Git~Hub", "..", "a b", "a_20b"]
    dirs = [repository_dir(tmp_path, f"acme/{name}") for name in names]

    assert len(set(dirs)) == len(names)
    assert dirs[0] == tmp_path / "repos" / "~2egithub"
    assert dirs[1] == tmp_path / "repos" / "github"
    assert repository_dir(tmp_path, "acme/GitHub") == dirs[1]
    for path in dirs:
        assert path.parent == tmp_path / "repos"
        assert not path.name.startswith((".", "-"))


@pytest.mark.xfail(strict=True, reason="a lone surrogate has no UTF-8 bytes")
def test_repository_component_escapes_a_lone_surrogate() -> None:
    """A lone surrogate becomes ``~xx`` escapes like any other unsafe character.

    JSON can carry one as ``\\ud800``. Found by ``fuzz/fuzz_paths.py``.
    """
    from github_statistics.store.paths import repository_component

    assert repository_component("a\ud800") == "a~ed~a0~80"
    assert repository_component("\udcff") == "~ed~b3~bf"


def test_item_round_trip_and_enrichment() -> None:
    """Items survive a round trip and enrichment marks them read."""
    from github_statistics.store import Enrichment

    item = _item(closed_at=_at(4), merged_at=_at(4))
    with _store() as store:
        store.upsert_items([item, _item(number=2, kind="issue")])
        assert [i.number for i in store.items_needing_enrichment("acme/a", 10)] == [
            1,
            2,
        ]

        store.mark_enriched(
            [
                Enrichment(
                    repo="acme/a",
                    number=1,
                    merged_by="carol",
                    merged_by_type="User",
                    closed_by="carol",
                    closed_by_type="User",
                    read_at=_at(5),
                )
            ]
        )

        [stored] = store.items_between(_day(4), _day(4))
        assert stored.merged_by == "carol"
        assert stored.reviews_read_at == _at(5)
        assert stored.created_at == item.created_at
        assert [i.number for i in store.items_needing_enrichment("acme/a", 10)] == [2]

        store.upsert_items(
            [_item(closed_at=_at(4), merged_at=_at(4), updated_at=_at(6))]
        )
        [again, _] = store.items_needing_enrichment("acme/a", 10)
        assert again.number == 1
        assert again.merged_by == "carol"


def test_items_between_filters_by_day_and_repository() -> None:
    """Day ranges are inclusive and the repository filter chunks."""
    with _store() as store:
        store.upsert_items(
            [
                _item(number=1, created_at=_at(1, 0)),
                _item(number=2, created_at=_at(2, 23)),
                _item(number=3, created_at=_at(3, 0)),
                _item(repo="acme/b", number=1, created_at=_at(2)),
            ]
        )

        assert sorted(
            (i.repo, i.number) for i in store.items_between(_day(1), _day(2))
        ) == [("acme/a", 1), ("acme/a", 2), ("acme/b", 1)]
        repos = ["acme/a", *(f"acme/x{n}" for n in range(1200))]
        assert sorted(
            i.number for i in store.items_between(_day(1), _day(2), repos=repos)
        ) == [1, 2]


def test_replace_reviews_replaces_one_pull_requests_set() -> None:
    """A re-read replaces that pull request's reviews and no other's."""
    with _store() as store:
        store.replace_reviews("acme/a", 1, [_review(1), _review(2)])
        store.replace_reviews("acme/a", 2, [_review(3, number=2)])
        store.replace_reviews("acme/a", 1, [_review(2)])

        assert store.reviews_for("acme/a", 1) == [_review(2)]
        assert store.reviews_for("acme/a", 2) == [_review(3, number=2)]
        assert [r.id for r in store.reviews_between(_day(3), _day(3))] == [2, 3]


def test_store_enrichments_writes_reviews_and_marks_in_one_transaction() -> None:
    """Reviews and read markers commit together, or neither does."""
    from github_statistics.store import Enrichment

    def enrichments(fail: bool = False) -> Any:
        if fail:
            raise RuntimeError("interrupted")
        yield Enrichment("acme/a", 1, None, None, None, None, _at(5))

    with _store() as store:
        store.upsert_items([_item(), _item(number=2)])
        store.replace_reviews("acme/a", 2, [_review(3, number=2)])
        with pytest.raises(RuntimeError):
            store.store_enrichments(
                enrichments(fail=True), {("acme/a", 1): [_review(1)]}
            )
        assert store.reviews_for("acme/a", 1) == []

        store.store_enrichments(enrichments(), {("acme/a", 1): [_review(1)]})

        assert store.reviews_for("acme/a", 1) == [_review(1)]
        assert store.reviews_for("acme/a", 2) == [_review(3, number=2)]
        assert [i.number for i in store.items_needing_enrichment("acme/a", 10)] == [2]


def test_run_round_trip_and_job_counts() -> None:
    """Runs round trip; job counts attach and pending runs are listed."""
    pending = _run(2, status="in_progress", conclusion=None)
    with _store() as store:
        store.upsert_runs([_run(1), pending])
        assert [r.id for r in store.runs_needing_jobs(10)] == [1, 2]
        assert store.pending_runs("acme/a") == [pending]

        store.set_job_counts({1: 7})

        assert store.runs_between(_day(2), _day(2))[0] == _run(1, jobs=7)
        assert [r.id for r in store.runs_needing_jobs(10)] == [2]


@pytest.mark.parametrize(
    ("change", "kept"),
    [
        ({}, True),
        ({"event": "schedule"}, True),
        ({"status": "in_progress"}, False),
        ({"conclusion": "failure"}, False),
        ({"attempt": 2}, False),
    ],
)
def test_upsert_runs_resets_jobs_on_a_state_change(
    change: dict[str, Any], kept: bool
) -> None:
    """A status, conclusion or attempt change clears the job count."""
    with _store() as store:
        store.upsert_runs([_run(1)])
        store.set_job_counts({1: 7})

        store.upsert_runs([_run(1, **change)])

        [run] = store.runs_between(_day(2), _day(2))
        assert run.jobs == (7 if kept else None)


@pytest.mark.parametrize(
    ("change", "kept"),
    [({}, True), ({"attempt": 2}, False), ({"conclusion": "failure"}, False)],
)
def test_upsert_runs_uncovers_the_day_of_a_cleared_job_count(
    change: dict[str, Any], kept: bool
) -> None:
    """A run whose job count is cleared takes its day out of jobs coverage."""
    with _store() as store:
        store.upsert_runs([_run(1), _run(2, repo="acme/b")])
        store.set_job_counts({1: 7, 2: 7})
        for repo in ("acme/a", "acme/b"):
            store.add_coverage(repo, "jobs", _day(1), _day(3))
        store.add_coverage("acme/a", "runs", _day(1), _day(3))

        store.upsert_runs([_run(1, **change)])

        expected = [(1, 3)] if kept else [(1, 1), (3, 3)]
        assert [
            (r.from_day.day, r.to_day.day) for r in store.coverage("acme/a", "jobs")
        ] == expected
        assert store.covered("acme/a", "jobs", _day(2)) is kept
        assert store.coverage("acme/b", "jobs") == store.coverage("acme/a", "runs")
        assert len(store.coverage("acme/b", "jobs")) == 1

        store.upsert_runs([_run(3, created_at=_at(1))])

        assert not store.covered("acme/a", "jobs", _day(1))


def test_replace_members_keeps_first_seen() -> None:
    """Logins already present keep ``first_seen``; gone ones are deleted."""
    from github_statistics.store import Member

    with _store() as store:
        store.replace_members("acme", ["alice", "bob"], _day(1))
        store.replace_members("other", ["zed"], _day(1))
        store.replace_members("acme", ["bob", "carol"], _day(5))

        assert store.members("acme") == [
            Member("acme", "bob", _day(1), _day(5)),
            Member("acme", "carol", _day(5), _day(5)),
        ]
        assert store.members("other") == [Member("other", "zed", _day(1), _day(1))]


def test_sync_state_round_trip() -> None:
    """Sync state reads back as written, and a second write replaces it."""
    from github_statistics.store import SyncState

    first = SyncState("acme/a", "runs", watermark=_at(1), etag='W/"1"')
    second = SyncState(
        "acme/a",
        "runs",
        watermark=_at(2),
        etag=None,
        oldest=_at(1),
        last_sync_at=_at(3),
        swept_to=_at(3),
    )
    with _store() as store:
        assert store.sync_state("acme/a", "runs") is None
        store.set_sync_state(first)
        assert store.sync_state("acme/a", "runs") == first
        store.set_sync_state(second)
        assert store.sync_state("acme/a", "runs") == second


def test_store_item_page_writes_items_and_watermark_together() -> None:
    """A page and its watermark commit together, or neither does."""
    from github_statistics.store import SyncState

    with _store() as store:
        state = SyncState("acme/a", "items", watermark=_at(2))
        store.store_item_page([_item(number=1)], state)
        assert store.counts()["items"] == 1
        assert store.sync_state("acme/a", "items") == state

        naive = SyncState("acme/a", "items", watermark=datetime(2026, 3, 3))
        with pytest.raises(ValueError):
            store.store_item_page([_item(number=2)], naive)

        assert store.counts()["items"] == 1
        assert store.sync_state("acme/a", "items") == state


def test_store_run_page_writes_runs_and_state_together() -> None:
    """Runs and their sync state commit together, or neither does."""
    from github_statistics.store import SyncState

    with _store() as store:
        state = SyncState("acme/a", "runs", watermark=_at(2), etag='W/"1"')
        store.store_run_page([_run(1)], state)
        assert store.counts()["runs"] == 1
        assert store.sync_state("acme/a", "runs") == state

        naive = SyncState("acme/a", "runs", watermark=datetime(2026, 3, 3))
        with pytest.raises(ValueError):
            store.store_run_page([_run(2)], naive)

        assert store.counts()["runs"] == 1
        assert store.sync_state("acme/a", "runs") == state


def test_earliest_run_day_is_per_owner() -> None:
    """The oldest run day of an owner's repositories, owner compared without case."""
    with _store() as store:
        assert store.earliest_run_day("acme") is None
        store.upsert_runs(
            [
                _run(1, created_at=_at(5)),
                _run(2, repo="Acme/b", created_at=_at(3, hour=23)),
                _run(3, repo="acme_x/c", created_at=_at(1)),
                _run(4, repo="other/d", created_at=_at(1)),
            ]
        )

        assert store.earliest_run_day("acme") == _day(3)
        assert store.earliest_run_day("ACME") == _day(3)
        assert store.earliest_run_day("acme_x") == _day(1)
        assert store.earliest_run_day("nobody") is None


def test_store_item_page_clears_a_read_marker_in_the_listed_second() -> None:
    """A listed update in the second of the last read leaves the item to re-read."""
    from github_statistics.store import SyncState

    with _store() as store:
        store.upsert_items(
            [
                _item(number=1, updated_at=_at(1), reviews_read_at=_at(2)),
                _item(number=2, updated_at=_at(1), reviews_read_at=_at(2)),
            ]
        )
        store.store_item_page(
            [_item(number=1, updated_at=_at(2)), _item(number=2, updated_at=_at(1))],
            SyncState("acme/a", "items", watermark=_at(2)),
        )

        needing = store.items_needing_enrichment("acme/a", 10)
        assert [(i.number, i.reviews_read_at) for i in needing] == [(1, None)]


@pytest.mark.parametrize(
    ("ranges", "expected"),
    [
        ([(1, 3), (4, 6)], [(1, 6)]),
        ([(1, 4), (3, 6)], [(1, 6)]),
        ([(1, 6), (2, 3)], [(1, 6)]),
        ([(2, 3), (1, 6)], [(1, 6)]),
        ([(1, 2), (5, 6)], [(1, 2), (5, 6)]),
        ([(1, 2), (5, 6), (3, 4)], [(1, 6)]),
    ],
    ids=["adjacent", "overlapping", "contained", "containing", "disjoint", "bridge"],
)
def test_add_coverage_merges_ranges(
    ranges: list[tuple[int, int]], expected: list[tuple[int, int]]
) -> None:
    """Adjacent and overlapping ranges merge; disjoint ones stay apart."""
    from github_statistics.store import DayRange

    with _store() as store:
        for start, end in ranges:
            store.add_coverage("acme/a", "issues", _day(start), _day(end))

        assert store.coverage("acme/a", "issues") == [
            DayRange(_day(start), _day(end)) for start, end in expected
        ]
        assert store.coverage("acme/a", "runs") == []
        days = {d for start, end in expected for d in range(start, end + 1)}
        for day in range(1, 8):
            assert store.covered("acme/a", "issues", _day(day)) is (day in days)


def test_add_coverage_rejects_a_reversed_range() -> None:
    """A range that ends before it starts is an error."""
    with _store() as store, pytest.raises(ValueError):
        store.add_coverage("acme/a", "issues", _day(3), _day(1))


def test_scope_intervals() -> None:
    """A repository is in scope from the day it enters until the day it leaves."""
    with _store() as store:
        store.enter_scope("acme/a", _day(1))
        store.enter_scope("acme/b", _day(3))
        store.enter_scope("acme/a", _day(2))
        store.leave_scope("acme/a", _day(5))
        store.enter_scope("acme/a", _day(8))

        assert store.in_scope(_day(1)) == ["acme/a"]
        assert store.in_scope(_day(3)) == ["acme/a", "acme/b"]
        assert store.in_scope(_day(5)) == ["acme/b"]
        assert store.in_scope(_day(8)) == ["acme/a", "acme/b"]

        store.leave_scope("acme/b", _day(9))
        store.enter_scope("acme/b", _day(9))
        assert store.in_scope(_day(9)) == ["acme/a", "acme/b"]


def test_trim_scope_moves_the_last_closed_end_earlier_only() -> None:
    """A trim ends the last closed interval earlier, never later or before it starts."""
    with _store() as store:
        store.enter_scope("acme/a", _day(1))
        store.leave_scope("acme/a", _day(3))
        store.enter_scope("acme/a", _day(5))
        store.leave_scope("acme/a", _day(9))
        store.enter_scope("acme/b", _day(1))

        store.trim_scope("acme/a", _day(10))
        store.trim_scope("acme/a", _day(7))
        store.trim_scope("acme/b", _day(2))
        assert store.scope_intervals("acme/a") == [
            (_day(1), _day(3)),
            (_day(5), _day(7)),
        ]
        assert store.scope_intervals("acme/b") == [(_day(1), None)]

        store.trim_scope("acme/a", _day(4))
        assert store.scope_intervals("acme/a") == [
            (_day(1), _day(3)),
            (_day(5), _day(5)),
        ]


def test_write_rolls_back_on_an_exception() -> None:
    """An exception inside a write leaves the previous state."""
    with _store() as store:
        store.upsert_items([_item(number=1)])
        broken = _item(number=2, created_at="not a datetime")

        with pytest.raises(TypeError):
            store.upsert_items([_item(number=3), broken])

        assert store.counts()["items"] == 1


@pytest.mark.parametrize("version", [99, 0])
def test_schema_version_mismatch_drops_every_table(
    tmp_path: Path, version: int
) -> None:
    """A store stamped with a version with no migration path is recreated."""
    from github_statistics.store import SCHEMA_VERSION, Store

    path = tmp_path / "stats.sqlite"
    with Store(path) as store:
        store.upsert_items([_item()])
    connection = sqlite3.connect(path)
    connection.execute("CREATE TABLE stray(x)")
    connection.execute("CREATE TABLE sqlitecache(x)")
    connection.execute(f"PRAGMA user_version = {version}")
    connection.commit()
    connection.close()

    with Store(path) as store:
        assert store.schema_version() == SCHEMA_VERSION
        assert set(store.counts().values()) == {0}

    connection = sqlite3.connect(path)
    tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master")}
    connection.close()
    assert "stray" not in tables
    assert "sqlitecache" not in tables


def test_store_keeps_rows_across_reopen(tmp_path: Path) -> None:
    """A matching schema version keeps the stored rows."""
    from github_statistics.store import Store

    path = tmp_path / "deep" / "stats.sqlite"
    with Store(path) as store:
        store.upsert_items([_item()])
    with Store(path) as store:
        assert store.counts()["items"] == 1


def test_failed_commit_rolls_back(tmp_path: Path) -> None:
    """A write whose COMMIT fails leaves no transaction for later writes to join."""
    from github_statistics.store import Store

    path = tmp_path / "stats.sqlite"
    with Store(path) as store:
        store.connection.execute("PRAGMA busy_timeout = 0")
        reader = sqlite3.connect(path, isolation_level=None)
        reader.execute("BEGIN")
        reader.execute("SELECT COUNT(*) FROM items").fetchone()

        with pytest.raises(sqlite3.OperationalError):
            store.upsert_items([_item(number=1)])

        assert not store.connection.in_transaction
        reader.execute("ROLLBACK")
        store.upsert_items([_item(number=2)])
        numbers = [row[0] for row in reader.execute("SELECT number FROM items")]
        reader.close()
    assert numbers == [2]


def test_schema_rebuild_rechecks_the_version_under_the_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A store rebuilt by another process after the first check keeps its rows."""
    from github_statistics.store import SCHEMA_VERSION, Store

    path = tmp_path / "stats.sqlite"
    with Store(path) as store:
        store.upsert_items([_item()])
    real = Store.schema_version
    calls = iter([SCHEMA_VERSION + 1])

    def racing(self: Any) -> int:
        """Report a stale version once, as seen before another process rebuilt."""
        return next(calls, None) or real(self)

    monkeypatch.setattr(Store, "schema_version", racing)
    with Store(path) as store:
        assert store.counts()["items"] == 1


def test_runs_needing_jobs_uses_its_partial_index() -> None:
    """Batch selection of unenriched runs reads the partial index."""
    with _store() as store:
        plan = " ".join(
            str(row[-1])
            for row in store.connection.execute(
                "EXPLAIN QUERY PLAN SELECT * FROM runs WHERE jobs IS NULL"
                " ORDER BY created_at, id LIMIT 50"
            )
        )
    assert "runs_needing_jobs" in plan
    assert "TEMP B-TREE" not in plan


def _fill(store: Any, repo: str, key: int) -> None:
    """Write at least one row for ``repo`` into every per-repository table."""
    from github_statistics.store import SyncState

    store.upsert_items([_item(repo=repo)])
    store.replace_reviews(repo, 1, [_review(key, repo=repo)])
    store.upsert_runs([_run(key, repo=repo)])
    store.set_sync_state(SyncState(repo, "issues", watermark=_at(1)))
    store.add_coverage(repo, "issues", _day(1), _day(2))
    store.enter_scope(repo, _day(1))


def test_purge_repository_leaves_nothing_behind() -> None:
    """Every row for the repository goes; other repositories stay."""
    from github_statistics.store import TABLES

    with _store() as store:
        _fill(store, "acme/private", 1)
        _fill(store, "acme/public", 2)
        store.replace_members("acme", ["alice"], _day(1))
        before = store.counts()

        store.purge_repository("acme/private")

        connection = store.connection
        for table in TABLES:
            columns = [
                row[1] for row in connection.execute(f"PRAGMA table_info({table})")
            ]
            if "repo" not in columns:
                continue
            leftover = connection.execute(
                f"SELECT COUNT(*) FROM {table} WHERE repo = ?", ("acme/private",)
            ).fetchone()[0]
            assert leftover == 0, table
            kept = connection.execute(
                f"SELECT COUNT(*) FROM {table} WHERE repo = ?", ("acme/public",)
            ).fetchone()[0]
            assert kept >= 1, table
        assert store.counts()["members"] == before["members"]


def test_a_version_1_store_migrates_keeping_every_row(tmp_path: Path) -> None:
    """A version-1 store gains the unfinished mark in place, rows kept.

    Its item sync states start unfinished, as it cannot say whether
    their last sync drained; other metrics' states do not. A repository
    with items but no item sync state, as a refresh stopped before its
    first page leaves, gains one. Each reads again from a second before
    its earliest stored update, even after a restart for a later window
    saved its own start before its first page.
    """
    from github_statistics.store import SCHEMA_VERSION, Store, SyncState

    path = tmp_path / "stats.sqlite"
    with Store(path) as store:
        _fill(store, "acme/a", 1)
        _fill(store, "acme/b", 2)
        store.set_sync_state(
            SyncState("acme/a", "items", watermark=_at(6), oldest=_at(5))
        )
        store.replace_members("acme", ["alice"], _day(1))
        before = store.counts()
    connection = sqlite3.connect(path)
    connection.execute("ALTER TABLE sync_state DROP COLUMN cursor")
    connection.execute("ALTER TABLE sync_state DROP COLUMN unfinished")
    connection.execute("PRAGMA user_version = 1")
    connection.commit()
    connection.close()

    with Store(path) as store:
        assert (store.schema_version(), SCHEMA_VERSION) == (5, 5)
        assert 0 not in before.values()
        assert store.counts() == {**before, "sync_state": before["sync_state"] + 1}
        state = store.sync_state("acme/a", "issues")
        assert state is not None and state.unfinished is False
        earliest = _at(1) - timedelta(seconds=1)
        for repo in ("acme/a", "acme/b"):
            state = store.sync_state(repo, "items")
            assert state == SyncState(repo, "items", oldest=earliest, unfinished=True)
        assert store.unfinished("items", _day(1), _day(2)) == ["acme/a", "acme/b"]


def test_a_version_2_store_gains_the_cursor_keeping_every_row(
    tmp_path: Path,
) -> None:
    """A version-2 store migrates in place, rows and unfinished marks kept."""
    from github_statistics.store import SCHEMA_VERSION, Store, SyncState

    path = tmp_path / "stats.sqlite"
    with Store(path) as store:
        _fill(store, "acme/a", 1)
        marked = SyncState("acme/a", "items", watermark=_at(6), unfinished=True)
        store.set_sync_state(marked)
        store.replace_members("acme", ["alice"], _day(1))
        before = store.counts()
    connection = sqlite3.connect(path)
    connection.execute("ALTER TABLE sync_state DROP COLUMN cursor")
    connection.execute("PRAGMA user_version = 2")
    connection.commit()
    connection.close()

    with Store(path) as store:
        assert (store.schema_version(), SCHEMA_VERSION) == (5, 5)
        assert 0 not in before.values()
        assert store.counts() == before
        assert store.sync_state("acme/a", "items") == marked


def test_a_version_3_store_gains_an_empty_run_log(tmp_path: Path) -> None:
    """A version-3 store gains the run log in place, every row kept."""
    from github_statistics.store import SCHEMA_VERSION, Store

    path = tmp_path / "stats.sqlite"
    with Store(path) as store:
        _fill(store, "acme/a", 1)
        before = store.counts()
    connection = sqlite3.connect(path)
    connection.execute("DROP TABLE run_log")
    connection.execute("PRAGMA user_version = 3")
    connection.commit()
    connection.close()

    with Store(path) as store:
        assert (store.schema_version(), SCHEMA_VERSION) == (5, 5)
        assert store.counts() == before
        assert store.run_log() == []


def test_a_version_4_store_keeps_its_members_and_learns_its_reads(
    tmp_path: Path,
) -> None:
    """A version-4 store keeps every member row; each organisation's reads follow."""
    from github_statistics.store import SCHEMA_VERSION, Member, Store

    path = tmp_path / "stats.sqlite"
    with Store(path) as store:
        _fill(store, "acme/a", 1)
        before = store.counts()
    connection = sqlite3.connect(path)
    connection.execute("DROP TABLE members")
    connection.execute("DROP TABLE member_reads")
    connection.execute(
        "CREATE TABLE members (org TEXT NOT NULL, login TEXT NOT NULL,"
        " first_seen TEXT NOT NULL, last_seen TEXT NOT NULL,"
        " PRIMARY KEY (org, login))"
    )
    connection.executemany(
        "INSERT INTO members VALUES ('acme', ?, ?, '2026-03-05')",
        [("alice", "2026-03-01"), ("bob", "2026-03-04")],
    )
    connection.execute("PRAGMA user_version = 4")
    connection.commit()
    connection.close()

    with Store(path) as opened:
        migrated: Any = opened
        assert migrated.schema_version() == SCHEMA_VERSION == 5
        assert migrated.counts() == {**before, "members": 2, "member_reads": 1}
        assert migrated.members("acme") == [
            Member("acme", "alice", _day(1), _day(5)),
            Member("acme", "bob", _day(4), _day(5)),
        ]
        assert migrated.member_spells(["acme"]) == [
            ("alice", None, None),
            ("bob", _day(4), None),
        ]


def test_replace_members_keeps_each_spell() -> None:
    """A login that leaves keeps its spell; one that returns opens another."""
    with _store() as store:
        store.replace_members("acme", ["alice", "bob"], _day(1))
        store.replace_members("acme", ["bob"], _day(3))
        store.replace_members("acme", ["alice", "bob"], _day(5))
        store.replace_members("acme", ["alice"], _day(5))

        assert store.member_logins(["acme"]) == ["alice"]
        assert store.member_spells(["acme"]) == [
            ("alice", None, _day(1)),
            ("alice", _day(5), None),
            ("bob", None, _day(4)),
        ]


def test_replace_members_opens_only_the_first_reads_spells() -> None:
    """A same-day reread neither backdates a joiner nor drops a first-read spell."""
    with _store() as store:
        store.replace_members("acme", [], _day(2))
        store.replace_members("acme", ["alice"], _day(2))
        store.replace_members("other", ["carol", "dave"], _day(2))
        store.replace_members("other", ["dave"], _day(2))

        assert store.member_spells(["acme"]) == [("alice", _day(2), None)]
        assert store.member_spells(["other"]) == [
            ("carol", None, _day(1)),
            ("dave", None, None),
        ]


def test_replace_members_matches_logins_whatever_their_case() -> None:
    """A login listed under a new spelling extends its spell."""
    with _store() as store:
        store.replace_members("acme", ["Alice"], _day(1))
        store.replace_members("acme", ["bob"], _day(3))
        store.replace_members("acme", ["bob", "Alice"], _day(5))
        store.replace_members("acme", ["alice", "BOB"], _day(7))

        assert store.member_logins(["acme"]) == ["BOB", "alice"]
        assert store.member_spells(["acme"]) == [
            ("Alice", None, _day(1)),
            ("BOB", _day(3), None),
            ("alice", _day(5), None),
        ]


def test_run_log_keeps_the_newest_runs() -> None:
    """The run log reads newest first and keeps only the newest ``keep`` runs."""
    from github_statistics.store import RunLogEntry

    with _store() as store:
        for day in (1, 2, 3):
            entry = RunLogEntry(_at(day), ("acme/a",), ("acme/b",), (_day(day),))
            store.log_run(entry, keep=2)

        assert store.run_log() == [
            RunLogEntry(_at(3), ("acme/a",), ("acme/b",), (_day(3),)),
            RunLogEntry(_at(2), ("acme/a",), ("acme/b",), (_day(2),)),
        ]


def test_purge_repository_drops_it_from_the_run_log() -> None:
    """A purged repository is named in no logged run; the runs stay."""
    from github_statistics.store import RunLogEntry

    with _store() as store:
        store.log_run(
            RunLogEntry(_at(1), ("acme/a", "acme/b"), ("acme/a",), (_day(1),)), keep=14
        )

        store.purge_repository("acme/a")

        assert store.run_log() == [RunLogEntry(_at(1), ("acme/b",), (), (_day(1),))]


def test_purge_repository_drops_every_spelling_from_the_run_log() -> None:
    """Names compare without case, so a purge drops each spelling the log holds."""
    from github_statistics.store import RunLogEntry

    with _store() as store:
        store.log_run(RunLogEntry(_at(1), ("Acme/A", "acme/b"), ("ACME/a",)), keep=14)
        assert store.logged_repositories() == ["ACME/a", "Acme/A", "acme/b"]

        store.purge_repository("acme/a")

        assert store.run_log() == [RunLogEntry(_at(1), ("acme/b",))]
        assert store.logged_repositories() == ["acme/b"]


def test_purge_repository_drops_a_stored_cursor() -> None:
    """The cursor lives in the sync state row, which a purge deletes."""
    from github_statistics.store import SyncState

    with _store() as store:
        store.set_sync_state(SyncState("acme/a", "items", cursor="c", unfinished=True))
        assert store.sync_state("acme/a", "items").cursor == "c"

        store.purge_repository("acme/a")

        assert store.sync_state("acme/a", "items") is None


def test_unfinished_names_marked_repositories_in_scope(tmp_path: Path) -> None:
    """A new store holds the mark; only repositories in scope count."""
    from github_statistics.store import Store, SyncState

    with Store(tmp_path / "stats.sqlite") as store:
        assert store.schema_version() == 5
        for repo in ("acme/a", "acme/b", "acme/c"):
            store.enter_scope(repo, _day(3))
            store.set_sync_state(SyncState(repo, "items", unfinished=repo != "acme/c"))
        store.leave_scope("acme/b", _day(5))
        store.enter_scope("acme/d", _day(3))
        store.leave_scope("acme/d", _day(3))
        store.set_sync_state(SyncState("acme/d", "items", unfinished=True))

        state = store.sync_state("acme/a", "items")
        assert state is not None and state.unfinished is True
        assert store.unfinished("items", _day(1), _day(2)) == []
        assert store.unfinished("items", _day(1), _day(4)) == ["acme/a", "acme/b"]
        assert store.unfinished("items", _day(5), _day(6)) == ["acme/a"]
        assert store.unfinished("runs", _day(1), _day(6)) == []


def test_prune_drops_rows_before_the_day() -> None:
    """Pruning removes finished history before the day and keeps the rest."""
    with _store() as store:
        store.upsert_items(
            [
                _item(number=1, created_at=_at(1), closed_at=_at(2)),
                _item(number=2, created_at=_at(1)),
                _item(number=3, created_at=_at(1), closed_at=_at(6)),
            ]
        )
        store.upsert_runs([_run(1, created_at=_at(1)), _run(2, created_at=_at(6))])
        store.add_coverage("acme/a", "issues", _day(1), _day(6))
        store.add_coverage("acme/a", "runs", _day(1), _day(2))

        store.prune(_day(5))

        assert sorted(i.number for i in store.items_between(_day(1), _day(9))) == [
            2,
            3,
        ]
        assert [r.id for r in store.runs_between(_day(1), _day(9))] == [2]
        assert [(r.from_day, r.to_day) for r in store.coverage("acme/a", "issues")] == [
            (_day(5), _day(6))
        ]
        assert store.coverage("acme/a", "runs") == []


def test_prune_keeps_items_updated_on_or_after_the_day() -> None:
    """An item finished before the day but updated since stays for enrichment."""
    with _store() as store:
        store.upsert_items(
            [
                _item(number=1, created_at=_at(1), closed_at=_at(2), updated_at=_at(6)),
                _item(number=2, created_at=_at(1), closed_at=_at(2), updated_at=_at(5)),
                _item(number=3, created_at=_at(1), closed_at=_at(2), updated_at=_at(3)),
            ]
        )

        deleted = store.prune(_day(5))

        assert deleted["items"] == 1
        assert sorted(i.number for i in store.items_between(_day(1), _day(9))) == [
            1,
            2,
        ]


def test_nested_write_failure_rolls_back_only_that_write() -> None:
    """A failed write inside an outer transaction leaves none of its rows."""
    from github_statistics.store import Store

    with Store(MEMORY) as store:
        with store._transaction():
            store.upsert_items([_item(number=1)])
            with pytest.raises(sqlite3.IntegrityError):
                store.upsert_items([_item(number=2), _item(number=3, kind="bogus")])
            assert store.connection.in_transaction
        numbers = [
            row[0] for row in store.connection.execute("SELECT number FROM items")
        ]
    assert numbers == [1]
