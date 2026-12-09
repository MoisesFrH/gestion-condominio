"""Exportación de informes a Excel (.xlsx) y PDF."""

from __future__ import annotations

import io
from datetime import date, datetime
from pathlib import Path

from fpdf import FPDF
from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from PIL import Image

from app.lib.dates import format_date
from app.lib.money import format_money
from app.modules.reports.charts import add_xlsx_chart, chart_png
from app.modules.reports.service import Column, Report

FONTS = Path(__file__).resolve().parents[2] / "assets" / "fonts"
INK, PALM, LINE, MIST = (23, 48, 43), (14, 107, 92), (220, 227, 225), (242, 245, 244)


def kind_of(col: Column, row: dict) -> str:
    return row.get("_kind", "text") if col.kind == "auto" else col.kind


def fmt(value, kind: str, currency: str) -> str:
    """Texto para mostrar en pantalla o en PDF."""
    if value is None or value == "":
        return "—" if kind in ("money", "pct", "int") else ""
    if kind == "money":
        return format_money(int(value), currency)
    if kind == "pct":
        return f"{value:.1f} %"
    if kind == "int":
        return f"{int(value):,}"
    if kind == "date" and isinstance(value, date | datetime):
        return format_date(value)
    return str(value)


# ─── Excel ──────────────────────────────────────────────────────────────


def to_xlsx(report: Report, residential_name: str) -> bytes:
    wb = Workbook()
    ws = wb.active
    ws.title = report.title[:31]
    bold = Font(bold=True)
    ws["A1"] = report.title
    ws["A1"].font = Font(bold=True, size=14)
    ws["A2"] = f"{residential_name}. {report.subtitle}"
    ws["A3"] = f"Generado el {format_date(date.today())}"
    ws["A3"].font = Font(italic=True, color="5E6E6B")
    r = 5
    if report.summary:
        for label, value in report.summary:
            ws.cell(r, 1, label).font = bold
            ws.cell(r, 2, value)
            r += 1
        r += 1
    header_row = r
    fill = PatternFill("solid", fgColor="0E6B5C")
    for c, col in enumerate(report.columns, 1):
        label = f"{col.label} ({report.currency})" if col.kind == "money" else col.label
        cell = ws.cell(r, c, label)
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = fill
        cell.alignment = Alignment(horizontal="right" if col.kind in ("money", "int", "pct") else "left",
                                   vertical="center", wrap_text=True)
    thin = Border(bottom=Side(style="thin", color="DCE3E1"))
    for row in report.rows:
        r += 1
        for c, col in enumerate(report.columns, 1):
            _xlsx_cell(ws.cell(r, c), row.get(col.key), kind_of(col, row))
            ws.cell(r, c).border = thin
    if report.totals:
        r += 1
        for c, col in enumerate(report.columns, 1):
            cell = ws.cell(r, c)
            _xlsx_cell(cell, report.totals.get(col.key), col.kind if col.kind != "auto" else "text")
            cell.font = bold
            cell.border = Border(top=Side(style="thin", color="17302B"))
    for note in report.notes:
        r += 2
        ws.cell(r, 1, note).font = Font(italic=True, color="5E6E6B")
    for c, col in enumerate(report.columns, 1):
        width = max([len(col.label) + (6 if col.kind == "money" else 2)]
                    + [len(fmt(row.get(col.key), kind_of(col, row), report.currency)) for row in report.rows[:500]])
        ws.column_dimensions[get_column_letter(c)].width = min(max(width + 2, 10), 60)
    ws.freeze_panes = ws.cell(header_row + 1, 1)
    for chart in report.charts:
        add_xlsx_chart(wb, chart, report.currency)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _xlsx_cell(cell, value, kind: str) -> None:
    if value is None:
        return
    if kind == "money":
        cell.value = int(value) / 100
        cell.number_format = "#,##0.00"
    elif kind == "pct":
        cell.value = float(value) / 100
        cell.number_format = "0.0%"
    elif kind == "int":
        cell.value = int(value)
        cell.number_format = "#,##0"
    elif kind == "date" and isinstance(value, date | datetime):
        cell.value = value
        cell.number_format = "DD/MM/YYYY"
    else:
        cell.value = str(value)


# ─── PDF ────────────────────────────────────────────────────────────────


class _Pdf(FPDF):
    def __init__(self, title: str, residential: str, orientation: str):
        super().__init__(orientation=orientation, unit="mm", format="A4")
        self.add_font("DejaVu", "", str(FONTS / "DejaVuSans.ttf"))
        self.add_font("DejaVu", "B", str(FONTS / "DejaVuSans-Bold.ttf"))
        self._title, self._res = title, residential
        self.set_auto_page_break(auto=True, margin=15)
        self.set_margins(12, 12, 12)

    def footer(self) -> None:
        self.set_y(-10)
        self.set_font("DejaVu", "", 7)
        self.set_text_color(94, 110, 107)
        self.cell(0, 5, f"{self._res}. {self._title}. Generado el {format_date(date.today())}. "
                        f"Página {self.page_no()} de {{nb}}", align="C")


def to_pdf(report: Report, residential_name: str) -> bytes:
    cols = report.columns
    orientation = "L" if len(cols) > 6 else "P"
    pdf = _Pdf(report.title, residential_name, orientation)
    pdf.alias_nb_pages()
    pdf.add_page()
    pdf.set_text_color(*INK)
    pdf.set_font("DejaVu", "B", 16)
    pdf.cell(0, 9, report.title, new_x="LMARGIN", new_y="NEXT")
    pdf.set_font("DejaVu", "", 9)
    pdf.set_text_color(94, 110, 107)
    pdf.multi_cell(0, 5, f"{residential_name}. {report.subtitle}", new_x="LMARGIN", new_y="NEXT")
    pdf.ln(3)

    if report.summary:
        pdf.set_text_color(*INK)
        per_row = 4 if orientation == "L" else 3
        w = (pdf.epw) / per_row
        for i, (label, value) in enumerate(report.summary):
            x = pdf.l_margin + (i % per_row) * w
            if i % per_row == 0 and i:
                pdf.ln(13)
            y = pdf.get_y()
            pdf.set_xy(x, y)
            pdf.set_font("DejaVu", "", 7.5)
            pdf.set_text_color(94, 110, 107)
            pdf.cell(w - 2, 4, label)
            pdf.set_xy(x, y + 4.5)
            pdf.set_font("DejaVu", "B", 10)
            pdf.set_text_color(*INK)
            pdf.cell(w - 2, 6, value)
            pdf.set_xy(pdf.l_margin, y)
        pdf.ln(15)

    # Gráficos (imagen) antes de la tabla, dos por fila en horizontal
    if report.charts:
        per_row = 2 if orientation == "L" and len(report.charts) > 1 else 1
        gap = 4
        w = (pdf.epw - gap * (per_row - 1)) / per_row
        for i in range(0, len(report.charts), per_row):
            group = report.charts[i:i + per_row]
            images = []
            for ch in group:
                png = chart_png(ch, report.currency, width_in=9.5 if per_row == 1 else 6.4,
                                height_in=3.2 if per_row == 1 else 3.4)
                images.append(png)
            heights = []
            for png in images:
                im = Image.open(io.BytesIO(png))
                heights.append(w * im.height / im.width)
            if pdf.get_y() + max(heights) > pdf.page_break_trigger:
                pdf.add_page()
            y = pdf.get_y()
            for j, png in enumerate(images):
                pdf.image(io.BytesIO(png), x=pdf.l_margin + j * (w + gap), y=y, w=w)
            pdf.set_y(y + max(heights) + 2)
            for ch in group:
                if ch.note:
                    pdf.set_font("DejaVu", "", 7)
                    pdf.set_text_color(94, 110, 107)
                    pdf.multi_cell(0, 4, f"{ch.title}: {ch.note}", new_x="LMARGIN", new_y="NEXT")
            pdf.ln(2)
        pdf.set_text_color(*INK)
        if pdf.get_y() > pdf.page_break_trigger - 30:
            pdf.add_page()

    # Anchos: proporcionales al contenido, con mínimo
    sample = report.rows[:200]
    raw = []
    for col in cols:
        longest = max([len(col.label)] + [len(fmt(r.get(col.key), kind_of(col, r), report.currency)) for r in sample])
        raw.append(min(max(longest, 5), 45))
    widths = [pdf.epw * x / sum(raw) for x in raw]
    aligns = ["R" if col.kind in ("money", "int", "pct", "auto") else "L" for col in cols]

    def header() -> None:
        pdf.set_font("DejaVu", "B", 7.5)
        pdf.set_fill_color(*PALM)
        pdf.set_text_color(255, 255, 255)
        for col, w, a in zip(cols, widths, aligns, strict=True):
            pdf.cell(w, 7, col.label, fill=True, align=a)
        pdf.ln()
        pdf.set_text_color(*INK)

    header()
    pdf.set_font("DejaVu", "", 7.5)
    for n, row in enumerate(report.rows):
        if pdf.get_y() > pdf.page_break_trigger - 7:
            pdf.add_page()
            header()
            pdf.set_font("DejaVu", "", 7.5)
        fill = n % 2 == 1
        pdf.set_fill_color(*MIST)
        for col, w, a in zip(cols, widths, aligns, strict=True):
            text = fmt(row.get(col.key), kind_of(col, row), report.currency)
            while text and pdf.get_string_width(text) > w - 1.5:
                text = text[:-2] + "…"
            pdf.cell(w, 6, text, fill=fill, align=a)
        pdf.ln()
    if not report.rows:
        pdf.set_text_color(94, 110, 107)
        pdf.cell(0, 8, "Sin datos para este informe.", new_x="LMARGIN", new_y="NEXT")
    if report.totals:
        pdf.set_draw_color(*INK)
        pdf.line(pdf.l_margin, pdf.get_y(), pdf.l_margin + pdf.epw, pdf.get_y())
        pdf.set_font("DejaVu", "B", 7.5)
        for col, w, a in zip(cols, widths, aligns, strict=True):
            pdf.cell(w, 7, fmt(report.totals.get(col.key), col.kind if col.kind != "auto" else "text",
                               report.currency), align=a)
        pdf.ln()
    if report.notes:
        pdf.ln(3)
        pdf.set_font("DejaVu", "", 7)
        pdf.set_text_color(94, 110, 107)
        for note in report.notes:
            pdf.multi_cell(0, 4, note, new_x="LMARGIN", new_y="NEXT")
    return bytes(pdf.output())
