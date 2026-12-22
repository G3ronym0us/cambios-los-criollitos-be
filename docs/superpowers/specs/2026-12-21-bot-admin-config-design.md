# Diseño: Configuración y control del bot de WhatsApp desde `/admin/bot`

**Fecha:** 2026-12-21  
**Repos involucrados:** `cambios-los-criollitos-be`, `cambios-los-criollitos-fe`, `tasas-bot`  
**Estado:** Borrador para aprobación

---

## 1. Intención y el porqué

El operador quiere reactivar su bot de WhatsApp (`tasas-bot`, desplegado en Lightsail como `tasas-bot-cutover`) sin depender de SSH ni logs de Docker para vincular la sesión (QR) o cambiar qué chats escucha el bot.

En esta primera etapa de reactivación, el operador quiere que el bot **monitoree únicamente un chat 1-a-1 puntual** — el del socio **Dionis**, quien actualmente escribe desde un número de teléfono diferente al que tenía registrado antes — ignorando el resto de chats, números no trackeados y grupos, mientras mantiene su propio chat de operador (`OPERATOR_PHONE`) para notificaciones y comandos `!`.

Más adelante el operador podrá sumar más chats o volver a monitoreo general desde la misma interfaz web, sin editar variables de entorno ni reiniciar contenedores.

---

## 2. Objetivos, no-objetivos y anti-objetivos

### Objetivos
1. **Ver estado y vincular WhatsApp desde `/admin/bot`**: mostrar si el bot está `CONNECTED`, `QR_READY` (con el QR renderizado en pantalla para escanear directo desde el teléfono), `CONNECTING`, `DISCONNECTED` o `OFFLINE` (sin heartbeat reciente), más última actividad.
2. **Controlar qué chats monitorea el bot en vivo (sin reiniciar)**:
   - Modo `allowlist` ("Solo chats permitidos") vs `all` ("Todos los chats").
   - Lista editable de teléfonos permitidos (normalizados a dígitos, ej. `58412...` / `57300...`), con etiqueta opcional para identificar quién es (ej. "Dionis (número nuevo)").
   - Switch para **pausar/reanudar** el bot globalmente (`is_paused`) sin apagar el contenedor.
   - Switch para **monitoreo de grupos de fondo** (`monitor_groups`, apagado por defecto en modo `allowlist` o controlable explícitamente).
3. **Respetar el flujo de socios (`VIA_PARTNER`) con múltiples números**: permitir agregar números de WhatsApp adicionales a un socio (ej. el número nuevo de Dionis **sin perder su número anterior**) desde `/admin/bot`, para que el bot reconozca ambos números como el mismo socio (`Cambios Colombia` / `VIA_PARTNER`) y no como cliente no trackeado.
4. **Aplicar el filtro de forma hermética en `tasas-bot`**: cuando está en modo `allowlist`, ignorar silenciosamente mensajes entrantes, imágenes, stickers, ediciones (`message_edit`), borrados (`message_revoke_everyone`), grupos (si `monitor_groups=false`) e imágenes salientes del operador hacia cualquier chat fuera de la lista — preservando únicamente los chats permitidos y el chat propio del operador (`OPERATOR_PHONE`).
5. **Reconexión / nuevo QR desde la web**: botón para solicitar al bot que reinicie la sesión (limpie/regenere QR o reconecte) sin entrar por SSH.

### No-objetivos
- No es un visor de conversaciones ni un chat web de WhatsApp.
- No incluye todavía el seguimiento de bancos (Banesco / Banco de Venezuela) ni Binance ni reportes semanales de ingresos/gastos (se diseñan por separado después).
- No expone el puerto interno `3457` de `tasas-bot` al exterior ni cambia reglas de nginx.

### Anti-objetivos (fallos inaceptables aunque técnicamente funcione)
- **Falsos disparos a terceros:** mientras el bot esté en modo `allowlist` con solo Dionis, nunca debe crear cotizaciones, registrar pagos ni enviar mensajes/alertas por actividad de otros chats o grupos.
- **Perder la identidad de socio:** si Dionis escribe desde su número nuevo y ya está configurado como socio, no debe caer en la rama de "número no trackeado" ni generar cotizaciones como cliente normal.
- **Perder config al reiniciar:** si el contenedor `tasas-bot-cutover` se reinicia o se redeploya, debe conservar exactamente la configuración guardada en PostgreSQL (nunca volver silenciosamente a "todos los chats").

---

## 3. Restricciones

- **Infraestructura existente:** `criollitos-stage-api` (FastAPI + Postgres + Redis) y `tasas-bot-cutover` (Node/TS + `whatsapp-web.js` + Chromium) corren ambos en Docker en el mismo servidor Lightsail (`34.200.102.213`). No se crean recursos nuevos en AWS ni costos adicionales.
- **Autenticación:**
  - Endpoints consumidos por `tasas-bot` bajo `/whatsapp/*` usan `X-Bot-Token` (`get_bot_principal`).
  - Endpoints consumidos por el frontend `/admin/bot` usan JWT de moderador/root (`get_moderator_user`).
- **Reglas del repo backend:** Router → Repository → Model; migración Alembic para tabla nueva; tests en pytest.
- **Resolución de `@lid`:** WhatsApp Web envía algunos chats como `@lid`. El filtro de `allowed_phones` en `tasas-bot` debe evaluarse **después** de resolver `resolvePhone(message)` / `resolveJid(message.to)` para que un chat de Dionis con JID `@lid` no sea descartado por error.
- **Fail-closed si falla el fetch inicial de config:** si el bot arranca y todavía no logra leer la config del backend, conserva en memoria/disco (caché local en SQLite o JSON junto a `bot.db`) la última config conocida; si no hay caché previa y falla el backend, no procesa chats de terceros hasta obtener la config (evita procesar todo por accidente tras un reinicio).

---

## 4. Enfoques considerados

### Opción 1 (Elegida): Backend como fuente de verdad (PostgreSQL + polling/heartbeat del bot)
- **Cómo funciona:** El backend guarda la configuración en una tabla singleton `whatsapp_bot_config` en Postgres y el estado en vivo (`status`, `qr_code`, `qr_updated_at`, `connected_phone`, `last_heartbeat_at`, `pending_action`) en la misma tabla o en Redis. El bot (`tasas-bot`) consulta `GET /whatsapp/bot/config` cada 15 s (y al arrancar) y envía `POST /whatsapp/bot/status` inmediatamente ante eventos `qr`, `authenticated`, `ready`, `disconnected` y cada 30 s como heartbeat. El frontend `/admin/bot` consume endpoints admin JWT y hace polling cada 3–5 s mientras la pestaña está abierta (más rápido cuando espera QR).
- **Trade-offs:** Requiere cambios en los 3 repos (`be`, `fe`, `tasas-bot`) y un delay máximo de ~15 s entre guardar en la web y que el bot aplique el cambio. A cambio, no abre puertos, no toca nginx, persiste en Postgres y escala limpio para futuras configuraciones del bot.

### Opción 2 (Descartada por el usuario): Filtro rápido por env var `ALLOWED_PHONES` hoy + panel web después
- **Cómo funciona:** Agregar primero solo una env var en `tasas-bot` y escanear el QR por terminal, dejando `/admin/bot` para una segunda fase.
- **Por qué no se eligió:** El usuario prefirió resolver de una vez el control y el QR desde la interfaz web de Cambios Los Criollitos.

### Opción 3 (Descartada por arquitectura): Exponer el servidor HTTP interno del bot (`:3457`) vía nginx/proxy
- **Por qué no se eligió:** Obliga a tocar nginx y red Docker, duplica autenticación fuera de FastAPI y deja la configuración partida entre SQLite del bot y Postgres del backend.

---

## 5. Diseño técnico

### 5.1 Modelo de datos (`cambios-los-criollitos-be`)

Tabla singleton `whatsapp_bot_config` (id = 1, creada automáticamente con defaults seguros en la migración y en lectura si no existe):

| Columna | Tipo | Default | Propósito |
|---|---|---|---|
| `id` | Integer PK | `1` | Fila única (singleton) |
| `is_paused` | Boolean | `False` | Si `True`, el bot ignora toda actividad excepto comandos del operador |
| `monitor_mode` | String(20) | `'allowlist'` | `'allowlist'` (solo teléfonos listados) o `'all'` (comportamiento clásico) |
| `allowed_phones` | JSONB / JSON | `[]` | Lista de objetos `{ "phone": "58412...", "label": "Dionis" }` |
| `monitor_groups` | Boolean | `False` | Si `True`, procesa grupos de fondo (`@g.us`) y reenvíos a grupos |
| `connection_status` | String(20) | `'OFFLINE'` | `CONNECTED`, `QR_READY`, `CONNECTING`, `DISCONNECTED`, `OFFLINE` |
| `qr_code` | Text (nullable) | `None` | String crudo del QR actual (se limpia al pasar a `CONNECTED`) |
| `qr_updated_at` | DateTime(tz) | `None` | Timestamp del último QR emitido |
| `connected_phone` | String(32) | `None` | Teléfono de WhatsApp actualmente vinculado |
| `last_heartbeat_at` | DateTime(tz) | `None` | Último reporte recibido del bot (si >90 s → UI muestra `OFFLINE`) |
| `pending_command` | String(32) | `None` | Comando en cola para el bot: `'reconnect'` o `'reset_session'` (se limpia cuando el bot lo toma) |
| `updated_at` | DateTime(tz) | `now()` | Última modificación |

> **Decisión del diseñador:** Arrancar con `monitor_mode='allowlist'`, `allowed_phones=[]`, `monitor_groups=False` por defecto para que el bot **nunca** procese chats por accidente antes de que el operador elija a quién escuchar.

**Tabla adicional `user_whatsapp_phones` (soporte multi-número para socios):**

Para conservar `User.phone_number` (y su sincronización actual con `FundGroupMember.whatsapp_phone`) como teléfono principal sin romper invariantes existentes, los teléfonos adicionales de un socio se guardan en una tabla dedicada:

| Columna | Tipo | Restricciones | Propósito |
|---|---|---|---|
| `id` | Integer PK | — | PK interna |
| `uuid` | String(36) | unique, not null | Identificador público (UUIDMixin) |
| `user_id` | Integer FK(`users.id`) | not null, ondelete CASCADE | Usuario/socio dueño del alias |
| `phone` | String(32) | unique, not null | Teléfono normalizado (solo dígitos); único globalmente (no puede chocar ni con otro alias ni con `User.phone_number` de otro usuario) |
| `label` | String(100) | nullable | Nota opcional (ej. "Número nuevo Colombia") |
| `created_at` | DateTime(tz) | server_default now() | Fecha de alta |

`WhatsAppQuoteService.list_partners()` emite una entrada en `/whatsapp/partners` por cada teléfono activo de cada miembro de fondo (`member.whatsapp_phone` + cada fila de `user_whatsapp_phones` para `member.user_id`, deduplicados). Así, `partnerCache` en `tasas-bot` reconoce ambos números de Dionis como el mismo socio sin cambiar el contrato HTTP de `/whatsapp/partners`.

### 5.2 Endpoints API (`cambios-los-criollitos-be`)

**Para el bot (`X-Bot-Token`, en `app/routers/whatsapp.py`):**
- `GET /whatsapp/bot/config`: devuelve `is_paused`, `monitor_mode`, `allowed_phones` (teléfonos normalizados), `monitor_groups`, y `pending_command` (si existe, lo consume/limpia atómicamente o el bot lo confirma en `POST /whatsapp/bot/status`).
- `POST /whatsapp/bot/status`: el bot reporta `connection_status`, `qr_code` (solo cuando `QR_READY`), `connected_phone`, `ack_command` (opcional, para limpiar `pending_command` una vez ejecutado).

**Para el panel admin (JWT `get_moderator_user`, en `app/routers/admin.py` o nuevo `app/routers/bot_admin.py`):**
- `GET /admin/bot/config`: devuelve la configuración actual + estado efectivo (`OFFLINE` si `last_heartbeat_at` es nulo o >90 s) + `qr_code` (si `QR_READY` y fresco) + lista de socios (`FundGroupMember`) con su `primary_phone` (`User.phone_number`) y sus `extra_phones` (`user_whatsapp_phones`).
- `PATCH /admin/bot/config`: actualiza `is_paused`, `monitor_mode`, `allowed_phones` (normalizando a solo dígitos y deduplicando), `monitor_groups`.
- `POST /admin/bot/actions`: encola `pending_command` (`"reconnect"` o `"reset_session"` — este último borra `.wwebjs_auth/session` y fuerza un QR nuevo).
- `POST /admin/bot/partners/{user_uuid}/phones`: agrega un teléfono adicional en `user_whatsapp_phones` (normalizado a dígitos, validando que no pertenezca a otro usuario).
- `DELETE /admin/bot/partners/{user_uuid}/phones/{phone_uuid}`: elimina un teléfono adicional del socio (sin tocar su `User.phone_number` principal).

### 5.3 Comportamiento en `tasas-bot`

1. **Módulo `src/bot-config.ts`:**
   - Mantiene en memoria la config activa + persiste la última config recibida en `bot.db` (tabla `bot_runtime_config`) para sobrevivir reinicios si el backend está momentáneamente caído.
   - Pollea `GET /whatsapp/bot/config` al arrancar y cada 15 s.
   - Envía `POST /whatsapp/bot/status` inmediatamente en `qr`, `authenticated`, `ready`, `disconnected`, `auth_failure`, y cada 30 s como heartbeat.
   - Si recibe `pending_command`:
     - `reconnect`: ejecuta `reconnectClient()` y confirma `ack_command`.
     - `reset_session`: destruye el cliente, borra `.wwebjs_auth/session`, reinicializa `whatsappClient` (lo que genera un nuevo QR y lo envía al backend) y confirma `ack_command`.
   - Expone helper puro `isPhoneAllowed(phone: string): boolean` y `isGroupMonitoringAllowed(): boolean`:
     - Si `is_paused === true`: bloquea todo tráfico de terceros/grupos (solo permite comandos del operador a sí mismo).
     - Si `monitor_mode === 'allowlist'`: solo permite teléfonos en `allowed_phones` (normalizados a dígitos).
     - Si `monitor_mode === 'all'`: comportamiento actual sin filtro adicional.
2. **Puntos de filtro en `src/whatsapp.ts`:**
   - `routeMessage(message)`:
     - Grupos (`@g.us`): si `!isGroupMonitoringAllowed()`, retornar silenciosamente.
     - Tras resolver `resolvedPhone` y `isOperator`: si `!isOperator && !isPhoneAllowed(resolvedPhone)`, retornar silenciosamente (antes de `handlePartnerMessage`, `bridgeGetClientAccess`, OCR o análisis).
   - `message_create` (`fromMe === true`):
     - Si `!isToSelf`: para imágenes salientes (`handleOperatorOutgoingImage`), resolver destinatario (`toNumber` o grupo). Si es grupo y `!isGroupMonitoringAllowed()`, ignorar; si es 1-a-1 y `!isPhoneAllowed(toNumber)`, ignorar.
   - `message_edit` y `message_revoke_everyone`: aplicar el mismo chequeo de `isPhoneAllowed` tras resolver el teléfono del chat.
   - **Refresco de socios:** cuando el operador actualiza el teléfono de Dionis en `/admin/funds` (o desde `/admin/bot`), el `partnerCache` en `tasas-bot` se refresca cada 5 min; opcionalmente, si `allowed_phones` cambia en el poll de 15 s, disparar `refreshPartnerCache()` de inmediato para que un cambio de número de socio surta efecto en segundos.

### 5.4 Interfaz web (`cambios-los-criollitos-fe`)

Nueva entrada **"Bot WhatsApp"** en la navegación de `/admin/layout.tsx` → `/admin/bot`:

1. **Tarjeta de Conexión y QR:**
   - Badge de estado (`Conectado`, `Esperando QR`, `Conectando`, `Desconectado`, `Sin conexión`), teléfono vinculado y último heartbeat ("hace 12 s").
   - Cuando está en `QR_READY`, renderiza el QR como imagen/SVG nítido en el navegador (usando la librería `qrcode` en el cliente) con indicador de actualización automática cada ~30 s.
   - Botones: **Pausar / Reanudar bot**, **Reconectar**, **Forzar nuevo QR** (con confirmación).
2. **Tarjeta de Monitoreo de Chats:**
   - Selector de modo: **Solo chats permitidos** vs **Todos los chats**.
   - En modo *Solo chats permitidos*:
     - Lista de teléfonos permitidos con etiqueta (ej. `Dionis` — `57300...`) y botón quitar.
     - Formulario rápido para agregar un teléfono + etiqueta (con botones de acceso rápido para agregar a un socio existente o advertencia si el teléfono agregado no coincide con ningún socio registrado).
   - Switch **Monitorear grupos de fondo** (`monitor_groups`).
   - Botón **Guardar cambios** (muestra toast de confirmación y nota de que el bot aplica cambios en ≤15 s).
3. **Sección de Socios y números adicionales:**
   - Muestra los socios activos (`FundGroupMember`, ej. Dionis — Cambios Colombia) con su número principal (`User.phone_number`) y sus números adicionales (`user_whatsapp_phones`).
   - Permite **agregar o quitar números adicionales** para un socio directo desde `/admin/bot` (así Dionis sigue siendo reconocido por su número anterior y por el nuevo a la vez), con acceso rápido para añadir ese número a la lista de chats monitoreados.

---

## 6. Decisiones tomadas por el diseñador (revisables)

- **Default seguro (`allowlist` vacío + `monitor_groups=false`):** al migrar, el bot no escucha chats de terceros hasta que el operador agregue el número de Dionis en `/admin/bot`.
- **Intervalos de polling:** 15 s para config del bot, 30 s para heartbeat, 4 s en el frontend mientras `/admin/bot` está abierto.
- **Renderizado de QR en el frontend:** instalar el paquete ligero `qrcode` (`+ @types/qrcode`) en `cambios-los-criollitos-fe` para dibujar el QR en canvas/dataURL sin depender de servicios externos.
- **Comandos del operador (`OPERATOR_PHONE`):** el chat propio del operador siempre sigue habilitado aunque el bot esté en `allowlist` o pausado, para no perder control de emergencia (`!tasas`, etc.).
- **Lo que queda abierto al implementador:** estilos visuales exactos (siguiendo shadcn/Tailwind existentes en `/admin`), nombres exactos de componentes internos y estructura de tests unitarios/integración.
