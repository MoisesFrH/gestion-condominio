# Despliegue en Railway

El sistema corre en Railway como **un servicio web** (este repositorio) más una base de datos
**PostgreSQL** y un **volumen** para los archivos (comprobantes, fotos del gas). Cada vez que se
sube una versión nueva a GitHub, Railway la despliega sola.

## Qué hace Railway al desplegar

1. Instala Python (versión en `.python-version`) y las dependencias de `requirements.txt`.
2. Arranca con `scripts/start.sh` (configurado en `railway.json`):
   - aplica las migraciones (`alembic upgrade head`);
   - si `LOAD_DEMO=1`, carga la demostración cuando la base de datos está vacía;
   - arranca la aplicación en el puerto que da Railway (`PORT`).
3. Comprueba que responde en `/salud` antes de dar por bueno el despliegue.

## Variables del servicio web

| Variable | Valor |
|---|---|
| `APP_ENV` | `production` |
| `APP_URL` | `https://<dominio>.up.railway.app` (el dominio público del servicio) |
| `DATABASE_URL` | `${{Postgres.DATABASE_URL}}` (referencia a la base de datos del proyecto) |
| `FILES_DIR` | `/data/archivos` (dentro del volumen montado en `/data`) |
| `APP_SECRET_KEY`, `APP_ENCRYPTION_KEY`, `APP_HMAC_KEY` | generadas con `generar_claves.bat` |
| `WHATSAPP_APP_SECRET` | clave secreta de la app de Meta |
| `WHATSAPP_VERIFY_TOKEN` | la palabra que se pone en Meta al configurar el webhook |
| `LOAD_DEMO` | `1` para tener la demostración (Residencial Las Palmeras) |
| `DEMO_ADMIN_PASSWORD` | contraseña de `admin@demo.local` (generada con `generar_claves.bat`) |

Sin `LOAD_DEMO`, la primera vez que se entra el sistema pide crear el primer administrador
(`/configuracion-inicial`).

**Importante:** `APP_ENCRYPTION_KEY` y `APP_HMAC_KEY` no se pueden cambiar después: los tokens de
WhatsApp y los documentos de identidad se guardan cifrados con ellas.

## En producción

- La verificación en dos pasos (2FA) es obligatoria para ver datos financieros. Se activa en
  **Mi cuenta** con una app como Google Authenticator.
- El token de WhatsApp y los IDs del número se configuran en el sistema
  (**Configuración → WhatsApp**), igual que en local.
- En Meta, la URL del webhook pasa a ser `https://<dominio>.up.railway.app/webhooks/whatsapp`.

## Pendiente para más adelante

- Rol de base de datos sin privilegios (`scripts/crear_rol_app.sql`) para que las políticas de
  Row Level Security apliquen también a la conexión de la app. Mientras tanto la app filtra por
  residencial en el código.
- Copias de seguridad: Railway hace copias del PostgreSQL según el plan; conviene probar una
  restauración antes de tener clientes.
