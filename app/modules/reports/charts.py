"""Gráficos de los informes.

Un ``Chart`` describe QUÉ se dibuja (datos y forma); este módulo sabe dibujarlo
en tres sitios: en pantalla (ECharts), dentro del PDF (imagen con matplotlib) y
dentro del Excel (gráfico nativo de Excel, editable).

Reglas de diseño (validadas con el comprobador de paletas):
- Colores categóricos en orden fijo, nunca rotados: verde, naranja, azul, magenta.
- Magnitudes ordenadas (antigüedad de la deuda): un solo tono de claro a oscuro.
- Nunca dos ejes Y: si dos medidas tienen escalas distintas, van en dos gráficos.
- Barras finas con esquinas redondeadas, líneas de 2 px, rejilla discreta.
"""

from __future__ import annotations

import io
from dataclasses import dataclass, field

# Categórica (orden fijo). Validada: CVD ΔE ≥ 9.7, visión normal ΔE ≥ 20.9 entre vecinos.
CATEGORICAL = ["#13866F", "#E07F1A", "#2A78D6", "#B5559A"]
# Secuencial (un tono, de claro a oscuro) para magnitudes ordenadas.
SEQUENTIAL = ["#F6C9A8", "#EE9A5B", "#D2622A", "#9C3D14"]
INK, MUTED, GRID = "#17302B", "#5E6E6B", "#E3E9E7"
FONT = "'Hanken Grotesk', system-ui, -apple-system, 'Segoe UI', sans-serif"


@dataclass
class Chart:
    title: str
    kind: str  # bar | stacked | hbar | line
    categories: list[str]
    series: list[tuple[str, list[float | None]]]  # valores ya en unidades (no céntimos)
    unit: str = "money"  # money | pct | int
    point_colors: list[str] | None = None  # un color por categoría (serie única ordinal)
    note: str | None = None
    colors: list[str] = field(default_factory=list)

    def __post_init__(self) -> None:
        if not self.colors:
            self.colors = CATEGORICAL[: max(1, len(self.series))]


def cents(values: list[int | None]) -> list[float | None]:
    return [None if v is None else round(v / 100, 2) for v in values]


def fold_series(series: list[tuple[str, list[float]]], keep: int = 3) -> list[tuple[str, list[float]]]:
    """Más de 4 series: se quedan las mayores y el resto se agrupa en «Otros» (nunca se inventan colores)."""
    series = [s for s in series if any(v for v in s[1])]
    if len(series) <= 4:
        return series
    series.sort(key=lambda s: -sum(v or 0 for v in s[1]))
    rest = series[keep:]
    other = [round(sum((s[1][i] or 0) for s in rest), 2) for i in range(len(series[0][1]))]
    return series[:keep] + [("Otros", other)]


def _fmt_axis(unit: str, currency: str) -> str:
    return {"pct": "{value} %", "int": "{value}"}.get(unit, "{value}")


# ─── pantalla (ECharts) ─────────────────────────────────────────────────


def _js_value_formatter(unit: str, currency: str) -> str:
    if unit == "pct":
        return "v => v == null ? '—' : v.toLocaleString('es', {maximumFractionDigits: 1}) + ' %'"
    if unit == "int":
        return "v => v == null ? '—' : v.toLocaleString('es')"
    return ("v => v == null ? '—' : v.toLocaleString('es', {minimumFractionDigits: 2, maximumFractionDigits: 2})"
            f" + ' {currency}'")


def echart_options(c: Chart, currency: str) -> dict:
    horizontal = c.kind == "hbar"
    # Importes abreviados en el eje (25 k, 1,2 M) para que no se pisen en gráficos estrechos.
    money_axis = ("v => Math.abs(v) >= 1e6 ? (v / 1e6).toLocaleString('es', {maximumFractionDigits: 1}) + ' M'"
                  " : Math.abs(v) >= 1e3 ? (v / 1e3).toLocaleString('es', {maximumFractionDigits: 1}) + ' k'"
                  " : v.toLocaleString('es')")
    value_axis = {"type": "value", "splitLine": {"lineStyle": {"color": GRID}},
                  "axisLabel": {"color": MUTED, "hideOverlap": True,
                                **({":formatter": money_axis} if c.unit == "money"
                                   else {"formatter": _fmt_axis(c.unit, currency)})},
                  **({"max": 100} if c.unit == "pct" else {})}
    cat_axis = {"type": "category", "data": c.categories, "axisTick": {"show": False},
                "axisLine": {"lineStyle": {"color": GRID}},
                "axisLabel": {"color": MUTED,
                              **({"hideOverlap": True} if horizontal or len(c.categories) > 8 else
                                 {"interval": 0, "width": 62 if len(c.categories) > 3 else 120, "fontSize": 11,
                                  "overflow": "break"})},
                **({"inverse": True} if horizontal else {})}
    series = []
    for i, (name, values) in enumerate(c.series):
        color = c.colors[i % len(c.colors)]
        if c.kind == "line":
            series.append({"name": name, "type": "line", "data": values, "symbol": "circle", "symbolSize": 8,
                           "lineStyle": {"width": 2, "color": color}, "itemStyle": {"color": color},
                           "connectNulls": False})
            continue
        radius = [0, 4, 4, 0] if horizontal else [4, 4, 0, 0]
        item = {"color": color, "borderRadius": radius if c.kind != "stacked" or i == len(c.series) - 1 else 0,
                "borderColor": "#fff", "borderWidth": 1 if c.kind == "stacked" else 0}
        data = values
        if c.point_colors:
            data = [{"value": v, "itemStyle": {"color": c.point_colors[j]}} for j, v in enumerate(values)]
        series.append({"name": name, "type": "bar", "data": data, "barMaxWidth": 22 if not horizontal else 16,
                       "barGap": "15%", "itemStyle": item, **({"stack": "total"} if c.kind == "stacked" else {})})
    multi = len(c.series) > 1
    return {
        "textStyle": {"fontFamily": FONT},
        "grid": {"left": 8, "right": 28, "top": 40 if multi else 16, "bottom": 8, "containLabel": True},
        "legend": {"show": multi, "top": 0, "left": 0, "itemWidth": 10, "itemHeight": 10, "icon": "roundRect",
                   "textStyle": {"color": INK}},
        "tooltip": {"trigger": "axis", "axisPointer": {"type": "line" if c.kind == "line" else "shadow"},
                    "textStyle": {"fontFamily": FONT}, ":valueFormatter": _js_value_formatter(c.unit, currency)},
        "xAxis": value_axis if horizontal else cat_axis,
        "yAxis": cat_axis if horizontal else value_axis,
        "series": series,
    }


# ─── PDF (imagen PNG con matplotlib) ────────────────────────────────────


def chart_png(c: Chart, currency: str, width_in: float = 9.5, height_in: float = 3.2) -> bytes:
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from matplotlib.ticker import FuncFormatter

    plt.rcParams.update({"font.family": "DejaVu Sans", "font.size": 8, "axes.edgecolor": GRID,
                         "axes.labelcolor": MUTED, "xtick.color": MUTED, "ytick.color": MUTED})
    n_cats = len(c.categories)
    if c.kind == "hbar":
        height_in = max(1.6, 0.32 * n_cats + 0.6)
    fig, ax = plt.subplots(figsize=(width_in, height_in), dpi=200)
    for side in ("top", "right"):
        ax.spines[side].set_visible(False)
    xs = list(range(n_cats))
    fmt = FuncFormatter(lambda v, _: f"{v:,.0f} %" if c.unit == "pct" else f"{v:,.0f}")

    if c.kind == "line":
        for i, (name, values) in enumerate(c.series):
            ys = [float("nan") if v is None else v for v in values]
            ax.plot(xs, ys, color=c.colors[i % len(c.colors)], linewidth=2, marker="o", markersize=4, label=name)
        ax.yaxis.set_major_formatter(fmt)
        ax.grid(axis="y", color=GRID, linewidth=0.8)
        ax.set_xticks(xs, c.categories, rotation=0 if n_cats <= 12 else 45, ha="center" if n_cats <= 12 else "right")
        if c.unit == "pct":
            ax.set_ylim(0, 105)
    elif c.kind == "hbar":
        values = c.series[0][1]
        colors = c.point_colors or [c.colors[0]] * n_cats
        ax.barh(xs, [v or 0 for v in values], color=colors, height=0.6)
        ax.set_yticks(xs, c.categories)
        ax.invert_yaxis()
        ax.xaxis.set_major_formatter(fmt)
        ax.grid(axis="x", color=GRID, linewidth=0.8)
        for y, v in zip(xs, values, strict=True):
            if v:
                ax.text(v, y, f"  {v:,.2f}" if c.unit == "money" else f"  {v:,.0f}", va="center", fontsize=7,
                        color=INK)
    else:
        k = len(c.series)
        width = 0.8 / (1 if c.kind == "stacked" else k)
        bottom = [0.0] * n_cats
        for i, (name, values) in enumerate(c.series):
            vals = [v or 0 for v in values]
            colors = c.point_colors if c.point_colors and k == 1 else c.colors[i % len(c.colors)]
            if c.kind == "stacked":
                ax.bar(xs, vals, width=0.6, bottom=bottom, color=colors, label=name, edgecolor="white", linewidth=0.8)
                bottom = [b + v for b, v in zip(bottom, vals, strict=True)]
            else:
                offs = [x - 0.4 + width * (i + 0.5) for x in xs]
                ax.bar(offs, vals, width=width * 0.9, color=colors, label=name)
        ax.set_xticks(xs, c.categories, rotation=0 if n_cats <= 8 else 45, ha="center" if n_cats <= 8 else "right")
        ax.yaxis.set_major_formatter(fmt)
        ax.grid(axis="y", color=GRID, linewidth=0.8)
    ax.set_axisbelow(True)
    if len(c.series) > 1:
        ax.legend(loc="upper left", bbox_to_anchor=(0, 1.18), ncol=len(c.series), frameon=False, fontsize=8)
    ax.set_title(c.title + (f" ({currency})" if c.unit == "money" else ""), loc="left", fontsize=9.5,
                 color=INK, pad=22 if len(c.series) > 1 else 8, fontweight="bold")
    fig.tight_layout()
    buf = io.BytesIO()
    fig.savefig(buf, format="png", facecolor="white")
    plt.close(fig)
    return buf.getvalue()


# ─── Excel (gráfico nativo) ─────────────────────────────────────────────


def add_xlsx_chart(wb, c: Chart, currency: str, sheet_name: str = "Gráficos", anchor_row: int | None = None) -> None:
    """Escribe los datos del gráfico en la hoja «Gráficos» y añade un gráfico de Excel editable."""
    from openpyxl.chart import BarChart, LineChart, Reference
    from openpyxl.styles import Font

    ws = wb[sheet_name] if sheet_name in wb.sheetnames else wb.create_sheet(sheet_name)
    start = (ws.max_row + 2) if ws.max_row > 1 else 1
    ws.cell(start, 1, c.title + (f" ({currency})" if c.unit == "money" else "")).font = Font(bold=True)
    head = start + 1
    ws.cell(head, 1, "")
    for j, (name, _) in enumerate(c.series, 2):
        ws.cell(head, j, name).font = Font(bold=True)
    for i, cat in enumerate(c.categories):
        ws.cell(head + 1 + i, 1, cat)
        for j, (_, values) in enumerate(c.series, 2):
            v = values[i]
            cell = ws.cell(head + 1 + i, j, v)
            cell.number_format = "#,##0.00" if c.unit == "money" else ("0.0" if c.unit == "pct" else "#,##0")
    last = head + len(c.categories)
    if c.kind == "line":
        ch = LineChart()
    else:
        ch = BarChart()
        ch.type = "bar" if c.kind == "hbar" else "col"
        if c.kind == "stacked":
            ch.grouping, ch.overlap = "stacked", 100
        ch.gapWidth = 60
    ch.title = c.title
    ch.height, ch.width = 7.5, 18
    ch.legend = ch.legend if len(c.series) > 1 else None
    data = Reference(ws, min_col=2, max_col=1 + len(c.series), min_row=head, max_row=last)
    ch.add_data(data, titles_from_data=True)
    ch.set_categories(Reference(ws, min_col=1, min_row=head + 1, max_row=last))
    for i, s in enumerate(ch.series):
        color = c.colors[i % len(c.colors)].lstrip("#")
        if c.kind == "line":
            s.graphicalProperties.line.solidFill = color
            s.graphicalProperties.line.width = 25400  # 2 pt
            s.smooth = False
        else:
            s.graphicalProperties.solidFill = color
            s.graphicalProperties.line.solidFill = "FFFFFF"
    if c.kind == "hbar":
        ch.x_axis.scaling.orientation = "maxMin"
    ws.add_chart(ch, f"{chr(ord('A') + len(c.series) + 2)}{start}")
    ws.column_dimensions["A"].width = max(ws.column_dimensions["A"].width or 10, 22)
    # Deja sitio para el gráfico antes del siguiente bloque de datos
    min_rows = 16
    if last - start < min_rows:
        ws.cell(start + min_rows, 1, "")
