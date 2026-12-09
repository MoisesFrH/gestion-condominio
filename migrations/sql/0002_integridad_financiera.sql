-- =============================================================================
--  0002 · Integridad financiera
--  Lo que no se puede expresar con CHECK/UNIQUE en los modelos:
--  tablas de solo inserción, inmutabilidad de pagos y cuotas, y coherencia
--  de las asignaciones de pago. La base de datos rechaza por sí misma
--  cualquier operación incoherente, aunque haya un bug en la aplicación.
-- =============================================================================

-- ─── 0. Fechas de período: siempre el día 1 del mes ──────────────────────

ALTER TABLE monthly_fees
  ADD CONSTRAINT ck_monthly_fees_from_month CHECK (effective_from = date_trunc('month', effective_from)::date);
ALTER TABLE invoices
  ADD CONSTRAINT ck_invoices_period_first_day CHECK (period = date_trunc('month', period)::date);

-- ─── 1. Tablas de solo inserción ──────────────────────────────────────────

CREATE OR REPLACE FUNCTION app_forbid_mutation() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
  RAISE EXCEPTION 'La tabla % es de solo inserción: % no permitido. Usa un contra-asiento.',
    TG_TABLE_NAME, TG_OP
    USING ERRCODE = 'check_violation';
END $$;

CREATE TRIGGER account_movements_append_only
  BEFORE UPDATE OR DELETE ON account_movements
  FOR EACH ROW EXECUTE FUNCTION app_forbid_mutation();

CREATE TRIGGER payment_allocations_append_only
  BEFORE UPDATE OR DELETE ON payment_allocations
  FOR EACH ROW EXECUTE FUNCTION app_forbid_mutation();

CREATE TRIGGER audit_logs_append_only
  BEFORE UPDATE OR DELETE ON audit_logs
  FOR EACH ROW EXECUTE FUNCTION app_forbid_mutation();

-- ─── 2. Pagos: no se borran; solo se revierten o se les adjunta comprobante ─

CREATE OR REPLACE FUNCTION app_guard_payment() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
  IF TG_OP = 'DELETE' THEN
    RAISE EXCEPTION 'Los pagos no se eliminan: revierte el pago.' USING ERRCODE = 'check_violation';
  END IF;
  IF (NEW.residential_id, NEW.apartment_id, NEW.resident_id, NEW.payment_method_id,
      NEW.amount_cents, NEW.paid_at, NEW.idempotency_key, NEW.created_by_id, NEW.created_at)
     IS DISTINCT FROM
     (OLD.residential_id, OLD.apartment_id, OLD.resident_id, OLD.payment_method_id,
      OLD.amount_cents, OLD.paid_at, OLD.idempotency_key, OLD.created_by_id, OLD.created_at) THEN
    RAISE EXCEPTION 'Los datos económicos de un pago son inmutables.' USING ERRCODE = 'check_violation';
  END IF;
  IF OLD.status = 'reversed' AND NEW IS DISTINCT FROM OLD THEN
    RAISE EXCEPTION 'Un pago revertido no puede modificarse.' USING ERRCODE = 'check_violation';
  END IF;
  RETURN NEW;
END $$;

CREATE TRIGGER payments_guard
  BEFORE UPDATE OR DELETE ON payments
  FOR EACH ROW EXECUTE FUNCTION app_guard_payment();

-- ─── 3. Cuotas: importe, período y número son inmutables; se anulan, no se borran ─

CREATE OR REPLACE FUNCTION app_guard_invoice() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
  IF TG_OP = 'DELETE' THEN
    RAISE EXCEPTION 'Las cuotas no se eliminan: anúlala.' USING ERRCODE = 'check_violation';
  END IF;
  IF (NEW.residential_id, NEW.apartment_id, NEW.amount_cents, NEW.period,
      NEW.dedupe_key, NEW.number, NEW.issue_date)
     IS DISTINCT FROM
     (OLD.residential_id, OLD.apartment_id, OLD.amount_cents, OLD.period,
      OLD.dedupe_key, OLD.number, OLD.issue_date) THEN
    RAISE EXCEPTION 'Importe, período y número de una cuota emitida son inmutables.'
      USING ERRCODE = 'check_violation';
  END IF;
  IF OLD.status = 'void' AND NEW.status <> 'void' THEN
    RAISE EXCEPTION 'Una cuota anulada no puede reactivarse.' USING ERRCODE = 'check_violation';
  END IF;
  RETURN NEW;
END $$;

CREATE TRIGGER invoices_guard
  BEFORE UPDATE OR DELETE ON invoices
  FOR EACH ROW EXECUTE FUNCTION app_guard_invoice();

-- ─── 4. Coherencia de asignaciones (se comprueba al confirmar la transacción) ─

CREATE OR REPLACE FUNCTION app_check_allocation() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
  p   payments%ROWTYPE;
  inv invoices%ROWTYPE;
  allocated_payment bigint;
  allocated_invoice bigint;
BEGIN
  SELECT * INTO p   FROM payments WHERE id = NEW.payment_id;
  SELECT * INTO inv FROM invoices WHERE id = NEW.invoice_id;

  IF p.apartment_id <> inv.apartment_id THEN
    RAISE EXCEPTION 'El pago y la cuota % pertenecen a apartamentos distintos.', inv.number
      USING ERRCODE = 'check_violation';
  END IF;
  IF p.status <> 'confirmed' THEN
    RAISE EXCEPTION 'No se puede asignar un pago revertido.' USING ERRCODE = 'check_violation';
  END IF;
  IF inv.status = 'void' THEN
    RAISE EXCEPTION 'No se puede asignar un pago a una cuota anulada.' USING ERRCODE = 'check_violation';
  END IF;

  SELECT coalesce(sum(amount_cents), 0) INTO allocated_payment
    FROM payment_allocations WHERE payment_id = NEW.payment_id;
  IF allocated_payment > p.amount_cents THEN
    RAISE EXCEPTION 'Se ha asignado más (%) que el importe del pago (%).', allocated_payment, p.amount_cents
      USING ERRCODE = 'check_violation';
  END IF;

  SELECT coalesce(sum(a.amount_cents), 0) INTO allocated_invoice
    FROM payment_allocations a
    JOIN payments pp ON pp.id = a.payment_id AND pp.status = 'confirmed'
   WHERE a.invoice_id = NEW.invoice_id;
  IF allocated_invoice > inv.amount_cents THEN
    RAISE EXCEPTION 'La cuota % quedaría sobrepagada (% > %).', inv.number, allocated_invoice, inv.amount_cents
      USING ERRCODE = 'check_violation';
  END IF;
  IF inv.paid_cents <> allocated_invoice THEN
    RAISE EXCEPTION 'paid_cents de la cuota % (%) no coincide con sus asignaciones (%).',
      inv.number, inv.paid_cents, allocated_invoice
      USING ERRCODE = 'check_violation';
  END IF;
  RETURN NULL;
END $$;

CREATE CONSTRAINT TRIGGER payment_allocations_consistency
  AFTER INSERT ON payment_allocations
  DEFERRABLE INITIALLY DEFERRED
  FOR EACH ROW EXECUTE FUNCTION app_check_allocation();

-- ─── 5. Vista de saldos ───────────────────────────────────────────────────
-- El saldo SIEMPRE sale del libro mayor. >0 = debe; <0 = saldo a favor.
-- security_invoker: la vista respeta las políticas RLS de quien consulta.

CREATE VIEW v_apartment_balances WITH (security_invoker = true) AS
SELECT a.residential_id,
       a.id                                     AS apartment_id,
       coalesce(sum(m.amount_cents), 0)::bigint AS balance_cents,
       max(m.occurred_at)                       AS last_movement_at
  FROM apartments a
  LEFT JOIN account_movements m ON m.apartment_id = a.id
 GROUP BY a.residential_id, a.id;
