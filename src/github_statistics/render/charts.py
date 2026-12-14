# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 The Linux Foundation
"""The charts of one target, from its daily series (design §8.4).

One chart per enabled metric and per view in ``classes``, written as
``<out>/<owner>/img/<metric>-<class>.png`` with one derivative per
width in ``render.derivatives``, and an SVG copy when ``render.svg``
is on. A repository page's charts go under its own directory (§8.5).
Reads no store and no clock: the generation date comes from
the ``now`` argument, so two renders on one day give identical files.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING

from github_statistics import __version__

from ..store import path_component, repository_dir
from .bars3d import render_chart
from .images import write_derivatives
from .model import ChartSpec, Coverage, RenderedChart, Series, Style
from .palette import series_colour

if TYPE_CHECKING:
    from ..config import Config, Target
    from ..series import TargetSeries

_GLOB = frozenset("*?[")
ALL_VIEW = "all"
# A repository page's charts render straight at this size (design §8.5).
DIRECT_SIZE = (1920, 1080)


@dataclass(frozen=True)
class _Metric:
    """How one metric's chart is titled and which two series it draws."""

    name: str
    title: str
    first: str
    second: str
    back_on_tie: str


_METRICS = (
    _Metric("pull_requests", "pull requests per day", "opened", "closed", "closed"),
    _Metric("issues", "issues per day", "opened", "closed", "closed"),
    _Metric("workflows", "workflow runs and jobs per day", "runs", "jobs", "jobs"),
    _Metric(
        "workflow_outcomes",
        "workflow outcomes per day",
        "succeeded",
        "failed",
        "failed",
    ),
    _Metric(
        "reviews",
        "pull request reviews per day",
        "approved",
        "changes_requested",
        "changes_requested",
    ),
)

VIEW_LABELS = {
    "all": "everyone",
    "member": "members",
    "external": "external contributors",
    "org_bot": "our bots",
    "external_bot": "external bots",
    "humans": "humans",
    "bots": "bots",
}


@dataclass(frozen=True)
class TargetChart:
    """One chart of a target: what it showed and the files it wrote."""

    metric: str
    view: str
    spec: ChartSpec
    chart: RenderedChart
    derivatives: tuple[Path, ...]

    @property
    def paths(self) -> tuple[Path, ...]:
        """The master, then each derivative, then the SVG when one was written."""
        svg = () if self.chart.svg is None else (self.chart.svg,)
        return (self.chart.path, *self.derivatives, *svg)


def _style(width: int, height: int, background: str) -> Style:
    """The style rendered at ``width`` by ``height`` pixels and ``background``.

    The renderer's geometry is fixed on its design canvas, so only the
    raster size changes, and only by a whole number of dots per inch.
    The configuration word ``transparent`` maps to matplotlib's ``none``.
    """
    base = Style()
    dpi, remainder = divmod(base.reference_dpi * width, base.canvas_width)
    if remainder or width * base.canvas_height != height * base.canvas_width or not dpi:
        raise ValueError(
            f"render size {width}x{height} must be a multiple of"
            f" {base.canvas_width // base.reference_dpi}x"
            f"{base.canvas_height // base.reference_dpi}"
        )
    return Style(
        dpi=dpi,
        background="none" if background == "transparent" else background,
    )


def _subject(target: Target) -> str:
    """The owner, or ``owner/repo`` for a target that selects one repository."""
    if len(target.include) == 1 and not _GLOB & set(target.include[0]):
        return f"{target.owner}/{target.include[0]}"
    return target.owner


def _count(count: int, one: str, many: str) -> str:
    """``1 <one>`` or ``<count> <many>``."""
    return f"{count} {one if count == 1 else many}"


def _days(count: int) -> str:
    """``1 day`` or ``<count> days``."""
    return _count(count, "day", "days")


def _footer(coverage: Sequence[Coverage], now: datetime) -> str:
    """Coverage in words, the tool version and the generation date."""
    complete = sum(day is Coverage.COMPLETE for day in coverage)
    missing = sum(day is Coverage.NONE for day in coverage)
    parts = [f"Coverage: {complete} of {_days(len(coverage))} complete"]
    if missing:
        parts.append(f"{_days(missing)} without data")
    parts.append(f"github-statistics {__version__}")
    parts.append(f"generated {now.date().isoformat()}")
    return " · ".join(parts)


def _words(key: str) -> str:
    """A series name in words: ``changes requested`` for ``changes_requested``."""
    return key.replace("_", " ")


def _series(
    series: TargetSeries, config: Config, metric: str, key: str, view: str
) -> Series:
    """One series of a chart, coloured by the palette or its override."""
    return Series(
        key=key,
        label=_words(key).capitalize(),
        colour=config.render.palette.get(key) or series_colour(key),
        values=series.values(metric, key, view),
    )


def render_target(
    series: TargetSeries,
    config: Config,
    target: Target,
    out_dir: Path,
    *,
    now: datetime,
    repo: str | None = None,
) -> list[TargetChart]:
    """Render every chart of ``target`` under ``out_dir`` and return them in order.

    Metrics run in a fixed order (pull requests, issues, workflows,
    workflow outcomes, reviews), each over the views in ``config.classes``. A
    metric off in ``config.metrics`` renders nothing; a view with no
    events still renders. With ``render.svg`` on, each chart is also
    written as ``<metric>-<class>.svg`` beside its master. A width in
    ``render.derivatives`` outside ``1..render.width`` raises
    `ValueError` before any file is written, as it would otherwise fail
    after the first charts were written.

    With ``repo``, ``series`` is that repository's and only the ``all``
    view renders, straight at 1920 pixels with no master, derivative or
    SVG, as ``<metric>-all-1920.png`` in its page's ``img`` (§8.5).
    """
    if repo is not None:
        owner_dir = Path(out_dir) / path_component(target.owner, "owner")
        layout = _Layout(
            images=repository_dir(owner_dir, repo) / "img",
            subject=repo,
            repositories=(),
            views=(ALL_VIEW,),
            style=_style(*DIRECT_SIZE, config.render.background),
            direct=True,
        )
        return _render(series, config, layout, now)
    style = _style(config.render.width, config.render.height, config.render.background)
    oversized = [
        width
        for width in config.render.derivatives
        if not 0 < width <= config.render.width
    ]
    if oversized:
        raise ValueError(
            f"render.derivatives {', '.join(map(str, oversized))} must lie"
            f" within 1..{config.render.width}, the render.width of the master"
        )
    layout = _Layout(
        images=Path(out_dir) / path_component(target.owner, "owner") / "img",
        subject=_subject(target),
        repositories=(_count(series.repositories[-1], "repository", "repositories"),),
        views=config.classes,
        style=style,
        direct=False,
    )
    return _render(series, config, layout, now)


@dataclass(frozen=True)
class _Layout:
    """Where a set of charts goes and how it reads.

    ``repositories`` holds the subtitle's repository count, if any;
    ``direct`` names each file for its width and writes no derivative
    or SVG.
    """

    images: Path
    subject: str
    repositories: tuple[str, ...]
    views: Sequence[str]
    style: Style
    direct: bool


def _render(
    series: TargetSeries, config: Config, layout: _Layout, now: datetime
) -> list[TargetChart]:
    """Render each enabled metric over the layout's views, as `render_target`."""
    images, direct = layout.images, layout.direct
    window = f"{_days(len(series.days))} to {series.days[-1].isoformat()} (UTC)"
    charts: list[TargetChart] = []
    for metric in _METRICS:
        if not getattr(config.metrics, metric.name):
            continue
        coverage = series.coverage[metric.name]
        footer = _footer(coverage, now)
        back = getattr(config.render.back_on_tie, metric.name, metric.back_on_tie)
        for view in layout.views:
            spec = ChartSpec(
                title=f"{layout.subject} — {metric.title}",
                subtitle=" · ".join(
                    (
                        window,
                        *layout.repositories,
                        VIEW_LABELS[view],
                        f"{_words(metric.first)} vs {_words(metric.second)}",
                    )
                ),
                footer=footer,
                days=series.days,
                first=_series(series, config, metric.name, metric.first, view),
                second=_series(series, config, metric.name, metric.second, view),
                coverage=coverage,
                back_on_tie=back,
            )
            stem = f"{metric.name}-{view}".replace("_", "-")
            if direct:
                stem = f"{stem}-{DIRECT_SIZE[0]}"
            svg = images / f"{stem}.svg" if config.render.svg and not direct else None
            chart = render_chart(
                spec, images / f"{stem}.png", style=layout.style, svg=svg
            )
            derivatives = (
                []
                if direct
                else write_derivatives(chart.path, config.render.derivatives)
            )
            charts.append(
                TargetChart(metric.name, view, spec, chart, tuple(derivatives))
            )
    return charts
