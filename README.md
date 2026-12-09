# Gestión de Condominios

Sistema de administración de residenciales con chatbot de WhatsApp.
Python · NiceGUI · FastAPI · SQLAlchemy.

**Estado:** ya funciona: inicio de sesión con verificación en dos pasos y permisos por rol, panel,
residenciales, edificios, apartamentos, residentes, cuotas y pagos (generación mensual, cuotas
puntuales, registro de pagos, reversión, anulación, morosidad), WhatsApp con envío asistido desde
tu WhatsApp Web (plantillas, destinatarios, cola de envío, grupos), informes con gráficos y descarga
en Excel y PDF, usuarios y roles, importación desde Excel, métodos de pago editables y registro de
auditoría, y chatbot de WhatsApp con menú de botones, reporte de averías con formulario nativo,
casos con plazo de respuesta según la severidad, pagos, saldo y obras del residencial (con simulador para probarlo sin
conectar nada; la conexión con Meta se explica en [`docs/WHATSAPP.md`](docs/WHATSAPP.md)), y
proyectos del residencial (pintura, parque…) con avance, historial y aviso a los residentes por
WhatsApp, y conciliación bancaria (subir el estado de cuenta en PDF o CSV y registrar los depósitos de
los residentes como pagos), gastos con caja chica y tareas internas, informe mensual a los residentes
y lectura mensual del gas (fotos por WhatsApp o desde el celular, cobro y aviso a cada residente). Falta:
recordatorios automáticos y el despliegue en producción.
La arquitectura completa y el plan por fases están en [`docs/ARQUITECTURA.md`](docs/ARQUITECTURA.md).

---

## Arrancar en tu ordenador (Windows + VS Code)

No necesitas instalar ninguna base de datos: en tu ordenador la app guarda todo en un
archivo, `datos_desarrollo.db`, que se crea solo.

Todos los comandos van en la terminal de VS Code (`Ctrl + ñ`), dentro de `C:\gestion_condominio`.

**1. Comprueba que tienes Python 3.11 o superior**

```powershell
py --version
```

Si sale una versión anterior, instala Python 3.12 o 3.13 desde python.org.

**2. Crea y activa el entorno virtual** (si ya tenías una carpeta `.venv`, bórrala antes)

```powershell
py -m venv .venv
.venv\Scripts\Activate.ps1
```

Verás `(.venv)` al principio de la línea. En VS Code: `Ctrl + Shift + P` →
**Python: Select Interpreter** → elige el de `.venv`.

**3. Instala las dependencias**

```powershell
python -m pip install --upgrade pip
pip install -r requirements-dev.txt
```

**4. (Opcional) Carga los datos de demostración**

```powershell
python -m app.demo
```

Crea un residencial de ejemplo con 24 apartamentos y un año de cuotas y pagos, y un usuario:

- Email: `admin@demo.local`
- Contraseña: `demo123456`

Para una demostración a escala, `python -m app.demo --grande` añade otro residencial,
«Los Almendros (DEMO)», con 40 edificios de 4 pisos y 2 apartamentos por piso (320 apartamentos).
Se elige con el selector de residencial de arriba a la izquierda.

**Atajo:** en lugar de los pasos 2 a 5 puedes hacer doble clic en `iniciar.bat`, que lo hace todo.

**5. Arranca la aplicación**

```powershell
python main.py
```

Se abre el navegador en http://localhost:8080. Si no cargaste la demostración, verás la
**configuración inicial**: crea tu usuario y tu primer residencial.

Para pararla: `Ctrl + C` en la terminal. Mientras está en marcha, cada vez que guardas un
archivo `.py` se recarga sola.

**Empezar de cero:** para la app y borra el archivo `datos_desarrollo.db`.

---

## Pruebas

```powershell
pytest
```

Resultado esperado: `130 passed, 21 skipped`. Las 21 omitidas son las de PostgreSQL; solo se
ejecutan si defines `TEST_ADMIN_DATABASE_URL` (ver `.env.example`). Las pruebas usan su propia
base de datos temporal y no tocan tus datos.

---

## Configuración

En tu ordenador no hace falta configurar nada. Para cambiar algo, copia `.env.example` como
`.env` y edítalo. En producción (Railway) se usa PostgreSQL y hay que definir, como mínimo,
`APP_ENV=production`, `DATABASE_URL` y `APP_SECRET_KEY`. La guía completa está en
[docs/RAILWAY.md](docs/RAILWAY.md).

## Estructura

```
main.py                 arranque de la aplicación
app/pages/              páginas (panel, apartamentos, residentes, cuotas y pagos, WhatsApp, informes…)
app/ui/                 tema visual, estructura común y control de acceso a páginas
app/modules/            lógica de negocio: apartamentos, residentes, cuotas, pagos, saldos, mensajes, informes
app/auth/               usuarios, sesiones, 2FA y permisos
app/db/                 modelos y conexión a la base de datos
app/demo.py             datos de demostración
migrations/             cambios de la base de datos (Alembic)
tests/                  pruebas automáticas
docs/                   arquitectura y plan
```

## Comandos útiles

| Acción | Comando |
|---|---|
| Activar el entorno | `.venv\Scripts\Activate.ps1` |
| Arrancar la app | `python main.py` |
| Datos de demostración | `python -m app.demo` (y `--grande` para 320 apartamentos) |
| Pruebas | `pytest` |
| Crear una migración tras cambiar modelos | `alembic revision --autogenerate -m "descripcion"` |
| Revisar estilo | `ruff check .` |
