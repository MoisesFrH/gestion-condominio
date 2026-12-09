"""La base de datos debe rechazar por sí misma cualquier operación financiera
incoherente. Cada test intenta "romper" una regla y comprueba que falla."""

from __future__ import annotations

import uuid
from datetime import date

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.orm import Session

from app.db.models import Apartment, Invoice

# ─── utilidades ──────────────────────────────────────────────────────────


def new_id() -> uuid.UUID:
    return uuid.uuid4()


def emit_invoice(s: Session, w: dict, *, period=date(2026, 9, 1), key=None, apt=None,
                 amount=10000, fee=True) -> uuid.UUID:
    """Emite una cuota + su asiento CHARGE (lo que hará el servicio de facturación)."""
    A = w["A"]
    inv = new_id()
    s.execute(text("""
        INSERT INTO invoices (id, residential_id, apartment_id, monthly_fee_id, source, number,
                              concept, period, amount_cents, issue_date, due_date, dedupe_key)
        VALUES (:id, :rid, :apt, :fee, :src, :num, 'Cuota', :period, :amt, :period,
                :period + 9, :key)"""),
        dict(id=inv, rid=A["res"], apt=apt or A["apt1"], fee=A["fee"] if fee else None,
             src="recurring" if fee else "manual", num=f"N-{inv.hex[:8]}", period=period,
             amt=amount, key=key or f"fee:{A['fee']}:{period:%Y-%m}"))
    s.execute(text("""
        INSERT INTO account_movements (id, residential_id, apartment_id, type, amount_cents,
                                       occurred_at, description, invoice_id)
        VALUES (:id, :rid, :apt, 'charge', :amt, :period, 'Cuota', :inv)"""),
        dict(id=new_id(), rid=A["res"], apt=apt or A["apt1"], amt=amount, period=period, inv=inv))
    return inv


def record_payment(s: Session, w: dict, amount: int, *, key=None, apt=None) -> uuid.UUID:
    """Registra un pago + su asiento PAYMENT."""
    A = w["A"]
    pay = new_id()
    s.execute(text("""
        INSERT INTO payments (id, residential_id, apartment_id, payment_method_id, amount_cents,
                              paid_at, idempotency_key, created_by_id)
        VALUES (:id, :rid, :apt, :pm, :amt, '2026-10-05', :key, :uid)"""),
        dict(id=pay, rid=A["res"], apt=apt or A["apt1"], pm=A["pm"], amt=amount,
             key=key or pay.hex, uid=w["user"]))
    s.execute(text("""
        INSERT INTO account_movements (id, residential_id, apartment_id, type, amount_cents,
                                       occurred_at, description, payment_id)
        VALUES (:id, :rid, :apt, 'payment', :amt, '2026-10-05', 'Pago', :pay)"""),
        dict(id=new_id(), rid=A["res"], apt=apt or A["apt1"], amt=-amount, pay=pay))
    return pay


def allocate(s: Session, w: dict, pay, inv, amount: int, *, update_cache=True) -> None:
    s.execute(text("""
        INSERT INTO payment_allocations (id, residential_id, payment_id, invoice_id, amount_cents)
        VALUES (:id, :rid, :pay, :inv, :amt)"""),
        dict(id=new_id(), rid=w["A"]["res"], pay=pay, inv=inv, amt=amount))
    if update_cache:
        s.execute(text("""
            UPDATE invoices SET paid_cents = paid_cents + :amt,
                   status = CASE WHEN paid_cents + :amt >= amount_cents THEN 'paid'::invoice_status
                                 ELSE 'partially_paid'::invoice_status END
             WHERE id = :inv"""), dict(amt=amount, inv=inv))


def balance(s: Session, apt) -> int:
    return s.execute(text("SELECT balance_cents FROM v_apartment_balances WHERE apartment_id = :a"),
                     {"a": apt}).scalar_one()


def must_fail(engine, fn, match: str):
    """Ejecuta fn en una transacción y exige que la BD la rechace con `match`."""
    with pytest.raises((IntegrityError, DBAPIError)) as exc:
        with Session(engine) as s, s.begin():
            fn(s)
    assert match.lower() in str(exc.value.orig).lower(), str(exc.value.orig)


# ─── cuotas ──────────────────────────────────────────────────────────────


def test_generar_la_misma_cuota_dos_veces_falla(engine, world):
    with Session(engine) as s, s.begin():
        emit_invoice(s, world)
    must_fail(engine, lambda s: emit_invoice(s, world), "uq_invoices_residential_id_dedupe_key")


def test_periodo_debe_ser_primer_dia_del_mes(engine, world):
    must_fail(engine, lambda s: emit_invoice(s, world, period=date(2026, 11, 15)),
              "ck_invoices_period_first_day")


def test_importe_de_cuota_emitida_es_inmutable(engine, world):
    with Session(engine) as s, s.begin():
        inv = emit_invoice(s, world)
    must_fail(engine, lambda s: s.execute(text("UPDATE invoices SET amount_cents = 5 WHERE id = :i"),
                                          {"i": inv}), "inmutables")


def test_cuota_no_se_borra(engine, world):
    with Session(engine) as s, s.begin():
        inv = emit_invoice(s, world)
    must_fail(engine, lambda s: s.execute(text("DELETE FROM invoices WHERE id = :i"), {"i": inv}),
              "no se eliminan")


def test_anular_cuota_exige_motivo(engine, world):
    with Session(engine) as s, s.begin():
        inv = emit_invoice(s, world)
    must_fail(engine, lambda s: s.execute(text(
        "UPDATE invoices SET status = 'void', voided_at = now(), voided_by_id = :u WHERE id = :i"),
        {"i": inv, "u": world["user"]}), "ck_invoices_void_reason")


def test_segundo_cargo_para_la_misma_cuota_falla(engine, world):
    with Session(engine) as s, s.begin():
        inv = emit_invoice(s, world)
    must_fail(engine, lambda s: s.execute(text("""
        INSERT INTO account_movements (id, residential_id, apartment_id, type, amount_cents,
                                       occurred_at, description, invoice_id)
        VALUES (gen_random_uuid(), :r, :a, 'charge', 10000, '2026-09-01', 'x', :i)"""),
        {"r": world["A"]["res"], "a": world["A"]["apt1"], "i": inv}),
        "uq_movement_charge_per_invoice")


def test_asiento_con_signo_incoherente_falla(engine, world):
    with Session(engine) as s, s.begin():
        inv = emit_invoice(s, world)
    must_fail(engine, lambda s: s.execute(text("""
        INSERT INTO account_movements (id, residential_id, apartment_id, type, amount_cents,
                                       occurred_at, description, invoice_id)
        VALUES (gen_random_uuid(), :r, :a, 'void_charge', 500, '2026-09-01', 'x', :i)"""),
        {"r": world["A"]["res"], "a": world["A"]["apt1"], "i": inv}), "ck_account_movements_sign")


# ─── pagos y asignaciones ────────────────────────────────────────────────


def test_pago_parcial_repartido_entre_cuotas_y_saldo(engine, world):
    with Session(engine) as s, s.begin():
        sep = emit_invoice(s, world, period=date(2026, 9, 1))
        oct_ = emit_invoice(s, world, period=date(2026, 10, 1))
        pay = record_payment(s, world, 15000)
        allocate(s, world, pay, sep, 10000)
        allocate(s, world, pay, oct_, 5000)
    with Session(engine) as s:
        assert balance(s, world["A"]["apt1"]) == 5000  # 200,00 − 150,00
        inv_sep, inv_oct = s.get(Invoice, sep), s.get(Invoice, oct_)
        assert (inv_sep.status.value, inv_oct.status.value) == ("paid", "partially_paid")
        assert sum(a.amount_cents for a in inv_oct.allocations) == 5000
        assert s.get(Apartment, world["A"]["apt1"]).building.code == "A"


def test_doble_envio_del_formulario_de_pago_falla(engine, world):
    with Session(engine) as s, s.begin():
        record_payment(s, world, 1000, key="form-123")
    must_fail(engine, lambda s: record_payment(s, world, 1000, key="form-123"),
              "uq_payments_residential_id_idempotency_key")


def test_sobrepagar_una_cuota_falla(engine, world):
    with Session(engine) as s, s.begin():
        inv = emit_invoice(s, world)

    def go(s):
        pay = record_payment(s, world, 15000)
        allocate(s, world, pay, inv, 15000)

    must_fail(engine, go, "ck_invoices_paid")


def test_asignar_mas_que_el_importe_del_pago_falla(engine, world):
    with Session(engine) as s, s.begin():
        inv = emit_invoice(s, world)

    def go(s):
        pay = record_payment(s, world, 1000)
        allocate(s, world, pay, inv, 2000)

    must_fail(engine, go, "que el importe del pago")


def test_asignacion_sin_actualizar_paid_cents_falla(engine, world):
    with Session(engine) as s, s.begin():
        inv = emit_invoice(s, world)

    def go(s):
        pay = record_payment(s, world, 1000)
        allocate(s, world, pay, inv, 1000, update_cache=False)

    must_fail(engine, go, "no coincide")


def test_pago_asignado_a_cuota_de_otro_apartamento_falla(engine, world):
    with Session(engine) as s, s.begin():
        inv_apt2 = emit_invoice(s, world, apt=world["A"]["apt2"], key="manual:1", fee=False)

    def go(s):
        pay = record_payment(s, world, 10000)  # pago del apt1
        allocate(s, world, pay, inv_apt2, 10000)

    must_fail(engine, go, "apartamentos distintos")


def test_pago_es_inmutable_y_no_se_borra(engine, world):
    with Session(engine) as s, s.begin():
        pay = record_payment(s, world, 1000)
    must_fail(engine, lambda s: s.execute(text("UPDATE payments SET amount_cents = 1 WHERE id = :p"),
                                          {"p": pay}), "inmutables")
    must_fail(engine, lambda s: s.execute(text("DELETE FROM payments WHERE id = :p"), {"p": pay}),
              "no se eliminan")


def test_libro_mayor_es_de_solo_insercion(engine, world):
    with Session(engine) as s, s.begin():
        record_payment(s, world, 1000)
    must_fail(engine, lambda s: s.execute(text(
        "UPDATE account_movements SET amount_cents = -1 WHERE residential_id = :r"),
        {"r": world["A"]["res"]}), "solo inserción")
    must_fail(engine, lambda s: s.execute(text(
        "DELETE FROM account_movements WHERE residential_id = :r"), {"r": world["A"]["res"]}),
        "solo inserción")


def test_reversion_de_pago_exige_motivo_y_restaura_saldo(engine, world):
    with Session(engine) as s, s.begin():
        inv = emit_invoice(s, world)
        pay = record_payment(s, world, 10000)
        allocate(s, world, pay, inv, 10000)

    must_fail(engine, lambda s: s.execute(text(
        "UPDATE payments SET status = 'reversed', reversed_at = now(), reversed_by_id = :u "
        "WHERE id = :p"), {"p": pay, "u": world["user"]}), "ck_payments_reversal")

    with Session(engine) as s, s.begin():  # reversión correcta (lo que hará el servicio)
        s.execute(text("""UPDATE payments SET status = 'reversed', reversed_at = now(),
                          reversed_by_id = :u, reversal_reason = 'Transferencia devuelta'
                          WHERE id = :p"""), {"p": pay, "u": world["user"]})
        s.execute(text("""INSERT INTO account_movements (id, residential_id, apartment_id, type,
                              amount_cents, occurred_at, description, payment_id)
                          VALUES (gen_random_uuid(), :r, :a, 'payment_reversal', 10000,
                                  '2026-10-06', 'Reversión', :p)"""),
                  {"r": world["A"]["res"], "a": world["A"]["apt1"], "p": pay})
        s.execute(text("UPDATE invoices SET paid_cents = 0, status = 'pending' WHERE id = :i"),
                  {"i": inv})
    with Session(engine) as s:
        assert balance(s, world["A"]["apt1"]) == 10000

    must_fail(engine, lambda s: s.execute(text(
        "UPDATE payments SET notes = 'x' WHERE id = :p"), {"p": pay}), "revertido")


# ─── recordatorios ───────────────────────────────────────────────────────


def test_aviso_al_administrador_no_se_duplica(engine, world):
    A = world["A"]
    with Session(engine) as s, s.begin():
        inv = emit_invoice(s, world)
        rule = new_id()
        s.execute(text("""INSERT INTO automation_rules (id, residential_id, name, offset_days, action)
                          VALUES (:id, :r, 'Escalado +30', 30, 'notify_admin')"""),
                  {"id": rule, "r": A["res"]})
        s.execute(text("""INSERT INTO automation_executions (id, residential_id, rule_id, invoice_id)
                          VALUES (gen_random_uuid(), :r, :rule, :inv)"""),
                  {"r": A["res"], "rule": rule, "inv": inv})
    must_fail(engine, lambda s: s.execute(text("""
        INSERT INTO automation_executions (id, residential_id, rule_id, invoice_id)
        VALUES (gen_random_uuid(), :r, :rule, :inv)"""), {"r": A["res"], "rule": rule, "inv": inv}),
        "uq_automation_executions_rule_id_invoice_id_resident_id")
