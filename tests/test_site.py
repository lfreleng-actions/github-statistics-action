# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 The Linux Foundation
"""Tests for the static site and the ``site`` command (design §8.5)."""

from __future__ import annotations

import json
import time
from datetime import UTC, date, datetime
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import pytest
import respx
from typer.testing import CliRunner

runner = CliRunner()

UNTIL = date(2026, 3, 10)
NOW = datetime(2026, 3, 11, 6, 30, tzinfo=UTC)
HOSTILE_LOGIN = "<img src=x onerror=1>"
HOSTILE_REPO = 'acme/"><script>alert(1)</script>'
METRICS = ("pull-requests", "issues", "workflows")
VIEWS = ("all", "member", "external", "org-bot", "external-bot")


@pytest.fixture(autouse=True)
def _isolated(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Keep the developer's own configuration and cache out of every test."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.delenv("GHS_CONFIG", raising=False)
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)


class _Page(HTMLParser):
    """Every start tag of a page, with its attributes, and each script's text."""

    def __init__(self, text: str) -> None:
        super().__init__()
        self.tags: list[tuple[str, dict[str, str | None]]] = []
        self.scripts: list[str] = []
        self._in_script = False
        self.feed(text)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.tags.append((tag, dict(attrs)))
        if tag == "script":
            self._in_script = True
            self.scripts.append("")

    def handle_endtag(self, tag: str) -> None:
        if tag == "script":
            self._in_script = False

    def handle_data(self, data: str) -> None:
        if self._in_script:
            self.scripts[-1] += data

    def find(self, tag: str) -> list[dict[str, str | None]]:
        return [attrs for name, attrs in self.tags if name == tag]


def _at(day: int) -> datetime:
    """Noon UTC on ``day`` March 2026."""
    return datetime(2026, 3, day, 12, tzinfo=UTC)


def _seed(cache: Path, owner: str, repo: str, author: str) -> None:
    """A store for ``owner``: ``repo`` in scope, one pull request, a bot review."""
    from github_statistics.collect import PULL_REQUESTS_METRIC
    from github_statistics.store import Item, Review, Store, store_path

    day = date(2026, 3, 1)
    with Store(store_path(cache, "api.github.com", owner)) as store:
        store.enter_scope(repo, day)
        store.replace_members(owner, ["alice"], day)
        store.add_coverage(repo, PULL_REQUESTS_METRIC, day, date(2026, 3, 5))
        store.upsert_items(
            [
                Item(
                    repo=repo,
                    number=1,
                    node_id=f"PR_{owner}",
                    kind="pr",
                    created_at=_at(2),
                    closed_at=_at(3),
                    merged_at=_at(3),
                    author=author,
                    author_type="User",
                    updated_at=_at(3),
                )
            ]
        )
        store.replace_reviews(
            repo,
            1,
            [
                Review(
                    1, f"PRR_{owner}", repo, 1, "dependabot", "Bot", "APPROVED", _at(3)
                )
            ],
        )


def _charts(out: Path, owner: str) -> None:
    """Small stand-ins for the charts `render` writes for ``owner``."""
    from PIL import Image

    img = out / owner / "img"
    img.mkdir(parents=True, exist_ok=True)
    for metric in METRICS:
        for view in VIEWS:
            Image.new("RGB", (32, 18)).save(img / f"{metric}-{view}.png")
            Image.new("RGB", (16, 9)).save(img / f"{metric}-{view}-1920.png")


def _run(tmp_path: Path, command: str, *orgs: str, extra: tuple[str, ...] = ()) -> Any:
    """Run ``command`` over ``orgs`` for the ten days to `UNTIL`, then ``extra``."""
    from github_statistics.cli import app

    args = [command, *extra]
    for org in orgs:
        args += ["--org", org]
    args += [
        "--days",
        "10",
        "--until",
        UNTIL.isoformat(),
        "--cache-dir",
        str(tmp_path / "cache"),
        "--output-dir",
        str(tmp_path / "site"),
    ]
    return runner.invoke(app, args)


def _site(tmp_path: Path, *orgs: str, charts: bool = True, export: bool = True) -> Path:
    """Seed a store per owner, then optionally charts and data, then the site."""
    for org in orgs:
        _seed(tmp_path / "cache", org, f"{org}/a", "alice")
        if charts:
            _charts(tmp_path / "site", org)
    if export:
        assert _run(tmp_path, "export", *orgs).exit_code == 0
    with respx.mock(assert_all_called=False) as mock:
        result = _run(tmp_path, "site", *orgs)
    assert result.exit_code == 0, result.output
    assert not mock.calls
    return tmp_path / "site"


def _pages(site: Path) -> dict[Path, str]:
    """Every HTML page of ``site``, by path."""
    return {path: path.read_text(encoding="utf-8") for path in site.rglob("*.html")}


def test_site_writes_landing_target_pages_and_assets(tmp_path: Path) -> None:
    site = _site(tmp_path, "acme", "other")
    for name in (
        ".nojekyll",
        "index.html",
        "assets/site.css",
        "assets/site.js",
        "assets/table-classes.js",
    ):
        assert (site / name).is_file(), name
    for owner in ("acme", "other"):
        page = (site / owner / "index.html").read_text(encoding="utf-8")
        assert "simple-datatables" in page
        hrefs = [a["href"] for a in _Page(page).find("a")]
        assert "data/contributors.json" in hrefs
        assert "img/pull-requests-member.png" in hrefs
    landing = _Page((site / "index.html").read_text(encoding="utf-8"))
    hrefs = [a["href"] for a in landing.find("a")]
    assert "acme/index.html" in hrefs
    assert "other/index.html" in hrefs
    sources = [img["src"] for img in landing.find("img")]
    assert "acme/img/pull-requests-all-1920.png" in sources
    assert "acme/img/workflows-all-1920.png" in sources


def test_relative_links_resolve(tmp_path: Path) -> None:
    site = _site(tmp_path, "acme", "other")
    checked = 0
    for path, text in _pages(site).items():
        page = _Page(text)
        for tag, key in (("a", "href"), ("img", "src"), ("link", "href")):
            for attrs in page.find(tag):
                url = attrs[key] or ""
                if urlsplit(url).scheme:
                    continue
                if url.startswith("#"):
                    assert f'id="{url[1:]}"' in text, (path, url)
                    continue
                assert (path.parent / url).resolve().is_file(), (path, url)
                checked += 1
        for attrs in page.find("script"):
            url = attrs["src"] or ""
            if not urlsplit(url).scheme:
                assert (path.parent / url).resolve().is_file(), (path, url)
    assert checked > 40


def test_external_assets_are_pinned_with_integrity(tmp_path: Path) -> None:
    site = _site(tmp_path, "acme")
    external = 0
    for text in _pages(site).values():
        assert "@latest" not in text
        page = _Page(text)
        tags = [("script", a, a.get("src")) for a in page.find("script")]
        tags += [("link", a, a.get("href")) for a in page.find("link")]
        for _, attrs, url in tags:
            if url and urlsplit(url).scheme:
                external += 1
                assert url.startswith("https://cdn.jsdelivr.net/npm/simple-datatables@")
                assert (attrs.get("integrity") or "").startswith("sha384-")
                assert attrs.get("crossorigin") == "anonymous"
    assert external == 2


def test_pages_carry_no_inline_script_or_style(tmp_path: Path) -> None:
    site = _site(tmp_path, "acme")
    for path, text in _pages(site).items():
        page = _Page(text)
        assert "default-src 'self'" in (
            next(
                m["content"] or ""
                for m in page.find("meta")
                if m.get("http-equiv") == "Content-Security-Policy"
            )
        ), path
        assert not page.find("style"), path
        assert all("style" not in attrs for _, attrs in page.tags), path
        assert all(attrs.get("src") for attrs in page.find("script")), path
        assert all(not body.strip() for body in page.scripts), path
        assert all(not k.startswith("on") for _, a in page.tags for k in a), path


def test_theme_toggle_and_product_name_are_present_on_every_page(
    tmp_path: Path,
) -> None:
    """Every page has the hidden toggle, early theme script and capitalised name."""
    site = _site(tmp_path, "acme")

    assert (site / "assets" / "theme.js").is_file()
    css = (site / "assets" / "site.css").read_text(encoding="utf-8")
    assert ':root[data-theme="light"]' in css
    assert "color-scheme: dark" in css
    assert "color-scheme: light" in css
    assert (
        ".datatable-ascending .datatable-sorter::after {\n"
        "  border-bottom-color: var(--link);\n"
        "  opacity: 1;" in css
    )
    assert (
        ".datatable-descending .datatable-sorter::before {\n"
        "  border-top-color: var(--link);\n"
        "  opacity: 1;" in css
    )
    assert ".chart" in css and "width: 100%;" in css
    assert ".card .chart" in css and "background: var(--background);" in css
    assert ".datatable-input" in css and ".datatable-selector" in css
    assert ".datatable-pagination .datatable-active a" in css
    assert ".datatable-pagination .datatable-active a:focus," in css
    assert ".datatable-pagination .datatable-active button:focus," in css
    assert ".datatable-pagination button:focus-visible" in css
    assert ".datatable-pagination ul" in css
    assert ".datatable-pagination .datatable-hidden {\n  visibility: hidden;" in css
    assert ".datatable-sorter::before" in css
    assert 'content: "";' not in css
    assert ".datatable-ascending .datatable-sorter::after" in css
    assert (
        ".datatable-ascending .datatable-sorter::after {\n  border-bottom-color: var(--link);"
        in css
    )
    assert ".datatable-descending .datatable-sorter::before" in css
    assert (
        ".datatable-descending .datatable-sorter::before {\n  border-top-color: var(--link);"
        in css
    )
    assert "100vw" not in css
    for path, text in _pages(site).items():
        page = _Page(text)
        toggle = [
            attrs for attrs in page.find("button") if attrs.get("id") == "theme-toggle"
        ]
        assert len(toggle) == 1, path
        assert "hidden" in toggle[0], path
        assert any(
            (attrs.get("src") or "").endswith("assets/theme.js")
            and "defer" not in attrs
            for attrs in page.find("script")
        ), path
        scripts = [
            attrs.get("src") or "" for attrs in page.find("script") if attrs.get("src")
        ]
        if any(src.endswith("assets/site.js") for src in scripts):
            classes_index = next(
                index
                for index, src in enumerate(scripts)
                if src.endswith("assets/table-classes.js")
            )
            table_index = next(
                index
                for index, src in enumerate(scripts)
                if src.endswith("assets/site.js")
            )
            assert classes_index < table_index, path
        assert "GitHub Statistics" in text, path
        assert "GitHub statistics" not in text, path
    script = (site / "assets" / "theme.js").read_text(encoding="utf-8")
    assert "github-statistics-theme" in script
    assert "localStorage" in script
    table_script = (site / "assets" / "site.js").read_text(encoding="utf-8")
    assert "wrapper: globalThis.githubStatisticsTableClasses.wrapper" in table_script
    classes_script = (site / "assets" / "table-classes.js").read_text(encoding="utf-8")
    for class_name in (
        "datatable-wrapper",
        "datatable-top",
        "datatable-bottom",
        "datatable-search",
        "datatable-input",
        "datatable-selector",
        "datatable-dropdown",
        "datatable-table",
        "datatable-pagination",
        "datatable-active",
        "datatable-disabled",
        "datatable-hidden",
        "datatable-sorter",
        "datatable-ascending",
        "datatable-descending",
    ):
        assert f'"{class_name}"' in classes_script


def test_theme_toggle_uses_action_name_without_pressed_state(tmp_path: Path) -> None:
    """The changing action label is not paired with a conflicting pressed state."""
    site = _site(tmp_path, "acme")
    page = _Page((site / "index.html").read_text(encoding="utf-8"))
    toggle = next(
        attrs for attrs in page.find("button") if attrs.get("id") == "theme-toggle"
    )
    script = (site / "assets" / "theme.js").read_text(encoding="utf-8")

    assert "aria-pressed" not in toggle
    assert "aria-pressed" not in script
    assert 'aria-label", "Switch to " + next + " theme"' in script


@pytest.mark.xfail(strict=True)
def test_headline_wraps_narrowly_and_uses_one_row_on_wide_screens(
    tmp_path: Path,
) -> None:
    site = _site(tmp_path, "acme")
    css = (site / "assets" / "site.css").read_text(encoding="utf-8")

    assert "grid-template-columns: repeat(auto-fill, minmax(8rem, 1fr));" in css
    assert (
        "@media (min-width: 64rem) {\n"
        "  .headline {\n"
        "    grid-template-columns: unset;\n"
        "    grid-auto-flow: column;\n"
        "    grid-auto-columns: minmax(0, 1fr);\n"
        "  }\n"
        "}" in css
    )
    assert (
        ".headline dd {\n"
        "  margin: 0;\n"
        "  font-size: 1.25rem;\n"
        "  font-weight: 600;\n"
        "  font-variant-numeric: tabular-nums;\n"
        "  white-space: nowrap;" in css
    )


def test_footer_and_scope_note_use_separate_lines(tmp_path: Path) -> None:
    """Target footer and card scope details each use separate paragraphs."""
    site = _site(tmp_path, "acme")
    target = (site / "acme" / "index.html").read_text(encoding="utf-8")
    landing = (site / "index.html").read_text(encoding="utf-8")
    target_footer = target.partition("<footer")[2].partition("</footer>")[0]
    landing_footer = landing.partition("<footer")[2].partition("</footer>")[0]
    assert target_footer.count("<p>") == 5
    assert landing_footer.count("<p>") == 2
    assert landing.count('<p class="scope">') == 3
    assert "Scope: public repositories of acme." in target
    assert "Excluded: archived repositories, forks." in target_footer
    assert "Included: templates." in target_footer


def test_hostile_login_and_repository_are_escaped(tmp_path: Path) -> None:
    _seed(tmp_path / "cache", "acme", HOSTILE_REPO, HOSTILE_LOGIN)
    result = _run(tmp_path, "site", "acme")
    assert result.exit_code == 0, result.output
    text = (tmp_path / "site" / "acme" / "index.html").read_text(encoding="utf-8")
    assert HOSTILE_LOGIN not in text
    assert "<script>alert(1)" not in text
    assert "&lt;img src=x onerror=1&gt;" in text
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in text
    assert not any(tag == "img" for tag, _ in _Page(text).tags)


def test_target_page_tables_tabs_and_notes(tmp_path: Path) -> None:
    site = _site(tmp_path, "acme")
    text = (site / "acme" / "index.html").read_text(encoding="utf-8")
    page = _Page(text)
    assert "Members are people whose membership of acme is public on GitHub" in text
    assert "configuration names as members" not in text
    rows = [a for a in page.find("tr") if "data-class" in a]
    assert {a["data-class"] for a in rows} == {"member", "external_bot"}
    radios = [a for a in page.find("input") if a.get("type") == "radio"]
    assert len(radios) == len(METRICS) * len(VIEWS)
    assert sum("checked" in a for a in radios) == len(METRICS)
    images = page.find("img")
    assert len(images) == len(METRICS) * len(VIEWS)
    assert "loading" not in images[0]
    assert all(img.get("loading") == "lazy" for img in images[1:])
    assert all(img["width"] == "16" and img["height"] == "9" for img in images)
    assert "acme" in (images[0]["alt"] or "")
    assert "1 opened" in (images[0]["alt"] or "")
    assert "GitHub lists workflow runs for about a year" in text
    boxes = [a for a in page.find("input") if a.get("type") == "checkbox"]
    assert {a.get("value") for a in boxes} == {"org_bot", "external_bot"}
    assert not any("checked" in a for a in boxes)


@pytest.mark.parametrize("svg", [True, False])
def test_svg_is_linked_beside_the_master_when_on(tmp_path: Path, svg: bool) -> None:
    _seed(tmp_path / "cache", "acme", "acme/a", "alice")
    _charts(tmp_path / "site", "acme")
    img = tmp_path / "site" / "acme" / "img"
    (img / "issues-member.svg").write_text("<svg/>", encoding="utf-8")
    config = json.dumps({"targets": [{"owner": "acme"}], "render": {"svg": svg}})
    result = _run(tmp_path, "site", "acme", extra=("--config-data", config))
    assert result.exit_code == 0, result.output
    page = _Page((tmp_path / "site" / "acme" / "index.html").read_text("utf-8"))
    links = [a["href"] for a in page.find("a")]
    assert ("img/issues-member.svg" in links) is svg
    assert links.count("img/issues-member.png") == (2 if svg else 1)
    sources = [tag["src"] or "" for tag in page.find("img")]
    assert not any(src.endswith(".svg") for src in sources)
    landing = (tmp_path / "site" / "index.html").read_text("utf-8")
    assert ".svg" not in landing


def test_missing_charts_and_data_are_named_not_linked(tmp_path: Path) -> None:
    site = _site(tmp_path, "acme", charts=False, export=False)
    text = (site / "acme" / "index.html").read_text(encoding="utf-8")
    assert not _Page(text).find("img")
    assert "github-statistics render" in text
    assert "github-statistics export" in text
    assert "data/" not in text


def test_downloads_link_export_documents_alone(tmp_path: Path) -> None:
    _seed(tmp_path / "cache", "acme", "acme/a", "alice")
    assert _run(tmp_path, "export", "acme").exit_code == 0
    data = tmp_path / "site" / "acme" / "data"
    exported = sorted(path.name for path in data.iterdir())
    (data / "contributors.csv").write_text("login\nstale\n", encoding="utf-8")
    (data / "purged.json").write_text("{}", encoding="utf-8")
    result = _run(tmp_path, "site", "acme")
    assert result.exit_code == 0, result.output
    text = (tmp_path / "site" / "acme" / "index.html").read_text(encoding="utf-8")
    links = [a["href"] or "" for a in _Page(text).find("a")]
    assert sorted(h[5:] for h in links if h.startswith("data/")) == exported


def test_single_target_site(tmp_path: Path) -> None:
    site = _site(tmp_path, "acme")
    assert sorted(p.relative_to(site).as_posix() for p in _pages(site)) == [
        "acme/index.html",
        "index.html",
    ]


def test_footer_date_comes_from_now_and_script_holds_no_data(tmp_path: Path) -> None:
    from github_statistics.config import Config, Target
    from github_statistics.config.models import Window
    from github_statistics.series import (
        build_leaderboard,
        build_repositories,
        build_series,
    )
    from github_statistics.site import SiteTarget, build_site
    from github_statistics.store import Store, store_path

    _seed(tmp_path / "cache", "acme", "acme/a", HOSTILE_LOGIN)
    target = Target("acme")
    config = Config(targets=(target,), window=Window(days=10))
    path = store_path(tmp_path / "cache", "api.github.com", "acme")
    with Store(path) as store:
        built = SiteTarget(
            target,
            build_series(store, config, target, until=UNTIL),
            build_leaderboard(store, config, target, until=UNTIL),
            build_repositories(store, config, target, until=UNTIL),
            merged=1,
        )
    written = build_site([built], config, tmp_path / "out", now=NOW)
    assert tmp_path / "out" / "acme" / "index.html" in written
    text = (tmp_path / "out" / "acme" / "index.html").read_text(encoding="utf-8")
    assert "2026-03-11" in text
    assert "06:30" not in text
    script = (tmp_path / "out" / "assets" / "site.js").read_text(encoding="utf-8")
    assert not script.startswith("\n")
    assert "SPDX" not in script
    assert "onerror" not in script
    assert "simpleDatatables.DataTable" in script
    assert "perPage: 50" in script
    assert "perPageSelect: [25, 50, 100, 250]" in script


def test_site_page_size_zero_disables_paging_and_keeps_all_rows(
    tmp_path: Path,
) -> None:
    """A zero page size shows every contributor and repository without paging."""
    _seed(tmp_path / "cache", "acme", "acme/a", "alice")
    config = json.dumps({"targets": [{"owner": "acme"}], "site": {"per_page": 0}})

    result = _run(tmp_path, "site", "acme", extra=("--config-data", config))

    assert result.exit_code == 0, result.output
    script = (tmp_path / "site" / "assets" / "site.js").read_text("utf-8")
    text = (tmp_path / "site" / "acme" / "index.html").read_text("utf-8")
    page = _Page(text)
    assert "paging: false" in script
    assert "perPageSelect" not in script
    assert sum(tag == "tr" for tag, _ in page.tags) == 5
    assert "alice" in text
    assert "acme/a" in text


def test_site_page_size_adds_the_configured_value_to_selector(tmp_path: Path) -> None:
    """A positive page size is selected initially and offered in the selector."""
    _seed(tmp_path / "cache", "acme", "acme/a", "alice")
    config = json.dumps({"targets": [{"owner": "acme"}], "site": {"per_page": 75}})

    result = _run(tmp_path, "site", "acme", extra=("--config-data", config))

    assert result.exit_code == 0, result.output
    script = (tmp_path / "site" / "assets" / "site.js").read_text("utf-8")
    assert "perPage: 75" in script
    assert "perPageSelect: [25, 50, 75, 100, 250]" in script


def test_membership_note_follows_the_identity_lists(tmp_path: Path) -> None:
    from github_statistics.config import Config, Identities, Target, resolve_identities
    from github_statistics.config.models import Window
    from github_statistics.series import (
        build_leaderboard,
        build_repositories,
        build_series,
    )
    from github_statistics.site import SiteTarget, build_site
    from github_statistics.store import Store, store_path

    _seed(tmp_path / "cache", "acme", "acme/a", "alice")
    target = Target(
        "acme", identities=Identities(members=("bob",), member_orgs=("acme", "labs"))
    )
    config = Config(targets=(target,), window=Window(days=10))
    identities = resolve_identities(target, config)
    path = store_path(tmp_path / "cache", "api.github.com", "acme")
    with Store(path) as store:
        built = SiteTarget(
            target,
            build_series(store, config, target, until=UNTIL),
            build_leaderboard(store, config, target, until=UNTIL),
            build_repositories(store, config, target, until=UNTIL),
            merged=1,
            identities=identities,
        )
    build_site([built], config, tmp_path / "out", now=NOW)
    text = (tmp_path / "out" / "acme" / "index.html").read_text(encoding="utf-8")
    assert "membership of acme or labs is public on GitHub" in text
    assert "configuration names as members" in text
    assert "bob" not in text
    assert "If acme is a user rather than an organisation" in text


def test_headline_counts_merges_by_deleted_accounts(tmp_path: Path) -> None:
    from github_statistics.store import Item, Store, store_path

    _seed(tmp_path / "cache", "acme", "acme/a", "alice")
    with Store(store_path(tmp_path / "cache", "api.github.com", "acme")) as store:
        store.upsert_items(
            [
                Item(
                    repo="acme/a",
                    number=2,
                    node_id="PR_ghost",
                    kind="pr",
                    created_at=_at(4),
                    closed_at=_at(5),
                    merged_at=_at(5),
                    author=None,
                    author_type=None,
                    updated_at=_at(5),
                )
            ]
        )
    result = _run(tmp_path, "site", "acme")
    assert result.exit_code == 0, result.output
    text = (tmp_path / "site" / "index.html").read_text(encoding="utf-8")
    assert "<dt>Pull requests opened</dt><dd>2</dd>" in text
    assert "<dt>Pull requests merged</dt><dd>2</dd>" in text


def test_scope_rule_names_both_include_and_exclude(tmp_path: Path) -> None:
    from github_statistics.config import Config, Target
    from github_statistics.config.models import Window
    from github_statistics.series import build_repositories, build_series
    from github_statistics.site import SiteTarget, build_site
    from github_statistics.store import Store, store_path

    _seed(tmp_path / "cache", "ACME", "ACME/a", "alice")
    target = Target("ACME", include=("a*",), exclude=("ab",), scan_archived=True)
    config = Config(targets=(target,), window=Window(days=10))
    path = store_path(tmp_path / "cache", "api.github.com", "ACME")
    with Store(path) as store:
        built = SiteTarget(
            target,
            build_series(store, config, target, until=UNTIL),
            [],
            build_repositories(store, config, target, until=UNTIL),
            merged=0,
        )
    build_site([built], config, tmp_path / "out", now=NOW)
    for page in ("index.html", "acme/index.html"):
        text = (tmp_path / "out" / page).read_text(encoding="utf-8")
        assert "Scope: public repositories of ACME matching a*." in text, page
        assert "Excluded: ab, forks." in text, page
        assert "Included: archived repositories, templates." in text, page


def test_scope_rule_for_exact_names_drops_the_toggles(tmp_path: Path) -> None:
    from github_statistics.config import Config, Target
    from github_statistics.config.models import Window
    from github_statistics.series import build_repositories, build_series
    from github_statistics.site import SiteTarget, build_site
    from github_statistics.store import Store, store_path

    _seed(tmp_path / "cache", "acme", "acme/a", "alice")
    target = Target("acme", include=("a",))
    config = Config(targets=(target,), window=Window(days=10))
    path = store_path(tmp_path / "cache", "api.github.com", "acme")
    with Store(path) as store:
        built = SiteTarget(
            target,
            build_series(store, config, target, until=UNTIL),
            [],
            build_repositories(store, config, target, until=UNTIL),
            merged=0,
        )
    build_site([built], config, tmp_path / "out", now=NOW)
    for page in ("index.html", "acme/index.html"):
        text = (tmp_path / "out" / page).read_text(encoding="utf-8")
        assert "Scope: public repositories of acme matching a." in text, page
        assert "Included: archived repositories, forks, templates." in text, page
        assert "Excluded:" not in text, page
        assert "left out" not in text, page


def test_scope_rule_omits_empty_included_line() -> None:
    """Do not render an Included line when every repository kind is excluded."""
    from github_statistics.config import Target
    from github_statistics.site.build import _scope_rule

    scope, excluded, included = _scope_rule(
        Target(
            "acme",
            exclude=("private",),
            scan_archived=False,
            scan_forks=False,
            scan_templates=False,
        )
    )

    assert scope == "Scope: public repositories of acme."
    assert excluded == ("Excluded: private, archived repositories, forks, templates.")
    assert included is None


def test_landing_card_names_each_missing_chart(tmp_path: Path) -> None:
    _seed(tmp_path / "cache", "acme", "acme/a", "alice")
    _charts(tmp_path / "site", "acme")
    for stale in (tmp_path / "site" / "acme" / "img").glob("issues-all*.png"):
        stale.unlink()
    result = _run(tmp_path, "site", "acme")
    assert result.exit_code == 0, result.output
    text = (tmp_path / "site" / "index.html").read_text(encoding="utf-8")
    assert "No issues chart yet: run <code>github-statistics render</code>" in text
    assert "No pull requests chart yet" not in text
    assert len(_Page(text).find("img")) == len(METRICS) - 1


def test_landing_card_without_the_all_class_names_classes(tmp_path: Path) -> None:
    from github_statistics.config import Config, Target
    from github_statistics.config.models import Window
    from github_statistics.series import build_repositories, build_series
    from github_statistics.site import SiteTarget, build_site
    from github_statistics.store import Store, store_path

    _seed(tmp_path / "cache", "acme", "acme/a", "alice")
    _charts(tmp_path / "out", "acme")
    target = Target("acme")
    config = Config(targets=(target,), window=Window(days=10), classes=("member",))
    path = store_path(tmp_path / "cache", "api.github.com", "acme")
    with Store(path) as store:
        built = SiteTarget(
            target,
            build_series(store, config, target, until=UNTIL),
            [],
            build_repositories(store, config, target, until=UNTIL),
            merged=0,
        )
    build_site([built], config, tmp_path / "out", now=NOW)
    text = (tmp_path / "out" / "index.html").read_text(encoding="utf-8")
    assert "github-statistics render" not in text
    assert "add <code>all</code> to <code>classes</code>" in text
    assert not _Page(text).find("img")


def test_site_command_fails_without_a_store(tmp_path: Path) -> None:
    result = _run(tmp_path, "site", "acme")
    assert result.exit_code == 1
    assert "no store for acme" in result.output
    assert not (tmp_path / "site").exists()


def test_site_command_refuses_a_selection_narrower_than_the_store(
    tmp_path: Path,
) -> None:
    from github_statistics.cli import app

    _seed(tmp_path / "cache", "acme", "acme/a", "alice")
    result = runner.invoke(
        app,
        [
            "site",
            "--repo",
            "acme/b",
            "--days",
            "10",
            "--until",
            UNTIL.isoformat(),
            "--cache-dir",
            str(tmp_path / "cache"),
            "--output-dir",
            str(tmp_path / "site"),
        ],
    )
    assert result.exit_code == 1
    assert "acme/a" in result.output
    assert not (tmp_path / "site").exists()


def test_package_holds_every_template_and_asset() -> None:
    from importlib.resources import files

    from github_statistics.site import build

    package = files("github_statistics.site")
    for name in build.TEMPLATES:
        assert (package / "templates" / name).is_file(), name
    for name in build.ASSETS:
        assert (package / "assets" / name).is_file(), name


def _coverage_pages(
    tmp_path: Path,
    coverage: dict[str, str],
    *,
    horizon: date | None = None,
    job_runs: tuple[int, int] | None = None,
    runs_partial: bool | None = None,
    charts: tuple[str, ...] = (),
) -> tuple[str, str]:
    """The landing and target pages of a ten-day series with ``coverage``.

    ``coverage`` gives each charted metric's grades, one letter a day:
    ``c`` complete, ``p`` partial, ``n`` none. Every series counts one
    a day in every view; ``charts`` names the chart stems to stand in.
    """
    from html import unescape

    from github_statistics.config import Config, Target
    from github_statistics.config.models import Window
    from github_statistics.render.charts import VIEW_LABELS
    from github_statistics.render.model import Coverage
    from github_statistics.series import TargetSeries
    from github_statistics.series.daily import SERIES, window
    from github_statistics.site import SiteTarget, build_site

    grades = {"c": Coverage.COMPLETE, "p": Coverage.PARTIAL, "n": Coverage.NONE}
    days = window(10, UNTIL)
    series = TargetSeries(
        owner="acme",
        days=days,
        counts={
            (metric, key, view): (1,) * len(days)
            for metric in coverage
            for key in SERIES[metric]
            for view in VIEW_LABELS
        },
        coverage={
            metric: tuple(grades[letter] for letter in letters)
            for metric, letters in coverage.items()
        },
        repositories=(1,) * len(days),
        unclassified_bots=(),
    )
    target = Target("acme")
    config = Config(targets=(target,), window=Window(days=10))
    out = tmp_path / "out"
    if charts:
        from PIL import Image

        (out / "acme" / "img").mkdir(parents=True)
        for stem in charts:
            Image.new("RGB", (32, 18)).save(out / "acme" / "img" / f"{stem}.png")
    site = SiteTarget(
        target,
        series,
        [],
        [],
        10,
        runs_horizon=horizon,
        job_runs=job_runs,
        runs_partial=runs_partial,
    )
    build_site([site], config, out, now=NOW)
    landing, page = (
        unescape((out / name).read_text(encoding="utf-8"))
        for name in ("index.html", "acme/index.html")
    )
    return landing, page


@pytest.mark.xfail(strict=True)
def test_card_and_page_show_coverage_per_metric(tmp_path: Path) -> None:
    pages = _coverage_pages(
        tmp_path,
        {"pull_requests": "c" * 10, "issues": "c" * 10, "workflows": "nnnn" + "p" * 6},
        horizon=date(2026, 3, 5),
        charts=("workflows-all",),
    )
    for text in pages:
        assert "<li>Pull requests: 10 of 10 days complete</li>" in text
        assert "<li>Issues: 10 of 10 days complete</li>" in text
        assert (
            "<li>Workflows: 0 of 6 days complete"
            " (4 days before GitHub's run history)</li>"
        ) in text
        assert "Days covered" not in text
    assert "<dt>Pull requests opened</dt><dd>10</dd>" in pages[0]
    assert (
        '<dt>Workflow runs</dt><dd><abbr title="at least" '
        'aria-label="at least">≥</abbr> 10</dd>'
    ) in pages[0]
    assert "at least 10 runs" in next(
        image["alt"] or "" for image in _Page(pages[0]).find("img")
    )


@pytest.mark.xfail(strict=True)
def test_jobs_say_how_many_runs_they_were_counted_for(tmp_path: Path) -> None:
    coverage = {"workflows": "c" * 10}
    stems = ("workflows-all", "workflows-member")
    partial, _ = _coverage_pages(
        tmp_path / "partial", coverage, job_runs=(3, 8), charts=stems
    )
    complete, _ = _coverage_pages(tmp_path / "complete", coverage, job_runs=(8, 8))
    assert (
        '<dt>Jobs</dt><dd title="counted for 3 of 8 runs">'
        '<abbr title="at least" aria-label="at least">≥</abbr> 10</dd>'
    ) in partial
    assert "<dt>Workflow runs</dt><dd>10</dd>" in partial
    assert "10 runs, 10 jobs (counted for 3 of 8 runs)" in partial
    assert "<dt>Jobs</dt><dd>10</dd>" in complete
    _, page = _coverage_pages(
        tmp_path / "page", coverage, job_runs=(3, 8), charts=stems
    )
    assert "10 runs, at least 10 jobs" in page


@pytest.mark.xfail(strict=True)
def test_counted_jobs_are_a_lower_bound_only_where_runs_are(tmp_path: Path) -> None:
    coverage = {"workflows": "c" * 9 + "p"}
    counted, _ = _coverage_pages(
        tmp_path / "counted", coverage, job_runs=(8, 8), runs_partial=False
    )
    assert "<dt>Jobs</dt><dd>10</dd>" in counted
    assert (
        '<dt>Workflow runs</dt><dd><abbr title="at least" '
        'aria-label="at least">≥</abbr> 10</dd>'
    ) in counted
    missing, _ = _coverage_pages(
        tmp_path / "missing", coverage, job_runs=(8, 8), runs_partial=True
    )
    assert (
        '<dt>Jobs</dt><dd><abbr title="at least" aria-label="at least">≥</abbr> 10</dd>'
    ) in missing


@pytest.mark.xfail(strict=True)
def test_a_metric_with_a_partial_day_shows_lower_bounds(tmp_path: Path) -> None:
    card, _ = _coverage_pages(
        tmp_path, {"pull_requests": "c" * 9 + "p", "issues": "c" * 10}
    )
    assert (
        '<dt>Pull requests opened</dt><dd><abbr title="at least" '
        'aria-label="at least">≥</abbr> 10</dd>'
    ) in card
    assert (
        '<dt>Pull requests merged</dt><dd><abbr title="at least" '
        'aria-label="at least">≥</abbr> 10</dd>'
    ) in card
    assert "<dt>Issues opened</dt><dd>10</dd>" in card
    assert "<li>Pull requests: 9 of 10 days complete</li>" in card


def test_no_horizon_note_without_workflows(tmp_path: Path) -> None:
    pages = _coverage_pages(
        tmp_path,
        {"pull_requests": "c" * 10, "issues": "c" * 10},
        horizon=date(2026, 3, 5),
    )
    for text in pages:
        assert "run history" not in text
        assert "<li>Issues: 10 of 10 days complete</li>" in text


@pytest.mark.xfail(strict=True)
def test_site_command_reads_the_horizon_and_job_counts(tmp_path: Path) -> None:
    from github_statistics.store import Run, Store, store_path

    def run(run_id: int, actor: str, event: str, jobs: int | None) -> Run:
        return Run(
            id=run_id,
            node_id=f"WFR_{run_id}",
            repo="acme/a",
            workflow_path=".github/workflows/ci.yaml",
            event=event,
            status="completed",
            conclusion="success",
            created_at=_at(2),
            actor=actor,
            actor_type="User",
            attempt=1,
            jobs=jobs,
        )

    _seed(tmp_path / "cache", "acme", "acme/a", "alice")
    with Store(store_path(tmp_path / "cache", "api.github.com", "acme")) as store:
        store.upsert_runs(
            [
                run(1, "alice", "push", None),
                run(2, "Spam", "push", None),
                run(3, "spam", "schedule", 2),
            ]
        )
    result = _run(tmp_path, "site", "acme", extra=("--ignore-logins", "spam"))
    assert result.exit_code == 0, result.output
    text = (tmp_path / "site" / "index.html").read_text(encoding="utf-8")
    assert (
        '<dt>Jobs</dt><dd title="counted for 1 of 2 runs">'
        '<abbr title="at least" aria-label="at least">≥</abbr> 2</dd>'
    ) in text
    assert "Workflows: 0 of 9 days complete (1 day before GitHub" in text


@pytest.mark.xfail(strict=True)
def test_site_command_counts_repositories_mid_sync(tmp_path: Path) -> None:
    from github_statistics.store import Store, SyncState, store_path

    _seed(tmp_path / "cache", "acme", "acme/a", "alice")
    with Store(store_path(tmp_path / "cache", "api.github.com", "acme")) as store:
        store.set_sync_state(SyncState("acme/a", "items", unfinished=True))
    result = _run(tmp_path, "site", "acme")
    assert result.exit_code == 0, result.output
    text = (tmp_path / "site" / "index.html").read_text(encoding="utf-8")
    note = "(1 repository mid-sync; their figures may mix two reads)</li>"
    assert f"Pull requests: 5 of 10 days complete {note}" in text
    assert (
        '<dt>Pull requests opened</dt><dd><abbr title="at least" '
        'aria-label="at least">≥</abbr> 1</dd>'
    ) in text


def test_site_command_gives_plain_jobs_when_only_ignored_runs_lack_counts(
    tmp_path: Path,
) -> None:
    from github_statistics.collect import RUNS_METRIC
    from github_statistics.store import Run, Store, store_path

    def run(run_id: int, actor: str, jobs: int | None) -> Run:
        return Run(
            id=run_id,
            node_id=f"WFR_{run_id}",
            repo="acme/a",
            workflow_path=".github/workflows/ci.yaml",
            event="push",
            status="completed",
            conclusion="success",
            created_at=_at(2),
            actor=actor,
            actor_type="User",
            attempt=1,
            jobs=jobs,
        )

    _seed(tmp_path / "cache", "acme", "acme/a", "alice")
    with Store(store_path(tmp_path / "cache", "api.github.com", "acme")) as store:
        store.add_coverage("acme/a", RUNS_METRIC, date(2026, 3, 1), date(2026, 3, 5))
        store.upsert_runs([run(1, "alice", 3), run(2, "spam", None)])
    result = _run(tmp_path, "site", "acme", extra=("--ignore-logins", "spam"))
    assert result.exit_code == 0, result.output
    text = (tmp_path / "site" / "index.html").read_text(encoding="utf-8")
    assert "<dt>Jobs</dt><dd>3</dd>" in text


def test_reviews_read_as_lower_bounds_while_mid_sync() -> None:
    from types import SimpleNamespace

    from github_statistics.render.model import Coverage
    from github_statistics.site.coverage import coverage_lines, figure

    complete = (Coverage.COMPLETE,) * 3
    series = SimpleNamespace(days=(), coverage={"reviews": complete})
    site: Any = SimpleNamespace(
        series=series, mid_sync=2, runs_horizon=None, job_runs=None
    )
    note = " (2 repositories mid-sync; their figures may mix two reads)"
    assert coverage_lines(site) == [("Reviews", f"3 of 3 days complete{note}")]
    assert figure(site, "reviews", 4, "approved") == "at least 4 approved"


def _repository_site(tmp_path: Path, *extra: str) -> Path:
    """Render, export and build ``acme``: ``a`` has a pull request, ``b`` a run.

    ``quiet`` is in scope with no activity; ``extra`` goes to each command.
    """
    from github_statistics.collect import RUNS_METRIC
    from github_statistics.store import Run, Store, store_path

    cache = tmp_path / "cache"
    _seed(cache, "acme", "acme/a", "alice")
    with Store(store_path(cache, "api.github.com", "acme")) as store:
        for repo in ("acme/b", "acme/quiet"):
            store.enter_scope(repo, date(2026, 3, 1))
        store.add_coverage("acme/b", RUNS_METRIC, date(2026, 3, 1), UNTIL)
        store.upsert_runs(
            [
                Run(
                    1,
                    "R1",
                    "acme/b",
                    ".github/workflows/ci.yaml",
                    "push",
                    "completed",
                    "success",
                    _at(4),
                    "bob",
                    "User",
                    1,
                    2,
                )
            ]
        )
    for command in ("render", "export", "site"):
        result = _run(tmp_path, command, "acme", extra=extra)
        assert result.exit_code == 0, result.output
    return tmp_path / "site"


def test_repository_pages_are_off_by_default(tmp_path: Path) -> None:
    site = _repository_site(tmp_path)
    assert not (site / "acme" / "repos").exists()
    assert "repos/" not in (site / "acme" / "index.html").read_text(encoding="utf-8")


def test_repository_pages_for_active_repositories(tmp_path: Path) -> None:
    started = time.monotonic()
    site = _repository_site(tmp_path, "--repository-pages")
    # Loose: a page's three charts and its documents take well under a second.
    assert time.monotonic() - started < 60
    repos = site / "acme" / "repos"
    assert sorted(path.name for path in repos.iterdir()) == ["a", "b"]
    for name in ("a", "b"):
        images = sorted(path.name for path in (repos / name / "img").iterdir())
        assert images == [f"{metric}-all-1920.png" for metric in sorted(METRICS)]
        data = sorted(path.name for path in (repos / name / "data").iterdir())
        assert data == ["coverage.json", "series.json"]
    owner = _Page((site / "acme" / "index.html").read_text(encoding="utf-8"))
    links = [a["href"] for a in owner.find("a") if "repos/" in (a["href"] or "")]
    assert links == ["repos/a/index.html", "repos/b/index.html"]
    text = (repos / "b" / "index.html").read_text(encoding="utf-8")
    page = _Page(text)
    assert "<h1>acme/b</h1>" in text
    assert 'id="repositories"' not in text
    assert "../../index.html" in [a["href"] for a in page.find("a")]
    assert [img["src"] for img in page.find("img")] == [
        f"img/{metric}-all-1920.png" for metric in METRICS
    ]
    for path in (repos / "a" / "index.html", repos / "b" / "index.html"):
        for attrs in _Page(path.read_text(encoding="utf-8")).find("a"):
            url = attrs["href"] or ""
            if not (urlsplit(url).scheme or url.startswith("#")):
                assert (path.parent / url).resolve().is_file(), (path, url)


def test_repository_page_series_and_coverage_are_its_own(tmp_path: Path) -> None:
    repos = _repository_site(tmp_path, "--repository-pages") / "acme" / "repos"
    series = json.loads((repos / "b" / "data" / "series.json").read_text())
    assert series["repository"] == "acme/b"
    metrics = series["metrics"]
    runs = metrics["workflows"]["series"]["runs"]["all"]
    assert sum(day["value"] for day in runs) == 1
    opened = metrics["pull_requests"]["series"]["opened"]["all"]
    assert sum(day["value"] for day in opened) == 0
    a_cover = json.loads((repos / "a" / "data" / "coverage.json").read_text())
    b_cover = json.loads((repos / "b" / "data" / "coverage.json").read_text())
    owner_cover = json.loads((repos.parent / "data" / "coverage.json").read_text())
    assert owner_cover["metrics"]["pull_requests"]["complete"] == []
    assert len(a_cover["metrics"]["pull_requests"]["complete"]) == 5
    assert b_cover["metrics"]["pull_requests"]["complete"] == []
    assert b_cover["metrics"]["workflows"]["complete"]
    text = (repos / "a" / "index.html").read_text(encoding="utf-8")
    assert "Pull requests: 5 of 10 days complete" in text
