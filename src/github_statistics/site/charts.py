# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 The Linux Foundation
"""Chart images and their text for the site (design §8.5)."""

from __future__ import annotations

from collections.abc import Iterable
from pathlib import Path
from typing import TYPE_CHECKING, Any

from PIL import Image

from ..render.charts import VIEW_LABELS
from ..series import TargetSeries
from ..series.daily import SERIES
from .coverage import days_text, figure

if TYPE_CHECKING:
    from .build import SiteTarget

INLINE_WIDTH = 1920
HEADINGS = {
    "pull_requests": "Pull requests",
    "issues": "Issues",
    "workflows": "Workflow runs and jobs",
    "workflow_outcomes": "Workflow outcomes",
    "reviews": "Pull request reviews",
}


def _window(series: TargetSeries) -> str:
    """The window in words: its length and its first and last days."""
    days = series.days
    return (
        f"{days_text(len(days))}, {days[0].isoformat()} to {days[-1].isoformat()} (UTC)"
    )


def _total(series: TargetSeries, metric: str, key: str, view: str = "all") -> int:
    """The sum over the window of one series of one view."""
    return sum(series.values(metric, key, view))


def _chart(
    owner_dir: Path, site: SiteTarget, metric: str, view: str
) -> dict[str, Any] | None:
    """The image of one chart, its master and its text; ``None`` when not rendered.

    The image is the `INLINE_WIDTH` derivative, or the master where
    `render` wrote no derivative at that width. Paths are relative to
    the target's directory.
    """
    stem = f"{metric}-{view}".replace("_", "-")
    master = owner_dir / "img" / f"{stem}.png"
    inline = owner_dir / "img" / f"{stem}-{INLINE_WIDTH}.png"
    shown = inline if inline.is_file() else master
    if not shown.is_file():
        return None
    with Image.open(shown) as image:
        width, height = image.size
    first, second = SERIES[metric]
    series = site.series
    figures = [
        figure(
            site,
            metric,
            _total(series, metric, key, view),
            key.replace("_", " "),
            jobs=(metric, key) == ("workflows", "jobs"),
            view=view,
        )
        for key in (first, second)
    ]
    alt = (
        f"{site.repository or site.target.owner} — {HEADINGS[metric].lower()} per day,"
        f" {VIEW_LABELS[view]}, {_window(series)}: {', '.join(figures)}"
    )
    return {
        "src": f"img/{shown.name}",
        "href": f"img/{master.name}" if master.is_file() else f"img/{shown.name}",
        "width": width,
        "height": height,
        "alt": alt,
    }


def _lazy_after_first(charts: Iterable[dict[str, Any] | None]) -> None:
    """Mark every chart of a page but the first to load lazily."""
    present = [chart for chart in charts if chart is not None]
    for index, chart in enumerate(present):
        chart["lazy"] = index > 0
