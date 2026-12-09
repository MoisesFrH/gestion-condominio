"""Datos de demostración de la operación interna: gastos, caja chica, una tarea interna y lecturas del gas.

Las lecturas de los dos meses anteriores ya están cobradas (y pagadas por quien está al día, para no
cambiar quién aparece como moroso). Las del mes en curso están a medias y con algunas alertas, para
enseñar la revisión.
"""

from __future__ import annotations

import io
import random
from datetime import date, timedelta
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm.attributes import flag_modified

from app.db.models import Apartment, PaymentMethod, Residential, ResidentialProject
from app.lib.dates import add_months, first_of_month
from app.modules.cases import service as cases
from app.modules.expenses import service as exp
from app.modules.gas import service as gas
from app.modules.ledger.service import account_states
from app.modules.payments.service import PaymentRequest, record_payment

READER_PHONE = "18095550150"  # WhatsApp del conserje que toma las lecturas en la demo
READER_NAME = "Ramón Almonte"
HELPER_NAME = "Carlos Batista"  # el otro empleado de la demo: toma lecturas desde el celular
GAS_PRICE_CENTS = 14280  # RD$ 142.80 por galón

# (días antes del fin del mes anterior o del día de hoy, descripción, categoría, suplidor, monto, caja chica)
EXPENSES_LAST_MONTH = [
    (28, "Nómina de conserjería", "Personal", None, 45_000_00, False),
    (27, "Servicio de limpieza de áreas comunes", "Limpieza", "Limpiezas Express, SRL", 18_750_00, False),
    (25, "Vigilancia del mes", "Seguridad", "Seguridad Total RD", 38_000_00, False),
    (22, "Pintura para fachadas (40 galones)", "Materiales e insumos", "Ferretería Ochoa", 22_400_00, False),
    (20, "Factura de electricidad de áreas comunes", "Electricidad", "Edesur", 9_850_00, False),
    (18, "Mantenimiento de jardines", "Jardinería", "Verde Vivo", 12_000_00, False),
    (15, "Bombillos LED para pasillos", "Materiales e insumos", "Ferretería Ochoa", 2_340_00, True),
    (12, "Reparación de tubería en el parqueo", "Mantenimiento y reparaciones", "Plomería Santana", 6_500_00, False),
    (10, "Productos de limpieza", "Limpieza", "Supermercado Bravo", 1_870_00, True),
    (8, "Factura de agua de áreas comunes", "Agua", "CAASD", 6_400_00, False),
    (5, "Copias y papelería de la asamblea", "Administración", None, 650_00, True),
    (2, "Candado y cadena del portón trasero", "Materiales e insumos", "Ferretería Ochoa", 1_150_00, True),
]
EXPENSES_THIS_MONTH = [
    (0, "Cloro y pastillas para la cisterna", "Mantenimiento y reparaciones", "Agua Pura", 980_00, True),
]


def meter_photo(reading: Decimal, apt_number: str, seed: int) -> bytes:
    """Foto ficticia de un contador de gas, con la etiqueta del apartamento."""
    from PIL import Image, ImageDraw, ImageFilter, ImageFont

    from app.modules.reports.export import FONTS

    rng = random.Random(seed)
    w, h = 480, 360
    bg = tuple(rng.randint(150, 190) for _ in range(3))
    img = Image.new("RGB", (w, h), bg)
    d = ImageDraw.Draw(img)
    for _ in range(25):  # textura de pared
        x, y = rng.randint(0, w), rng.randint(0, h)
        d.ellipse([x, y, x + rng.randint(20, 80), y + rng.randint(10, 40)],
                  fill=tuple(max(0, c - rng.randint(5, 20)) for c in bg))
    body = (60, 100, 420, 300)
    d.rounded_rectangle(body, 24, fill=(214, 200, 120), outline=(120, 110, 60), width=4)
    d.rounded_rectangle((95, 150, 385, 215), 8, fill=(20, 20, 20))
    big = ImageFont.truetype(str(FONTS / "DejaVuSans-Bold.ttf"), 40)
    small = ImageFont.truetype(str(FONTS / "DejaVuSans-Bold.ttf"), 20)
    whole = f"{int(reading):05d}"
    dec = f"{int((reading - int(reading)) * 1000):03d}"[:2]
    x = 105
    for ch in whole:
        d.rectangle((x, 157, x + 36, 208), fill=(245, 245, 245))
        d.text((x + 6, 159), ch, font=big, fill=(10, 10, 10))
        x += 40
    for ch in dec:
        d.rectangle((x, 157, x + 36, 208), fill=(200, 40, 40))
        d.text((x + 6, 159), ch, font=big, fill=(255, 255, 255))
        x += 40
    d.text((180, 112), "GAS  m³/gal", font=small, fill=(60, 50, 20))
    d.rounded_rectangle((150, 240, 330, 285), 6, fill=(255, 255, 255), outline=(80, 80, 80), width=2)
    d.text((165, 248), apt_number, font=big.font_variant(size=26), fill=(20, 20, 20))
    img = img.rotate(rng.uniform(-6, 6), resample=Image.BICUBIC, fillcolor=bg).filter(ImageFilter.GaussianBlur(0.6))
    out = io.BytesIO()
    img.save(out, "JPEG", quality=70)
    return out.getvalue()


async def add_operations(s, res: Residential, admin_id, today: date, *, photos: bool = True) -> str:
    rng = random.Random(11)
    rid = res.id
    # Configuración: categorías por defecto, fondo de caja chica y gas activado.
    settings = dict(res.settings or {})
    settings["expenses"] = {"categories": list(exp.DEFAULT_CATEGORIES), "petty_cash_fund_cents": 15_000_00}
    settings["gas"] = {"enabled": True, "unit": "galones", "price_cents": GAS_PRICE_CENTS, "due_days": 10,
                       "readers": [{"name": READER_NAME, "phone": READER_PHONE}]}
    res.settings = settings
    flag_modified(res, "settings")
    await s.flush()

    # Caja chica, gastos y una tarea interna
    this_month = first_of_month(today)
    last_month = add_months(this_month, -1)
    last_end = this_month - timedelta(days=1)
    await exp.replenish(s, residential_id=rid, actor_id=admin_id, amount_cents=15_000_00, day=last_month,
                        description="Fondo inicial de caja chica (cheque 000127)")
    painting = await s.scalar(select(ResidentialProject).where(ResidentialProject.residential_id == rid,
                                                               ResidentialProject.name == "Pintura de los edificios"))
    task = await cases.open_case(s, residential=res, category=cases.INTERNAL_TYPE[0], channel="internal",
                                 description="Cambiar los bombillos fundidos de los pasillos por LED.",
                                 location="Pasillos", actor_user_id=admin_id)
    apts = (await s.scalars(select(Apartment).where(Apartment.residential_id == rid)
                            .order_by(Apartment.number))).all()
    scale = min(max(len(apts) / 150, 0.15), 2.5)  # los montos de ejemplo son de un residencial de ~150 aptos.

    def sized(cents: int, cash: bool) -> int:
        return cents if cash else max(100_00, round(cents * scale / 1000) * 1000)

    n = 0
    for days, desc, cat, supplier, amount, cash in EXPENSES_LAST_MONTH:
        amount = sized(amount, cash)
        when = max(last_month, last_end - timedelta(days=days))
        await exp.create_expense(s, residential=res, actor_id=admin_id, today=today, data=exp.ExpenseData(
            spent_on=when, description=desc, category=cat, amount_cents=amount, supplier=supplier,
            source="petty_cash" if cash else "bank",
            project_id=painting.id if painting and "fachadas" in desc else None,
            ticket_id=task.id if "Bombillos" in desc else None))
        n += 1
    for days, desc, cat, supplier, amount, cash in EXPENSES_THIS_MONTH:
        amount = sized(amount, cash)
        await exp.create_expense(s, residential=res, actor_id=admin_id, today=today, data=exp.ExpenseData(
            spent_on=today - timedelta(days=days), description=desc, category=cat, amount_cents=amount,
            supplier=supplier, source="petty_cash" if cash else "bank"))
        n += 1

    # Gas: dos meses cobrados y el mes en curso a medias
    base = {a.id: Decimal(rng.randint(300, 2400)) + Decimal(rng.randint(0, 999)) / 1000 for a in apts}
    usage = {a.id: Decimal(rng.randint(60, 260)) / 10 for a in apts}  # galones al mes
    method = await s.scalar(select(PaymentMethod).where(PaymentMethod.residential_id == rid,
                                                        PaymentMethod.is_active.is_(True)).limit(1))
    for k, period in enumerate([add_months(this_month, -2), last_month]):
        for a in apts:
            base[a.id] += usage[a.id] * Decimal(rng.uniform(0.8, 1.2)).quantize(Decimal("0.001"))
            await gas.record_reading(s, res=res, period=period, apartment_id=a.id,
                                     reading=base[a.id].quantize(Decimal("0.001")),
                                     reported_by=READER_NAME if a.number[-1] in "13579" else HELPER_NAME,
                                     source="web", previous=None if k else (base[a.id] - usage[a.id]).quantize(
                                         Decimal("0.001")))
        rnd = await gas.get_round(s, rid, period)
        rnd.price_cents = GAS_PRICE_CENTS
        billed_on = min(today, add_months(period, 1) + timedelta(days=2))
        before = await account_states(s, rid, billed_on)
        await gas.bill_round(s, res=res, actor_id=admin_id, round_id=rnd.id, today=billed_on)
        if method is None:
            continue
        for r in (await s.scalars(select(gas.GasReading).where(gas.GasReading.round_id == rnd.id))).all():
            st = before.get(r.apartment_id)
            if r.amount_cents and (st is None or st.balance_cents <= 0):  # quien estaba al día lo paga
                await record_payment(s, PaymentRequest(
                    residential_id=rid, apartment_id=r.apartment_id, amount_cents=r.amount_cents,
                    paid_at=min(today, billed_on + timedelta(days=rng.randint(0, 6))),
                    payment_method_id=method.id, idempotency_key=f"demo-gas:{r.id}"),
                    actor_user_id=admin_id, today=today)

    done = [a for a in apts if rng.random() <= 0.72]  # el resto aún sin lectura
    for i, a in enumerate(done):
        value = base[a.id] + usage[a.id] * Decimal(rng.uniform(0.8, 1.2)).quantize(Decimal("0.001"))
        if i == 2:
            value = base[a.id] - Decimal("12.5")  # error al leer: menor que la anterior
        elif i == 6:
            value = base[a.id] + usage[a.id] * 5  # consumo muy alto: ¿fuga?
        reading = value.quantize(Decimal("0.001"))
        photo = gas.Photo(f"contador_{a.number}.jpg", meter_photo(reading, a.number, i)) if photos else None
        await gas.record_reading(s, res=res, period=this_month, apartment_id=a.id,
                                 reading=None if i in (4, 9) else reading, photo=photo,
                                 source="whatsapp" if i % 2 else "web",
                                 reported_by=READER_NAME if i % 2 else HELPER_NAME)
    taken = len(done)
    rnd = await gas.get_round(s, rid, this_month)
    if rnd is not None:
        rnd.price_cents = GAS_PRICE_CENTS
    await s.flush()
    return f"{n} gastos, caja chica y {taken} lecturas de gas de este mes (más dos meses cobrados)"


async def add_operations_to_old_demos(demos, admin) -> None:
    """Residenciales de demostración creados antes de existir gastos y gas."""
    from sqlalchemy import func

    from app.db.models import Expense
    from app.db.session import tenant_session
    from app.lib.dates import today_in

    for res in demos:
        if admin is None:
            return
        async with tenant_session(res.id) as s:
            if await s.scalar(select(func.count()).select_from(Expense).where(Expense.residential_id == res.id)):
                continue
            live = await s.get(Residential, res.id)
            summary = await add_operations(s, live, admin.id, today_in(live.timezone))
        print(f"Añadidos a {res.name}: {summary}")
