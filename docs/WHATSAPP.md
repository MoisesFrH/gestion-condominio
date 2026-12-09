# Chatbot de WhatsApp: cómo funciona y cómo conectarlo

## Qué hace

Cuando un residente escribe al WhatsApp del residencial, el chatbot lo reconoce por su número
(el de su ficha de residente) y le ofrece un menú (en WhatsApp sale como lista, con el botón
«Ver opciones»):

| Opción | Qué pasa |
| --- | --- |
| **Reportar una avería** | Se abre un formulario dentro de WhatsApp: apartamento (si tiene varios), tipo de avería, dónde es, descripción y hasta 3 fotos. Al enviarlo se abre un **caso** y el residente recibe el número (C-0042), la severidad y la hora límite de respuesta. |
| **Hacer un pago** | Instrucciones de pago, la referencia (el número del apartamento) y lo pendiente. Si después envía una foto o PDF del comprobante, se abre un caso «Comprobante de pago» para que la administración registre el pago. |
| **Consultar mi saldo** | Pendiente, vencido y próximo vencimiento, solo si ese residente puede ver las finanzas del apartamento. |
| **Mi lectura de gas** | Solo si el gas está activado: la última lectura, el consumo y el monto de cada apartamento del residente (si puede ver sus finanzas). También responde a «gas». |
| **Obras y proyectos** | Las obras en marcha del residencial y las de su edificio, con el estado, el % de avance, la fecha prevista y la última novedad publicada en «Proyectos». También responde si escribe «obras» o «proyectos». |

Un número que no está registrado recibe un aviso con el contacto de la administración y nada más.
Con un caso abierto, lo que el residente escriba se anota en el historial del caso.

## Plazos de respuesta

La severidad sale del **tipo de avería** (Configuración → Casos y averías) y fija el plazo:

| Severidad | Plazo por defecto |
| --- | --- |
| Urgente (agua, electricidad) | 4 horas |
| Alta (seguridad, ascensor) | 24 horas |
| Media (plomería, áreas comunes, otro) | 72 horas |
| Baja (limpieza, ruido) | 7 días |

El conteo empieza al abrir el caso y se detiene con la primera respuesta al residente o al pasar
el caso a «En proceso». La administración puede cambiar la severidad de un caso (el plazo se
recalcula desde la apertura) y los plazos de cada severidad.

## Probarlo sin conectar nada

WhatsApp → **Simulador del chatbot**. Eliges un residente y escribes como si fueras él. Usa el
mismo bot que el WhatsApp real; los casos se abren de verdad (marcados como «Simulador») pero no
se envía nada a ningún teléfono. Las respuestas que escribas en la ficha del caso aparecen ahí.

## Conectar la API oficial de WhatsApp (Meta)

Hace falta que el sistema esté publicado en internet con HTTPS (por ejemplo en Railway): Meta
tiene que poder llamar a `https://TU-DOMINIO/webhooks/whatsapp`.

> **El número.** Un número conectado a la API no se puede usar a la vez en la app de WhatsApp
> Business ni en WhatsApp Web, salvo con la función de «coexistencia» de Meta. Lo más sencillo es
> usar un número nuevo para el chatbot y seguir con el envío asistido desde el número actual.

1. **Cuenta y app de Meta.** En developers.facebook.com crea una app de tipo «Business» y añade el
   producto **WhatsApp**. Asocia (o crea) la cuenta de WhatsApp Business del residencial y añade
   el número.
2. **Datos del número.** En WhatsApp → *Configuración de la API* copia el **Phone number ID** y el
   **WhatsApp Business Account ID**.
3. **Token permanente.** En la configuración del negocio (business.facebook.com) crea un *usuario
   del sistema*, dale acceso a la app y a la cuenta de WhatsApp, y genera un token con los
   permisos `whatsapp_business_messaging` y `whatsapp_business_management`.
4. **Formulario de averías.** Lo más fácil: en el sistema, Configuración → WhatsApp, guarda los datos
   y pulsa **«Publicar formulario de averías en Meta»**; el Flow ID se rellena solo. A mano: en el Administrador de WhatsApp → *Herramientas de la cuenta* →
   *Flows* → *Crear flow*, pega el contenido de `docs/whatsapp/formulario_averias.json` (también
   se descarga desde Configuración) y **publícalo**. Copia su **Flow ID**.
5. **En el sistema:** Configuración → *WhatsApp Business (API oficial)*: número visible, Phone
   number ID, WhatsApp Business Account ID, token y Flow ID. Guarda.
6. **En el servidor** (variables de entorno, nunca en el código):
   - `WHATSAPP_APP_SECRET`: la *clave secreta de la app* (Configuración de la app → Básica).
   - `WHATSAPP_VERIFY_TOKEN`: una frase larga inventada por ti.
   - `APP_URL`: la dirección pública del sistema.
7. **Webhook.** En la app de Meta → WhatsApp → *Configuración*: URL de devolución de llamada
   `https://TU-DOMINIO/webhooks/whatsapp`, el mismo token de verificación del paso 6, y suscríbete
   al campo **messages**.
8. Escribe «Hola» al número desde un teléfono que esté registrado como residente.

## Reglas de WhatsApp que conviene saber

- El chatbot solo responde a quien le escribe, así que no necesita plantillas aprobadas.
- La administración puede escribir libremente a un residente durante las **24 horas** siguientes a
  su último mensaje. Pasado ese tiempo WhatsApp exige una plantilla aprobada; el sistema lo avisa y
  ofrece enviar el mensaje desde WhatsApp Web (envío asistido), que queda anotado en el caso.
- Meta puede repetir un mismo aviso: cada mensaje se procesa una sola vez.

## Seguridad

- Cada aviso de Meta se comprueba con la firma `X-Hub-Signature-256` y la clave secreta de la app;
  sin firma válida se rechaza.
- El token de acceso se guarda cifrado; nunca se muestra en pantalla ni en los registros.
- El bot solo da datos de dinero a quien tiene permiso para ver las finanzas de ese apartamento.
- Las fotos se guardan en el almacenamiento privado del sistema y solo se ven con sesión iniciada y
  permiso de casos.

## Lectura del gas por WhatsApp

Los empleados se registran en **Gas → Configuración**, uno por línea con su nombre y su WhatsApp
(«Ramón Pérez, +1 809 555 0150»). Mandan la foto del contador con el apartamento y la lectura en el
texto («B-302 1254.3»); si falta algo, el bot lo pregunta. «faltan» devuelve los apartamentos sin
lectura del mes. Cada lectura queda con el nombre de quien la envió, y en **Gas** se ve cuántas tomó
cada uno. Las fotos quedan en el apartamento y en **Gas**.

### Número del personal

Lo normal es que el personal tenga **su propio número**, distinto del de los residentes. Se conecta en
**Configuración → Número del personal (lecturas del gas)**:

1. En Meta, en la misma app, **Add new number** (o WhatsApp Manager → Números de teléfono). Si queda en
   la misma cuenta de WhatsApp que el de los residentes, la suscripción al webhook y el token sirven
   para los dos. Si Meta crea otra cuenta, hay que activar «Subscribe webhooks» en ella y darle acceso
   al usuario del sistema.
2. En el sistema, pon el número, su Phone number ID y el WhatsApp Business Account ID. El token puede
   quedar vacío: se usa el mismo que el del número de los residentes.

Cómo responde cada número:

- **Número del personal**: solo atiende a los empleados registrados. A cualquier otro le dice que es
  solo para el personal y le da el número de los residentes.
- **Número de los residentes**: si un empleado escribe ahí, se le indica el número del personal (salvo
  que además sea residente). Si no hay número del personal, los empleados mandan las lecturas a este
  número, como antes.
- **Simulador**: los empleados siguen pudiendo probar las lecturas desde el simulador.
