# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 The Linux Foundation
"""Tests for the budgeted sync that orders the collectors (design §6.5)."""

from __future__ import annotations

import asyncio
import importlib
import logging
from collections.abc import Iterable
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx

API = "https://api.github.com"
NOW = datetime(2026, 3, 10, 6, tzinfo=UTC)
WINDOW = date(2026, 3, 7)
YESTERDAY = date(2026, 3, 9)


def _run() -> Any:
    """The orchestration module, loaded when a test runs."""
    return importlib.import_module("github_statistics.collect.run")


async def _instant(_seconds: float) -> None:
    """A sleep that returns at once."""


def _store() -> Any:
    """An in-memory store."""
    from github_statistics.store import Store

    return Store(Path(":memory:"))


def _config(**metrics: bool) -> Any:
    """A three-day window over target ``acme``, with ``metrics`` overridden."""
    from github_statistics.config import Config, Target
    from github_statistics.config.models import Metrics, Window

    return Config(
        targets=(Target("acme"),), window=Window(days=3), metrics=Metrics(**metrics)
    )


def _scope(*names: str, owner_type: str = "Organization") -> Any:
    """A resolved scope of ``acme`` holding ``names``."""
    from github_statistics.scope import Repository, ResolvedScope

    repositories = tuple(
        Repository(name, "2020-01-01T00:00:00Z", False, False, False, "main")
        for name in names
    )
    return ResolvedScope("acme", owner_type, repositories, ())


class _Fakes:
    """Stub collectors recording each call, in order, in ``calls``."""

    def __init__(
        self, monkeypatch: pytest.MonkeyPatch, scope: Any, **unreadable: Any
    ) -> None:
        self.calls: list[tuple[str, ...]] = []
        self.scope = scope
        self.unreadable = unreadable
        self.spend = 0
        self.recent_spend = 0
        self.stop: str | None = None
        self.backfilled = 1
        self.cleared: set[str] = set()
        self.outage: str | None = None
        self.window_starts: list[Any] = []
        run = _run()
        fakes = self

        class RunSync:
            def __init__(self, transport: Any, _s: Any, key: str, **_kw: Any) -> None:
                self.transport = transport
                self.key = key
                self.runs = 0

            async def guarded(self, phase: Any) -> bool:
                await phase()
                return fakes.stop != "runs"

            async def recent(self) -> None:
                fakes.calls.append(("runs.recent", self.key))
                for _ in range(fakes.recent_spend):
                    self.transport.budget.try_spend_rest()

            async def backfill(self) -> None:
                fakes.calls.append(("runs.backfill", self.key))
                self.runs += fakes.backfilled

            def result(self) -> Any:
                from github_statistics.collect import RunSyncResult

                status = fakes.unreadable.get("runs")
                stalled = fakes.unreadable.get("stalled") == self.key
                return RunSyncResult(
                    self.key, self.runs, 0, True, False, status, stalled
                )

        monkeypatch.setattr(run, "_RunSync", RunSync)
        for name in (
            "resolve_scope",
            "sync_members",
            "sync_all_items",
            "enrich_items",
            "enrich_jobs",
            "sweep_runs",
        ):
            monkeypatch.setattr(run, name, getattr(self, name))

    async def resolve_scope(self, transport: Any, _target: Any, **_kw: Any) -> Any:
        self.calls.append(("scope",))
        self.known = list(_kw.get("known", ()))
        return self.scope

    async def sync_members(self, _t: Any, _s: Any, orgs: Iterable[str], **_kw: Any):
        self.calls.append(("members", *orgs))
        if self.stop == "members":
            from github_statistics.client import BudgetExhaustedError

            raise BudgetExhaustedError("the core rate limit is spent")
        return {}

    async def sync_all_items(self, transport: Any, _s: Any, scope: Any, **_kw: Any):
        from github_statistics.collect import ItemSyncResult

        keys = tuple(f"acme/{repository.name}" for repository in scope.repositories)
        self.window_starts.append(_kw["window_start"])
        self.calls.append(("items.start", *keys))
        await asyncio.sleep(0)
        for _ in range(self.spend):
            transport.budget.try_spend_rest()
        self.calls.append(("items.end", *keys))
        status = self.unreadable.get("items")
        drained = self.stop != "items"
        return {key: ItemSyncResult(key, 0, 0, drained, status) for key in keys}

    async def enrich_items(self, _t: Any, _s: Any, repos: Iterable[str]) -> Any:
        self.calls.append(("enrich_items", *repos))

    async def enrich_jobs(self, _t: Any, _s: Any, repos: Iterable[str]) -> Any:
        self.calls.append(("enrich_jobs", *repos))

    async def sweep_runs(self, _t: Any, store: Any, owner: str, repo: str, **_kw: Any):
        """Clear a re-run's job count in ``cleared``; fail in ``outage`` after."""
        from github_statistics.client import TransportError
        from github_statistics.collect import SweepResult
        from github_statistics.store import Run

        key = f"{owner}/{repo}"
        self.calls.append(("sweep", key))
        if key in self.cleared:
            run_id = len(self.calls)
            rerun = Run(
                run_id, f"WFR_{run_id}", key, ".github/workflows/ci.yaml", "push",
                "completed", "success", NOW - timedelta(days=3), "alice", "User", 2,
            )  # fmt: skip
            store.upsert_runs([rerun])
        if key == self.outage:
            raise TransportError(f"GET /repos/{key}/actions/runs: timed out")
        return SweepResult(key, 0, 0, True, self.stop != "sweep")


async def _collect(store: Any, config: Any = None, **kwargs: Any) -> Any:
    """Run ``collect`` for ``acme`` on an unbudgeted, offline transport."""
    from github_statistics.client import Budget, Transport

    config = config or _config()
    budget = kwargs.pop("budget", Budget())
    async with Transport(None, sleep=_instant, budget=budget) as transport:
        return await _run().collect(
            config,
            config.targets[0],
            now=NOW,
            transport=transport,
            store=store,
            **kwargs,
        )


def _watermark(store: Any, key: str) -> None:
    """Give ``key`` an item watermark, as an earlier sync leaves."""
    from github_statistics.store import SyncState

    store.set_sync_state(SyncState(key, "items", watermark=NOW, oldest=NOW))


async def test_runs_the_steps_in_order(monkeypatch: pytest.MonkeyPatch) -> None:
    """Scope, members, items, runs, enrichment, backfill, sweep, job counts."""
    store = _store()
    _watermark(store, "acme/a")
    fakes = _Fakes(monkeypatch, _scope("a", "b"))

    await _collect(store)

    assert fakes.calls == [
        ("scope",),
        ("members", "acme"),
        ("items.start", "acme/a"),
        ("items.end", "acme/a"),
        ("items.start", "acme/b"),
        ("items.end", "acme/b"),
        ("runs.recent", "acme/a"),
        ("runs.recent", "acme/b"),
        ("enrich_items", "acme/a", "acme/b"),
        ("enrich_jobs", "acme/a", "acme/b"),
        ("runs.backfill", "acme/a"),
        ("runs.backfill", "acme/b"),
        ("sweep", "acme/a"),
        ("sweep", "acme/b"),
        ("enrich_jobs", "acme/a", "acme/b"),
    ]


async def test_a_run_the_sweep_clears_is_counted_in_the_same_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The job counts after the sweep take the repositories it cleared."""
    store = _store()
    _watermark(store, "acme/a")
    _watermark(store, "acme/b")
    fakes = _Fakes(monkeypatch, _scope("a", "b"))
    fakes.backfilled = 0
    fakes.cleared = {"acme/b"}

    await _collect(store)

    assert fakes.calls[-3:] == [
        ("sweep", "acme/a"),
        ("sweep", "acme/b"),
        ("enrich_jobs", "acme/b"),
    ]


async def test_a_sweep_an_outage_cuts_short_still_counts_what_it_cleared(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A sweep that cleared a count before failing has it counted all the same."""
    store = _store()
    _watermark(store, "acme/a")
    fakes = _Fakes(monkeypatch, _scope("a"))
    fakes.backfilled = 0
    fakes.cleared = {"acme/a"}
    fakes.outage = "acme/a"

    await _collect(store)

    assert fakes.calls[-2:] == [("sweep", "acme/a"), ("enrich_jobs", "acme/a")]


async def test_a_sweep_that_clears_nothing_adds_no_job_counts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With nothing backfilled or cleared, the job counts run once."""
    store = _store()
    _watermark(store, "acme/a")
    fakes = _Fakes(monkeypatch, _scope("a"))
    fakes.backfilled = 0

    await _collect(store)

    names = [call[0] for call in fakes.calls]
    assert names.count("enrich_jobs") == 1
    assert names[-1] == "sweep"


async def test_a_cold_store_lists_every_item_before_reading_runs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A budget the recent runs spend still leaves every item listing done."""
    from github_statistics.client import Budget

    store = _store()
    fakes = _Fakes(monkeypatch, _scope("a", "b", "c"))
    fakes.recent_spend = 5

    result = await _collect(store, budget=Budget(rest=5))

    first_runs = fakes.calls.index(("runs.recent", "acme/a"))
    for key in ("acme/a", "acme/b", "acme/c"):
        assert fakes.calls.index(("items.start", key)) < first_runs
        assert fakes.calls.index(("items.end", key)) < first_runs
    assert result.exhausted == "incremental"


async def test_the_first_enrichment_sees_items_without_a_watermark(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Items a first sync lists are enriched once, in the first pass."""
    store = _store()
    _watermark(store, "acme/a")
    fakes = _Fakes(monkeypatch, _scope("a", "b"))

    await _collect(store)

    enrich = fakes.calls.index(("enrich_items", "acme/a", "acme/b"))
    assert fakes.calls.index(("items.end", "acme/b")) < enrich
    assert enrich < fakes.calls.index(("runs.backfill", "acme/a"))
    assert [call[0] for call in fakes.calls].count("enrich_items") == 1


async def test_item_listing_ends_before_enrichment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A repository's listing sync completes before its enrichment starts."""
    store = _store()
    _watermark(store, "acme/a")
    fakes = _Fakes(monkeypatch, _scope("a"))

    await _collect(store)

    names = [call[0] for call in fakes.calls]
    assert names.index("items.end") < names.index("enrich_items")
    assert names.count("items.start") == 1


async def test_a_small_budget_still_runs_incremental_and_enrichment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A budget spent in step 3 still enriches, and reports where it ran out."""
    from github_statistics.client import Budget

    store = _store()
    _watermark(store, "acme/a")
    fakes = _Fakes(monkeypatch, _scope("a"))
    fakes.spend = 5

    result = await _collect(store, budget=Budget(rest=5))

    names = [call[0] for call in fakes.calls]
    assert "runs.recent" in names
    assert "enrich_items" in names
    assert "enrich_jobs" in names
    assert result.exhausted == "incremental"


async def test_a_first_sync_enriches_its_items_in_the_same_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Items a repository's first sync stores are enriched before the run ends."""
    store = _store()
    fakes = _Fakes(monkeypatch, _scope("a"))

    await _collect(store, _config(workflows=False))

    assert fakes.calls[-3:] == [
        ("items.start", "acme/a"),
        ("items.end", "acme/a"),
        ("enrich_items", "acme/a"),
    ]


async def test_a_warm_run_enriches_once(monkeypatch: pytest.MonkeyPatch) -> None:
    """With nothing to backfill, each enrichment runs once."""
    store = _store()
    _watermark(store, "acme/a")
    fakes = _Fakes(monkeypatch, _scope("a"))
    fakes.backfilled = 0

    await _collect(store)

    names = [call[0] for call in fakes.calls]
    assert names.count("enrich_items") == 1
    assert names.count("enrich_jobs") == 1


async def test_a_budget_spent_in_backfill_still_enriches_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A REST budget the first item sync spends leaves the GraphQL passes."""
    from github_statistics.client import Budget

    store = _store()
    fakes = _Fakes(monkeypatch, _scope("a"))
    fakes.spend = 5

    result = await _collect(store, budget=Budget(rest=5))

    assert result.exhausted == "backfill"
    assert fakes.calls[2:] == [
        ("items.start", "acme/a"),
        ("items.end", "acme/a"),
        ("runs.recent", "acme/a"),
        ("enrich_items", "acme/a"),
        ("enrich_jobs", "acme/a"),
        ("runs.backfill", "acme/a"),
        ("sweep", "acme/a"),
        ("enrich_jobs", "acme/a"),
    ]


async def test_a_spent_scope_budget_stops_cleanly(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A budget the scope resolution spends ends the run without an error."""
    from github_statistics.client import BudgetExhaustedError

    store = _store()
    fakes = _Fakes(monkeypatch, _scope("a"))

    async def spent(*_args: Any, **_kw: Any) -> Any:
        raise BudgetExhaustedError("no REST budget left")

    monkeypatch.setattr(_run(), "resolve_scope", spent)

    result = await _collect(store)

    assert result.exhausted == "scope"
    assert fakes.calls == []


@pytest.mark.parametrize(
    ("stop", "step"),
    [
        ("members", "members"),
        ("items", "incremental"),
        ("runs", "incremental"),
        ("sweep", "sweep"),
    ],
)
async def test_a_collector_stop_reports_its_step(
    monkeypatch: pytest.MonkeyPatch, stop: str, step: str
) -> None:
    """A rate limit a collector stops at is reported with budget to spare."""
    store = _store()
    _watermark(store, "acme/a")
    fakes = _Fakes(monkeypatch, _scope("a"))
    fakes.stop = stop

    result = await _collect(store)

    assert result.exhausted == step
    assert result.unreadable == {}
    assert ("enrich_items", "acme/a") in fakes.calls


async def test_refresh_clears_watermarks_and_coverage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``refresh`` drops the scope's sync state and coverage, not its rows."""
    from github_statistics.store import Item

    store = _store()
    _watermark(store, "acme/a")
    store.add_coverage("acme/a", "issues", WINDOW, YESTERDAY)
    item = Item("acme/a", 1, "I_1", "issue", NOW, None, None, "alice", "User", NOW)
    store.upsert_items([item])
    fakes = _Fakes(monkeypatch, _scope("a"))

    await _collect(store, refresh=True)

    assert store.sync_state("acme/a", "items") is None
    assert store.coverage("acme/a", "issues") == []
    assert store.counts()["items"] == 1
    starts = [call for call in fakes.calls if call[0] == "items.start"]
    assert starts == [("items.start", "acme/a")]
    assert fakes.calls.index(starts[0]) < fakes.calls.index(("runs.recent", "acme/a"))


async def test_refresh_keeps_the_unfinished_mark(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``refresh`` keeps an unfinished sync's mark and its unread boundary."""
    from github_statistics.store import SyncState

    store = _store()
    store.set_sync_state(
        SyncState("acme/a", "items", watermark=NOW, oldest=NOW, unfinished=True)
    )
    _Fakes(monkeypatch, _scope("a"))

    await _collect(store, refresh=True)

    assert store.sync_state("acme/a", "items") == SyncState(
        "acme/a", "items", oldest=NOW - timedelta(seconds=1), unfinished=True
    )


@respx.mock
async def test_an_empty_scope_makes_no_further_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An empty scope still purges what left it, and calls nothing else."""
    store = _store()
    store.enter_scope("acme/old", date(2026, 1, 1))
    store.add_coverage("acme/old", "issues", WINDOW, YESTERDAY)
    respx.get(f"{API}/users/acme").respond(
        200, json={"login": "acme", "type": "Organization"}
    )
    respx.get(f"{API}/orgs/acme/repos").respond(200, json=[])
    respx.get(f"{API}/repos/acme/old").respond(404, json={})
    fakes = _Fakes(monkeypatch, None)
    monkeypatch.setattr(_run(), "resolve_scope", _real_resolve_scope())

    result = await _collect(store)

    assert fakes.calls == []
    assert store.stored_repositories() == []
    assert result.dropped == {"acme/old": "not found"}


@respx.mock
@pytest.mark.parametrize("status", [500, 503])
@pytest.mark.parametrize("failing", ["owner", "listing"])
async def test_a_rest_server_error_ends_the_scope_step(
    monkeypatch: pytest.MonkeyPatch, failing: str, status: int
) -> None:
    """A REST ``5xx`` past the retries in the scope read ends that step."""
    store = _store()
    owner = respx.get(f"{API}/users/acme")
    if failing == "owner":
        owner.respond(status, json={})
    else:
        owner.respond(200, json={"login": "acme", "type": "Organization"})
        respx.get(f"{API}/orgs/acme/repos").respond(status, json={})
    fakes = _Fakes(monkeypatch, None)
    monkeypatch.setattr(_run(), "resolve_scope", _real_resolve_scope())

    result = await _collect(store)

    assert fakes.calls == []
    assert result.owner == "acme"
    assert result.exhausted is None


@respx.mock
async def test_a_rest_client_error_in_the_scope_read_propagates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A REST error that is not a server error, such as a ``404``, propagates."""
    store = _store()
    respx.get(f"{API}/users/acme").respond(404, json={})
    _Fakes(monkeypatch, None)
    monkeypatch.setattr(_run(), "resolve_scope", _real_resolve_scope())

    with pytest.raises(httpx.HTTPStatusError):
        await _collect(store)


async def test_the_summary_names_a_repository_purged_as_left_incomplete(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A departed repository purged as incomplete reports why it went."""
    import dataclasses

    from github_statistics.scope import Dropped

    store = _store()
    store.enter_scope("acme/old", WINDOW)
    scope = dataclasses.replace(_scope("a"), dropped=(Dropped("old", "archived"),))
    _Fakes(monkeypatch, scope)

    result = await _collect(store)

    assert result.dropped == {"acme/old": "archived, purged: left incomplete"}
    assert "acme/old" not in store.stored_repositories()


def _real_resolve_scope() -> Any:
    """The scope resolver itself, unstubbed."""
    from github_statistics.scope import resolve_scope

    return resolve_scope


async def test_disabled_metrics_skip_their_collectors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With workflows off, no run, job or sweep collector runs."""
    store = _store()
    fakes = _Fakes(monkeypatch, _scope("a"))

    await _collect(store, _config(workflows=False))

    names = {call[0] for call in fakes.calls}
    assert names == {"scope", "members", "enrich_items", "items.start", "items.end"}


@pytest.mark.xfail(strict=True)
async def test_reviews_alone_still_list_and_enrich_items(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Reviews come from item enrichment, so the reviews metric reads items."""
    store = _store()
    fakes = _Fakes(monkeypatch, _scope("a"))

    config = _config(pull_requests=False, issues=False, workflows=False, reviews=True)
    await _collect(store, config)

    names = {call[0] for call in fakes.calls}
    assert names == {"scope", "members", "enrich_items", "items.start", "items.end"}


async def test_reports_unreadable_and_stalled_repositories(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Item and run failures and a stalled read reach the result."""
    store = _store()
    _watermark(store, "acme/a")
    _Fakes(monkeypatch, _scope("a", "b"), items=404, runs=502, stalled="acme/b")

    result = await _collect(store)

    assert result.unreadable == {
        "acme/a": "items: HTTP 404",
        "acme/b": "items: HTTP 404",
    }
    assert result.stalled == ("acme/b",)


async def test_reports_and_logs_repositories_mid_sync(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A repository whose last item sync stopped short is named and counted."""
    from github_statistics.store import SyncState

    store = _store()
    _Fakes(monkeypatch, _scope("a", "b"))
    for repo in ("acme/a", "acme/b"):
        store.enter_scope(repo, date(2026, 1, 1))
    store.set_sync_state(SyncState("acme/b", "items", unfinished=True))

    with caplog.at_level(logging.INFO, logger="github_statistics.collect"):
        result = await _collect(store)

    assert result.mid_sync == ("acme/b",)
    assert (
        "1 repository mid-sync; their issue and pull request figures"
        " may mix two reads: acme/b"
    ) in caplog.messages


async def test_reports_window_coverage(monkeypatch: pytest.MonkeyPatch) -> None:
    """Days complete, partial and missing per enabled metric, and gap days."""
    store = _store()
    _Fakes(monkeypatch, _scope("a"))
    store.enter_scope("acme/a", date(2026, 1, 1))
    for metric in ("issues", "pull_requests"):
        store.add_coverage("acme/a", metric, WINDOW, YESTERDAY)

    result = await _collect(store, _config(workflows=False))

    from github_statistics.collect import MetricCoverage

    assert result.coverage == {
        "pull_requests": MetricCoverage(3, 0, 0),
        "issues": MetricCoverage(3, 0, 0),
    }
    assert result.gap_days == 0
    assert result.coverage_complete


async def test_a_repository_unreadable_on_two_runs_degrades_coverage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each call logs its run; the second unreadable read in a row fires."""
    from github_statistics.collect.degraded import Trigger

    store = _store()
    _watermark(store, "acme/a")
    _Fakes(monkeypatch, _scope("a"), items=404)

    first = await _collect(store)
    second = await _collect(store)

    assert not first.degradation.degraded
    assert second.degradation.triggers == (Trigger("unreadable", 2, ("acme/a",)),)
    assert [entry.unreadable for entry in store.run_log()] == [("acme/a",)] * 2


async def test_a_budget_stop_keeps_the_unreadable_streak(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A repository whose read the budget stops stays logged unreadable."""
    from github_statistics.collect.degraded import Trigger
    from github_statistics.store import RunLogEntry

    store = _store()
    _watermark(store, "acme/a")
    store.log_run(RunLogEntry(NOW - timedelta(days=1), ("acme/a",)), keep=14)
    fakes = _Fakes(monkeypatch, _scope("a"))
    fakes.stop = "items"

    result = await _collect(store, _config(workflows=False))

    assert store.run_log()[0].unreadable == ("acme/a",)
    assert result.degradation.triggers == (Trigger("unreadable", 2, ("acme/a",)),)


async def test_a_clean_read_ends_the_unreadable_streak(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every enabled read finishing clears a repository the last run logged."""
    from github_statistics.store import RunLogEntry

    store = _store()
    _watermark(store, "acme/a")
    store.log_run(RunLogEntry(NOW - timedelta(days=1), ("acme/a",)), keep=14)
    fakes = _Fakes(monkeypatch, _scope("a"))
    fakes.stop = "runs"

    stopped = await _collect(store)
    fakes.stop = None
    cleared = await _collect(store)

    assert stopped.degradation.degraded
    assert store.run_log()[0].unreadable == ()
    assert not cleared.degradation.degraded


async def test_an_enrichment_the_budget_stops_keeps_the_unreadable_streak(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Drained listings do not clear a repository whose items still need enriching."""
    from github_statistics.client import BudgetExhaustedError
    from github_statistics.collect.degraded import Trigger
    from github_statistics.store import Item, RunLogEntry

    store = _store()
    _watermark(store, "acme/a")
    store.log_run(RunLogEntry(NOW - timedelta(days=1), ("acme/a",)), keep=14)
    item = Item(
        "acme/a", 1, "I_1", "issue", NOW, None, None, "alice", "User", updated_at=NOW
    )
    store.upsert_items([item])
    _Fakes(monkeypatch, _scope("a"))

    async def spent(*_args: Any, **_kw: Any) -> Any:
        raise BudgetExhaustedError("no GraphQL points left")

    monkeypatch.setattr(_run(), "enrich_items", spent)

    result = await _collect(store, _config(workflows=False))

    assert store.run_log()[0].unreadable == ("acme/a",)
    assert result.degradation.triggers == (Trigger("unreadable", 2, ("acme/a",)),)


async def test_job_counts_left_unread_keep_the_unreadable_streak(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A run whose job count was not reached keeps its repository's streak."""
    from github_statistics.collect.jobs import JobsResult
    from github_statistics.store import Run, RunLogEntry

    store = _store()
    _watermark(store, "acme/a")
    store.log_run(RunLogEntry(NOW - timedelta(days=1), ("acme/a",)), keep=14)
    run = Run(
        1, "WFR_1", "acme/a", ".github/workflows/ci.yaml", "push", "completed",
        "success", NOW, "alice", "User", 1,
    )  # fmt: skip
    store.upsert_runs([run])
    _Fakes(monkeypatch, _scope("a"))

    async def unread(*_args: Any, **_kw: Any) -> Any:
        return JobsResult(runs=0, remaining=("WFR_1",))

    monkeypatch.setattr(_run(), "enrich_jobs", unread)

    await _collect(store)

    assert store.run_log()[0].unreadable == ("acme/a",)


@pytest.mark.parametrize("outage", [True, False])
async def test_an_enrichment_outage_starts_an_unreadable_streak(
    monkeypatch: pytest.MonkeyPatch, outage: bool
) -> None:
    """An outage leaves items to enrich unreadable; a budget stop does not."""
    from github_statistics.client import BudgetExhaustedError, TransportError
    from github_statistics.store import Item

    store = _store()
    _watermark(store, "acme/a")
    item = Item(
        "acme/a", 1, "I_1", "issue", NOW, None, None, "alice", "User", updated_at=NOW
    )
    store.upsert_items([item])
    _Fakes(monkeypatch, _scope("a"))

    async def ended(*_args: Any, **_kw: Any) -> Any:
        if outage:
            raise TransportError("POST /graphql: timed out")
        raise BudgetExhaustedError("no GraphQL points left")

    monkeypatch.setattr(_run(), "enrich_items", ended)

    result = await _collect(store, _config(workflows=False))

    expected = ("acme/a",) if outage else ()
    assert store.run_log()[0].unreadable == expected
    assert bool(result.unreadable) is outage


async def test_a_later_job_count_pass_settles_its_repository(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Job counts the second pass reads clear what the first pass left."""
    from github_statistics.collect.jobs import JobsResult
    from github_statistics.store import Run, RunLogEntry

    store = _store()
    _watermark(store, "acme/a")
    store.log_run(RunLogEntry(NOW - timedelta(days=1), ("acme/a",)), keep=14)
    run = Run(
        1, "WFR_1", "acme/a", ".github/workflows/ci.yaml", "push", "completed",
        "success", NOW, "alice", "User", 1,
    )  # fmt: skip
    store.upsert_runs([run])
    _Fakes(monkeypatch, _scope("a"))
    passes: list[tuple[str, ...]] = []

    async def counts(_t: Any, _s: Any, repos: Iterable[str]) -> Any:
        passes.append(tuple(repos))
        if len(passes) == 1:
            return JobsResult(runs=0, remaining=("WFR_1",))
        return JobsResult(runs=1)

    monkeypatch.setattr(_run(), "enrich_jobs", counts)

    await _collect(store)

    assert passes == [("acme/a",), ("acme/a",)]
    assert store.run_log()[0].unreadable == ()


@pytest.mark.parametrize("read", [False, True])
async def test_a_failed_job_count_stands_until_a_later_pass_reads_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, read: bool
) -> None:
    """A second pass the budget stops keeps the first pass's failure."""
    from typer.testing import CliRunner

    import github_statistics.cli.collect as command
    from github_statistics.cli import app
    from github_statistics.collect.degraded import Trigger
    from github_statistics.collect.jobs import JobsResult
    from github_statistics.store import Run, RunLogEntry

    store = _store()
    _watermark(store, "acme/a")
    store.log_run(RunLogEntry(NOW - timedelta(days=1), ("acme/a",)), keep=14)
    run = Run(
        1, "WFR_1", "acme/a", ".github/workflows/ci.yaml", "push", "completed",
        "success", NOW, "alice", "User", 1,
    )  # fmt: skip
    store.upsert_runs([run])
    fakes = _Fakes(monkeypatch, _scope("a"))
    passes: list[tuple[str, ...]] = []

    async def counts(_t: Any, _s: Any, repos: Iterable[str]) -> Any:
        passes.append(tuple(repos))
        if len(passes) == 1:
            return JobsResult(runs=0, failed=("WFR_1",))
        if read:
            store.set_job_counts({1: 2})
            return JobsResult(runs=1)
        return JobsResult(runs=0, remaining=("WFR_1",))

    monkeypatch.setattr(_run(), "enrich_jobs", counts)

    result = await _collect(store)

    assert passes == [("acme/a",), ("acme/a",)]
    assert ("runs.backfill", "acme/a") in fakes.calls
    if read:
        assert result.unreadable == {}
        assert store.run_log()[0].unreadable == ()
        return
    assert result.unreadable == {"acme/a": "job counts: 1 failed"}
    assert store.run_log()[0].unreadable == ("acme/a",)
    assert result.degradation.triggers == (Trigger("unreadable", 2, ("acme/a",)),)

    async def done(*_args: Any, **_kw: Any) -> Any:
        return result

    monkeypatch.setattr(command, "collect", done)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    for name in ("GHS_CONFIG", "GITHUB_OUTPUT", "GITHUB_STEP_SUMMARY"):
        monkeypatch.delenv(name, raising=False)
    with respx.mock:
        respx.get(f"{API}/rate_limit").respond(404, json={})
        strict = await asyncio.to_thread(
            CliRunner().invoke,
            app,
            ["collect", "--repo", "acme/a", "--cache-dir", str(tmp_path), "--strict"],
        )
    assert strict.exit_code == 2, strict.output


def _scope_down(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make every scope read outlast its retries."""
    from github_statistics.client import TransportError

    async def down(*_args: Any, **_kw: Any) -> Any:
        raise TransportError("GET /orgs/acme: timed out")

    monkeypatch.setattr(_run(), "resolve_scope", down)


async def test_a_scope_outage_keeps_the_unreadable_streak(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failed scope read logs the owner and keeps what was unreadable."""
    from github_statistics.collect.degraded import Trigger
    from github_statistics.store import RunLogEntry

    store = _store()
    store.log_run(RunLogEntry(NOW - timedelta(days=1), ("acme/a",)), keep=14)
    _Fakes(monkeypatch, _scope("a"))
    _scope_down(monkeypatch)

    result = await _collect(store)

    assert store.run_log()[0].unreadable == ("acme", "acme/a")
    assert result.degradation.triggers == (Trigger("unreadable", 2, ("acme/a",)),)
    assert store.logged_repositories() == ["acme/a"]


async def test_scope_outages_on_an_empty_store_fire(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With nothing stored, the owner itself is unreadable on each outage."""
    from github_statistics.collect.degraded import Trigger

    store = _store()
    _Fakes(monkeypatch, _scope("a"))
    _scope_down(monkeypatch)

    await _collect(store)
    result = await _collect(store)

    assert result.degradation.triggers == (Trigger("unreadable", 2, ("acme",)),)
    assert store.logged_repositories() == []


async def test_a_spent_scope_budget_logs_no_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A run the budget stops before the scope reads nothing, so logs nothing."""
    from github_statistics.client import BudgetExhaustedError
    from github_statistics.store import RunLogEntry

    store = _store()
    store.log_run(RunLogEntry(NOW - timedelta(days=1), ("acme/a",)), keep=14)
    _Fakes(monkeypatch, _scope("a"))

    async def spent(*_args: Any, **_kw: Any) -> Any:
        raise BudgetExhaustedError("no REST budget left")

    monkeypatch.setattr(_run(), "resolve_scope", spent)

    result = await _collect(store)

    assert len(store.run_log()) == 1
    assert not result.degradation.degraded


async def test_logs_only_the_recent_days_not_complete(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Of the window's gap days, only those among ``recent_days`` are logged."""
    import dataclasses

    from github_statistics.config.models import Degraded, Notify

    store = _store()
    _Fakes(monkeypatch, _scope("a"))
    store.enter_scope("acme/a", date(2026, 1, 1))
    middle = date(2026, 3, 8)
    for metric in ("issues", "pull_requests"):
        store.add_coverage("acme/a", metric, middle, middle)
    config = dataclasses.replace(
        _config(workflows=False), notify=Notify(Degraded(recent_days=2))
    )

    result = await _collect(store, config)

    assert result.gap_days == 2
    assert store.run_log()[0].partial_days == (YESTERDAY,)


async def test_logs_no_day_before_the_runs_horizon_its_coverage_reaches(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A day before the oldest run held is lagging only where runs coverage misses it."""
    from github_statistics.store import Run

    store = _store()
    _Fakes(monkeypatch, _scope("a"))
    store.enter_scope("acme/a", date(2026, 1, 1))
    for metric in ("issues", "pull_requests"):
        store.add_coverage("acme/a", metric, WINDOW, YESTERDAY)
    store.add_coverage("acme/a", "runs", date(2026, 3, 8), YESTERDAY)
    run = Run(
        1, "WFR_1", "acme/a", ".github/workflows/ci.yaml", "push", "completed",
        "success", NOW - timedelta(days=1), "alice", "User", attempt=1, jobs=2,
    )  # fmt: skip
    store.upsert_runs([run])

    result = await _collect(store)

    assert result.gap_days == 2
    assert store.run_log()[0].partial_days == (WINDOW,)


async def test_a_repository_only_the_run_log_names_is_read_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A logged name goes to the resolver; dropped as not public, it is purged."""
    from github_statistics.scope import Dropped, ResolvedScope
    from github_statistics.store import RunLogEntry

    store = _store()
    store.log_run(RunLogEntry(NOW - timedelta(days=1), ("acme/gone",)), keep=14)
    scope = ResolvedScope("acme", "Organization", (), (Dropped("Gone", "not public"),))
    fakes = _Fakes(monkeypatch, scope)

    await _collect(store)

    assert fakes.known == ["acme/gone"]
    assert store.logged_repositories() == []


async def test_a_rejected_token_propagates(monkeypatch: pytest.MonkeyPatch) -> None:
    """An ``AuthError`` from any step reaches the caller as itself."""
    from github_statistics.client import AuthError

    store = _store()
    _Fakes(monkeypatch, _scope("a"))

    async def rejected(*_args: Any, **_kw: Any) -> Any:
        raise AuthError("401")

    monkeypatch.setattr(_run(), "sync_all_items", rejected)

    with pytest.raises(AuthError):
        await _collect(store)


@pytest.mark.parametrize("collector", ["enrich_items", "enrich_jobs"])
@pytest.mark.parametrize("status", [500, 503])
async def test_a_graphql_server_error_ends_its_step(
    monkeypatch: pytest.MonkeyPatch, collector: str, status: int
) -> None:
    """A GraphQL ``5xx`` past the retries ends enrichment; later steps run."""
    from github_statistics.client import GraphQLError

    store = _store()
    _watermark(store, "acme/a")
    fakes = _Fakes(monkeypatch, _scope("a"))

    async def outage(*_args: Any, **_kw: Any) -> Any:
        raise GraphQLError(f"GraphQL HTTP {status}", status=status)

    monkeypatch.setattr(_run(), collector, outage)

    result = await _collect(store)

    names = [call[0] for call in fakes.calls]
    assert "runs.backfill" in names
    assert "sweep" in names
    assert result.exhausted is None


@pytest.mark.parametrize("status", [None, 400])
async def test_a_refused_graphql_query_propagates(
    monkeypatch: pytest.MonkeyPatch, status: int | None
) -> None:
    """A GraphQL error that is not a server error reaches the caller."""
    from github_statistics.client import GraphQLError

    store = _store()
    _Fakes(monkeypatch, _scope("a"))

    async def refused(*_args: Any, **_kw: Any) -> Any:
        raise GraphQLError("GraphQL query failed", status=status)

    monkeypatch.setattr(_run(), "enrich_items", refused)

    with pytest.raises(GraphQLError):
        await _collect(store)


async def test_until_ends_the_window(monkeypatch: pytest.MonkeyPatch) -> None:
    """``until`` sets the window read and reported, not ``now``."""
    store = _store()
    fakes = _Fakes(monkeypatch, _scope("a"))
    store.enter_scope("acme/a", date(2026, 1, 1))
    for metric in ("issues", "pull_requests"):
        store.add_coverage("acme/a", metric, date(2026, 2, 26), date(2026, 2, 28))

    result = await _collect(store, _config(workflows=False), until=date(2026, 2, 28))

    assert fakes.window_starts == [date(2026, 2, 26)]
    assert result.gap_days == 0


async def test_an_outage_marks_its_repository_unreadable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An item read that outlasts its retries makes the repository unreadable."""
    store = _store()
    _Fakes(monkeypatch, _scope("a"))
    items = importlib.import_module("github_statistics.collect.items")
    monkeypatch.setattr(_run(), "sync_all_items", items.sync_all_items)

    with respx.mock:
        respx.get(f"{API}/repos/acme/a/issues").mock(side_effect=httpx.ConnectTimeout)
        result = await _collect(store, _config(workflows=False))

    assert list(result.unreadable) == ["acme/a"]
    assert result.unreadable["acme/a"].startswith("items: GET ")


async def _outage_after(ticks: int) -> None:
    """Yield ``ticks`` times, then fail as a read past its retries does."""
    from github_statistics.client import TransportError

    for _ in range(ticks):
        await asyncio.sleep(0)
    raise TransportError("GET /repos/acme/b: timed out")


async def test_a_sibling_outage_keeps_finished_run_phases(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A repository whose recent runs finished goes on to backfill and sweep."""
    store = _store()
    fakes = _Fakes(monkeypatch, _scope("a", "b"))
    run = _run()
    base = run._RunSync

    class RunSync(base):  # type: ignore[misc, valid-type]
        async def recent(self) -> None:
            await super().recent()
            if self.key == "acme/b":
                await _outage_after(3)

    monkeypatch.setattr(run, "_RunSync", RunSync)

    result = await _collect(store, _config(issues=False, pull_requests=False))

    assert ("runs.backfill", "acme/a") in fakes.calls
    assert ("sweep", "acme/a") in fakes.calls
    assert ("runs.backfill", "acme/b") not in fakes.calls
    assert list(result.unreadable) == ["acme/b"]
    assert result.exhausted is None


async def test_a_sibling_outage_keeps_finished_item_reports(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An item sync that finished reports its unreadable repository."""
    from github_statistics.collect import ItemSyncResult

    store = _store()
    _watermark(store, "acme/a")
    _watermark(store, "acme/b")
    _Fakes(monkeypatch, _scope("a", "b"))

    async def items(_t: Any, _s: Any, scope: Any, **_kw: Any) -> Any:
        key = f"acme/{scope.repositories[0].name}"
        if key == "acme/b":
            await _outage_after(3)
        return {key: ItemSyncResult(key, 0, 0, True, 404)}

    monkeypatch.setattr(_run(), "sync_all_items", items)

    result = await _collect(store, _config(workflows=False))

    assert result.unreadable["acme/a"] == "items: HTTP 404"
    assert result.unreadable["acme/b"].startswith("items: GET ")


def _forbidden(_request: httpx.Request) -> httpx.Response:
    """A GraphQL answer refusing every node it was asked for."""
    error = {"type": "FORBIDDEN", "message": "Resource not accessible"}
    return httpx.Response(200, json={"data": {"nodes": [None]}, "errors": [error]})


async def test_an_item_enrichment_failure_makes_its_repository_unreadable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An item the real enrichment cannot read reaches ``unreadable``."""
    from github_statistics.collect import enrich_items
    from github_statistics.store import Item

    store = _store()
    _Fakes(monkeypatch, _scope("a", "b"))
    monkeypatch.setattr(_run(), "enrich_items", enrich_items)
    store.upsert_items(
        [
            Item(
                repo="acme/a",
                number=1,
                node_id="I_1",
                kind="issue",
                created_at=NOW,
                closed_at=None,
                merged_at=None,
                author="alice",
                author_type="User",
                updated_at=NOW,
            )
        ]
    )

    with respx.mock:
        respx.post(f"{API}/graphql").mock(side_effect=_forbidden)
        result = await _collect(store, _config(workflows=False))

    assert result.unreadable == {"acme/a": "item enrichment: 1 failed"}
    assert result.exhausted is None


async def test_a_job_count_failure_makes_its_repository_unreadable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A run the real job count cannot read reaches ``unreadable``."""
    from github_statistics.collect import enrich_jobs
    from github_statistics.store import Run

    store = _store()
    _Fakes(monkeypatch, _scope("a", "b"))
    monkeypatch.setattr(_run(), "enrich_jobs", enrich_jobs)
    store.upsert_runs(
        [
            Run(
                1,
                "WFR_1",
                "acme/b",
                ".github/workflows/ci.yaml",
                "push",
                "completed",
                "success",
                NOW,
                "alice",
                "User",
                1,
            )
        ]
    )

    with respx.mock:
        respx.post(f"{API}/graphql").mock(side_effect=_forbidden)
        result = await _collect(store)

    assert result.unreadable == {"acme/b": "job counts: 1 failed"}
