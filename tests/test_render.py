# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 The Linux Foundation
"""Tests for the 2.5D chart renderer."""

from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path
from typing import Any

import pytest
from hypothesis import given
from hypothesis import strategies as st

START = date(2026, 1, 1)
SMALL_DPI = 24


def _spec(
    first: list[int],
    second: list[int],
    *,
    coverage: list[str] | None = None,
    back_on_tie: str = "closed",
) -> Any:
    """Build a chart spec over consecutive days from two value lists."""
    from github_statistics.render import ChartSpec, Coverage, Series

    count = len(first)
    states = coverage or ["complete"] * count
    return ChartSpec(
        title="Pull requests",
        subtitle="test",
        footer="footer",
        days=tuple(START + timedelta(days=i) for i in range(count)),
        first=Series("opened", "Opened", "#0072B2", tuple(first)),
        second=Series("closed", "Closed", "#E69F00", tuple(second)),
        coverage=tuple(Coverage(state) for state in states),
        back_on_tie=back_on_tie,
    )


def _small_style() -> Any:
    """A style that renders the master's picture at a tenth of its size."""
    from github_statistics.render import Style

    return Style(dpi=SMALL_DPI)


_pairs = st.integers(min_value=1, max_value=60).flatmap(
    lambda n: st.tuples(
        st.lists(st.integers(0, 10_000), min_size=n, max_size=n),
        st.lists(st.integers(0, 10_000), min_size=n, max_size=n),
        st.sampled_from(["opened", "closed"]),
    )
)


@given(_pairs)
def test_row_assignment_puts_the_larger_value_behind(
    case: tuple[list[int], list[int], str],
) -> None:
    """The back value is never smaller, each series appears once per day, ties follow back_on_tie."""
    from github_statistics.render import plan_chart

    first, second, tie = case
    plan = plan_chart(_spec(first, second, back_on_tie=tie))

    assert len(plan.back) == len(plan.front) == len(first)
    for day, (back, front) in enumerate(zip(plan.back, plan.front, strict=True)):
        assert back.day == front.day == day
        assert back.value >= front.value
        assert {back.series, front.series} == {"opened", "closed"}
        values = {"opened": first[day], "closed": second[day]}
        assert back.value == values[back.series]
        assert front.value == values[front.series]
        if first[day] == second[day]:
            assert back.series == tie


def test_ticks_are_round_and_cover_the_peak() -> None:
    """Ticks start at zero, step by a round amount and reach the largest covered value."""
    from github_statistics.render import plan_chart

    plan = plan_chart(_spec([3, 47, 12], [9, 0, 130]))

    assert plan.ticks == (0, 25, 50, 75, 100, 125, 150)
    assert plan.y_max == 150


def test_thirty_day_render_draws_three_polygons_per_bar(tmp_path: Path) -> None:
    """Each non-zero bar on a covered day is three polygons; zero values draw none."""
    from github_statistics.render import render_chart

    first = [(i * 7) % 11 for i in range(30)]
    second = [(i * 5) % 9 for i in range(30)]
    nonzero = sum(v > 0 for v in first) + sum(v > 0 for v in second)

    chart = render_chart(
        _spec(first, second), tmp_path / "chart.png", style=_small_style()
    )

    assert chart.bar_polygons == 3 * nonzero
    assert chart.gap_slabs == 0
    assert chart.legend == ("Opened", "Closed")


def test_gap_days_draw_slabs_and_partial_days_keep_bars(tmp_path: Path) -> None:
    """Gap days draw a slab per run; partial days keep their bars, no-data days lose them."""
    from github_statistics.render import Coverage, GapSpan, render_chart

    coverage = ["complete"] * 30
    coverage[4] = coverage[5] = "none"
    coverage[20] = "partial"
    values = [10] * 30

    chart = render_chart(
        _spec(values, values, coverage=coverage),
        tmp_path / "chart.png",
        style=_small_style(),
    )

    assert chart.plan.gaps == (
        GapSpan(4, 6, Coverage.NONE),
        GapSpan(20, 21, Coverage.PARTIAL),
    )
    assert chart.gap_slabs == 2
    assert chart.bar_polygons == 3 * 2 * 28
    assert chart.legend == (
        "Opened",
        "Closed",
        "no data",
        "partial data (lower bound)",
    )


def test_partial_slab_is_drawn_over_its_bars() -> None:
    """A partial slab covers its own bars, not later ones; a no-data slab lies beneath."""
    from matplotlib.figure import Figure

    from github_statistics.render import plan_chart
    from github_statistics.render.bars3d import _draw_gaps, _draw_rows
    from github_statistics.render.layout import Geometry

    style = _small_style()
    spec = _spec([4, 4, 4], [2, 2, 2], coverage=["partial", "complete", "none"])
    plan = plan_chart(spec, style)
    geo = Geometry.build(style, len(spec.days))
    ax = Figure().add_axes((0.0, 0.0, 1.0, 1.0))

    _draw_gaps(ax, plan, style, geo)
    _draw_rows(ax, spec, plan, style, geo)
    none, *rest = ax.collections
    order = sorted(rest, key=lambda artist: artist.get_zorder())
    slab = next(i for i, artist in enumerate(order) if artist.get_hatch())

    def days(artists: list[Any]) -> set[int]:
        return {
            int((min(path.vertices[:, 0]) - geo.left) // geo.pitch)
            for artist in artists
            for path in artist.get_paths()
        }

    assert none.get_zorder() < min(artist.get_zorder() for artist in rest)
    assert days(order[:slab]) == {0}
    assert days(order[slab + 1 :]) == {1}


def test_partial_days_set_the_scale_but_not_the_peaks() -> None:
    """A partial bar fits under the top tick, yet only complete days carry a peak."""
    from github_statistics.render import plan_chart

    plan = plan_chart(
        _spec([5, 90, 3], [2, 80, 4], coverage=["complete", "partial", "complete"])
    )

    assert plan.y_max >= 90
    assert {(peak.series, peak.day, peak.value) for peak in plan.peaks} == {
        ("opened", 0, 5),
        ("closed", 2, 4),
    }


def test_no_peak_without_a_complete_day() -> None:
    """A series with only partial days shows no peak label."""
    from github_statistics.render import plan_chart

    plan = plan_chart(_spec([5, 9], [2, 3], coverage=["partial", "partial"]))

    assert plan.peaks == ()


def test_legend_lists_only_the_gap_kinds_present() -> None:
    """A chart with only no-data days gains the "no data" entry alone."""
    from github_statistics.render import plan_chart

    coverage = ["complete", "none", "complete"]

    plan = plan_chart(_spec([1, 2, 3], [3, 2, 1], coverage=coverage))

    assert plan.legend == ("Opened", "Closed", "no data")


def test_two_renders_are_byte_identical(tmp_path: Path) -> None:
    """Rendering one spec twice writes the same bytes."""
    from github_statistics.render import render_chart

    spec = _spec(
        [1, 5, 3, 0, 8],
        [2, 2, 7, 1, 0],
        coverage=["complete", "none", "complete", "partial", "complete"],
    )

    a = render_chart(spec, tmp_path / "a.png", style=_small_style())
    b = render_chart(spec, tmp_path / "b.png", style=_small_style())

    assert a.path.read_bytes() == b.path.read_bytes()


def test_ambient_rc_settings_do_not_change_the_output(tmp_path: Path) -> None:
    """A caller's rcParams, such as a tight bbox, leave the PNG unchanged."""
    import matplotlib
    from PIL import Image

    from github_statistics.render import render_chart

    spec = _spec([3, 1, 4], [2, 7, 1])
    clean = render_chart(spec, tmp_path / "clean.png", style=_small_style())
    with matplotlib.rc_context(
        {"savefig.bbox": "tight", "savefig.transparent": True, "font.size": 30}
    ):
        ambient = render_chart(spec, tmp_path / "ambient.png", style=_small_style())

    with Image.open(ambient.path) as image:
        assert image.size == (ambient.width, ambient.height)
    assert ambient.path.read_bytes() == clean.path.read_bytes()


def test_render_writes_a_png_at_the_exact_path(tmp_path: Path) -> None:
    """The PNG lands at the path given, whatever its suffix."""
    from PIL import Image

    from github_statistics.render import render_chart

    spec = _spec([3, 1, 4], [2, 7, 1])
    for name in ("chart", "chart.jpg"):
        chart = render_chart(spec, tmp_path / name, style=_small_style())
        assert chart.path == tmp_path / name
        with Image.open(chart.path) as image:
            assert image.format == "PNG"
    assert not (tmp_path / "chart.png").exists()


def test_master_is_4k_and_derivatives_have_the_requested_width(tmp_path: Path) -> None:
    """The master is exactly 3840x2160; each derivative is named and sized by its width."""
    from PIL import Image

    from github_statistics.render import render_chart, write_derivatives

    chart = render_chart(
        _spec([3, 1, 4, 1, 5, 9, 2], [2, 7, 1, 8, 2, 8, 1]), tmp_path / "chart.png"
    )
    derivatives = write_derivatives(chart.path, [1920, 640])

    with Image.open(chart.path) as master:
        assert master.size == (3840, 2160)
    assert [p.name for p in derivatives] == ["chart-1920.png", "chart-640.png"]
    for path, width in zip(derivatives, (1920, 640), strict=True):
        with Image.open(path) as image:
            assert image.size == (width, width * 9 // 16)


@pytest.mark.xfail(
    strict=True, reason="transparent RGBA rendering is not implemented yet"
)
def test_transparent_master_and_derivative_keep_alpha(tmp_path: Path) -> None:
    """The master and Lanczos derivative retain transparent pixels without edge halos."""
    from PIL import Image

    from github_statistics.render import render_chart, write_derivatives

    chart = render_chart(
        _spec([3, 1, 4], [2, 7, 1]),
        tmp_path / "chart.png",
        style=_small_style(),
    )
    derivative = write_derivatives(chart.path, [192])[0]
    with Image.open(chart.path) as master, Image.open(derivative) as downscaled:
        assert master.mode == downscaled.mode == "RGBA"
        assert master.getpixel((0, 0)) == downscaled.getpixel((0, 0)) == (0, 0, 0, 0)

    source = Image.new("RGBA", (8, 8), (255, 255, 255, 0))
    for x in range(4):
        for y in range(8):
            source.putpixel((x, y), (220, 30, 10, 255))
    source_path = tmp_path / "source.png"
    source.save(source_path)
    edge = write_derivatives(source_path, [4])[0]
    with Image.open(edge) as image:
        partial = [
            pixel
            for pixel in image.getdata()
            if isinstance(pixel, tuple) and len(pixel) == 4 and 0 < pixel[3] < 255
        ]
    assert partial
    assert all(
        red > 200 and green < 40 and blue < 20 for red, green, blue, _ in partial
    )


@pytest.mark.xfail(strict=True, reason="neutral chart furniture is not implemented yet")
def test_chart_text_and_furniture_use_neutral_colours() -> None:
    """Chart text is #767676 and translucent furniture uses neutral greys."""
    from github_statistics.render.model import Style

    style = Style()

    assert style.text == style.muted == "#767676"
    assert style.floor == style.wall == style.gridline == "#808080"
    assert getattr(style, "floor_alpha", 1) <= 0.12
    assert getattr(style, "wall_alpha", 1) <= 0.12
    assert 0.25 <= getattr(style, "gridline_alpha", 0) <= 0.6


@pytest.mark.xfail(strict=True, reason="peak labels need clear chart backgrounds")
def test_peak_labels_do_not_overlap_wall_pixels(tmp_path: Path) -> None:
    """Peak annotations have no translucent wall beneath their text bounds."""
    from math import ceil, floor

    from PIL import Image

    from github_statistics.render import Style, render_chart
    from github_statistics.render.layout import Geometry

    first = [7, 0, 0, 0, 0, 0, 0]
    style = Style()
    chart = render_chart(
        _spec(first, [0] * len(first)), tmp_path / "chart.png", style=style
    )
    label = chart.peak_labels[0]
    x0, x1 = ceil(label.box.x0 + 2), floor(label.box.x1 - 2)
    y0 = ceil(chart.height - label.box.y1 + 2)
    y1 = floor(chart.height - label.box.y0 - 2)
    geo = Geometry.build(style, len(first))
    sample_x = round(geo.right + geo.floor_dx - 3)
    sample_y = round(
        chart.height - (geo.bottom + geo.floor_dy + 3 * geo.scale(chart.plan.y_max))
    )

    with Image.open(chart.path) as image:
        wall_pixel = image.getpixel((sample_x, sample_y))
        pixels = image.crop((x0, y0, x1, y1)).get_flattened_data()

    assert wall_pixel not in pixels


def test_opaque_chart_background_is_preserved(tmp_path: Path) -> None:
    """An explicit colour background produces opaque pixels of that colour."""
    from PIL import Image

    from github_statistics.render import render_chart
    from github_statistics.render.model import Style

    chart = render_chart(
        _spec([1], [2]),
        tmp_path / "chart.png",
        style=Style(dpi=SMALL_DPI, background="#123456"),
    )

    with Image.open(chart.path) as image:
        assert image.mode == "RGBA"
        assert image.getpixel((0, 0)) == (18, 52, 86, 255)


# Measured at 3840x2160 for the chart below; the bound sits 25% above it.
SVG_MEASURED_BYTES = 593_878
SVG_BOUND_BYTES = SVG_MEASURED_BYTES * 5 // 4


def test_year_with_gaps_writes_a_small_reproducible_svg(tmp_path: Path) -> None:
    """A 365-day chart with gaps writes well-formed SVG, every bar and slab, within the size bound."""
    import xml.etree.ElementTree as ET

    from matplotlib.colors import to_hex

    from github_statistics.render import Style, render_chart
    from github_statistics.render.furniture import shade

    n = 365
    coverage = ["complete"] * n
    coverage[40:52] = ["none"] * 12
    coverage[200:203] = ["none"] * 3
    coverage[300] = "partial"
    spec = _spec(
        [(day * 37) % 50 for day in range(n)],
        [(day * 53) % 40 for day in range(n)],
        coverage=coverage,
    )

    chart = render_chart(spec, tmp_path / "a.png", svg=tmp_path / "a.svg")
    again = render_chart(spec, tmp_path / "b.png", svg=tmp_path / "b.svg")

    assert chart.svg == tmp_path / "a.svg"
    data = (tmp_path / "a.svg").read_bytes()
    assert data == (tmp_path / "b.svg").read_bytes()
    assert again.path.read_bytes() == chart.path.read_bytes()
    assert len(data) <= SVG_BOUND_BYTES
    assert b"<image" not in data
    assert b"Gradient" not in data
    root = ET.fromstring(data)
    ns = "{http://www.w3.org/2000/svg}"
    assert root.tag == f"{ns}svg"
    assert len(root.findall(f".//{ns}pattern")) == 2
    assert root.find(f".//{ns}text") is None
    style = Style()
    faces = {
        to_hex(shade(series.colour, factor))
        for series in (spec.first, spec.second)
        for factor in (style.side_shade, style.top_shade, style.front_shade)
    }
    fills = [
        path.get("style", "").split(";")[0].removeprefix("fill: ")
        for path in root.iter(f"{ns}path")
    ]
    # Each legend swatch draws three faces: two series swatches, then
    # one hatched swatch per gap kind.
    gap_kinds = len(chart.legend) - 2
    assert chart.gap_slabs == 3
    assert sum(fill in faces for fill in fills) == chart.bar_polygons + 3 * 2
    assert chart.bar_polygons == 3 * sum(
        value > 0 and state != "none"
        for values in (spec.first.values, spec.second.values)
        for value, state in zip(values, coverage, strict=True)
    )
    assert sum(fill.startswith("url(#h") for fill in fills) == 3 * (
        chart.gap_slabs + gap_kinds
    )


def test_derivative_wider_than_master_is_rejected(tmp_path: Path) -> None:
    """Upscaling is refused."""
    from github_statistics.render import render_chart, write_derivatives

    chart = render_chart(_spec([1], [2]), tmp_path / "chart.png", style=_small_style())

    with pytest.raises(ValueError, match="outside"):
        write_derivatives(chart.path, [chart.width + 1])


@pytest.mark.parametrize(
    ("first", "second", "coverage", "polygons", "slabs"),
    [
        pytest.param([0] * 14, [0] * 14, None, 0, 0, id="all-zero"),
        pytest.param([4], [6], None, 6, 0, id="single-day"),
        pytest.param([3] * 730, [0] * 730, None, 3 * 730, 0, id="730-days"),
        pytest.param([5] * 10, [6] * 10, ["none"] * 10, 0, 1, id="all-gaps"),
    ],
)
def test_edge_cases_render(
    tmp_path: Path,
    first: list[int],
    second: list[int],
    coverage: list[str] | None,
    polygons: int,
    slabs: int,
) -> None:
    """Degenerate windows still render, with a positive scale."""
    from github_statistics.render import render_chart

    chart = render_chart(
        _spec(first, second, coverage=coverage),
        tmp_path / "chart.png",
        style=_small_style(),
    )

    assert chart.path.stat().st_size > 0
    assert chart.bar_polygons == polygons
    assert chart.gap_slabs == slabs
    assert chart.plan.y_max > 0


@pytest.mark.parametrize("peak_day", [0, 180, 322, 364])
def test_peak_labels_clear_the_legend(tmp_path: Path, peak_day: int) -> None:
    """Peak labels clear a four-entry legend and each other, even on the last days."""
    from github_statistics.render import render_chart

    first = [0] * 365
    first[peak_day] = 10
    second = [0] * 365
    second[364 - peak_day] = 4
    coverage = ["complete"] * 365
    coverage[100] = "none"
    coverage[101] = "partial"
    chart = render_chart(
        _spec(first, second, coverage=coverage),
        tmp_path / "chart.png",
        style=_small_style(),
    )

    assert len(chart.legend) == 4
    assert len(chart.peak_labels) == 2
    for label in chart.peak_labels:
        assert not label.box.overlaps(chart.legend_box)
    one, two = (label.box for label in chart.peak_labels)
    assert not one.overlaps(two)


@pytest.mark.parametrize("days", [30, 365])
def test_peak_labels_clear_taller_neighbours(tmp_path: Path, days: int) -> None:
    """A low peak among taller bars of the other series is labelled above them."""
    from github_statistics.render import render_chart
    from github_statistics.render.layout import Geometry

    peak_day = days // 2
    first = [0] * days
    first[peak_day] = 10
    second = [0] * days
    for day in range(max(peak_day - 10, 0), min(peak_day + 11, days)):
        if day != peak_day:
            second[day] = 100
    style = _small_style()
    chart = render_chart(_spec(first, second), tmp_path / "chart.png", style=style)

    geo = Geometry.build(style, days)
    scale = geo.scale(chart.plan.y_max)
    assert len(chart.peak_labels) == 2
    for label in chart.peak_labels:
        for row, bars in ((1, chart.plan.back), (0, chart.plan.front)):
            for bar in bars:
                left, base = geo.bar_origin(bar.day, row)
                if (
                    bar.value
                    and left < label.box.x1
                    and label.box.x0 < left + geo.width + geo.dx
                ):
                    assert label.box.y0 >= base + bar.value * scale + geo.dy


@pytest.mark.parametrize(("wide", "narrow"), [(50, 72), (72, 50)])
def test_peak_labels_of_unequal_width_stack(
    tmp_path: Path, wide: int, narrow: int
) -> None:
    """A narrow label near a wider one stacks clear of it, in either order."""
    from github_statistics.render import render_chart

    first = [0] * 365
    first[wide] = 100_000
    first[narrow] = 99_999
    second = [0] * 365
    second[narrow] = 1
    chart = render_chart(
        _spec(first, second), tmp_path / "chart.png", style=_small_style()
    )

    assert len(chart.peak_labels) == 2
    one, two = (label.box for label in chart.peak_labels)
    assert not one.overlaps(two)


@pytest.mark.parametrize("days", [7, 90, 365, 730])
def test_month_labels_do_not_collide(days: int) -> None:
    """Month labels thin out so neighbours stay at least a label apart."""
    from github_statistics.render import Style, plan_chart

    style = Style()
    plan = plan_chart(_spec([1] * days, [2] * days), style)
    pitch = (style.canvas_width - style.margin_left - style.margin_right) / days
    label_px = len("Mmm YYYY") * 0.62 * style.month_pt * style.reference_dpi / 72

    assert plan.month_labels
    centres = [label.centre * pitch for label in plan.month_labels]
    assert all(b - a >= label_px for a, b in zip(centres, centres[1:], strict=False))


def test_spec_rejects_days_that_are_not_consecutive() -> None:
    """A window with a missing day is an error, not a silently squashed chart."""
    from github_statistics.render import ChartSpec, Coverage, Series

    with pytest.raises(ValueError, match="consecutive"):
        ChartSpec(
            title="t",
            subtitle="s",
            footer="f",
            days=(START, START + timedelta(days=2)),
            first=Series("opened", "Opened", "#0072B2", (1, 2)),
            second=Series("closed", "Closed", "#E69F00", (2, 1)),
            coverage=(Coverage.COMPLETE, Coverage.COMPLETE),
            back_on_tie="closed",
        )


@pytest.mark.parametrize("gap", ["none", "partial"])
@pytest.mark.xfail(strict=True, reason="peak labels can overlap gap slabs")
def test_peak_labels_clear_gap_slabs(tmp_path: Path, gap: str) -> None:
    """Low-peak labels clear both no-data and partial-data slabs."""
    from github_statistics.render import Style, render_chart
    from github_statistics.render.layout import Geometry

    first = [0] * 365
    first[0] = 1
    second = [0] * 365
    second[100] = 1_000
    coverage = ["complete"] * 365
    coverage[1] = gap
    style = Style()
    chart = render_chart(
        _spec(first, second, coverage=coverage),
        tmp_path / "chart.png",
        style=style,
    )

    geo = Geometry.build(style, len(first))
    label = next(label for label in chart.peak_labels if label.series == "opened")
    span = chart.plan.gaps[0]
    slab_left = geo.left + span.start * geo.pitch
    slab_right = geo.left + (span.stop - 1) * geo.pitch + geo.width + geo.floor_dx
    if label.box.x0 < slab_right and slab_left < label.box.x1:
        assert label.box.y0 >= geo.top + style.annotation_gap
