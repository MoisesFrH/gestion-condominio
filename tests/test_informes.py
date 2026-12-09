"""Informes: cifras correctas y exportación válida a Excel y PDF."""

from __future__ import annotations

import io
import uuid
from datetime import date

import pytest
from openpyxl import load_workbook
from sqlalchemy import select

from app.auth.permissions import ensure_rbac
from app.auth.service import create_first_admin
from app.db.enums import ApartmentStatus
from app.db.models import Apartment, Building, PaymentMethod, Residential
from app.db.session import platform_session, tenant_session
from app.modules.billing.service import generate_month
from app.modules.payments.service import PaymentRequest, record_payment, reverse_payment
from app.modules.property.service import FeeChange, set_monthly_fee
from app.modules.reports import service as R
from app.modules.reports.export import to_pdf, to_xlsx

TODAY = date(2026, 11, 20)


@pytest.fixture
async def w():
    async with platform_session() as s:
        await ensure_rbac(s)
        admin = await create_first_admin(s, name="Ana", email="ana@test.local", password="contrasena-segura",
                                         residential_name="Las Palmas")
        res = await s.scalar(select(Residential))
    async with tenant_session(res.id) as s:
        b = Building(residential_id=res.id, code="A", name="Torre A")
        s.add(b)
        await s.flush()
        a1 = Apartment(residential_id=res.id, building_id=b.id, number="A-101", status=ApartmentStatus.OCCUPIED)
        a2 = Apartment(residential_id=res.id, building_id=b.id, number="A-102", status=ApartmentStatus.AVAILABLE)
        s.add_all([a1, a2])
        await s.flush()
        await set_monthly_fee(s, residential_id=res.id, actor_id=admin.id, apartment_id=a1.id,
                              change=FeeChange(350000, 10, date(2026, 9, 1)))
        for m in (9, 10, 11):
            await generate_month(s, residential_id=res.id, period=date(2026, m, 1), actor_user_id=admin.id)
        pm = await s.scalar(select(PaymentMethod.id))
        await record_payment(s, PaymentRequest(res.id, a1.id, 350000, date(2026, 9, 5), pm, "p1"),
                             actor_user_id=admin.id, today=TODAY)
        await record_payment(s, PaymentRequest(res.id, a1.id, 350000, date(2026, 10, 25), pm, "p2"),
                             actor_user_id=admin.id, today=TODAY)
        p3 = await record_payment(s, PaymentRequest(res.id, a1.id, 100000, date(2026, 11, 2), pm, "p3"),
                                  actor_user_id=admin.id, today=TODAY)
        await reverse_payment(s, residential_id=res.id, actor_id=admin.id, payment_id=p3.id, reason="Devuelto",
                              today=TODAY)
    return {"res": res, "a1": a1.id}


async def _run(w, fn, *args):
    async with tenant_session(w["res"].id) as s:
        return await fn(s, w["res"], *args)


async def test_ingresos_excluye_revertidos(w):
    rep = await _run(w, R.income_report, date(2026, 9, 1), TODAY)
    assert [r["total"] for r in rep.rows] == [350000, 350000, 0]
    assert rep.totals["total"] == 700000 and rep.totals["count"] == 2


async def test_resumen_anual_y_comparativa_historica(w):
    rep = await _run(w, R.annual_report, 2026)
    sep, oct_, nov = rep.rows[8], rep.rows[9], rep.rows[10]
    assert (sep["billed"], sep["billed_paid"], sep["rate"]) == (350000, 350000, 100.0)
    assert oct_["collected"] == 350000 and nov["open"] == 350000
    assert rep.totals["rate"] == pytest.approx(66.7)
    cmp = await _run(w, R.compare_report, date(2026, 10, 1), date(2026, 11, 1), TODAY)
    by = {r["metric"]: r for r in cmp.rows}
    # A 31/10 octubre ya estaba pagada (pago del 25/10) → sin deuda vencida.
    assert by["Deuda vencida al cierre del mes (o a hoy)"]["a"] == 0
    # A hoy (20/11) vence noviembre sin pagar (el pago de noviembre se revirtió).
    assert by["Deuda vencida al cierre del mes (o a hoy)"]["b"] == 350000


async def test_pendientes_morosidad_ocupacion_estado(w):
    pend = await _run(w, R.pending_report, TODAY)
    assert [(r["apt"], r["open"], r["state"]) for r in pend.rows] == [("A-101", 350000, "Vencida")]
    mor = await _run(w, R.delinquency_report, TODAY)
    assert mor.totals["overdue"] == 350000
    occ = await _run(w, R.occupancy_report, TODAY)
    assert (occ.totals["total"], occ.totals["occupied"], occ.totals["rate"]) == (2, 1, 50.0)
    st = await _run(w, R.statement_report, w["a1"], TODAY)
    assert st.rows[-1]["running"] == 350000  # saldo final del libro mayor
    with pytest.raises(R.ReportError):
        await _run(w, R.statement_report, uuid.uuid4(), TODAY)


async def test_exportaciones_validas(w):
    rep = await _run(w, R.annual_report, 2026)
    xlsx = to_xlsx(rep, "Las Palmas")
    ws = load_workbook(io.BytesIO(xlsx)).active
    values = [c.value for row in ws.iter_rows() for c in row if c.value is not None]
    assert "Resumen anual 2026" in values and 3500 in values  # importes como números, no texto
    pdf = to_pdf(rep, "Las Palmas")
    assert pdf.startswith(b"%PDF") and len(pdf) > 5000
    import pymupdf
    doc = pymupdf.open(stream=pdf, filetype="pdf")
    text = "".join(page.get_text() for page in doc)
    assert "Resumen anual 2026" in text and "RD$ 3,500.00" in text and "Página 1 de" in text
    assert len(doc[0].get_images()) == 2  # los dos gráficos van como imagen dentro del PDF


async def test_graficos_de_cada_informe(w):
    from app.modules.reports.charts import CATEGORICAL, SEQUENTIAL, chart_png, echart_options

    annual = await _run(w, R.annual_report, 2026)
    bars, rate = annual.charts
    assert [name for name, _ in bars.series] == ["Facturado", "Cobrado en el mes"]
    assert bars.series[0][1][8] == 3500.0 and rate.unit == "pct" and rate.series[0][1][8] == 100.0
    # Nunca dos ejes: el porcentaje va en su propio gráfico.
    opts = echart_options(bars, "DOP")
    assert isinstance(opts["yAxis"], dict) and opts["legend"]["show"] is True
    assert [s["itemStyle"]["color"] for s in opts["series"]] == CATEGORICAL[:2]

    mor = await _run(w, R.delinquency_report, TODAY)
    aging = mor.charts[0]
    assert aging.point_colors == SEQUENTIAL and sum(v or 0 for v in aging.series[0][1]) == 3500.0

    inc = await _run(w, R.income_report, date(2026, 9, 1), TODAY)
    assert inc.charts and sum(inc.charts[0].series[0][1]) == 7000.0
    occ = await _run(w, R.occupancy_report, TODAY)
    assert occ.charts[0].kind == "stacked" and occ.charts[0].series[0][1] == [1]
    st = await _run(w, R.statement_report, w["a1"], TODAY)
    assert st.charts[0].kind == "line" and st.charts[0].series[0][1][-1] == 3500.0
    cmp = await _run(w, R.compare_report, date(2026, 10, 1), date(2026, 11, 1), TODAY)
    assert len(cmp.charts[0].series) == 2
    pend = await _run(w, R.pending_report, TODAY)
    assert pend.charts[0].categories == ["A-101"]

    for rep in (annual, mor, inc, occ, st, cmp, pend):
        for ch in rep.charts:
            assert chart_png(ch, "DOP").startswith(b"\x89PNG")
        if rep.charts:
            wb = load_workbook(io.BytesIO(to_xlsx(rep, "Las Palmas")))
            assert "Gráficos" in wb.sheetnames and len(wb["Gráficos"]._charts) == len(rep.charts)
