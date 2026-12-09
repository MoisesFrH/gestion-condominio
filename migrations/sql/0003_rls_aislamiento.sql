-- =============================================================================
--  0003 · Aislamiento entre residenciales con Row Level Security
--  Segunda línea de defensa: aunque una consulta olvide filtrar por
--  residential_id, PostgreSQL solo devuelve filas del residencial activo.
--
--  Cómo funciona
--  - Cada transacción de la app fija:  set_config('app.residential_id', <id>, true)
--    (lo hace app/db/session.py → tenant_session()).
--  - Las políticas solo afectan a roles que NO son dueños de las tablas.
--    En desarrollo, conectando con el usuario propietario, no cambia nada.
--    En producción la app se conecta con un rol sin privilegios
--    (ver scripts/crear_rol_app.sql) y el aislamiento queda activo.
-- =============================================================================

DO $$
DECLARE
  t text;
  tenant_tables text[] := ARRAY[
    'buildings','apartments','residents','apartment_residents','monthly_fees',
    'invoices','payment_methods','payments','payment_allocations','account_movements',
    'messaging_channels','whatsapp_contacts','whatsapp_conversations','whatsapp_messages',
    'verification_challenges','message_templates','campaigns','campaign_recipients',
    'whatsapp_groups','group_posts','knowledge_base','notifications','automation_rules',
    'automation_executions','documents','support_tickets','memberships'
  ];
BEGIN
  FOREACH t IN ARRAY tenant_tables LOOP
    EXECUTE format('ALTER TABLE %I ENABLE ROW LEVEL SECURITY', t);
    EXECUTE format($p$
      CREATE POLICY tenant_isolation ON %I
        USING (residential_id::text = current_setting('app.residential_id', true))
        WITH CHECK (residential_id::text = current_setting('app.residential_id', true))
    $p$, t);
  END LOOP;
END $$;

-- audit_logs admite residential_id NULL (eventos de plataforma).
ALTER TABLE audit_logs ENABLE ROW LEVEL SECURITY;
CREATE POLICY tenant_isolation ON audit_logs
  USING (residential_id::text = current_setting('app.residential_id', true))
  WITH CHECK (residential_id IS NULL OR residential_id::text = current_setting('app.residential_id', true));

-- El webhook entrante solo conoce el phone_number_id de Meta. Esta función
-- (SECURITY DEFINER, devuelve solo identificadores) resuelve el residencial
-- antes de fijar el contexto, sin abrir la tabla al rol de aplicación.
CREATE OR REPLACE FUNCTION app_resolve_channel(p_phone_number_id text)
RETURNS TABLE (residential_id uuid, channel_id uuid)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public AS $$
  SELECT residential_id, id FROM messaging_channels
   WHERE phone_number_id = p_phone_number_id AND is_active;
$$;
