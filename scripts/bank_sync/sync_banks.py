"""
Sincronizador local asistido (Playwright) para Banesco Online y BDVenlínea.

Por seguridad y respeto a los controles 2FA/CAPTCHA de los bancos:
- Corre en tu PC con un navegador VISIBLE (headless=False).
- Tú inicias sesión manualmente (usuario, clave, 2FA/clave dinámica).
- Una vez que entras a la pantalla de movimientos, el script lee la tabla completa
  (Pago Móvil, Transferencias, Punto de Venta/Tarjeta, Otros) + saldo disponible
  y los envía de forma idempotente a `POST /finance/ingest` en tu backend.

Extensible a nuevos bancos agregando un adaptador en `ADAPTERS`.

Uso:
    pip install playwright requests
    playwright install chromium
    python scripts/bank_sync/sync_banks.py --bank banesco
    python scripts/bank_sync/sync_banks.py --bank bdv
"""

import argparse
import hashlib
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional
from zoneinfo import ZoneInfo

import requests
from playwright.sync_api import Page, sync_playwright


CARACAS_TZ = ZoneInfo("America/Caracas")


def _load_local_env() -> None:
    env_path = Path(__file__).resolve().parent / ".env.local"
    if not env_path.exists():
        return
    for line in env_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip())


_load_local_env()

BANK_CONFIGS = {
    "banesco": {
        "provider": "BANESCO",
        "login_url": "https://www.banesconline.com/mantis/Website/Login.aspx",
        "instructions": "Inicia sesión en Banesco Online y navega a Consulta de Movimientos de tu cuenta.",
    },
    "bdv": {
        "provider": "BDV",
        "login_url": "https://bdvenlinea.banvenez.com/",
        "instructions": "Inicia sesión en BDVenlínea y navega a Posición Consolidada -> Movimientos de tu cuenta.",
    },
}


def parse_ve_amount(raw: str) -> Optional[float]:
    s = (raw or "").strip().replace("Bs.", "").replace("Bs", "").replace("VES", "").replace(" ", "")
    if not s or s in {"-", "--"}:
        return None
    sign = -1.0 if s.startswith("-") else 1.0
    s = s.lstrip("+-")
    if "," in s and "." in s:
        if s.rfind(",") > s.rfind("."):
            s = s.replace(".", "").replace(",", ".")
        else:
            s = s.replace(",", "")
    elif "," in s:
        s = s.replace(",", ".")
    try:
        return sign * float(s)
    except ValueError:
        return None


def parse_ve_date(raw: str) -> Optional[datetime]:
    s = (raw or "").strip()
    for fmt in ("%d/%m/%Y %H:%M:%S", "%d/%m/%Y %H:%M", "%d/%m/%Y", "%d-%m-%Y", "%Y-%m-%d"):
        try:
            return datetime.strptime(s, fmt).replace(tzinfo=CARACAS_TZ).astimezone(timezone.utc)
        except ValueError:
            continue
    return None


def detect_channel(desc: str) -> str:
    d = (desc or "").upper()
    if any(k in d for k in ("PAGO MOVIL", "PAGOMOVIL", "PAGO MÓVIL", "C2P", "P2P", "T-PAGO")):
        return "PAGO_MOVIL"
    if any(k in d for k in ("POS", "PUNTO DE VENTA", "TDD", "TDC", "TARJETA", "COMPRA ", "MAESTRO")):
        return "CARD_POS"
    if any(k in d for k in ("COMISION", "COMISIÓN", "MANTENIMIENTO", "IGTF")):
        return "FEE"
    if any(k in d for k in ("TRANSF", "TRANSFERENCIA", "ABONO", "CREDITO", "CRÉDITO", "DEBITO", "DÉBITO")):
        return "TRANSFER"
    return "OTHER"


def scrape_visible_tables(page: Page, provider: str) -> list[dict]:
    """
    Extrae filas de todas las tablas visibles (incluyendo iframes, común en Banesco Online)
    que parezcan contener una fecha + descripción + monto.
    """
    frames = [page.main_frame, *page.frames]
    items: list[dict] = []
    seen: set[str] = set()

    for frame in frames:
        try:
            tables = frame.eval_on_selector_all(
                "table",
                """(els) => els.map(t => Array.from(t.querySelectorAll('tr')).map(
                    tr => Array.from(tr.querySelectorAll('th,td')).map(td => (td.innerText || '').trim())
                ))""",
            )
        except Exception:
            continue

        for rows in tables:
            for cells in rows:
                if len(cells) < 3:
                    continue
                occurred_at = None
                date_idx = -1
                for i, c in enumerate(cells[:3]):
                    dt = parse_ve_date(c)
                    if dt is not None:
                        occurred_at = dt
                        date_idx = i
                        break
                if occurred_at is None:
                    continue

                # Buscar montos en las celdas restantes
                amounts: list[tuple[int, float]] = []
                for i, c in enumerate(cells):
                    if i == date_idx:
                        continue
                    if re.search(r"\d+[.,]\d{2}$", c.replace("Bs.", "").replace("Bs", "").strip()):
                        val = parse_ve_amount(c)
                        if val is not None and val != 0:
                            amounts.append((i, val))
                if not amounts:
                    continue

                # Heurística estándar: si hay columna de saldo al final, el penúltimo monto es el movimiento
                mov_idx, mov_val = amounts[0] if len(amounts) == 1 else amounts[-2]
                direction = "OUT" if mov_val < 0 else "IN"
                amount = abs(mov_val)

                # Descripción: la celda de texto más larga que no es fecha ni monto
                amount_indices = {idx for idx, _ in amounts}
                text_cells = [c for i, c in enumerate(cells) if i != date_idx and i not in amount_indices and c]
                desc = max(text_cells, key=len) if text_cells else ""
                ref_candidates = [c for c in text_cells if re.fullmatch(r"\d{4,20}", c)]
                ref = ref_candidates[0] if ref_candidates else None

                # Si la descripción indica débito/compra/pago enviado y el monto vino sin signo
                if direction == "IN" and any(
                    k in desc.upper() for k in ("DEBITO", "DÉBITO", "COMPRA", "POS", "CARGO", "RETIRO", "COMISION", "PAGO MOVIL ENVIADO", "ENVIO")
                ):
                    direction = "OUT"

                if ref:
                    ext_id = f"{provider.lower()}:{ref}:{direction}:{amount:.2f}"
                else:
                    h = hashlib.sha256(
                        f"{provider}|{occurred_at.strftime('%Y-%m-%d')}|{direction}|{amount:.2f}|{desc[:60]}".encode()
                    ).hexdigest()[:20]
                    ext_id = f"{provider.lower()}:h:{h}"

                if ext_id in seen:
                    continue
                seen.add(ext_id)
                items.append(
                    {
                        "external_id": ext_id,
                        "occurred_at": occurred_at.isoformat(),
                        "direction": direction,
                        "amount": amount,
                        "currency": "VES",
                        "channel": detect_channel(desc),
                        "description": desc,
                        "reference": ref,
                        "raw_payload": {"cells": cells},
                    }
                )
    return items


def push_to_backend(
    backend_url: str,
    bot_token: str,
    provider: str,
    items: list[dict],
    current_balance: Optional[float],
) -> dict:
    url = f"{backend_url.rstrip('/')}/finance/ingest"
    resp = requests.post(
        url,
        headers={"X-Bot-Token": bot_token, "Content-Type": "application/json"},
        json={
            "provider": provider,
            "source": "PLAYWRIGHT_LOCAL",
            "current_balance": current_balance,
            "items": items,
        },
        timeout=30,
    )
    resp.raise_for_status()
    return resp.json()


def main() -> None:
    parser = argparse.ArgumentParser(description="Sincronizador local asistido para Banesco / BDV")
    parser.add_argument("--bank", required=True, choices=list(BANK_CONFIGS.keys()))
    parser.add_argument(
        "--backend-url",
        default=os.environ.get("CRIOLLITOS_API_URL", "https://api.cambiosloscriollitos.com"),
    )
    parser.add_argument("--bot-token", default=os.environ.get("BOT_API_KEY", ""))
    parser.add_argument("--balance", type=float, default=None, help="Saldo actual opcional en Bs")
    args = parser.parse_args()

    if not args.bot_token:
        print("Error: configura BOT_API_KEY en tu entorno o pásalo con --bot-token", file=sys.stderr)
        sys.exit(1)

    cfg = BANK_CONFIGS[args.bank]
    profile_dir = Path.home() / ".criollitos-bank-sync" / args.bank
    profile_dir.mkdir(parents=True, exist_ok=True)

    with sync_playwright() as p:
        context = p.chromium.launch_persistent_context(
            user_data_dir=str(profile_dir),
            headless=False,
            viewport={"width": 1280, "height": 900},
        )
        page = context.pages[0] if context.pages else context.new_page()
        page.goto(cfg["login_url"], wait_until="domcontentloaded")

        print(f"\n[{cfg['provider']}] {cfg['instructions']}")
        input("Cuando veas la tabla de movimientos en pantalla, presiona ENTER aquí para sincronizar... ")

        items = scrape_visible_tables(page, cfg["provider"])
        print(f"[{cfg['provider']}] Detectados {len(items)} movimientos en pantalla.")

        if items:
            result = push_to_backend(
                args.backend_url, args.bot_token, cfg["provider"], items, args.balance
            )
            print(
                f"[{cfg['provider']}] Sincronizado: leídos={result['fetched_count']}, nuevos={result['inserted_count']}"
            )
        else:
            print(f"[{cfg['provider']}] No se detectaron filas de movimientos en la vista actual.")

        context.close()


if __name__ == "__main__":
    main()
