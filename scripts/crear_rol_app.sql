-- Rol con el que se conecta la aplicación en PRODUCCIÓN (Fase 7).
-- No es dueño de las tablas ni tiene BYPASSRLS, así que las políticas de
-- Row Level Security (migración 0003) le aplican: solo ve el residencial activo.
-- Ejecutar como el usuario propietario, cambiando la contraseña.

CREATE ROLE app_runtime LOGIN PASSWORD 'CAMBIAR_POR_UNA_CLAVE_LARGA';
DO $$ BEGIN
  EXECUTE format('GRANT CONNECT ON DATABASE %I TO app_runtime', current_database());
END $$;
GRANT USAGE ON SCHEMA public TO app_runtime;
GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO app_runtime;
ALTER DEFAULT PRIVILEGES IN SCHEMA public
  GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO app_runtime;

-- Luego:  DATABASE_URL=postgresql://app_runtime:...@host/base
--         DATABASE_MIGRATION_URL=postgresql://<propietario>:...@host/base
