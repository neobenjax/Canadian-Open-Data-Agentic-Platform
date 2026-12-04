# pyright: reportMissingTypeStubs=false, reportUnknownMemberType=false, reportUnknownVariableType=false
"""Plotly figures for one run's fetched series and computed results (CAN-32).

Rules the figures follow:

- One y-axis per unit. Series that share a unit are drawn on one axis; series with different
  units are stacked as small multiples on a shared time axis, never on a second y-axis.
- Colour follows the series' position in the plan (fetch order), from the Okabe-Ito palette,
  which stays distinguishable under the common colour-vision deficiencies.
- Observations StatCan flags with a status or symbol code, and missing values, are marked and
  named in the hover text, so a "use with caution" figure never looks like a clean one.
- At most ``MAX_SERIES`` series per chart (one per palette colour, never a generated one). When
  more are passed, a note under the chart says how many are shown; the tables hold them all.
- Series names come from planner-written step descriptions and units from the publisher, so
  they are never put into a hover template and their markup characters are escaped.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Final

import plotly.graph_objects as go
from plotly.subplots import make_subplots

from candata_agent.ui.stream import AnalysisResult, FetchedSeries

# Okabe-Ito, in fixed order (black omitted: it reads as an axis, not a series).
PALETTE: Final = ("#0072B2", "#E69F00", "#009E73", "#CC79A7", "#56B4E9", "#D55E00", "#F0E442")
FLAG_COLOUR: Final = "#D55E00"
MAX_SERIES: Final = len(PALETTE)
CUT_NOTE: Final = "cut-note"
# Names and units reach the hover box as trace data (%{fullData.name}, %{customdata}), never as
# part of the template, so a "%{...}" in a planner-written description is shown, not evaluated.
# Not ``meta``: setting it makes Plotly evaluate templates inside the trace name itself.
_HOVER_SERIES: Final = "%{x}<br>%{y} %{customdata}<extra>%{fullData.name}</extra>"
_HOVER_RESULT: Final = "%{x}<br>%{y}<extra>%{fullData.name}</extra>"


@dataclass(frozen=True, slots=True)
class ResultMetric:
    """The column a recipe's headline figure lives in, and the time column it runs along."""

    x: str
    y: str
    title: str


# Recipes whose output is a time series of one metric. The others (CAGR, ranking, regime-change
# counts, affordability) are single rows or categories and are shown as tables.
RESULT_METRICS: Final = {
    "yoy_point_to_point": ResultMetric("obs_date", "change_pct", "Year-over-year change (%)"),
    "annual_inflation_rate": ResultMetric(
        "cal_year", "annual_inflation_pct", "Annual inflation (%)"
    ),
    "calendar_year_aggregation": ResultMetric(
        "cal_year", "aggregated_total", "Calendar-year total"
    ),
    "percentage_point_spread": ResultMetric("obs_date", "spread_pp", "Spread"),
    "real_wage_change": ResultMetric("obs_date", "real_wage_change_pct", "Real wage change (%)"),
    "change_vs_standard_error": ResultMetric(
        "obs_date", "change_in_se", "Change in standard errors (beyond ±1 = significant at 68%)"
    ),
}


def flag_text(row: dict[str, Any]) -> str | None:
    """Why an observation needs care, or None for a clean, published value."""
    reasons: list[str] = []
    if row.get("value") is None:
        reasons.append("value not available")
    if row.get("status_code"):
        reasons.append(f"StatCan status code {row['status_code']}")
    if row.get("symbol_code"):
        reasons.append(f"StatCan symbol code {row['symbol_code']}")
    return "; ".join(reasons) or None


def plain(text: str) -> str:
    """``text`` with Plotly's pseudo-HTML characters escaped, so it is shown as written."""
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def series_figure(series: Sequence[FetchedSeries]) -> go.Figure | None:
    """Line chart of the fetched series, or None when there is nothing to draw."""
    available = [s for s in series if s.rows]
    drawn = available[:MAX_SERIES]
    if not drawn:
        return None
    units = list(dict.fromkeys(s.unit or "" for s in drawn))
    shared = len(units) == 1
    fig = (
        go.Figure()
        if shared
        else make_subplots(
            rows=len(units), cols=1, shared_xaxes=True, vertical_spacing=0.08,
            subplot_titles=[plain(u or "unitless") for u in units],
        )
    )  # fmt: skip

    for index, item in enumerate(drawn):
        colour = PALETTE[index]
        dates = [r.get("date") for r in item.rows]
        values = [r.get("value") for r in item.rows]
        panel = None if shared else units.index(item.unit or "") + 1
        name = plain(item.name)
        _add(
            fig,
            go.Scatter(
                x=dates,
                y=values,
                name=name,
                customdata=[plain(item.unit or "")] * len(item.rows),
                mode="lines+markers",
                line={"width": 2, "color": colour},
                marker={"size": 6, "color": colour},
                hovertemplate=_HOVER_SERIES,
                legendgroup=name,
            ),
            panel,
        )
        flagged = [(r, flag_text(r)) for r in item.rows]
        flagged = [(r, why) for r, why in flagged if why and r.get("value") is not None]
        if flagged:
            _add(
                fig,
                go.Scatter(
                    x=[r.get("date") for r, _ in flagged],
                    y=[r.get("value") for r, _ in flagged],
                    name=f"{name}: flagged",
                    mode="markers",
                    marker={
                        "size": 11, "symbol": "diamond-open", "color": FLAG_COLOUR,
                        "line": {"width": 2},
                    },
                    text=[why for _, why in flagged],
                    hovertemplate="%{x}<br>%{y}<br>%{text}<extra>flagged</extra>",
                    legendgroup=name,
                ),
                panel,
            )  # fmt: skip

    if shared and units[0]:
        fig.update_yaxes(title_text=plain(units[0]))
    _style(fig, height=380 if shared else 260 * len(units))
    _note_cut(fig, len(drawn), len(available), "series")
    return fig


def spread_axis_title(unit: str | None) -> str:
    """Y-axis title for ``percentage_point_spread`` derived from the input series unit (#102).

    A unit is used only when every input has the same known unit (or both are percent changes):
    percent or rate inputs show ``Spread (percentage points)``, and other known units (such as
    ``Years``) show ``Spread (<unit>)`` (e.g. ``Spread (years)``). If any input's unit is unknown
    or the units differ, the label is plain ``Spread``.
    """
    cleaned = (unit or "").strip()
    if not cleaned:
        return "Spread"
    lower = cleaned.lower()
    if (
        "%" in lower
        or "percent" in lower
        or "per cent" in lower
        or lower in ("pp", "percentage point", "percentage points", "rate")
    ):
        return "Spread (percentage points)"
    if cleaned.isalpha() and cleaned[0].isupper() and cleaned[1:].islower():
        cleaned = cleaned.lower()
    return f"Spread ({plain(cleaned)})"


def _spread_unit(analyses: Sequence[AnalysisResult], series: Sequence[FetchedSeries]) -> str | None:
    """Resolve one common input unit for ``percentage_point_spread`` analyses, or None."""
    meta_units: list[str] = []
    for analysis in analyses:
        meta = analysis.artifact.metadata
        unit = meta.get("unit")
        if isinstance(unit, str) and unit.strip():
            meta_units.append(unit.strip())
        elif meta.get("compare") == "change":
            meta_units.append("percent")
    if meta_units:
        return meta_units[0] if len({u.lower() for u in meta_units}) == 1 else None

    if not series:
        return None
    cited_ids = {c.core.vector_id for a in analyses for c in a.artifact.citations} | {
        a.artifact.source_series_id for a in analyses if a.artifact.source_series_id
    }
    matched = [s for s in series if s.source in cited_ids] or list(series)
    units = [s.unit.strip() if s.unit else "" for s in matched]
    if not units or any(not u for u in units):
        return None
    return units[0] if len({u.lower() for u in units}) == 1 else None


def result_figure(
    analyses: Sequence[AnalysisResult], *, series: Sequence[FetchedSeries] = ()
) -> go.Figure | None:
    """One chart of the headline metric when every analysis is the same time-series recipe.

    A comparison (GT-12: the same recipe on two series) becomes grouped bars, one colour per
    series in plan order; mixed recipes or non-time-series recipes return None.
    """
    recipes = {a.recipe for a in analyses}
    if len(recipes) != 1:
        return None
    recipe = recipes.pop()
    metric = RESULT_METRICS.get(recipe)
    if metric is None:
        return None
    fig = go.Figure()
    for index, analysis in enumerate(analyses[:MAX_SERIES]):
        name = plain(analysis.name)
        rows = sorted(
            (r for r in analysis.artifact.rows if r.get(metric.y) is not None),
            key=lambda r: str(r.get(metric.x)),
        )
        if not rows:
            continue
        fig.add_trace(
            go.Bar(
                x=[_period(r.get(metric.x)) for r in rows],
                y=[r[metric.y] for r in rows],
                name=name,
                marker={"color": PALETTE[index]},
                hovertemplate=_HOVER_RESULT,
                text=[r[metric.y] for r in rows],
                texttemplate="%{text:,.2~f}",
                textposition="outside",
                cliponaxis=False,
            )
        )
    if not fig.data:
        return None
    y_title = (
        spread_axis_title(_spread_unit(analyses, series))
        if recipe == "percentage_point_spread"
        else metric.title
    )
    fig.update_layout(barmode="group", bargap=0.45, bargroupgap=0.08)
    fig.update_xaxes(type="category")
    fig.update_yaxes(title_text=y_title, zeroline=True, zerolinewidth=1)
    _style(fig, height=340)
    _note_cut(fig, min(len(analyses), MAX_SERIES), len(analyses), "results")
    return fig


def _period(value: object) -> str:
    """``2026-08-01`` as ``2026-08``: monthly results are labelled by month, not by a day."""
    text = str(value)
    return text[:7] if len(text) == 10 and text.endswith("-01") else text


def _note_cut(fig: go.Figure, shown: int, total: int, what: str) -> None:
    """Say under the chart when it leaves items out, instead of dropping them silently."""
    if total > shown:
        fig.add_annotation(
            text=f"Showing the first {shown} of {total} {what}; the tables list all of them.",
            xref="paper",
            yref="paper",
            x=0,
            y=0,
            xanchor="left",
            yanchor="top",
            yshift=-36,
            showarrow=False,
            font={"size": 12},
            name=CUT_NOTE,
        )
        fig.update_layout(margin={"b": 52})


def _add(fig: go.Figure, trace: go.Scatter, panel: int | None) -> None:
    if panel is None:
        fig.add_trace(trace)
    else:
        fig.add_trace(trace, row=panel, col=1)


def _style(fig: go.Figure, *, height: int) -> None:
    fig.update_layout(
        height=height,
        margin={"l": 8, "r": 8, "t": 36, "b": 8},
        hovermode="x unified",
        showlegend=True,  # name the series even when there is only one
        legend={"orientation": "h", "yanchor": "bottom", "y": 1.02, "x": 0},
    )
    fig.update_xaxes(showgrid=False)
    fig.update_yaxes(gridcolor="rgba(128,128,128,0.18)")
