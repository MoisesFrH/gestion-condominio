# Gestión de Condominios — Arquitectura técnica (Fase 1)

Plataforma para administrar residenciales: apartamentos, residentes, cuotas, pagos y comunicación por WhatsApp con un chatbot que consulta datos reales.

**Stack:** Python · FastAPI · NiceGUI · SQLAlchemy 2 · Alembic · PostgreSQL (producción) y SQLite (desarrollo local).

Este documento fija las decisiones antes de escribir módulos. Todo lo descrito aquí ya está implementado y probado en:

- `app/db/models/`: modelos SQLAlchemy (36 tablas)
- `migrations/`: migraciones Alembic (esquema, integridad financiera, aislamiento por residencial)
- `tests/`: pruebas automáticas (20 sobre SQLite y 21 de la capa de integridad de PostgreSQL)

---

## 1. Principios que guían todas las decisiones

1. **El saldo sale de un libro mayor, nunca de un campo editable.** Cada cuota, pago, anulación o ajuste es un asiento inmutable. Saldo = suma de asientos.
2. **La base de datos se defiende sola.** Restricciones, triggers y claves foráneas compuestas impiden datos financieros incoherentes aunque la aplicación tenga un bug.
3. **El chatbot nunca genera cifras.** El modelo de IA decide *qué* consultar; el código decide *qué* se responde con números.
4. **Aislamiento entre residenciales en tres capas**: aplicación, claves foráneas compuestas y Row Level Security.
5. **Integraciones detrás de interfaces.** WhatsApp, IA, email y almacenamiento son adaptadores intercambiables.
6. **Todo lo que sale del sistema pasa por una cola** con reintentos, idempotencia y registro de estado.

---

## 2. Vista general

```mermaid
flowchart LR
  subgraph Clientes
    A[Panel admin<br/>NiceGUI]:::ui
    P[Portal residente<br/>opcional]:::ui
    W[(WhatsApp<br/>residentes)]:::ext
  end

  subgraph "Servicio web (FastAPI + NiceGUI, uvicorn)"
    UI[Páginas NiceGUI]
    WH[/webhooks/whatsapp/]
    SRV[Servicios de dominio<br/>app/modules]
  end

  subgraph "Servicio worker (Procrastinate)"
    Q[Cola + tareas<br/>programadas]
    BOT[Orquestador<br/>chatbot]
    SEND[Envíos WhatsApp<br/>campañas · recordatorios]
  end

  DB[(PostgreSQL<br/>datos + cola + outbox)]
  META[WhatsApp Cloud API]:::ext
  LLM[Gemini / otro LLM]:::ext
  MAIL[Email]:::ext
  S3[(Bucket privado<br/>comprobantes)]:::ext

  A --> UI --> SRV --> DB
  P --> UI
  W <--> META
  META -- webhook firmado --> WH --> DB
  DB --> Q --> BOT --> LLM
  BOT --> SRV
  Q --> SEND --> META
  SRV --> S3
  Q --> MAIL

  classDef ui fill:#eef2ff,stroke:#6366f1
  classDef ext fill:#f8fafc,stroke:#94a3b8
```

**Una sola base de código Python, dos procesos:**

| Proceso | Comando | Responsabilidad |
|---|---|---|
| **web** | `python main.py` | Panel y portal (NiceGUI montado sobre FastAPI), webhooks (solo validan, registran y encolan), exportaciones |
| **worker** | `procrastinate --app=app.jobs.app worker` | Respuestas del chatbot, envíos de WhatsApp, campañas, recordatorios, generación mensual de cuotas, marcado de vencidas, reintentos |

El `app` de NiceGUI es una aplicación FastAPI: la interfaz y las rutas de API (webhooks, `/salud`) comparten servidor, configuración y sesión de base de datos.

---

## 3. Decisiones técnicas importantes

### 3.1 Stack

| Capa | Elección | Motivo |
|---|---|---|
| Interfaz | **NiceGUI** (componentes Quasar + clases Tailwind) | Todo en Python; tablas, formularios, diálogos y gráficos listos. Tema propio para un aspecto moderno y limpio (fondo claro, sidebar, tarjetas) |
| Gráficos | `ui.echart` (ECharts) | Incluido en NiceGUI; interactivo y limpio |
| API / webhooks | **FastAPI** | Validación con Pydantic, rutas async, mismo proceso que la interfaz |
| ORM | **SQLAlchemy 2.1** (tipado con `Mapped[...]`) | Estándar en Python; soporta todo lo que necesitamos de PostgreSQL |
| Migraciones | **Alembic** | El esquema se versiona; el SQL que el ORM no expresa (triggers, RLS) va en archivos `.sql` aplicados por migraciones |
| Drivers | **asyncpg** (web) y **psycopg 3** (migraciones, scripts, tests) | Ver 3.7 |
| Base de datos | PostgreSQL 15+ gestionado | Necesario para `NULLS NOT DISTINCT`, RLS y triggers diferidos |
| Validación | Pydantic v2 | Los mismos esquemas validan formularios y API |
| Autenticación | Propia con librerías probadas | Ver 3.2 |
| Cola y cron | **Procrastinate** sobre PostgreSQL | Ver 3.3 |
| IA | Interfaz `LlmProvider`; adaptador **Gemini** (`google-genai`) por defecto | Ver 3.5 |
| HTTP saliente | `httpx` | Cliente async para la Cloud API de Meta |
| Email | Resend (interfaz `EmailProvider`) | OTP del chatbot y estados de cuenta |
| Archivos | Bucket S3-compatible privado (`boto3`) con URLs firmadas de corta duración | Comprobantes y documentos nunca son públicos |
| PDF / Excel | `fpdf2` · `openpyxl` | Python puro: se instalan sin dependencias del sistema, también en Windows |
| Tests | `pytest` contra PostgreSQL real | Los cálculos financieros se prueban contra la base de datos real, no contra simulaciones |

### 3.2 Autenticación

NiceGUI no trae un sistema de usuarios. Se construye uno pequeño con piezas estándar:

- **Contraseñas** con `argon2-cffi` (argon2id).
- **Sesiones en base de datos** (`user_sessions`). La cookie (almacenamiento firmado de NiceGUI) solo guarda un token aleatorio; en la base de datos se guarda su hash SHA-256. Cerrar la sesión de un empleado es inmediato: se marca `revoked_at`.
- **2FA (TOTP)** con `pyotp`, obligatorio para roles con permisos financieros. El secreto se guarda cifrado.
- **Bloqueo** tras intentos fallidos (`failed_login_count`, `locked_until`).
- **RBAC** propio: `roles`, `permissions`, `role_permissions`, `memberships`. Cada página y cada servicio llama a `require_permission("payments.create")`; ocultar botones nunca es la única protección.

### 3.3 Cola de trabajos: Procrastinate

- Usa **el mismo PostgreSQL** como cola: sin Redis, una sola copia de seguridad, y los trabajos se pueden consultar con SQL.
- Tareas periódicas con expresiones cron (generación de cuotas, recordatorios, marcado de vencidas).
- Reintentos con espera creciente y bloqueo por clave, para no procesar dos veces la misma conversación a la vez.
- **Patrón outbox:** la operación de negocio y el evento a enviar se guardan en la **misma transacción** (`outbox_events`). Un despachador los pasa a la cola. Si el proceso cae entre "guardar" y "encolar", nada se pierde ni se duplica.

**Despliegue:** Railway, con dos servicios (web y worker) y PostgreSQL gestionado en el mismo proyecto.

### 3.4 Dinero y libro mayor

- Importes en **céntimos enteros** (`int`), nunca `float`. Moneda, país y zona horaria por residencial; por defecto `DOP` y `America/Santo_Domingo`, configurables para cualquier país.
- **La deuda pertenece al apartamento**, no a la persona: si cambia el inquilino, la deuda no desaparece. Cada cuota indica además el *residente responsable* de pago. El estado de cuenta de un residente son los apartamentos donde tiene permiso `can_view_financials`.
- `account_movements` es el libro mayor (solo inserción):

| Tipo | Signo | Origen |
|---|---|---|
| `charge` | + | Emisión de cuota |
| `payment` | − | Pago registrado |
| `void_charge` | − | Anulación de cuota |
| `payment_reversal` | + | Reversión de pago |
| `adjustment` | ± | Ajuste manual (permiso específico + motivo + auditoría) |

- **Saldo** = suma de `amount_cents` por apartamento (vista `v_apartment_balances`). Positivo = debe; negativo = saldo a favor.
- `invoices.paid_cents` es una caché para listar rápido. Un trigger diferido comprueba, al confirmar la transacción, que coincide con la suma de asignaciones; si no, la transacción entera se cancela.
- **Nada se borra ni se edita en silencio.** Los pagos se revierten y las cuotas se anulan, ambos con motivo obligatorio, contra-asiento y registro de auditoría.

### 3.5 Chatbot: la IA interpreta, el código responde

```mermaid
sequenceDiagram
  participant R as Residente (WhatsApp)
  participant M as Meta Cloud API
  participant W as Webhook (FastAPI)
  participant Q as Worker
  participant B as Orquestador
  participant L as LLM
  participant F as Servicio financiero

  R->>M: "¿Cuánto debo?"
  M->>W: POST firmado (X-Hub-Signature-256)
  W->>W: verificar firma · deduplicar por wamid
  W-->>M: 200 OK (inmediato)
  W->>Q: encolar mensaje
  Q->>B: procesar
  B->>B: contacto → residente · ¿sesión verificada?
  alt sin verificar y pide datos privados
    B->>R: código enviado a tu email / pide PIN
  else verificado
    B->>L: mensaje + herramientas disponibles
    L-->>B: llamar get_balance()
    B->>F: get_balance(residente de la SESIÓN)
    F-->>B: {apartamentos, cuotas, saldo, próximo vencimiento}
    B->>B: plantilla de código redacta la respuesta
    B->>M: enviar respuesta
  end
```

Reglas que lo hacen fiable:

- **Las herramientas no aceptan identificadores del modelo.** `get_balance()` no recibe residente ni apartamento como argumento: los toma de la sesión verificada. Aunque alguien intente engañar al modelo, no puede pedir datos de otra persona.
- **Las respuestas con cifras se generan con plantillas de código** a partir del resultado de la herramienta. El modelo solo elige la intención y, como mucho, añade una frase de cortesía.
- **Validador de salida:** cualquier texto del modelo con un importe o una fecha que no proceda de una herramienta en ese turno se descarta y se sustituye por la plantilla, o se deriva a una persona.
- **Base de conocimiento separada por visibilidad:** el bot solo usa entradas `residents`; las `internal` nunca llegan al modelo.
- **Derivación a una persona:** intención no reconocida dos veces, petición explícita, palabras clave configurables o reclamaciones. La conversación pasa a `human`, se crea una incidencia y se notifica al administrador. Mientras está en `human`, el bot no responde.
- **Trazabilidad:** cada respuesta guarda qué herramientas se usaron (`whatsapp_messages.bot_tool_calls`).

Herramientas previstas: `get_balance`, `list_pending_invoices`, `get_next_due_date`, `get_last_payment`, `get_monthly_fee`, `send_account_statement` (PDF), `get_payment_instructions`, `search_knowledge_base`, `get_active_notices`, `request_human`.

**Proveedor de IA:** Gemini por defecto, como en tus otros bots de WhatsApp. La interfaz `LlmProvider` permite cambiar a Claude u otro sin tocar el orquestador.

### 3.6 Verificación de identidad en el chatbot

Un código OTP enviado **por el mismo WhatsApp** no añade seguridad: quien tiene el teléfono recibe el código. El riesgo real es un móvil compartido o prestado, o un número reasignado a otra persona. Por eso el segundo factor tiene que ser algo distinto del teléfono:

1. **OTP al email registrado** (por defecto), o
2. **PIN personal** de 4–6 dígitos que el residente fija en el portal o le entrega administración (se guarda con hash).

| Situación | Qué puede consultar |
|---|---|
| Número no registrado | Información general y contacto con administración |
| Registrado sin permiso financiero | Información general y avisos |
| Registrado con permiso financiero | Al pedir datos privados, se le solicita el segundo factor. La sesión verificada dura **30 minutos** (configurable) y queda ligada a esa conversación |

Límites: máximo 5 intentos por reto, caducidad de 10 minutos, bloqueo temporal y aviso al administrador tras fallos repetidos.

### 3.7 SQLite en desarrollo, PostgreSQL en producción

- **En tu ordenador:** SQLite (un archivo, `datos_desarrollo.db`). No hay que instalar nada; la app aplica las migraciones sola al arrancar.
- **En producción:** PostgreSQL. Ahí se activan además las capas que SQLite no tiene: triggers de integridad financiera (migración 0002) y Row Level Security (0003). Las reglas de negocio están en los servicios, así que la app se comporta igual en ambos; PostgreSQL añade una segunda línea de defensa.
- Los modelos son portables (JSON, valores por defecto, índices parciales). Las migraciones funcionan en los dos motores y se prueban en ambos.
- Drivers: **asyncpg** (web) y **psycopg 3** (migraciones) en PostgreSQL; **aiosqlite** y `sqlite3` en SQLite. Solo se configura una URL, `DATABASE_URL`; la app elige el driver.

### 3.8 WhatsApp en dos etapas

**Etapa 1 (implementada): envío asistido desde el WhatsApp Web del administrador.** La plataforma calcula los destinatarios, aplica consentimientos y permisos, redacta cada mensaje con los datos reales y abre el chat en WhatsApp Web con el texto ya escrito mediante los enlaces oficiales «clic para chatear» (`web.whatsapp.com/send?phone=…&text=…`). La persona pulsa enviar y confirma en la plataforma. No se automatiza WhatsApp Web (eso incumple las condiciones de WhatsApp y pone en riesgo el número de la empresa). Cada envío queda en `campaigns` (`channel = whatsapp_web`) y `campaign_recipients` (texto exacto, quién lo envió y cuándo). Grupos: publicación manual con registro.

**Etapa 2 (pendiente): API oficial (Cloud API)** para el chatbot y los recordatorios automáticos. Los mismos envíos pasarán a `channel = cloud_api` sin cambiar plantillas ni destinatarios. Con la «coexistencia» de Meta se puede usar el mismo número en la app de WhatsApp Business y en la API.

### 3.8.1 Reglas de la plataforma para la etapa 2

- **Solo API oficial (WhatsApp Cloud API).** Nada de automatizar WhatsApp Web.
- **Ventana de 24 horas:** solo se puede responder con texto libre si el residente escribió en las últimas 24 horas (`whatsapp_contacts.last_inbound_at`). Fuera de esa ventana, solo con **plantillas aprobadas** por Meta.
- **Categorías de plantilla:** los recordatorios de pago son `utility`. Los avisos generales pueden ser clasificados por Meta como `marketing`, que tiene otro precio y exige consentimiento de marketing. El módulo de plantillas sincroniza el estado de aprobación (`provider_status`).
- **Consentimiento:** sin `whatsapp_opt_in` no se envía nada automático; los avisos que no son transaccionales exigen además `marketing_opt_in`.
- **Webhooks:** se verifica la firma `X-Hub-Signature-256` con el *App Secret* (comparación en tiempo constante), se registra el evento (`webhook_events`) y se deduplica por `wamid`. Los estados de entrega (`sent`, `delivered`, `read`, `failed`) actualizan mensajes y destinatarios de campañas.
- **Límites de envío:** el worker respeta el límite de mensajes por segundo y el nivel de mensajería del número; las campañas se envían en lotes.
- **Interfaz `MessagingProvider`:** `send_text`, `send_template`, `send_document`, `parse_webhook`, `verify_signature`. Solo el adaptador `WhatsAppCloudProvider` conoce la API de Meta.

### 3.9 Grupos de WhatsApp

Meta ya ofrece una **Groups API** en la Cloud API, pero solo para cuentas con insignia de Cuenta Oficial de Empresa, con un máximo de **8 participantes por grupo** y sin forma de añadir personas directamente (solo por enlace de invitación). No sirve para el grupo de un residencial con decenas o cientos de vecinos.

Por eso el módulo de grupos es independiente y manual:

- Registro interno de grupos (`whatsapp_groups`): nombre, enlace de invitación y a quién va dirigido.
- Preparación de publicaciones (`group_posts`) con estados `draft → published_manually`, botón "copiar texto" y registro de quién publicó.
- Campo `provider_group_id` reservado: si en el futuro hay una integración oficial adecuada, se añade un adaptador sin tocar el resto.
- El **envío individual masivo** sigue siendo la vía principal.

### 3.10 Idempotencia

| Operación | Mecanismo |
|---|---|
| Generar las cuotas del mes | `invoices.dedupe_key = fee:{monthly_fee_id}:{YYYY-MM}` único por residencial: el proceso se puede ejecutar N veces |
| Registrar un pago | `payments.idempotency_key` generada al abrir el formulario: un doble clic no crea dos pagos |
| Asientos contables | Índices únicos parciales: un `charge` y un `void_charge` por cuota; un `payment` y un `payment_reversal` por pago |
| Webhook entrante | `webhook_events (provider, external_id)` y `whatsapp_messages.provider_message_id` únicos |
| Campaña | `campaign_recipients (campaign_id, resident_id)` único; los reintentos solo afectan a los `failed` |
| Recordatorio | `automation_executions (rule_id, invoice_id, resident_id)` único con `NULLS NOT DISTINCT` |

---

## 4. Modelo de datos

36 tablas. Los modelos están en `app/db/models/`, uno por dominio.

```mermaid
erDiagram
  RESIDENTIAL ||--o{ BUILDING : tiene
  RESIDENTIAL ||--o{ MEMBERSHIP : "usuarios con rol"
  USER ||--o{ MEMBERSHIP : ""
  ROLE ||--o{ MEMBERSHIP : ""
  ROLE ||--o{ ROLE_PERMISSION : ""
  PERMISSION ||--o{ ROLE_PERMISSION : ""
  BUILDING ||--o{ APARTMENT : contiene
  APARTMENT ||--o{ APARTMENT_RESIDENT : ""
  RESIDENT ||--o{ APARTMENT_RESIDENT : "propietario / inquilino / familiar"
  APARTMENT ||--o{ MONTHLY_FEE : "cuota recurrente"
  MONTHLY_FEE ||--o{ INVOICE : genera
  APARTMENT ||--o{ INVOICE : ""
  RESIDENT |o--o{ INVOICE : responsable
  APARTMENT ||--o{ PAYMENT : ""
  PAYMENT_METHOD ||--o{ PAYMENT : ""
  PAYMENT ||--o{ PAYMENT_ALLOCATION : reparte
  INVOICE ||--o{ PAYMENT_ALLOCATION : ""
  APARTMENT ||--o{ ACCOUNT_MOVEMENT : "libro mayor"
  INVOICE |o--o{ ACCOUNT_MOVEMENT : ""
  PAYMENT |o--o{ ACCOUNT_MOVEMENT : ""
  RESIDENT |o--o{ WHATSAPP_CONTACT : ""
  WHATSAPP_CONTACT ||--o{ WHATSAPP_CONVERSATION : ""
  WHATSAPP_CONVERSATION ||--o{ WHATSAPP_MESSAGE : ""
  WHATSAPP_CONVERSATION ||--o{ VERIFICATION_CHALLENGE : ""
  MESSAGE_TEMPLATE ||--o{ CAMPAIGN : ""
  CAMPAIGN ||--o{ CAMPAIGN_RECIPIENT : ""
  AUTOMATION_RULE ||--o{ AUTOMATION_EXECUTION : ""
  INVOICE ||--o{ AUTOMATION_EXECUTION : ""
  WHATSAPP_GROUP ||--o{ GROUP_POST : ""
```

| Dominio | Archivo | Tablas |
|---|---|---|
| Identidad y permisos | `identity.py` | `users`, `user_sessions`, `roles`, `permissions`, `role_permissions`, `memberships` |
| Estructura | `structure.py` | `residentials`, `buildings`, `apartments`, `residents`, `apartment_residents` |
| Finanzas | `finance.py` | `monthly_fees`, `invoices`, `payment_methods`, `payments`, `payment_allocations`, `account_movements` (+ vista `v_apartment_balances`) |
| Mensajería | `messaging.py` | `messaging_channels`, `whatsapp_contacts`, `whatsapp_conversations`, `whatsapp_messages`, `verification_challenges` |
| Comunicaciones y automatización | `communications.py` | `message_templates`, `campaigns`, `campaign_recipients`, `whatsapp_groups`, `group_posts`, `automation_rules`, `automation_executions` |
| Soporte, trazabilidad e infraestructura | `support.py` | `knowledge_base`, `support_tickets`, `notifications`, `documents`, `audit_logs`, `outbox_events`, `webhook_events` |

### Puntos de diseño a destacar

- **`apartment_residents`** separa tres permisos que el administrador controla por persona y apartamento: `is_billing_responsible`, `can_view_financials` y `receives_communications`. Con `end_date` se conserva el historial cuando alguien se muda.
- **`monthly_fees`** tiene vigencia (`effective_from` / `effective_to`): subir la cuota en enero no altera las cuotas ya emitidas.
- **Estado de la cuota:** `pending`, `partially_paid`, `paid` y `void` los fija el servicio de pagos; `overdue` lo marca una tarea diaria. La fuente de verdad son siempre los importes y las fechas.
- **Documento de identidad** guardado cifrado (`document_id_enc`, AES-256-GCM), más un HMAC (`document_id_hash`) para poder buscarlo sin descifrar.
- **Token de WhatsApp** de cada residencial guardado cifrado (`messaging_channels.access_token_enc`); la clave maestra vive solo en las variables de entorno del servidor.
- **Datos de demostración:** `residentials.is_demo` y un script de carga separado que solo crea residenciales de demostración; nunca se mezclan con uno real.

### Cómo se implementa el aislamiento entre residenciales

1. **Aplicación:** todo acceso pasa por `tenant_session(residential_id)` (`app/db/session.py`), que abre una transacción y fija `app.residential_id`.
2. **Claves foráneas compuestas** `(residential_id, x_id) → tabla(residential_id, id)`: la base de datos impide, por ejemplo, asignar un pago del residencial A a una cuota del residencial B.
3. **Row Level Security** (migración `0003`): con el rol de aplicación de producción (`scripts/crear_rol_app.sql`), PostgreSQL solo devuelve y acepta filas del residencial activo. En desarrollo, conectando con el usuario propietario, no estorba.

### Integridad verificada (21 pruebas, todas superadas)

`pytest` crea una base de datos temporal, aplica las migraciones como en producción y comprueba:

- **Cuotas:** duplicar la cuota del mismo mes, período que no empieza el día 1, cambiar el importe de una cuota emitida, borrarla, anularla sin motivo, segundo asiento de cargo, asiento con signo incoherente → todo rechazado.
- **Pagos:** pago de 150,00 repartido 100,00 + 50,00 → aceptado, con saldo final de 50,00 y estados correctos. Doble envío del formulario, sobrepago, asignar más que el importe del pago, caché desincronizada, asignar a otro apartamento, modificar o borrar un pago, editar o borrar el libro mayor → rechazados. Reversión sin motivo → rechazada; con motivo → saldo restaurado y pago bloqueado para cambios.
- **Aislamiento:** apartamento de A colgando de edificio de B → rechazado. Con RLS, un residencial no ve filas de otro, sin residencial activo no se ve nada, y escribir en otro residencial → rechazado.
- **Recordatorios:** aviso duplicado al administrador → rechazado.

---

## 5. Módulos

Cada módulo tiene un **servicio** (lógica de negocio, transaccional), **esquemas Pydantic** y **páginas NiceGUI** que llaman al servicio. Las páginas nunca tocan la base de datos directamente.

| Módulo | Responsabilidades clave | Permisos |
|---|---|---|
| `auth` | Login, 2FA, sesiones, residencial activo, `require_permission()` | — |
| `residentials` | Configuración, datos bancarios, métodos de pago | `settings.*` |
| `apartments` | Altas y edición, filtros, ficha con historial | `apartments.*` |
| `residents` | Altas y edición, vínculos con apartamentos, consentimientos, perfil | `residents.*` |
| `billing` | Cuotas recurrentes, generación mensual, cuotas puntuales, anulación, vencidas | `invoices.*` |
| `payments` | Registro, asignación automática (la cuota más antigua primero) o manual, reversión, comprobantes | `payments.*` |
| `ledger` | Asientos, saldos, estados de cuenta, ajustes | `ledger.adjust` |
| `delinquency` | Morosidad: antigüedad (0–30, 31–60, 61–90, +90 días) y filtros | `reports.read` |
| `dashboard` | Indicadores y series de 12 meses (consultas SQL agregadas) | `dashboard.read` |
| `messaging` | `MessagingProvider`, contactos, conversaciones, bandeja | `inbox.*` |
| `chatbot` | Orquestador, herramientas, verificación, derivación | (sistema) |
| `knowledge_base` | Entradas, visibilidad, vigencia | `knowledge.*` |
| `communications` | Plantillas, audiencias, campañas, previsualización, programación | `campaigns.*` |
| `groups` | Registro de grupos y publicaciones manuales | `campaigns.*` |
| `automations` | Reglas de recordatorio y su ejecución | `automations.*` |
| `reports` | Informes y exportación a PDF y Excel | `reports.*` |
| `notifications` | Avisos internos | — |
| `audit` | `audit()` en cada operación que modifica datos | `audit.read` |

**Roles iniciales** (los permisos del personal se pueden ajustar por residencial):

| Permiso | Superadmin | Administrador | Personal (por defecto) | Residente (portal) |
|---|:-:|:-:|:-:|:-:|
| Usuarios y roles | ✓ | | | |
| Configuración general | ✓ | | | |
| Apartamentos / residentes | ✓ | ✓ | lectura | |
| Cuotas | ✓ | ✓ | lectura | las suyas |
| Registrar pagos | ✓ | ✓ | ✓ | |
| Revertir pagos / ajustes | ✓ | ✓ | | |
| Campañas y plantillas | ✓ | ✓ | | |
| Bandeja de WhatsApp | ✓ | ✓ | ✓ | |
| Informes | ✓ | ✓ | | su estado de cuenta |
| Auditoría | ✓ | ✓ | | |

---

## 6. Flujos principales

### 6.1 Registrar un pago

1. El administrador abre el formulario y se genera una `idempotency_key`.
2. Servicio: `require_permission("payments.create")`, validación Pydantic, y el comprobante se sube al bucket (se guarda en `documents` con su SHA-256).
3. En **una sola transacción**:
   - `payments` (`confirmed`) + asiento `payment` (−importe).
   - Asignación: manual si el administrador eligió cuotas; si no, a la cuota más antigua primero. El sobrante queda como saldo a favor.
   - `payment_allocations` + actualización de `paid_cents` y `status` de cada cuota.
   - `audit_logs` + `outbox_events` (notificación y, si procede, recibo por WhatsApp).
4. Al confirmar, el trigger diferido comprueba la coherencia. Si algo no cuadra, se deshace todo.

**Saldo a favor:** cuando se emite una cuota nueva y el apartamento tiene saldo negativo, el servicio de facturación le aplica automáticamente los pagos con importe sin asignar.

### 6.2 Generación mensual de cuotas

Tarea diaria a las 02:00 (hora del residencial). Para cada cuota recurrente activa y vigente en el mes: `INSERT … ON CONFLICT (residential_id, dedupe_key) DO NOTHING` + asiento `charge`. Se puede relanzar sin riesgo. También hay un botón "Generar cuotas de {mes}" con previsualización.

### 6.3 Recordatorios automáticos

Tarea cada 15 minutos. Para cada regla activa, busca las cuotas con `due_date + offset_days = hoy` (en la zona horaria del residencial), con pendiente mayor que el mínimo y sin estar pagadas ni anuladas. Comprueba la ventana horaria y el día permitido, inserta `automation_executions` (si ya existe, se omite) y encola el envío. **Justo antes de enviar, vuelve a comprobar que la cuota sigue pendiente.**

Reglas por defecto: −5, 0, +3 y +10 días (WhatsApp al responsable) y +30 días (aviso al administrador).

### 6.4 Campaña masiva

Borrador → audiencia (todos, propietarios, inquilinos, por edificio, con cuotas pendientes o vencidas, o selección manual) → **previsualización** con el número de destinatarios y los motivos de exclusión (sin consentimiento, sin número, duplicado) → envío inmediato o programado. El worker congela la lista en `campaign_recipients`, envía en lotes y actualiza los estados con los webhooks de entrega.

### 6.5 Conversación con el bot

Ver el diagrama de 3.5. Si el administrador toma una conversación desde la bandeja, pasa a `human` y el bot se detiene hasta que se devuelva o se cierre.

---

## 7. Estructura de carpetas

```
gestion_condominio/
├── .venv/                       # entorno virtual (no se sube a Git)
├── main.py                      # arranque (NiceGUI + FastAPI)
├── app/
│   ├── config.py                # configuración desde .env
│   ├── db/
│   │   ├── base.py              # Base, convenciones, FKs compuestas
│   │   ├── enums.py
│   │   ├── session.py           # tenant_session(), platform_session()
│   │   └── models/              # identity, structure, finance, messaging,
│   │                            # communications, support
│   ├── auth/                    # login, sesiones, 2FA, RBAC
│   ├── modules/                 # lógica de negocio, un paquete por módulo de la §5
│   ├── pages/                   # páginas NiceGUI
│   ├── ui/                      # tema, estructura con barra lateral, control de acceso
│   ├── demo.py                  # datos de demostración
│   ├── integrations/            # whatsapp_cloud, gemini, resend, s3  (Fase 5)
│   ├── jobs/                    # app de Procrastinate y tareas       (Fase 4)
│   └── lib/                     # dinero, fechas, teléfonos, cifrado
├── migrations/
│   ├── env.py
│   ├── sql/                     # SQL de integridad y RLS
│   └── versions/                # 0001 esquema · 0002 integridad · 0003 RLS
├── scripts/
│   └── crear_rol_app.sql        # rol de producción sin privilegios
├── tests/
├── docs/ARQUITECTURA.md
├── alembic.ini
├── pyproject.toml
├── requirements.txt
├── requirements-dev.txt
└── .env.example
```

---

## 8. Seguridad y protección de datos

| Riesgo | Medida |
|---|---|
| Acceso no autorizado | Contraseñas argon2id, sesiones en base de datos revocables, 2FA obligatorio para permisos financieros, bloqueo por intentos |
| Escalada de permisos | `require_permission()` en **cada** servicio y página; nunca solo ocultar botones |
| Fuga entre residenciales | `tenant_session` + FKs compuestas + RLS; pruebas de aislamiento automáticas |
| Fuga entre residentes vía bot | Herramientas sin parámetros de identidad; sesión verificada; validador de salida |
| Webhooks falsos | Firma HMAC-SHA256 con App Secret, comparación en tiempo constante |
| Inyección / XSS | SQLAlchemy parametrizado; NiceGUI escapa el texto por defecto; prohibido `ui.html` con datos del usuario |
| Secretos | Solo en variables de entorno del servidor; tokens de terceros cifrados en la base de datos |
| Datos sensibles | Documento de identidad cifrado; comprobantes en bucket privado con URL firmada (5 min) |
| Manipulación financiera | Tablas de solo inserción, triggers, auditoría con antes/después, reversión con motivo obligatorio |
| Abuso del bot | Límite de mensajes por contacto y minuto; límite de retos de verificación |
| Copias de seguridad | Copias automáticas del PostgreSQL gestionado + volcado diario cifrado a un bucket externo; prueba de restauración trimestral |
| Retención de datos | Mensajes de WhatsApp purgables tras N meses (configurable); residentes inactivos anonimizables conservando los asientos contables; exportación de los datos de un residente si lo solicita |

---

## 9. Variables de entorno

Ver `.env.example`. Resumen:

| Variable | Uso |
|---|---|
| `DATABASE_URL` | Conexión de la app (`postgresql://…`) |
| `DATABASE_MIGRATION_URL` | Opcional: usuario propietario para migraciones en producción |
| `TEST_ADMIN_DATABASE_URL` | Usuario para que las pruebas creen su base temporal |
| `APP_SECRET_KEY` | Firma de la cookie de sesión |
| `APP_ENCRYPTION_KEY`, `APP_HMAC_KEY` | Cifrado de campos sensibles |
| `WHATSAPP_APP_SECRET`, `WHATSAPP_VERIFY_TOKEN`, `WHATSAPP_GRAPH_API_VERSION` | Webhooks de Meta |
| `LLM_PROVIDER`, `LLM_MODEL`, `GEMINI_API_KEY`, `ANTHROPIC_API_KEY` | Chatbot |
| `RESEND_API_KEY`, `EMAIL_FROM` | Email |
| `S3_*` | Archivos |
| `LOG_LEVEL`, `SENTRY_DSN` | Observabilidad |

El token de acceso de WhatsApp y el `phone_number_id` se configuran **por residencial** desde el panel y se guardan cifrados; no son variables globales.

---

## 10. Plan de implementación

Cada fase termina con algo que funciona de principio a fin y con pruebas. No se pasa a la siguiente con la anterior a medias.

| Fase | Entregables | Criterio de aceptación |
|---|---|---|
| **1. Arquitectura** ✅ | Este documento, modelos, migraciones de integridad y RLS, pruebas | Migraciones limpias en PostgreSQL y SQLite; pruebas superadas |
| **2. Base técnica e interfaz** ✅ | `main.py`, tema visual, barra lateral, selector de residencial, configuración inicial, login + 2FA, bloqueo por intentos, RBAC, auditoría, panel con mapa de cobro e indicadores, residenciales, mi cuenta, datos de demostración. Adelantado de la fase 4: servicios de generación de cuotas y registro de pagos (sin pantallas todavía) | Recorridos de interfaz y servicios cubiertos por pruebas automáticas |
| **3. Estructura del residencial** ✅ | Edificios, apartamentos (lista con filtros + ficha con estado de cuenta), cuota mensual con vigencia, residentes (lista + perfil), vínculos y permisos por persona, mudanzas con historial, documento de identidad cifrado, importación de apartamentos y residentes desde Excel (plantilla, revisión previa y sin duplicados), métodos de pago editables | Altas y ediciones completas con auditoría; pruebas de servicios e interfaz |
| **4. Finanzas** ✅ | Generación mensual con vista previa, cuotas puntuales, anulación con motivo, registro de pagos con asignación automática o manual, comprobantes, reversión con motivo, morosidad por antigüedad, 8 informes con gráficos (en pantalla con ECharts, como imagen dentro del PDF y como gráfico nativo editable en Excel) y exportación a Excel y PDF. Pendiente: generación mensual automática (tarea programada) | Pruebas: generación idempotente, pagos parciales, reparto entre cuotas, saldo a favor, reversión, anulación, cifras de informes, exportaciones |
| **5a. Chatbot de averías** ✅ | Webhook de Meta con firma e idempotencia, configuración del número (token cifrado), menú de opciones (lista de WhatsApp), formulario nativo de WhatsApp (Flow) para reportar averías con fotos, casos con número correlativo, severidad por tipo y plazo de respuesta, historial y respuestas al residente (ventana de 24 h con alternativa por WhatsApp Web), «Hacer un pago» con comprobante, «Consultar mi saldo» con permisos, simulador dentro del sistema. Guía: `docs/WHATSAPP.md` | Pruebas del bot, del webhook firmado con red simulada, de plazos y de las pantallas |
| **5d. Gastos, caja chica e informe mensual** ✅ | Gastos con categoría, suplidor, comprobante y forma de pago; nunca se borran, se anulan con motivo; ligados a una tarea interna, avería o proyecto (la ficha muestra lo gastado y el % del presupuesto); caja chica con fondo fijo, reposiciones y arqueo (el saldo es la suma de sus movimientos); tareas internas como casos de origen «internal» que no avisan a residentes; informe mensual (cobrado, % de las cuotas del mes pagadas, gastos por categoría, caja chica, obras y averías) en pantalla, PDF y WhatsApp como aviso general, con aviso en el panel desde el día configurado (10 por defecto); nunca muestra quién debe | Caja chica y anulación, enlaces, categorías, cifras del informe, texto sin datos personales, día del informe, envío |
| **5e. Lectura del gas** ✅ | Una ronda por mes con su precio por unidad; lecturas con foto desde el celular (`/gas/tomar`) o por WhatsApp desde los números de los lectores (foto con «B-302 1254.3» en el texto; el bot pide lo que falte; «faltan» lista pendientes); consumo contra la lectura anterior y alertas (menor que la anterior, consumo > 3 veces lo normal del apartamento, falta el número); cobro como cuota puntual idempotente (`gas:<lectura>`) solo de las lecturas listas; aviso personalizado por apartamento (variables `{gas_*}`) a quien ve las finanzas; «Mi lectura de gas» en el chatbot; historial con fotos en la ficha del apartamento | Cantidades, alertas, cobro sin duplicar, aviso, lector por WhatsApp, consulta del residente, interfaz |
| **5c. Conciliación bancaria** ✅ | Subir el estado de cuenta (PDF con texto o CSV); lectura independiente del banco (fecha al inicio, importe y balance al final; el signo sale del cambio de balance); cada depósito se asocia a un apartamento por número de apartamento, nombre del residente o, como sugerencia débil, monto igual a su deuda; los pagos se registran por transferencia con la fecha del banco y se aplican a las cuotas más antiguas; subir el mismo estado dos veces no duplica (clave idempotente por movimiento); en residenciales de demostración, botón para descargar un estado de cuenta ficticio | Lectura de texto y CSV, coincidencias, no duplicar, estado de prueba de ida y vuelta, recorrido de interfaz |
| **5b. Proyectos del residencial** ✅ | Obras y mejoras (pintura, parque, impermeabilización…) con estado, % de avance, edificio, contratista, presupuesto y fechas; historial de avances; aviso a los residentes por WhatsApp Web como aviso general (respeta el consentimiento); «Obras y proyectos» en el chatbot muestra las del residencial y las del edificio de cada residente; marca de proyecto atrasado | Pruebas de servicio, consentimiento, filtrado por edificio en el bot y recorrido de interfaz |
| **5. WhatsApp y chatbot** | Configuración del número, webhook firmado, contactos y conversaciones, bandeja, verificación (OTP por email / PIN), herramientas financieras, base de conocimiento, derivación a una persona, estado de cuenta en PDF | Batería de conversaciones de prueba: ninguna respuesta con cifras que no vengan de herramientas; cualquier intento de consultar otro apartamento, rechazado |
| **3b. Administración** ✅ | Usuarios del residencial (alta con contraseña temporal y cambio obligatorio, roles, activar/desactivar, restablecer contraseña), roles personalizados con permisos por área, pantalla de auditoría con filtros por área, usuario y fechas | Pruebas de permisos, de que nadie se quita a sí mismo el acceso y de los recorridos de interfaz |
| **6a. Comunicaciones asistidas** ✅ | Plantillas con variables, destinatarios por filtros, vista previa con motivos de exclusión, cola de envío por WhatsApp Web, historial por residente, grupos con publicación manual | Pruebas de consentimiento, privacidad financiera, registro y recorridos de interfaz |
| **6. Automatizaciones y comunicaciones** | Plantillas sincronizadas con Meta, constructor de audiencias, campañas con previsualización y programación, estados de entrega, reglas de recordatorio, grupos manuales, notificaciones internas | Campaña de prueba con exclusiones correctas; recordatorios que no se duplican y se cancelan si la cuota se paga |
| **7. Endurecimiento y despliegue** | Rol de aplicación sin privilegios (RLS activo), límites de tasa, copias de seguridad y restauración probada, política de retención, documentación de operación, despliegue en Railway (web + worker + PostgreSQL) | Lista de comprobación de producción completa |

### Antes de la Fase 5 conviene tener preparado

- Cuenta de **Meta Business verificada**, una app en Meta for Developers con el producto WhatsApp y un **número dedicado** (que no esté en uso en la app de WhatsApp normal).
- Las plantillas iniciales enviadas a revisión con antelación, porque la aprobación puede tardar.
- Dominio y remitente de email verificados para los OTP.
