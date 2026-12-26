"""
Sincronizador local de Binance (solo lectura) para correr desde tu PC fuera de EE.UU.

Binance bloquea peticiones desde IPs de EE.UU. (HTTP 451, como AWS us-east-1 / Lightsail).
Este script corre desde tu computadora local, consulta tus movimientos de solo lectura
(P2P, Depósitos, Retiros, Binance Pay y saldo USDT en Spot + Funding) y los sube de forma
idempotente a `POST /finance/ingest` en tu backend.

Uso:
    $env:BINANCE_API_KEY = "<tu-api-key-solo-lectura>"
    $env:BINANCE_API_SECRET = "<tu-api-secret>"
    $env:BOT_API_KEY = "<tu-bot-api-key>"
    python scripts/bank_sync/sync_binance.py --days 14
"""

import argparse
import hashlib
import hmac
import json
import os
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

BINANCE_BASE = "https://api.binance.com"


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


class LocalBinanceClient:
    def __init__(self, api_key: str, api_secret: str):
        self.api_key = api_key.strip()
        self.api_secret = api_secret.strip()
        self.time_offset_ms = self._sync_server_time_offset()

    def _sync_server_time_offset(self) -> int:
        try:
            req = Request(f"{BINANCE_BASE}/api/v3/time", headers={"User-Agent": "CriollitosSync/1.0"})
            with urlopen(req, timeout=10) as resp:
                server_ms = int(json.loads(resp.read().decode("utf-8"))["serverTime"])
            return server_ms - int(time.time() * 1000)
        except Exception:
            return 0

    def _signed_request(self, method: str, path: str, params: Optional[dict[str, Any]] = None) -> Any:
        clean = {k: v for k, v in (params or {}).items() if v is not None}
        clean["timestamp"] = int(time.time() * 1000) + self.time_offset_ms
        clean.setdefault("recvWindow", 15000)
        query = urlencode(clean)
        sig = hmac.new(
            self.api_secret.encode("utf-8"),
            query.encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()
        url = f"{BINANCE_BASE}{path}?{query}&signature={sig}"
        req = Request(url, method=method, headers={"X-MBX-APIKEY": self.api_key, "User-Agent": "CriollitosSync/1.0"})
        try:
            with urlopen(req, timeout=20) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace")
            try:
                msg = json.loads(body).get("msg", body)
            except Exception:
                msg = body
            raise RuntimeError(f"Binance {path} HTTP {exc.code}: {msg}") from exc

    def fetch_p2p(self, start_ms: int, end_ms: int) -> list[dict]:
        items: list[dict] = []
        for trade_type in ("BUY", "SELL"):
            data = self._signed_request(
                "GET",
                "/sapi/v1/c2c/orderMatch/listUserOrderHistory",
                {
                    "tradeType": trade_type,
                    "startTimestamp": start_ms,
                    "endTimestamp": end_ms,
                    "rows": 100,
                    "page": 1,
                },
            )
            for row in (data or {}).get("data", []) if isinstance(data, dict) else []:
                if str(row.get("orderStatus", "")).upper() != "COMPLETED":
                    continue
                amount = float(row.get("amount") or 0)
                if amount <= 0:
                    continue
                asset = str(row.get("asset") or "USDT").upper()
                fiat = str(row.get("fiat") or "")
                total_price = row.get("totalPrice") or ""
                order_no = str(row.get("orderNumber") or "")
                create_ms = int(row.get("createTime") or int(time.time() * 1000))
                items.append(
                    {
                        "external_id": f"binance:p2p:{order_no}",
                        "occurred_at": datetime.fromtimestamp(create_ms / 1000.0, tz=timezone.utc).isoformat(),
                        "direction": "IN" if trade_type == "BUY" else "OUT",
                        "amount": amount,
                        "currency": asset,
                        "channel": "BINANCE_P2P",
                        "description": f"P2P {trade_type} {amount:.2f} {asset} ({total_price} {fiat})".strip(),
                        "counterparty": row.get("counterPartNickName"),
                        "reference": order_no,
                        "raw_payload": row,
                    }
                )
        return items

    def fetch_deposits(self, start_ms: int, end_ms: int) -> list[dict]:
        rows = self._signed_request(
            "GET",
            "/sapi/v1/capital/deposit/hisrec",
            {"startTime": start_ms, "endTime": end_ms, "status": 1, "limit": 200},
        )
        items: list[dict] = []
        for row in rows if isinstance(rows, list) else []:
            amount = float(row.get("amount") or 0)
            if amount <= 0:
                continue
            coin = str(row.get("coin") or "USDT").upper()
            tx_id = str(row.get("txId") or row.get("id") or "")
            insert_ms = int(row.get("insertTime") or int(time.time() * 1000))
            items.append(
                {
                    "external_id": f"binance:dep:{tx_id}",
                    "occurred_at": datetime.fromtimestamp(insert_ms / 1000.0, tz=timezone.utc).isoformat(),
                    "direction": "IN",
                    "amount": amount,
                    "currency": coin,
                    "channel": "BINANCE_DEPOSIT",
                    "description": f"Depósito {coin} ({row.get('network', '')})".strip(),
                    "reference": tx_id,
                    "raw_payload": row,
                }
            )
        return items

    def fetch_withdrawals(self, start_ms: int, end_ms: int) -> list[dict]:
        rows = self._signed_request(
            "GET",
            "/sapi/v1/capital/withdraw/history",
            {"startTime": start_ms, "endTime": end_ms, "status": 6, "limit": 200},
        )
        items: list[dict] = []
        for row in rows if isinstance(rows, list) else []:
            amount = float(row.get("amount") or 0)
            if amount <= 0:
                continue
            coin = str(row.get("coin") or "USDT").upper()
            wid = str(row.get("id") or row.get("txId") or "")
            apply_time = row.get("applyTime")
            occurred_at = datetime.now(timezone.utc)
            if isinstance(apply_time, str):
                try:
                    occurred_at = datetime.strptime(apply_time, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
                except ValueError:
                    pass
            items.append(
                {
                    "external_id": f"binance:wd:{wid}",
                    "occurred_at": occurred_at.isoformat(),
                    "direction": "OUT",
                    "amount": amount,
                    "currency": coin,
                    "channel": "BINANCE_WITHDRAW",
                    "description": f"Retiro {coin} ({row.get('network', '')})".strip(),
                    "counterparty": row.get("address"),
                    "reference": str(row.get("txId") or wid),
                    "raw_payload": row,
                }
            )
        return items

    def fetch_pay(self, start_ms: int, end_ms: int) -> list[dict]:
        data = self._signed_request(
            "GET",
            "/sapi/v1/pay/transactions",
            {"startTime": start_ms, "endTime": end_ms, "limit": 100},
        )
        items: list[dict] = []
        for row in (data or {}).get("data", []) if isinstance(data, dict) else []:
            raw_amount = float(row.get("amount") or 0)
            if raw_amount == 0:
                continue
            direction = "IN" if raw_amount > 0 else "OUT"
            amount = abs(raw_amount)
            currency = str(row.get("currency") or "USDT").upper()
            order_id = str(row.get("orderId") or row.get("transactionId") or "")
            ts_ms = int(row.get("transactionTime") or int(time.time() * 1000))
            cp_info = row.get("payerInfo") if direction == "IN" else row.get("receiverInfo")
            counterparty = cp_info.get("name") if isinstance(cp_info, dict) else None
            items.append(
                {
                    "external_id": f"binance:pay:{order_id}",
                    "occurred_at": datetime.fromtimestamp(ts_ms / 1000.0, tz=timezone.utc).isoformat(),
                    "direction": direction,
                    "amount": amount,
                    "currency": currency,
                    "channel": "BINANCE_PAY",
                    "description": f"Binance Pay {row.get('orderType', '')} {row.get('note', '') or ''}".strip(),
                    "counterparty": counterparty,
                    "reference": order_id,
                    "raw_payload": row,
                }
            )
        return items

    def fetch_usdt_balance(self) -> Optional[float]:
        total = 0.0
        found = False
        try:
            spot = self._signed_request("GET", "/api/v3/account", {})
            for b in (spot or {}).get("balances", []):
                if str(b.get("asset", "")).upper() == "USDT":
                    total += float(b.get("free") or 0) + float(b.get("locked") or 0)
                    found = True
        except Exception as exc:
            print(f"[Binance] Aviso saldo Spot: {exc}")
        try:
            funding = self._signed_request("POST", "/sapi/v1/asset/get-funding-asset", {"asset": "USDT"})
            for b in funding if isinstance(funding, list) else []:
                if str(b.get("asset", "")).upper() == "USDT":
                    total += float(b.get("free") or 0) + float(b.get("locked") or 0) + float(b.get("freeze") or 0)
                    found = True
        except Exception as exc:
            print(f"[Binance] Aviso saldo Funding: {exc}")
        try:
            p2p_funds = self._signed_request("POST", "/sapi/v1/asset/get-p2p-asset", {"asset": "USDT"})
            for b in p2p_funds if isinstance(p2p_funds, list) else []:
                if str(b.get("asset", "")).upper() == "USDT":
                    total += float(b.get("free") or 0) + float(b.get("locked") or 0) + float(b.get("freeze") or 0)
                    found = True
        except Exception as exc:
            print(f"[Binance] Aviso saldo Fondos P2P: {exc}")
        return round(total, 4) if found else None


def main() -> None:
    parser = argparse.ArgumentParser(description="Sincronizador local de Binance (solo lectura)")
    parser.add_argument("--days", type=int, default=14, help="Días hacia atrás a sincronizar (default: 14)")
    parser.add_argument(
        "--backend-url",
        default=os.environ.get("CRIOLLITOS_API_URL", "https://api.cambiosloscriollitos.com"),
    )
    parser.add_argument("--bot-token", default=os.environ.get("BOT_API_KEY", ""))
    parser.add_argument("--api-key", default=os.environ.get("BINANCE_API_KEY", ""))
    parser.add_argument("--api-secret", default=os.environ.get("BINANCE_API_SECRET", ""))
    args = parser.parse_args()

    if not args.api_key or not args.api_secret:
        print("Error: define BINANCE_API_KEY y BINANCE_API_SECRET", file=sys.stderr)
        sys.exit(1)
    if not args.bot_token:
        print("Error: define BOT_API_KEY o pásalo con --bot-token", file=sys.stderr)
        sys.exit(1)

    now = datetime.now(timezone.utc)
    end_ms = int(now.timestamp() * 1000)
    start_ms = int((now - timedelta(days=args.days)).timestamp() * 1000)

    client = LocalBinanceClient(args.api_key, args.api_secret)
    items: list[dict] = []
    for label, fn in (
        ("P2P", client.fetch_p2p),
        ("Depósitos", client.fetch_deposits),
        ("Retiros", client.fetch_withdrawals),
        ("Binance Pay", client.fetch_pay),
    ):
        try:
            batch = fn(start_ms, end_ms)
            print(f"[Binance] {label}: {len(batch)} movimientos")
            items.extend(batch)
        except Exception as exc:
            print(f"[Binance] Error en {label}: {exc}", file=sys.stderr)

    balance = client.fetch_usdt_balance()
    if balance is not None:
        print(f"[Binance] Saldo USDT actual (Spot + Funding): {balance:.2f} USDT")

    url = f"{args.backend_url.rstrip('/')}/finance/ingest"
    body = json.dumps(
        {
            "provider": "BINANCE",
            "source": "BINANCE_LOCAL",
            "current_balance": balance,
            "items": items,
        }
    ).encode("utf-8")
    req = Request(
        url,
        data=body,
        method="POST",
        headers={
            "X-Bot-Token": args.bot_token,
            "Content-Type": "application/json",
            "User-Agent": "CriollitosSync/1.0",
        },
    )
    with urlopen(req, timeout=30) as resp:
        res = json.loads(resp.read().decode("utf-8"))
    print(
        f"[Binance] Subido al backend: leídos={res['fetched_count']}, nuevos={res['inserted_count']}"
    )


if __name__ == "__main__":
    main()
