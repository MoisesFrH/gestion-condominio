"""Conciliación bancaria: leer un estado de cuenta, reconocer los depósitos de los residentes y registrarlos.

1. ``parse_statement`` saca los movimientos de un PDF (o CSV) de estado de cuenta. No depende del
   formato de un banco concreto: busca líneas que empiezan por una fecha y terminan en importe y
   balance, y deduce si es depósito o cargo por cómo cambia el balance.
2. ``match_deposits`` propone, para cada depósito, el apartamento que lo hizo: por el número de
   apartamento escrito en la descripción, por el nombre del residente y, si no hay nada más, por
   un importe igual a lo que debe un solo apartamento (sugerencia débil, para revisar).
3. ``apply_deposits`` registra los pagos elegidos con el servicio de pagos de siempre (se aplican
   a las cuotas más antiguas). Subir el mismo estado dos veces no duplica nada.
"""

from __future__ import annotations

import csv
import hashlib
import io
import re
import unicodedata
import uuid
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.enums import PaymentMethodKind
from app.db.models import (
    Apartment,
    ApartmentResident,
    Payment,
    PaymentMethod,
    Resident,
    Residential,
)
from app.lib.money import format_money
from app.modules.ledger.service import account_states
from app.modules.payments.service import PaymentRequest, record_payment


class StatementError(Exception):
    """Error mostrado tal cual al usuario."""


@dataclass
class Movement:
    day: date
    description: str
    amount_cents: int  # positivo = depósito, negativo = cargo
    balance_cents: int | None = None
    reference: str | None = None

    @property
    def key(self) -> str:
        """Identifica el movimiento aunque se suba el mismo estado de cuenta otra vez."""
        raw = f"{self.day.isoformat()}|{self.amount_cents}|{self.reference or ''}|{self.description}"
        return "banco:" + hashlib.sha256(raw.encode()).hexdigest()[:32]


# ─── lectura ────────────────────────────────────────────────────────────

DATE = r"(\d{1,2})[/-](\d{1,2})[/-](\d{2,4})"
AMOUNT = r"-?\(?(?:\d{1,3}(?:,\d{3})+|\d+)\.\d{2}\)?"
LINE = re.compile(rf"^\s*{DATE}\s+(.*?)\s*$")
OPENING = re.compile(rf"(?:balance|saldo)\s+(?:anterior|inicial)[^\d-]*({AMOUNT})", re.I)
REFERENCE = re.compile(r"(?:ref(?:erencia)?\.?\s*:?\s*)?\b(\d{6,})\b", re.I)
CREDIT_WORDS = ("DEP", "TRANSF RECIB", "CREDITO", "CRÉDITO", "ABONO", "RECIBIDA")


def _cents(text: str) -> int:
    neg = text.startswith("-") or text.startswith("(")
    value = int(text.strip("-()").replace(",", "").replace(".", ""))
    return -value if neg else value


def _date(d: str, m: str, y: str) -> date:
    year = int(y) + (2000 if len(y) == 2 else 0)
    return date(year, int(m), int(d))


def parse_text(text: str) -> list[Movement]:
    opening = OPENING.search(text)
    prev = _cents(opening.group(1)) if opening else None
    out: list[Movement] = []
    for line in text.splitlines():
        m = LINE.match(line)
        if not m:
            continue
        rest = m.group(4)
        amounts = list(re.finditer(AMOUNT, rest))
        if not amounts:
            continue
        try:
            day = _date(m.group(1), m.group(2), m.group(3))
        except ValueError:
            continue
        description = rest[:amounts[0].start()].strip(" |")
        values = [_cents(a.group(0)) for a in amounts]
        balance = values[-1] if len(values) >= 2 else None
        amount = abs(values[-2] if len(values) >= 2 else values[0])
        if balance is not None and prev is not None and abs(balance - prev) == amount:
            sign = 1 if balance > prev else -1
        elif len(values) >= 3:  # columnas débito / crédito / balance, una vacía
            sign = 1 if values[-2] and not values[-3] else -1
        else:
            upper = description.upper()
            sign = 1 if any(w in upper for w in CREDIT_WORDS) else -1
        if balance is not None:
            prev = balance
        ref = REFERENCE.search(description)
        out.append(Movement(day, re.sub(r"\s{2,}", " ", description), sign * amount, balance,
                            ref.group(1) if ref else None))
    return out


def parse_csv(text: str) -> list[Movement]:
    """CSV con columnas fecha, descripción, (referencia), débito/crédito o monto."""
    rows = list(csv.reader(io.StringIO(text), delimiter=";" if text.count(";") > text.count(",") else ","))
    if not rows:
        return []
    head = [_norm(h) for h in rows[0]]

    def col(*names: str) -> int | None:
        for i, h in enumerate(head):
            if any(n in h for n in names):
                return i
        return None

    c_date, c_desc, c_ref = col("FECHA"), col("DESCRIP", "CONCEPTO", "DETALLE"), col("REFER")
    c_cred, c_deb, c_amt = col("CREDITO", "DEPOSITO", "ABONO"), col("DEBITO", "CARGO", "RETIRO"), col("MONTO", "IMPORTE")
    if c_date is None or c_desc is None or (c_cred is None and c_amt is None):
        raise StatementError("No reconozco las columnas del CSV: hace falta fecha, descripción y crédito o monto.")
    out = []
    for r in rows[1:]:
        try:
            d = re.match(DATE, r[c_date].strip())
            if d:
                day = _date(*d.groups())
            else:
                day = date.fromisoformat(r[c_date].strip()[:10])
            if c_cred is not None and r[c_cred].strip():
                amount = abs(_cents(_money_text(r[c_cred])))
            elif c_deb is not None and r[c_deb].strip():
                amount = -abs(_cents(_money_text(r[c_deb])))
            elif c_amt is not None and r[c_amt].strip():
                amount = _cents(_money_text(r[c_amt]))
            else:
                continue
        except (ValueError, IndexError):
            continue
        ref = r[c_ref].strip() if c_ref is not None and c_ref < len(r) else None
        out.append(Movement(day, r[c_desc].strip(), amount, None, ref or None))
    return out


def _money_text(s: str) -> str:
    s = s.strip().replace("RD$", "").replace("$", "").replace(" ", "")
    return s if "." in s else s + ".00"


def parse_statement(data: bytes, filename: str) -> list[Movement]:
    name = filename.lower()
    if name.endswith(".csv"):
        movements = parse_csv(data.decode("utf-8-sig", errors="replace"))
    elif name.endswith(".pdf") or data[:5] == b"%PDF-":
        from pypdf import PdfReader
        from pypdf.errors import PdfReadError

        try:
            reader = PdfReader(io.BytesIO(data))
            text = "\n".join(p.extract_text(extraction_mode="layout") or "" for p in reader.pages)
        except (PdfReadError, ValueError) as e:
            raise StatementError("No pude leer el PDF. ¿Es el estado de cuenta que descargaste del banco?") from e
        if not text.strip():
            raise StatementError("El PDF no tiene texto (parece una imagen escaneada). "
                                 "Descarga el estado de cuenta desde la banca en línea.")
        movements = parse_text(text)
    else:
        raise StatementError("Sube el estado de cuenta en PDF o CSV.")
    if not movements:
        raise StatementError("No encontré movimientos en el archivo.")
    return movements


# ─── coincidencias ──────────────────────────────────────────────────────


def _norm(text: str) -> str:
    text = unicodedata.normalize("NFKD", text or "")
    return "".join(c for c in text if not unicodedata.combining(c)).upper()


def _words(text: str) -> set[str]:
    return set(re.findall(r"[A-Z]+", _norm(text)))


def _apt_key(number: str) -> str:
    return re.sub(r"[^A-Z0-9]", "", _norm(number)).lstrip("0")


APT_IN_TEXT = re.compile(r"(?<![A-Z0-9])([A-Z]{1,2}|\d{1,2})\s*[-/ ]?\s*(\d{3,4})(?![0-9])")


@dataclass
class Match:
    movement: Movement
    apartment_id: uuid.UUID | None = None
    resident_id: uuid.UUID | None = None
    confidence: str = "none"  # high | medium | low | none | done
    reason: str = "Sin identificar"
    already: bool = False


@dataclass
class Candidate:
    id: uuid.UUID
    number: str
    holder: str | None
    balance_cents: int
    resident_ids: list[uuid.UUID] = field(default_factory=list)


@dataclass
class Reconciliation:
    matches: list[Match]
    apartments: dict[uuid.UUID, Candidate]
    debits: int = 0
    period: tuple[date, date] | None = None


async def match_deposits(session: AsyncSession, residential_id: uuid.UUID, movements: list[Movement],
                         today: date) -> Reconciliation:
    states = await account_states(session, residential_id, today)
    apts = (await session.scalars(select(Apartment).where(Apartment.residential_id == residential_id))).all()
    links = (await session.execute(
        select(ApartmentResident, Resident).join(Resident, Resident.id == ApartmentResident.resident_id)
        .where(ApartmentResident.residential_id == residential_id, ApartmentResident.end_date.is_(None)))).all()

    cands: dict[uuid.UUID, Candidate] = {
        a.id: Candidate(a.id, a.number, None, states[a.id].balance_cents if a.id in states else 0) for a in apts}
    by_key = {_apt_key(a.number): a.id for a in apts}
    residents: dict[uuid.UUID, tuple[Resident, list[tuple[uuid.UUID, bool]]]] = {}
    for link, r in links:
        residents.setdefault(r.id, (r, []))[1].append((link.apartment_id, link.is_billing_responsible))
        c = cands.get(link.apartment_id)
        if c is not None:
            c.resident_ids.append(r.id)
            if link.is_billing_responsible or c.holder is None:
                c.holder = r.full_name

    done = set((await session.scalars(select(Payment.idempotency_key).where(
        Payment.residential_id == residential_id,
        Payment.idempotency_key.in_([m.key for m in movements])))).all())

    rec = Reconciliation([], cands)
    deposits = [m for m in movements if m.amount_cents > 0]
    rec.debits = len(movements) - len(deposits)
    if movements:
        rec.period = (min(m.day for m in movements), max(m.day for m in movements))
    for mv in deposits:
        rec.matches.append(_match_one(mv, cands, by_key, residents, mv.key in done))
    return rec


def _match_one(mv: Movement, cands, by_key, residents, already: bool) -> Match:
    m = Match(mv, already=already)
    text = _norm(mv.description)
    words = _words(mv.description)

    apt_id = None
    for g in APT_IN_TEXT.finditer(text):
        key = _apt_key(g.group(1) + g.group(2))
        if key in by_key:
            apt_id = by_key[key]
            break

    full: list[uuid.UUID] = []  # todas las palabras del nombre
    partial: list[uuid.UUID] = []  # nombre y un apellido, o los dos apellidos
    for rid, (r, _) in residents.items():
        parts = [w for w in re.findall(r"[A-Z]+", _norm(r.full_name)) if len(w) > 1]
        if len(parts) < 2:
            continue
        if set(parts) <= words:
            full.append(rid)
        elif {parts[0], parts[1]} <= words or (len(parts) >= 3 and {parts[1], parts[2]} <= words):
            partial.append(rid)
    named = full + partial

    def apartment_of(rid: uuid.UUID) -> uuid.UUID | None:
        own = residents[rid][1]
        paying = [a for a, resp in own if resp] or [a for a, _ in own]
        owing = [a for a in paying if cands[a].balance_cents > 0]
        options = owing or paying
        return options[0] if len(options) == 1 else None

    if apt_id:
        m.apartment_id = apt_id
        named_here = [rid for rid in named if any(a == apt_id for a, _ in residents[rid][1])]
        if named_here:
            m.resident_id = named_here[0]
            m.confidence, m.reason = "high", "Apartamento y nombre del residente"
        elif cands[apt_id].balance_cents == mv.amount_cents:
            m.confidence, m.reason = "high", "Apartamento y monto de su deuda"
        else:
            m.confidence, m.reason = "medium", "Número de apartamento en la descripción"
    elif len(full) == 1 and apartment_of(full[0]):
        m.resident_id, m.apartment_id = full[0], apartment_of(full[0])
        m.confidence, m.reason = "medium", "Nombre completo del residente"
    elif not full and len(partial) == 1 and apartment_of(partial[0]):
        m.resident_id, m.apartment_id = partial[0], apartment_of(partial[0])
        m.confidence = "low"
        m.reason = f"Nombre parecido a {residents[partial[0]][0].full_name}: revisa"
    elif len(named) > 1:
        m.reason = "El nombre coincide con varios residentes"
    elif len(full) == 1:
        m.resident_id = full[0]
        m.reason = f"{residents[full[0]][0].full_name} tiene varios apartamentos: elige cuál"
    else:
        same = [c.id for c in cands.values() if c.balance_cents > 0 and c.balance_cents == mv.amount_cents]
        if len(same) == 1:
            m.apartment_id = same[0]
            m.confidence, m.reason = "low", "Solo coincide el monto con lo que debe: revisa"
    if already:
        m.confidence, m.reason = "done", "Ya registrado"
    return m


# ─── registrar ──────────────────────────────────────────────────────────


@dataclass
class ApplyResult:
    created: int = 0
    skipped: int = 0
    total_cents: int = 0
    apartments: set[uuid.UUID] = field(default_factory=set)


async def transfer_method(session: AsyncSession, residential_id: uuid.UUID) -> PaymentMethod:
    methods = (await session.scalars(select(PaymentMethod).where(
        PaymentMethod.residential_id == residential_id, PaymentMethod.is_active.is_(True)))).all()
    for m in methods:
        if m.kind == PaymentMethodKind.BANK_TRANSFER or "TRANSF" in _norm(m.name):
            return m
    if not methods:
        raise StatementError("No hay métodos de pago activos. Crea uno en Configuración.")
    return methods[0]


async def apply_deposits(session: AsyncSession, *, residential_id: uuid.UUID, actor_id: uuid.UUID,
                         items: list[tuple[Movement, uuid.UUID, uuid.UUID | None]], filename: str,
                         today: date) -> ApplyResult:
    method = await transfer_method(session, residential_id)
    res = ApplyResult()
    for mv, apt_id, resident_id in items:
        exists = await session.scalar(select(Payment.id).where(
            Payment.residential_id == residential_id, Payment.idempotency_key == mv.key))
        if exists or mv.amount_cents <= 0:
            res.skipped += 1
            continue
        await record_payment(session, PaymentRequest(
            residential_id=residential_id, apartment_id=apt_id, amount_cents=mv.amount_cents, paid_at=mv.day,
            payment_method_id=method.id, idempotency_key=mv.key, resident_id=resident_id,
            reference=(mv.reference or mv.description)[:100],
            notes=f"Importado del estado de cuenta «{filename}»: {mv.description}"[:1000],
        ), actor_user_id=actor_id, today=today)
        res.created += 1
        res.total_cents += mv.amount_cents
        res.apartments.add(apt_id)
    return res


# ─── estado de cuenta de prueba ─────────────────────────────────────────

DEMO_BANK = "Banco Ejemplo, S.A."


async def demo_statement_pdf(session: AsyncSession, res: Residential, today: date) -> bytes:
    """Estado de cuenta FICTICIO para probar la conciliación con los morosos de la demo."""
    from fpdf import FPDF

    from app.modules.reports.export import FONTS

    states = await account_states(session, res.id, today)
    rows = (await session.execute(
        select(Apartment, Resident).join(ApartmentResident, ApartmentResident.apartment_id == Apartment.id)
        .join(Resident, Resident.id == ApartmentResident.resident_id)
        .where(Apartment.residential_id == res.id, ApartmentResident.end_date.is_(None),
               ApartmentResident.is_billing_responsible.is_(True))
        .order_by(Apartment.number))).all()
    owing = [(a, r, states[a.id]) for a, r in rows if a.id in states and states[a.id].overdue_cents > 0]
    if len(owing) < 4:
        raise StatementError("Hacen falta al menos 4 apartamentos con cuotas vencidas para el ejemplo.")
    step = max(1, len(owing) // 9)
    pick = owing[::step][:9]

    def upper(s: str) -> str:
        return _norm(s)

    def first_last(name: str) -> str:
        p = name.split()
        return upper(" ".join(p[:2]))

    lines: list[tuple[date, str, int]] = []  # (día, descripción, ±céntimos)
    d0 = today - timedelta(days=12)
    ref = 40817265
    used: set = set()
    for i, (a, r, st) in enumerate(pick):
        day = d0 + timedelta(days=1 + i)
        ref += 7919 * (i + 3)
        if i < 4:  # transferencia con nombre y apartamento, paga toda la deuda
            text, amount = f"TRANSF RECIBIDA {first_last(r.full_name)} APTO {a.number} REF {ref}", st.balance_cents
        elif i < 6:  # depósito con el nombre completo, paga una parte
            text, amount = f"DEP EFECTIVO {upper(r.full_name)}", max(100_00, st.overdue_cents // 2 // 100 * 100)
        elif i == 6:  # solo el apartamento
            text, amount = f"PAGO MANTENIMIENTO APTO {a.number.replace('-', '')}", st.balance_cents
        elif i == 7:  # sin nada: solo el monto coincide (con un apartamento de deuda única)
            balances = [x[2].balance_cents for x in owing]
            unique = [x for x in owing if balances.count(x[2].balance_cents) == 1 and x[0] not in used]
            if not unique:
                continue
            a, st = unique[0][0], unique[0][2]
            text, amount = f"DEPOSITO EN SUCURSAL REF {ref}", st.balance_cents
        else:
            text, amount = f"TRANSF RECIBIDA {upper(r.full_name)} REF {ref}", st.balance_cents
        if amount > 0:
            lines.append((day, text, amount))
            used.add(a)
    lines += [
        (d0 + timedelta(days=3), "TRANSF RECIBIDA JOSE A RODRIGUEZ PERALTA", 3_500_00),
        (d0 + timedelta(days=5), "PAGO NOMINA CONSERJERIA", -45_000_00),
        (d0 + timedelta(days=8), "PAGO SUPLIDOR LIMPIEZA Y JARDINERIA", -18_750_00),
        (today - timedelta(days=1), "COMISION MANEJO DE CUENTA", -350_00),
    ]
    lines.sort(key=lambda t: t[0])

    pdf = FPDF(unit="mm", format="A4")
    pdf.add_font("DejaVu", "", str(FONTS / "DejaVuSans.ttf"))
    pdf.add_font("DejaVu", "B", str(FONTS / "DejaVuSans-Bold.ttf"))
    pdf.set_auto_page_break(auto=True, margin=18)
    pdf.add_page()
    pdf.set_margins(14, 14, 14)
    pdf.set_font("DejaVu", "B", 15)
    pdf.cell(0, 8, DEMO_BANK, new_x="LMARGIN", new_y="NEXT")
    pdf.set_font("DejaVu", "", 9)
    pdf.set_text_color(200, 30, 50)
    pdf.cell(0, 5, "DOCUMENTO DE PRUEBA — BANCO Y DATOS FICTICIOS, SOLO PARA DEMOSTRACIÓN",
             new_x="LMARGIN", new_y="NEXT")
    pdf.set_text_color(0, 0, 0)
    pdf.ln(3)
    pdf.set_font("DejaVu", "B", 11)
    pdf.cell(0, 6, "Estado de cuenta", new_x="LMARGIN", new_y="NEXT")
    pdf.set_font("DejaVu", "", 9)
    start, end = lines[0][0], today
    for label, value in [("Titular", res.name), ("Cuenta corriente", "000-123456-7 (ficticia)"),
                         ("Período", f"{start:%d/%m/%Y} al {end:%d/%m/%Y}"), ("Moneda", "Pesos dominicanos (DOP)")]:
        pdf.cell(34, 5, label + ":")
        pdf.cell(0, 5, value, new_x="LMARGIN", new_y="NEXT")
    pdf.ln(4)

    opening = 1_250_000_00
    widths = [22, 96, 22, 22, 26]
    pdf.set_font("DejaVu", "B", 8)
    pdf.set_fill_color(230, 236, 235)
    for w, h in zip(widths, ["Fecha", "Descripción", "Débito", "Crédito", "Balance"], strict=True):
        pdf.cell(w, 7, h, border="B", fill=True, align="R" if h in ("Débito", "Crédito", "Balance") else "L")
    pdf.ln()
    pdf.set_font("DejaVu", "", 8)
    pdf.cell(sum(widths[:4]), 6, "Balance anterior")
    pdf.cell(widths[4], 6, f"{opening / 100:,.2f}", align="R", new_x="LMARGIN", new_y="NEXT")
    balance = opening
    for day, text, amount in lines:
        balance += amount
        pdf.cell(widths[0], 6, day.strftime("%d/%m/%Y"))
        pdf.cell(widths[1], 6, text[:58])
        pdf.cell(widths[2], 6, f"{-amount / 100:,.2f}" if amount < 0 else "", align="R")
        pdf.cell(widths[3], 6, f"{amount / 100:,.2f}" if amount > 0 else "", align="R")
        pdf.cell(widths[4], 6, f"{balance / 100:,.2f}", align="R", new_x="LMARGIN", new_y="NEXT")
    pdf.ln(3)
    pdf.set_font("DejaVu", "B", 9)
    pdf.cell(0, 6, f"Balance final: {format_money(balance, 'DOP')}", new_x="LMARGIN", new_y="NEXT")
    pdf.set_font("DejaVu", "", 7)
    pdf.set_text_color(110, 110, 110)
    pdf.cell(0, 5, f"Generado por Gestión de Condominios el {datetime.now():%d/%m/%Y %H:%M}. "
                   "No es un documento bancario.", new_x="LMARGIN", new_y="NEXT")
    return bytes(pdf.output())
