"""PNG charts for ``results.md``: estimates with intervals, and category heatmaps."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from matplotlib.axes import Axes
from matplotlib.colors import LinearSegmentedColormap
from matplotlib.figure import Figure

from evals.metrics import Estimate

_SURFACE = "#ffffff"
_INK = "#191919"
_INK_MUTED = "#666666"
_GRID = "#e7e7e7"
_AXIS = "#c2c2c2"
_SERIES = "#257de0"
_EMPTY = "#f9f9f9"
_BLUES = LinearSegmentedColormap.from_list(
    "blues", ["#cce3fd", "#84b9f3", "#338ced", "#2370cd", "#1757ac", "#0e3d7e"]
)


@dataclass(frozen=True)
class Panel:
    """One metric, with an estimate per condition."""

    title: str
    estimates: Mapping[str, Estimate]
    percent: bool = True


def _title(figure: Figure, title: str, subtitle: str) -> None:
    height = figure.get_figheight()
    figure.text(
        0.012, 1 - 0.18 / height, title, fontsize=13, weight="bold", color=_INK,
        va="top",
    )  # fmt: skip
    figure.text(
        0.012, 1 - 0.46 / height, subtitle, fontsize=9.5, color=_INK_MUTED,
        va="top",
    )  # fmt: skip


def _bare(axes: Axes) -> None:
    for side in ("top", "right", "bottom", "left"):
        axes.spines[side].set_visible(False)
    axes.tick_params(length=0, labelcolor=_INK_MUTED, labelsize=9)
    axes.set_facecolor(_SURFACE)


def _save(figure: Figure, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    figure.savefig(path, dpi=160, facecolor=_SURFACE)


def interval_chart(
    path: Path,
    panels: Sequence[Panel],
    conditions: Sequence[str],
    *,
    title: str,
    subtitle: str,
) -> None:
    """Draw one dot with its 95% interval per condition, one panel per metric."""
    figure = Figure(figsize=(2.75 * len(panels) + 1.6, 0.42 * len(conditions) + 1.75))
    grid = figure.subplots(1, len(panels), sharey=True, squeeze=False)
    for axes, panel in zip(grid[0], panels, strict=True):
        _bare(axes)
        axes.spines["left"].set_visible(True)
        axes.spines["left"].set_color(_AXIS)
        axes.xaxis.grid(True, color=_GRID, linewidth=0.8)
        axes.set_axisbelow(True)
        axes.set_title(panel.title, fontsize=10, color=_INK, loc="left", pad=8)
        scale = 100 if panel.percent else 1
        top = 100.0
        if not panel.percent:
            ends = [e.high or e.value or 0.0 for e in panel.estimates.values()]
            top = max([*ends, 0.0]) * 1.1 or 1.0
        for row, condition in enumerate(conditions):
            found = panel.estimates.get(condition)
            if found is None or found.value is None:
                axes.text(
                    top * 0.02, row, "n/a", va="center", fontsize=9,
                    color=_INK_MUTED,
                )  # fmt: skip
                continue
            value = found.value * scale
            if found.low is not None and found.high is not None:
                axes.plot(
                    [found.low * scale, found.high * scale], [row, row],
                    color=_SERIES, linewidth=2, solid_capstyle="round", clip_on=False,
                )  # fmt: skip
            axes.plot(
                [value], [row], "o", color=_SERIES, markersize=8,
                markeredgecolor=_SURFACE, markeredgewidth=1.5, clip_on=False,
            )  # fmt: skip
            label = f"{value:.0f}%" if panel.percent else f"{value:,.0f}"
            axes.annotate(
                label, (value, row), xytext=(0, 7), textcoords="offset points",
                ha="center", fontsize=8.5, color=_INK,
            )  # fmt: skip
        axes.set_xlim(0, top)
        if panel.percent:
            axes.set_xticks([0, 50, 100], ["0%", "50%", "100%"])
        else:
            axes.locator_params(axis="x", nbins=4)
        axes.set_ylim(len(conditions) - 0.5, -0.65)
        axes.set_yticks(range(len(conditions)), list(conditions))
    figure.subplots_adjust(
        left=1.55 / figure.get_figwidth(),
        right=1 - 0.3 / figure.get_figwidth(),
        top=1 - 1.05 / figure.get_figheight(),
        bottom=0.35 / figure.get_figheight(),
        wspace=0.22,
    )
    _title(figure, title, subtitle)
    _save(figure, path)


def heatmaps(
    path: Path,
    grids: Sequence[tuple[str, Mapping[tuple[str, str], float | None]]],
    rows: Sequence[str],
    columns: Sequence[str],
    *,
    title: str,
    subtitle: str,
) -> None:
    """Draw rates by category (rows) and condition (columns), one grid per metric."""
    figure = Figure(
        figsize=(1.25 * len(columns) * len(grids) + 2.1, 0.36 * len(rows) + 1.75)
    )
    plots = figure.subplots(1, len(grids), sharey=True, squeeze=False)
    for axes, (name, values) in zip(plots[0], grids, strict=True):
        _bare(axes)
        axes.set_title(name, fontsize=10, color=_INK, loc="left", pad=8)
        for y, row in enumerate(rows):
            for x, column in enumerate(columns):
                value = values.get((row, column))
                fill = _EMPTY if value is None else _BLUES(value)
                axes.barh(y, 0.97, left=x + 0.015, height=0.92, color=fill)
                dark = value is not None and value > 0.35
                axes.text(
                    x + 0.5, y, "n/a" if value is None else f"{value:.0%}",
                    ha="center", va="center", fontsize=9,
                    color=_SURFACE if dark else _INK,
                )  # fmt: skip
        axes.set_xlim(0, len(columns))
        axes.set_ylim(len(rows) - 0.5, -0.5)
        labels = [
            "\n".join(column.rsplit("_", 1)).replace("_", " ") for column in columns
        ]
        axes.set_xticks([x + 0.5 for x in range(len(columns))], labels, fontsize=8)
        axes.set_yticks(range(len(rows)), [row.replace("_", " ") for row in rows])
    figure.subplots_adjust(
        left=1.55 / figure.get_figwidth(),
        right=1 - 0.15 / figure.get_figwidth(),
        top=1 - 1.05 / figure.get_figheight(),
        bottom=0.5 / figure.get_figheight(),
        wspace=0.06,
    )
    _title(figure, title, subtitle)
    _save(figure, path)
