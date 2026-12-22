# WhatsApp Bot Admin Config (`/admin/bot`) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Manage and monitor the WhatsApp bot (`tasas-bot`) from the Cambios Los Criollitos web admin (`/admin/bot`) — live status & QR scanning, pause/reconnect/reset actions, allowlist-based single-chat monitoring, and multi-number partner phone aliases so Dionis is recognized on both his old and new numbers.

**Architecture:** PostgreSQL in `cambios-los-criollitos-be` is the single source of truth via a singleton `whatsapp_bot_config` table and a `user_whatsapp_phones` alias table. `tasas-bot` polls `GET /whatsapp/bot/config` every 15 s (caching the last config in SQLite and failing closed if never fetched) and pushes connection/QR events immediately to `POST /whatsapp/bot/status` using its existing `X-Bot-Token` auth. `cambios-los-criollitos-fe` adds `/admin/bot` (moderator/root JWT) polling every 4 s and rendering the QR client-side with `qrcode`.

**Tech Stack:** FastAPI + SQLAlchemy + Alembic + PostgreSQL (`cambios-los-criollitos-be`), Node.js + TypeScript + SQLite + `whatsapp-web.js` (`tasas-bot`), Next.js 15 + React 19 + Tailwind + shadcn + `qrcode` (`cambios-los-criollitos-fe`).

**Spec:** `c:\Projects\cambios-los-criollitos-be\docs\superpowers\specs\2026-12-21-bot-admin-config-design.md`

## Global Constraints

- **Commit messages must always be in English** (repo convention).
- **Backend architecture:** Router → Repository → Model; never access SQLAlchemy models directly from routers.
- **No new AWS resources:** runs on the existing Lightsail host (`34.200.102.213`), no nginx changes, no exposed bot ports.
- **Auth boundaries:** `/whatsapp/bot/*` requires `X-Bot-Token` (`get_bot_principal`); `/admin/bot/*` requires moderator/root JWT (`get_moderator_user`).
- **Safe defaults:** `monitor_mode = "allowlist"`, `allowed_phones = []`, `monitor_groups = False`, `is_paused = False`.
- **Operator self-chat always active:** `OPERATOR_PHONE` commands (`!tasas`, etc.) continue working even when `is_paused = True` or `monitor_mode = "allowlist"`.
- **Phone normalization:** all stored/compared phone numbers are digits-only (strip `+`, spaces, dashes, `@c.us`, `@lid`).

## Review Focus

1. **WhatsApp `@lid` JIDs on allowlisted chats:** A message from Dionis arriving as `<lid>@lid` must resolve to his real phone number via `resolvePhone` / `resolveJid` *before* checking `isPhoneAllowed`, or his messages get silently dropped. (Pinned in Task 5.)
2. **Duplicate phone conflict across users:** Adding a partner alias phone that already belongs to another user's `User.phone_number` or another `user_whatsapp_phones` row must fail with `409 Conflict`, never silently hijack another partner's identity. (Pinned in Task 2 & Task 3.)
3. **Stale heartbeat / stale QR:** If the bot container crashes while `connection_status = "QR_READY"` or `"CONNECTED"`, `GET /admin/bot/config` must compute effective status `"OFFLINE"` and clear `qr_code` once `last_heartbeat_at` is older than 90 seconds (so the UI never displays a dead QR or false "Connected"). (Pinned in Task 3.)
4. **Fail-closed startup when backend is unreachable:** If `tasas-bot` restarts while the backend is temporarily down and has no cached config in `bot.db`, it must default to `allowlist` with `[]` and `monitor_groups = false` (not `"all"`), preventing accidental replies to third-party chats. (Pinned in Task 4.)
5. **`pending_command` replay loop:** A `"reset_session"` or `"reconnect"` command must be acknowledged/cleared so the bot does not wipe its session again on the next 15 s poll. (Pinned in Task 3 & Task 4.)

---

### Task 1: Backend Models, Migration, and `BotConfigRepository` (`cambios-los-criollitos-be`)

**Files:**
- Create: `app/models/bot_config.py`
- Modify: `app/models/__init__.py`
- Create: `alembic/versions/e5f6a7b8c9d0_add_bot_config_and_user_whatsapp_phones.py`
- Create: `app/repositories/bot_config_repository.py`
- Test: `tests/test_bot_config_repository.py`

**Interfaces:**
- Consumes: `Base` (`app.database.connection`), `UUIDMixin` (`app.models.mixins`), `User` (`app.models.user`), `FundGroupMember` (`app.models.fund`).
- Produces:
  - `WhatsAppBotConfig` model (`__tablename__ = "whatsapp_bot_config"`)
  - `UserWhatsAppPhone` model (`__tablename__ = "user_whatsapp_phones"`)
  - `normalize_phone(raw: str) -> str`
  - `BotConfigRepository(db: Session)` with methods:
    - `get_or_create_config() -> WhatsAppBotConfig`
    - `update_config(*, is_paused: Optional[bool], monitor_mode: Optional[str], allowed_phones: Optional[list[dict]], monitor_groups: Optional[bool]) -> WhatsAppBotConfig`
    - `report_status(*, connection_status: str, qr_code: Optional[str], connected_phone: Optional[str], ack_command: Optional[str]) -> WhatsAppBotConfig`
    - `enqueue_command(command: str) -> WhatsAppBotConfig`
    - `list_partner_phones() -> list[UserWhatsAppPhone]`
    - `add_partner_phone(user_id: int, phone: str, label: Optional[str]) -> UserWhatsAppPhone` (raises `ValueError` on duplicate/invalid phone)
    - `delete_partner_phone(user_id: int, phone_uuid: str) -> bool`

- [ ] **Step 1: Write failing repository tests in `tests/test_bot_config_repository.py`**

Write tests verifying:
- `test_get_or_create_config_returns_safe_defaults`: `monitor_mode == "allowlist"`, `allowed_phones == []`, `monitor_groups is False`, `is_paused is False`, `connection_status == "OFFLINE"`.
- `test_update_config_normalizes_and_deduplicates_allowed_phones`: passing `[{"phone": "+57 300-123 4567", "label": "Dionis"}, {"phone": "573001234567", "label": "Dup"}]` stores a single entry `{"phone": "573001234567", "label": "Dionis"}`.
- `test_report_status_clears_qr_on_connected_and_acks_command`: calling `enqueue_command("reset_session")`, then `report_status(connection_status="QR_READY", qr_code="abc", connected_phone=None, ack_command="reset_session")` sets `pending_command is None` and `qr_code == "abc"`; then `report_status(connection_status="CONNECTED", qr_code=None, connected_phone="58412...", ack_command=None)` clears `qr_code` to `None`.
- `test_add_partner_phone_rejects_conflict_with_existing_user_or_alias`: adding a phone that matches another user's `User.phone_number` or an existing `UserWhatsAppPhone.phone` raises `ValueError`.

- [ ] **Step 2: Run tests to verify they fail**

Run: `pytest tests/test_bot_config_repository.py -v`
Expected: FAIL (`ModuleNotFoundError: No module named 'app.models.bot_config'`)

- [ ] **Step 3: Create `app/models/bot_config.py` and register in `app/models/__init__.py`**

Define `WhatsAppBotConfig` (singleton `id=1`, columns per spec §5.1) and `UserWhatsAppPhone` (`UUIDMixin`, `id`, `uuid`, `user_id` FK `users.id` `ondelete="CASCADE"`, `phone` `String(32)` unique not null, `label` `String(100)` nullable, `created_at`). Export both in `app/models/__init__.py`.

- [ ] **Step 4: Create Alembic migration `alembic/versions/e5f6a7b8c9d0_add_bot_config_and_user_whatsapp_phones.py`**

`revision = "e5f6a7b8c9d0"`, `down_revision = "d4a5b6c7d8e9"`. Create both tables and seed row `id = 1` in `whatsapp_bot_config` with safe defaults (`is_paused=False`, `monitor_mode='allowlist'`, `allowed_phones='[]'`, `monitor_groups=False`, `connection_status='OFFLINE'`). Include clean `downgrade()`.

- [ ] **Step 5: Implement `app/repositories/bot_config_repository.py`**

Implement `normalize_phone(raw: str) -> str` (strips `@c.us`/`@lid`, keeps digits only; raises `ValueError` if < 6 digits) and `BotConfigRepository` matching the Interfaces block. Check conflicts against both `User.phone_number` (normalized) and `UserWhatsAppPhone.phone`.

- [ ] **Step 6: Run tests to verify they pass**

Run: `pytest tests/test_bot_config_repository.py -v`
Expected: PASS

- [ ] **Step 7: Commit**

```bash
git add app/models/bot_config.py app/models/__init__.py alembic/versions/e5f6a7b8c9d0_add_bot_config_and_user_whatsapp_phones.py app/repositories/bot_config_repository.py tests/test_bot_config_repository.py
git commit -m "feat: add whatsapp bot config and partner phone alias models"
```

---

### Task 2: Multi-Number Partner Resolution in `WhatsAppQuoteService.list_partners` (`cambios-los-criollitos-be`)

**Files:**
- Modify: `app/services/whatsapp_quote_service.py:1609-1633`
- Test: `tests/test_whatsapp_partners_multi_phone.py`

**Interfaces:**
- Consumes: `UserWhatsAppPhone` (`app.models.bot_config`), `BotConfigRepository.list_partner_phones()`.
- Produces: `WhatsAppQuoteService.list_partners() -> list[dict]` emitting one dict per active phone (primary `FundGroupMember.whatsapp_phone` + every `UserWhatsAppPhone.phone` for that member's `user_id`, deduplicated per `(whatsapp_phone, group_uuid)`).

- [ ] **Step 1: Write failing test in `tests/test_whatsapp_partners_multi_phone.py`**

Test that a `FundGroupMember` (e.g., Dionis in `Cambios Colombia`) with `whatsapp_phone = "573001111111"` and an alias `UserWhatsAppPhone(phone="573002222222")` produces **two** entries in `WhatsAppQuoteService(db).list_partners()` with identical `user_uuid`, `username`, `group_uuid`, `group_name`, `is_fund_manager`, and distinct `whatsapp_phone` values (`"573001111111"` and `"573002222222"`). Also verify deduplication if an alias matches the primary phone.

- [ ] **Step 2: Run test to verify it fails**

Run: `pytest tests/test_whatsapp_partners_multi_phone.py -v`
Expected: FAIL (only 1 entry returned)

- [ ] **Step 3: Update `WhatsAppQuoteService.list_partners` in `app/services/whatsapp_quote_service.py`**

Query `BotConfigRepository(self.db).list_partner_phones()` grouped by `user_id`. For each `FundGroupMember` (including members whose `user_id` has an alias even if `member.whatsapp_phone` is null), emit one partner dict per unique phone.

- [ ] **Step 4: Run test to verify it passes**

Run: `pytest tests/test_whatsapp_partners_multi_phone.py -v`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add app/services/whatsapp_quote_service.py tests/test_whatsapp_partners_multi_phone.py
git commit -m "feat: emit extra partner whatsapp numbers in list_partners"
```

---

### Task 3: Bot & Admin REST Endpoints and Schemas (`cambios-los-criollitos-be`)

**Files:**
- Create: `app/schemas/bot_config.py`
- Create: `app/routers/bot_admin.py`
- Modify: `app/routers/whatsapp.py` (add `GET /whatsapp/bot/config` and `POST /whatsapp/bot/status`)
- Modify: `app/main.py` (include `bot_admin.router`)
- Test: `tests/test_bot_config_api.py`

**Interfaces:**
- Consumes: `BotConfigRepository`, `get_bot_principal`, `get_moderator_user`.
- Produces:
  - `GET /whatsapp/bot/config` → `{ is_paused, monitor_mode, allowed_phones: list[str], monitor_groups, pending_command }`
  - `POST /whatsapp/bot/status` ← `{ connection_status, qr_code?, connected_phone?, ack_command? }` → `{ ok: true }`
  - `GET /admin/bot/config` → `{ is_paused, monitor_mode, allowed_phones: list[{phone, label}], monitor_groups, connection_status, effective_status, qr_code, qr_updated_at, connected_phone, last_heartbeat_at, pending_command, partners: list[{user_uuid, username, group_name, primary_phone, extra_phones: list[{uuid, phone, label}]}] }`
  - `PATCH /admin/bot/config` ← `{ is_paused?, monitor_mode?, allowed_phones?, monitor_groups? }` → same as `GET /admin/bot/config`
  - `POST /admin/bot/actions` ← `{ action: "reconnect" | "reset_session" }` → `{ pending_command }`
  - `POST /admin/bot/partners/{user_uuid}/phones` ← `{ phone, label? }` → `201 { uuid, phone, label }` (409 on conflict)
  - `DELETE /admin/bot/partners/{user_uuid}/phones/{phone_uuid}` → `204`

- [ ] **Step 1: Write failing API tests in `tests/test_bot_config_api.py`**

Test:
- `test_bot_config_requires_bot_token` (401 without `X-Bot-Token`, 200 with valid token).
- `test_admin_bot_config_requires_moderator` (401/403 for unauthenticated or `USER` role; 200 for `MODERATOR`/`ROOT`).
- `test_stale_heartbeat_reports_offline_and_hides_qr`: report `QR_READY` with `last_heartbeat_at = now - 120s` → `GET /admin/bot/config` returns `effective_status == "OFFLINE"` and `qr_code is None`.
- `test_admin_update_config_and_bot_reads_it`: `PATCH /admin/bot/config` sets `allowed_phones = [{"phone": "+57 300 555 1234", "label": "Dionis"}]`, then `GET /whatsapp/bot/config` returns `allowed_phones == ["573005551234"]`.
- `test_admin_action_enqueue_and_bot_ack`: `POST /admin/bot/actions` with `{"action": "reset_session"}` → `GET /whatsapp/bot/config` returns `pending_command == "reset_session"` → `POST /whatsapp/bot/status` with `ack_command="reset_session"` clears `pending_command` to `None`.
- `test_partner_extra_phone_crud_and_conflict`: `POST /admin/bot/partners/{user_uuid}/phones` returns 201; duplicate returns 409; `DELETE` returns 204.

- [ ] **Step 2: Run tests to verify they fail**

Run: `pytest tests/test_bot_config_api.py -v`
Expected: FAIL (404 / import error)

- [ ] **Step 3: Create `app/schemas/bot_config.py`, `app/routers/bot_admin.py`, add `/whatsapp/bot/*` to `app/routers/whatsapp.py`, and include `bot_admin.router` in `app/main.py`**

Compute `effective_status`: if `last_heartbeat_at is None` or `(now_utc - last_heartbeat_at).total_seconds() > 90`, return `"OFFLINE"` and `qr_code = None`; otherwise return `connection_status` (and `qr_code` only when `connection_status == "QR_READY"`).

- [ ] **Step 4: Run tests to verify they pass**

Run: `pytest tests/test_bot_config_api.py -v`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add app/schemas/bot_config.py app/routers/bot_admin.py app/routers/whatsapp.py app/main.py tests/test_bot_config_api.py
git commit -m "feat: add bot config, live status, and partner phone endpoints"
```

---

### Task 4: Runtime Config Store, Polling & Fail-Closed Filter (`tasas-bot`)

**Files:**
- Modify: `C:\Projects\tasas-bot\src\api-client.ts` (add `fetchBotConfig`, `reportBotStatus`)
- Modify: `C:\Projects\tasas-bot\src\db.ts` (create `bot_runtime_config` table)
- Create: `C:\Projects\tasas-bot\src\bot-config.ts`
- Test: `C:\Projects\tasas-bot\src\test-bot-config.ts`

**Interfaces:**
- Consumes: `GET /whatsapp/bot/config`, `POST /whatsapp/bot/status`, `db` (`./db`).
- Produces (`src/bot-config.ts`):
  - `BotRuntimeConfig`: `{ is_paused: boolean; monitor_mode: 'allowlist' | 'all'; allowed_phones: string[]; monitor_groups: boolean }`
  - `normalizeDigits(phone: string): string`
  - `isPhoneAllowed(phone: string, cfg?: BotRuntimeConfig): boolean`
  - `isGroupMonitoringAllowed(cfg?: BotRuntimeConfig): boolean`
  - `initBotConfig(handlers: { onCommand: (cmd: 'reconnect' | 'reset_session') => Promise<void>; onAllowedPhonesChanged: () => void }): void`
  - `stopBotConfig(): void`
  - `pushBotStatus(payload: { connection_status: string; qr_code?: string | null; connected_phone?: string | null; ack_command?: string | null }): Promise<void>`

- [ ] **Step 1: Write failing unit tests in `C:\Projects\tasas-bot\src\test-bot-config.ts`**

Test:
- Default uncached config is fail-closed: `monitor_mode === 'allowlist'`, `allowed_phones === []`, `monitor_groups === false` → `isPhoneAllowed('573001234567') === false`, `isGroupMonitoringAllowed() === false`.
- `isPhoneAllowed('+57 300-1234567', { is_paused: false, monitor_mode: 'allowlist', allowed_phones: ['573001234567'], monitor_groups: false }) === true` and returns `false` for `'584129999999'`.
- When `is_paused === true`, `isPhoneAllowed` returns `false` even in `'all'` mode and `isGroupMonitoringAllowed` returns `false`.
- Persisting config to SQLite and reloading returns the exact saved config.
- Command dispatch calls `onCommand('reset_session')` once and acknowledges via `ack_command`.

- [ ] **Step 2: Run test to verify it fails**

Run: `npx tsx src/test-bot-config.ts` (in `C:\Projects\tasas-bot`)
Expected: FAIL (`Cannot find module './bot-config'`)

- [ ] **Step 3: Implement `fetchBotConfig`/`reportBotStatus` in `src/api-client.ts`, table in `src/db.ts`, and `src/bot-config.ts`**

Poll config every `15_000` ms, heartbeat every `30_000` ms. Persist last successful config JSON in `bot_runtime_config (id=1)`. Guard against concurrent command execution (`commandInFlight` flag).

- [ ] **Step 4: Run test to verify it passes**

Run: `npx tsx src/test-bot-config.ts`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add src/api-client.ts src/db.ts src/bot-config.ts src/test-bot-config.ts
git commit -m "feat: add backend-synced bot runtime config and fail-closed filter"
```

---

### Task 5: Wire Config Filter, Status Push, and Session Actions into `src/whatsapp.ts` (`tasas-bot`)

**Files:**
- Modify: `C:\Projects\tasas-bot\src\whatsapp.ts`
- Test: `C:\Projects\tasas-bot\src\test-bot-routing-filter.ts`

**Interfaces:**
- Consumes: `src/bot-config.ts` (`isPhoneAllowed`, `isGroupMonitoringAllowed`, `initBotConfig`, `stopBotConfig`, `pushBotStatus`).
- Produces: Filtered `routeMessage`, `message_create` outgoing image handler, `handleEdit`, `handleRevoke`, `resetSessionAndReconnect()`, and live status/QR reporting on `qr`, `authenticated`, `ready`, `disconnected`, `auth_failure`.

- [ ] **Step 1: Write failing filter tests in `C:\Projects\tasas-bot\src\test-bot-routing-filter.ts`**

Test:
- In `allowlist` mode with only Dionis's new number (`573009999999`), a message from another number (`584121111111`) is silently ignored (zero quotes, zero operator notifications).
- A message from Dionis arriving as an `@lid` JID that resolves via `resolveLidPhone` to `573009999999` **is** processed normally as `VIA_PARTNER`.
- Operator self-chat (`OPERATOR_PHONE`) commands still work when `is_paused = true` or `monitor_mode = 'allowlist'`.
- Outgoing image sent by operator to a non-allowlisted phone is ignored; outgoing image to Dionis (`573009999999`) is processed.

- [ ] **Step 2: Run test to verify it fails**

Run: `npx tsx src/test-bot-routing-filter.ts`
Expected: FAIL

- [ ] **Step 3: Wire hooks into `C:\Projects\tasas-bot\src\whatsapp.ts`**

- In `routeMessage`: gate `@g.us` with `isGroupMonitoringAllowed()`; after resolving `resolvedPhone` and `isOperator`, gate `!isOperator` with `isPhoneAllowed(resolvedPhone)`.
- In `message_create` (`fromMe && !isToSelf`): check `isGroupMonitoringAllowed()` for `@g.us` and `isPhoneAllowed(toNumber)` for 1-on-1 outgoing images.
- In `handleEdit` and `handleRevoke`: resolve phone and return early if `!isOperator && !isPhoneAllowed(resolvedPhone)`.
- In `initClient`: call `initBotConfig({ onCommand, onAllowedPhonesChanged: () => void refreshPartnerCache() })`, push status immediately on `qr` (with raw `qr`), `authenticated` (`CONNECTING`), `ready` (`CONNECTED` + `whatsappClient.info?.wid?.user`), `disconnected` (`DISCONNECTED`), `auth_failure` (`DISCONNECTED`). Implement `resetSessionAndReconnect()` which destroys `whatsappClient`, removes `<sessionPath>/session`, and reinitializes.
- In `shutdownClient`: call `stopBotConfig()`.

- [ ] **Step 4: Run tests and TypeScript build**

Run: `npx tsx src/test-bot-routing-filter.ts && npm run build` (in `C:\Projects\tasas-bot`)
Expected: PASS and clean `tsc` build

- [ ] **Step 5: Commit**

```bash
git add src/whatsapp.ts src/test-bot-routing-filter.ts
git commit -m "feat: enforce allowlist filter and push live qr status to backend"
```

---

### Task 6: `/admin/bot` Web Interface (`cambios-los-criollitos-fe`)

**Files:**
- Modify: `package.json` / `package-lock.json` (add `qrcode` and `@types/qrcode`)
- Create: `src/services/botAdminService.ts`
- Create: `src/app/admin/bot/page.tsx`
- Modify: `src/app/admin/layout.tsx:36-53` (add `{ name: 'Bot WhatsApp', href: '/admin/bot', icon: Bot }`)
- Test: `src/services/botAdminService.test.ts`

**Interfaces:**
- Consumes: `GET /admin/bot/config`, `PATCH /admin/bot/config`, `POST /admin/bot/actions`, `POST /admin/bot/partners/{user_uuid}/phones`, `DELETE /admin/bot/partners/{user_uuid}/phones/{phone_uuid}`.
- Produces: `botAdminService` typed client and `/admin/bot` page.

- [ ] **Step 1: Install `qrcode` and `@types/qrcode`**

Run: `npm install qrcode && npm install -D @types/qrcode` (in `c:\Projects\cambios-los-criollitos-fe`)

- [ ] **Step 2: Write failing service test in `src/services/botAdminService.test.ts`**

Test `getConfig()`, `updateConfig()`, `triggerAction('reset_session')`, `addPartnerPhone()`, and `deletePartnerPhone()` hit the exact backend paths and payloads.

- [ ] **Step 3: Run test to verify it fails**

Run: `npm test -- src/services/botAdminService.test.ts`
Expected: FAIL (`Cannot find module './botAdminService'`)

- [ ] **Step 4: Implement `src/services/botAdminService.ts`, `src/app/admin/bot/page.tsx`, and add sidebar link in `src/app/admin/layout.tsx`**

`/admin/bot` UI sections (using existing shadcn/Tailwind components + `sonner` toasts):
1. **Conexión y QR:** status badge (`effective_status`), connected phone, relative heartbeat, QR `<img src={qrDataUrl} />` rendered via `QRCode.toDataURL(config.qr_code, { width: 260, margin: 2 })` when `effective_status === 'QR_READY'`, plus **Pausar/Reanudar**, **Reconectar**, and **Forzar nuevo QR** (with confirm modal) buttons. Polls `GET /admin/bot/config` every 4 s while mounted.
2. **Monitoreo de chats:** radio/toggle **Solo chats permitidos** (`allowlist`) vs **Todos los chats** (`all`), editable list of allowed phones (`phone` + `label`) with quick add/remove, switch **Monitorear grupos de fondo** (`monitor_groups`), and **Guardar cambios** button.
3. **Socios y números adicionales:** lists each partner's `username`, `group_name`, `primary_phone`, and `extra_phones` chips with remove button, inline form to add an extra WhatsApp number (e.g., Dionis's new number), and a one-click **"Monitorear este número"** button that adds it to `allowed_phones`.

- [ ] **Step 5: Run tests and frontend build**

Run: `npm test -- src/services/botAdminService.test.ts && npm run build`
Expected: PASS and clean Next.js production build

- [ ] **Step 6: Commit**

```bash
git add package.json package-lock.json src/services/botAdminService.ts src/services/botAdminService.test.ts src/app/admin/bot/page.tsx src/app/admin/layout.tsx
git commit -m "feat: add /admin/bot page for whatsapp bot config and live qr"
```

---

### Task 7: Deploy & End-to-End Verification on Lightsail

**Files:**
- None (deployment & verification across the 3 repos)

- [ ] **Step 1: Push changes and run backend migration + deploy on Lightsail (`34.200.102.213`)**
- [ ] **Step 2: Rebuild and restart `tasas-bot-cutover` container on Lightsail**
- [ ] **Step 3: Deploy `cambios-los-criollitos-fe`**
- [ ] **Step 4: End-to-end check**
  - Open `/admin/bot` in the web panel.
  - Verify status shows `QR_READY` and the QR image renders cleanly.
  - Add Dionis's new number as an extra partner phone AND add it to `allowed_phones` (keeping `monitor_mode = allowlist`, `monitor_groups = false`).
  - Scan the QR from WhatsApp on the phone and confirm `/admin/bot` transitions to `CONNECTED`.
