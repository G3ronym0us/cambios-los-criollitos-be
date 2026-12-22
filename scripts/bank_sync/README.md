# Sincronizador local de Banesco y Banco de Venezuela

Este script corre en tu PC con un navegador **visible** (Playwright) para extraer todos tus movimientos bancarios (Pago Móvil, Transferencias, Tarjeta/POS, Otros) y enviarlos al backend (`POST /finance/ingest`) **sin guardar tus claves bancarias en ningún servidor**.

## Instalación (una sola vez)

```powershell
pip install playwright requests
playwright install chromium
```

## Uso

Configura tu `BOT_API_KEY` (la misma que usa el bot) y corre el banco que quieras sincronizar:

```powershell
$env:BOT_API_KEY = "<tu-bot-api-key>"

# Banesco Online
python scripts/bank_sync/sync_banks.py --bank banesco

# Banco de Venezuela (BDVenlínea)
python scripts/bank_sync/sync_banks.py --bank bdv
```

1. Se abrirá Chrome en la página del banco.
2. Inicia sesión normalmente (con tu clave / 2FA) y entra a **Consulta de Movimientos**.
3. Presiona **ENTER** en la terminal: el script extrae todas las filas visibles (incluso dentro de iframes), las deduplica y las sube a `/admin/finance`, donde se convierten automáticamente a **USDT** y se clasifican según tus reglas.

También puedes exportar el estado de cuenta en CSV desde el banco y subirlo directo en el botón **Importar CSV** de `/admin/finance`.

## Sincronizador local de Binance (evita bloqueo geo de EE.UU. en Lightsail)

```powershell
$env:BINANCE_API_KEY = "<tu-api-key-solo-lectura>"
$env:BINANCE_API_SECRET = "<tu-api-secret>"
$env:BOT_API_KEY = "<tu-bot-api-key>"

python scripts/bank_sync/sync_binance.py --days 14
```

Lee P2P (BUY/SELL), Depósitos, Retiros, Binance Pay y tu saldo USDT (Spot + Funding) desde tu IP local y los sube a `/admin/finance`.
