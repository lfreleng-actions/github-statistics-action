# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 The Linux Foundation
"""Default colours for charts: Okabe-Ito series colours and chart furniture.

The series colours are colour-blind safe and stay distinct when two
series swap rows, which is how a chart shows that the smaller value of
a day changed hands.
"""

from __future__ import annotations

from types import MappingProxyType

SERIES_COLOURS = MappingProxyType(
    {
        "opened": "#0072B2",
        "closed": "#E69F00",
        "runs": "#009E73",
        "jobs": "#CC79A7",
        "succeeded": "#009E73",
        "failed": "#D55E00",
        "approved": "#56B4E9",
        "changes_requested": "#F0E442",
    }
)

BACKGROUND = "none"
FLOOR = "#808080"
WALL = "#808080"
GRIDLINE = "#808080"
SEPARATOR = "#808080"
TEXT = "#767676"
MUTED = "#767676"
NO_DATA = "#767676"
PARTIAL_DATA = "#A0A0A0"


def series_colour(key: str) -> str:
    """Return the default colour for the series named ``key``."""
    try:
        return SERIES_COLOURS[key]
    except KeyError:
        raise KeyError(f"no default colour for series {key!r}") from None
