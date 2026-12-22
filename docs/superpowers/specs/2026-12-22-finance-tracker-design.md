# Diseño: Seguimiento Financiero Personal (Banesco, BDV, Binance y Balance Semanal en USDT)

**Fecha:** 2026-12-22  
**Repos:** `cambios-los-criollitos-be`, `cambios-los-criollitos-fe`  
**Estado:** Aprobado para implementación autónoma

---

## 1. Objetivo

Integrar dentro de Cambios Los Criollitos un módulo unificado de finanzas personales (`/admin/finance`) que consolide:
1. **Movimientos bancarios de Banesco y Banco de Venezuela** (Pago Móvil, transferencias, pagos con tarjeta/POS, débitos y créditos), extensible a nuevos bancos sin cambiar el esquema.
2. **Movimientos y saldos de Binance** (P2P, Depósitos, Retiros y Binance Pay) vía API Key de solo lectura.
3. **Ganancias por operaciones de cambio** tomadas automáticamente del sistema de reparto/operaciones como **entradas reales (`INCOME_EXCHANGE`)**.
4. **Balance semanal en USDT** (lunes a domingo, hora de Caracas) que separa el flujo operativo de cambios (`BUSINESS_FLOW`) y transferencias internas (`TRANSFER_INTERNAL`) de los **gastos personales reales (`EXPENSE_PERSONAL`)** y las **ganancias (`INCOME_EXCHANGE` + `INCOME_OTHER`)**, alertando de inmediato si estás gastando más de lo que generas.

---

## 2. Arquitectura de ingesta

- **Binance (automático en servidor):** cliente HMAC-SHA256 read-only (`BINANCE_API_KEY` / `BINANCE_API_SECRET`) para P2P (`/sapi/v1/c2c/orderMatch/listUserOrderHistory`), Depósitos (`/sapi/v1/capital/deposit/hisrec`), Retiros (`/sapi/v1/capital/withdraw/history`), Binance Pay (`/sapi/v1/pay/transactions`) y saldos actuales. Ejecutable manualmente desde `/admin/finance` y programable en Celery.
- **Banesco y Banco de Venezuela (scraping asistido local + importador CSV):**
  - Como Banesco Online y BDVenlínea requieren 2FA/clave dinámica/CAPTCHA al iniciar sesión, las credenciales bancarias **nunca se guardan en el servidor**.
  - Un script local en Playwright (`scripts/bank_sync/sync_banks.py`, con adaptadores `banesco.py` y `bdv.py`) abre el navegador visible en la PC del operador: el operador inicia sesión manualmente y el script extrae automáticamente la tabla completa de movimientos (Pago Móvil, Transferencias, Tarjeta/POS, Otros) + saldo y los envía de forma idempotente a `POST /finance/ingest` con `X-Bot-Token`.
  - Adicionalmente, el backend incluye parsers de estados de cuenta CSV/TSV para Banesco y BDV (`POST /admin/finance/movements/import`) y carga manual.

---

## 3. Modelo de datos y conversión a USDT

- **`finance_accounts`**: cuentas configuradas (`BANESCO`, `BDV`, `BINANCE`, futuras), moneda, saldo actual y fecha de última sincronización.
- **`finance_movements`**: libro unificado con `external_id` único por cuenta (deduplicación idempotente), monto original + `currency`, `amount_usdt` + `usdt_rate_used` (conversión automática usando `ExchangeRate`), `channel` (`PAGO_MOVIL`, `TRANSFER`, `CARD_POS`, `BINANCE_P2P`, `BINANCE_DEPOSIT`, `BINANCE_WITHDRAW`, `BINANCE_PAY`, `OTHER`), `classification` (`EXPENSE_PERSONAL`, `INCOME_EXCHANGE`, `INCOME_OTHER`, `BUSINESS_FLOW`, `TRANSFER_INTERNAL`, `UNCLASSIFIED`), `category`, `matched_operation_uuid`, y `classification_locked`.
- **`finance_classification_rules`**: reglas editables por proveedor/canal/palabra clave para ir afinando la clasificación automática con el uso.
- **`finance_sync_runs`**: historial de ejecuciones de sincronización (estado, nuevos registros, errores).

---

## 4. Cálculo del balance semanal (USDT)

- Ventana: lunes 00:00 a domingo 23:59 (`America/Caracas`).
- **Ingresos (`total_income_usdt`):** suma de ganancias de cambios del usuario en esa semana (desde `OperationProfitAllocation` / `TransactionProfitSplit`, convertidas a USDT) + movimientos clasificados como `INCOME_OTHER` / `INCOME_EXCHANGE`.
- **Gastos (`total_expenses_usdt`):** suma de movimientos `OUT` clasificados como `EXPENSE_PERSONAL` en USDT.
- **Flujo operativo (`BUSINESS_FLOW`) y transferencias entre cuentas propias (`TRANSFER_INTERNAL`):** visibles en el resumen como contexto, excluidos del cálculo de gasto personal para no distorsionar si estás gastando más de lo que generas.
- **Estado de alerta:** `OVERSPENDING` si `total_expenses_usdt > total_income_usdt`, `WARNING` si `>= 80%` de los ingresos, `HEALTHY` en caso contrario.
