"""
Exira chart builder — UI-independent.

Turns a Prompt C visualization spec + result rows into a Plotly figure
(Teal & Coral theme), and converts it to / from JSON so the same chart can be
shown in Streamlit, returned from an API, or rendered by any frontend
(Plotly.js, react-plotly.js, Python).

No Streamlit imports here on purpose.

Usage
-----
    from charts.exira_charts import build_figure, chart_payload, figure_from_json

    fig = build_figure(spec, rows)            # plotly Figure, or None -> show a table
    payload = chart_payload(spec, rows)       # JSON-safe dict for an API response
    fig2 = figure_from_json(payload["chart"]) # back to a Figure (Python side)

Spec keys used (Prompt C):
    type              none | structured_table | bar_chart | line_chart | pie_chart | scatter_chart
    title             optional
    x_column, y_column
    series_column     optional
    trendline_column  optional (line_chart)
    columns           optional (structured_table)
"""

from __future__ import annotations

import json
from typing import Any, Optional

import pandas as pd

try:
    import plotly.express as px
    import plotly.graph_objects as go
    import plotly.io as pio
    PLOTLY_AVAILABLE = True
except Exception:  # pragma: no cover
    px = go = pio = None
    PLOTLY_AVAILABLE = False


# =========================================================
# THEME — Teal & Coral
# =========================================================

EXIRA_COLORWAY = [
    "#14b8a6",  # teal
    "#fb7185",  # coral
    "#60a5fa",  # sky blue
    "#fbbf24",  # amber
    "#c084fc",  # violet
    "#34d399",  # mint
    "#f97316",  # orange
    "#94a3b8",  # slate (use for "Others")
]

# Single-hue scale for magnitude (heatmaps, maps, treemaps)
EXIRA_SEQUENTIAL = ["#0b2a33", "#0f4c4f", "#0f766e", "#14b8a6", "#5eead4", "#ccfbf1"]

# Teal = growth / positive, coral = decline / negative
EXIRA_DIVERGING = [[0.0, "#fb7185"], [0.5, "#2a2b2e"], [1.0, "#14b8a6"]]

EXIRA_POSITIVE = "#14b8a6"
EXIRA_NEGATIVE = "#fb7185"
EXIRA_SOFT = "#0f766e"
EXIRA_MUTED = "#5f6066"
EXIRA_BG = "#020303"  # matches ex-im background

CHART_TYPES = {"bar_chart", "line_chart", "pie_chart", "scatter_chart"}

PLOTLY_CONFIG = {
    "displaylogo": False,
    "modeBarButtonsToRemove": ["lasso2d", "select2d", "autoScale2d"],
}


def apply_theme(fig, horizontal: bool = False):
    """Apply the Exira dark Teal & Coral look to any Plotly figure."""
    if fig is None:
        return fig
    horizontal = bool(horizontal)  # accept numpy bools from callers

    fig.update_layout(
        template="none",  # our theme sets everything; keeps JSON small
        title=dict(text=""),  # explicit empty title (avoids "undefined" in Plotly.js)
        colorway=EXIRA_COLORWAY,
        paper_bgcolor="rgba(0,0,0,0)",
        plot_bgcolor="rgba(0,0,0,0)",
        font=dict(color="#E4E5E7", family="Inter, Segoe UI, sans-serif"),
        margin=dict(l=18, r=18, t=36, b=18),
        bargap=0.28,
        bargroupgap=0.08,
        coloraxis=dict(
            colorscale=EXIRA_SEQUENTIAL,
            colorbar=dict(outlinewidth=0, thickness=10,
                          tickfont=dict(color="#9A9B9E", size=10)),
        ),
        hoverlabel=dict(bgcolor="#161616", font_color="#F3F4F6", bordercolor=EXIRA_POSITIVE),
        legend=dict(
            bgcolor="rgba(0,0,0,0)", orientation="h",
            yanchor="bottom", y=1.01, xanchor="left", x=0,
            font=dict(size=11, color="#A9AAAD"),
        ),
    )

    axis_common = dict(
        automargin=True,
        title_standoff=10,
        ticks="",
        zeroline=False,
        linecolor="rgba(255,255,255,.12)",
        tickfont=dict(color="#9A9B9E", size=11),
        title_font=dict(color="#9A9B9E", size=11),
    )
    # Gridlines only along the value axis
    fig.update_xaxes(showgrid=horizontal, gridcolor="rgba(255,255,255,.07)", **axis_common)
    fig.update_yaxes(showgrid=not horizontal, gridcolor="rgba(255,255,255,.07)", **axis_common)
    return fig


# =========================================================
# BUILD
# =========================================================

MAX_LABEL = 28


def _short(label: Any, n: int = MAX_LABEL) -> str:
    """Shorten long category labels (company names); full text stays in hover."""
    t = " ".join(str(label).split())
    return t if len(t) <= n else t[: n - 1].rstrip() + "…"


def _col(df: pd.DataFrame, name: Optional[str]) -> Optional[str]:
    return name if name and name in df.columns else None


def build_figure(spec: dict, rows: list):
    """
    Build a themed Plotly figure from a Prompt C spec and its rows.

    Returns None when the result should be shown as a table instead
    (type none/structured_table, missing columns, no rows, unknown type).
    Raises on unexpected plotting errors so the caller can fall back.
    """
    spec = spec or {}
    rows = rows or []
    vtype = spec.get("type", "none")

    if not PLOTLY_AVAILABLE or vtype not in CHART_TYPES or not rows:
        return None

    df = pd.DataFrame(rows)
    x, y = _col(df, spec.get("x_column")), _col(df, spec.get("y_column"))
    if not x or not y:
        return None

    series = _col(df, spec.get("series_column"))
    trend = _col(df, spec.get("trendline_column"))
    df[y] = pd.to_numeric(df[y], errors="coerce")
    horizontal = False

    if vtype == "bar_chart":
        labels = df[x].astype(str)
        max_len = labels.str.len().max()
        # bool(...): pandas comparisons return numpy.bool_, which Plotly rejects
        horizontal = bool(series is None and (df[x].nunique() > 6
                                              or (pd.notna(max_len) and max_len > 12)))

        if series:
            fig = px.bar(df, x=x, y=y, color=series, barmode="group",
                         color_discrete_sequence=EXIRA_COLORWAY)
        elif horizontal:
            d = df.sort_values(y, ascending=True).copy()
            d["_label"] = d[x].map(_short)
            # duplicate short labels would merge bars -> keep them unique
            d["_label"] = d["_label"].where(~d["_label"].duplicated(keep=False),
                                            d["_label"] + " (" + (d.groupby("_label").cumcount() + 1).astype(str) + ")")
            fig = px.bar(d, x=y, y="_label", orientation="h", custom_data=[x])
            # Leader in bright teal, the rest in a softer teal
            fig.update_traces(marker_color=[EXIRA_SOFT] * (len(d) - 1) + [EXIRA_POSITIVE],
                              hovertemplate="%{customdata[0]}<br>%{x:,.2f}<extra></extra>")
            fig.update_yaxes(title_text=x)
            fig.update_layout(height=max(280, 34 * len(d) + 80))
        else:
            fig = px.bar(df, x=x, y=y)
            fig.update_traces(marker_color=EXIRA_POSITIVE,
                              hovertemplate="%{x}<br>%{y:,.2f}<extra></extra>")
        fig.update_traces(marker_line_width=0)

    elif vtype == "line_chart":
        d = df.sort_values(x)
        fig = px.line(d, x=x, y=y, color=series, markers=len(d) <= 24,
                      color_discrete_sequence=EXIRA_COLORWAY)
        fig.update_traces(line=dict(width=2.5), marker=dict(size=6))
        if not series:
            fig.update_traces(fill="tozeroy", fillcolor="rgba(20,184,166,0.10)")
        if trend:
            fig.update_traces(name=str(y), showlegend=True)
            fig.add_scatter(x=d[x], y=d[trend], name="Trend", mode="lines",
                            line=dict(dash="dash", width=1.8, color=EXIRA_NEGATIVE))
        fig.update_layout(hovermode="x unified")

    elif vtype == "scatter_chart":
        fig = px.scatter(df, x=x, y=y, color=series,
                         color_discrete_sequence=EXIRA_COLORWAY)
        fig.update_traces(marker=dict(size=10, opacity=0.8,
                                      line=dict(width=1, color=EXIRA_BG)))

    else:  # pie_chart
        d = df.groupby(x, as_index=False)[y].sum().sort_values(y, ascending=False)
        if len(d) > 7:  # fold the tail into "Others"
            d = pd.concat([d.head(6),
                           pd.DataFrame({x: ["Others"], y: [d[y].iloc[6:].sum()]})])
        fig = px.pie(d, names=x, values=y, hole=0.58,
                     color_discrete_sequence=EXIRA_COLORWAY)
        fig.update_traces(textinfo="percent", textfont=dict(color=EXIRA_BG, size=11),
                          marker=dict(line=dict(color=EXIRA_BG, width=2)), sort=False)

    apply_theme(fig, horizontal=horizontal)
    if not fig.layout.height:
        fig.update_layout(height=360)
    return fig


# =========================================================
# JSON
# =========================================================

def figure_to_json(fig) -> Optional[dict]:
    """Plotly figure -> plain JSON dict {"data": [...], "layout": {...}}."""
    if fig is None:
        return None
    return json.loads(pio.to_json(fig, validate=False))


def figure_from_json(chart: Any):
    """JSON dict or string -> Plotly figure (for Python clients / Streamlit)."""
    if not chart:
        return None
    if not isinstance(chart, str):
        chart = json.dumps(chart)
    return pio.from_json(chart)


def _json_safe_rows(rows: list) -> list:
    """Make DB rows JSON-safe (dates, Decimals, numpy types, NaN -> null)."""
    if not rows:
        return []
    return json.loads(pd.DataFrame(rows).to_json(orient="records", date_format="iso"))


def chart_payload(spec: dict, rows: list) -> dict:
    """
    Everything a client needs to show the result, JSON-ready:

        {
          "chart": {"data": [...], "layout": {...}} | null,   # ready-to-render Plotly
          "config": {...},                                    # Plotly.js config
          "visualization": {...},                             # original Prompt C spec
          "rows": [...]                                       # raw data
        }

    "chart" is null when the result is a table — clients then render "rows".
    """
    try:
        chart = figure_to_json(build_figure(spec, rows))
    except Exception:
        chart = None
    return {
        "chart": chart,
        "config": PLOTLY_CONFIG,
        "visualization": spec or {},
        "rows": _json_safe_rows(rows),
    }
