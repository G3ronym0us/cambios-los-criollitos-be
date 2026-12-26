"""
Cliente de solo lectura para Binance (P2P, Depósitos, Retiros, Binance Pay y Saldos).

Usa firma HMAC-SHA256 con `BINANCE_API_KEY` y `BINANCE_API_SECRET` (permiso `Enable Reading`
únicamente). Nunca ejecuta órdenes ni retiros.
"""

import hashlib
import hmac
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Optional
from urllib.parse import urlencode

import aiohttp

from app.core.config import settings


BINANCE_SAPI_BASE = "https://api.binance.com"


@dataclass
class BinanceMovementItem:
    external_id: str
    occurred_at: datetime
    direction: str          # IN | OUT
    amount: float
    currency: str
    channel: str            # BINANCE_P2P | BINANCE_DEPOSIT | BINANCE_WITHDRAW | BINANCE_PAY
    description: str
    counterparty: Optional[str] = None
    reference: Optional[str] = None
    raw_payload: Optional[dict] = None


class BinanceConfigError(RuntimeError):
    pass


class BinanceAccountClient:
    def __init__(
        self,
        api_key: Optional[str] = None,
        api_secret: Optional[str] = None,
        base_url: str = BINANCE_SAPI_BASE,
    ):
        self.api_key = (api_key or settings.BINANCE_API_KEY or "").strip()
        self.api_secret = (api_secret or settings.BINANCE_API_SECRET or "").strip()
        self.base_url = base_url.rstrip("/")
        if not self.api_key or not self.api_secret:
            raise BinanceConfigError(
                "BINANCE_API_KEY y BINANCE_API_SECRET no están configurados en el servidor."
            )

    def _sign(self, params: dict[str, Any]) -> str:
        clean = {k: v for k, v in params.items() if v is not None}
        clean["timestamp"] = int(time.time() * 1000)
        clean.setdefault("recvWindow", 10000)
        query = urlencode(clean)
        sig = hmac.new(
            self.api_secret.encode("utf-8"),
            query.encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()
        return f"{query}&signature={sig}"

    async def _signed_request(
        self,
        session: aiohttp.ClientSession,
        method: str,
        path: str,
        params: Optional[dict[str, Any]] = None,
    ) -> Any:
        qs = self._sign(params or {})
        url = f"{self.base_url}{path}?{qs}"
        headers = {"X-MBX-APIKEY": self.api_key}
        async with session.request(method, url, headers=headers, timeout=aiohttp.ClientTimeout(total=20)) as resp:
            data = await resp.json(content_type=None)
            if resp.status >= 400:
                msg = data.get("msg") if isinstance(data, dict) else str(data)
                raise RuntimeError(f"Binance API {path} HTTP {resp.status}: {msg}")
            return data

    async def fetch_p2p_orders(
        self, session: aiohttp.ClientSession, start_ms: int, end_ms: int
    ) -> list[BinanceMovementItem]:
        items: list[BinanceMovementItem] = []
        for trade_type in ("BUY", "SELL"):
            data = await self._signed_request(
                session,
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
                    BinanceMovementItem(
                        external_id=f"binance:p2p:{order_no}",
                        occurred_at=datetime.fromtimestamp(create_ms / 1000.0, tz=timezone.utc),
                        direction="IN" if trade_type == "BUY" else "OUT",
                        amount=amount,
                        currency=asset,
                        channel="BINANCE_P2P",
                        description=f"P2P {trade_type} {amount:.2f} {asset} ({total_price} {fiat})".strip(),
                        counterparty=row.get("counterPartNickName"),
                        reference=order_no,
                        raw_payload=row,
                    )
                )
        return items

    async def fetch_deposits(
        self, session: aiohttp.ClientSession, start_ms: int, end_ms: int
    ) -> list[BinanceMovementItem]:
        rows = await self._signed_request(
            session,
            "GET",
            "/sapi/v1/capital/deposit/hisrec",
            {"startTime": start_ms, "endTime": end_ms, "status": 1, "limit": 200},
        )
        items: list[BinanceMovementItem] = []
        for row in rows if isinstance(rows, list) else []:
            amount = float(row.get("amount") or 0)
            if amount <= 0:
                continue
            coin = str(row.get("coin") or "USDT").upper()
            tx_id = str(row.get("txId") or row.get("id") or "")
            insert_ms = int(row.get("insertTime") or int(time.time() * 1000))
            items.append(
                BinanceMovementItem(
                    external_id=f"binance:dep:{tx_id}",
                    occurred_at=datetime.fromtimestamp(insert_ms / 1000.0, tz=timezone.utc),
                    direction="IN",
                    amount=amount,
                    currency=coin,
                    channel="BINANCE_DEPOSIT",
                    description=f"Depósito {coin} ({row.get('network', '')})".strip(),
                    reference=tx_id,
                    raw_payload=row,
                )
            )
        return items

    async def fetch_withdrawals(
        self, session: aiohttp.ClientSession, start_ms: int, end_ms: int
    ) -> list[BinanceMovementItem]:
        rows = await self._signed_request(
            session,
            "GET",
            "/sapi/v1/capital/withdraw/history",
            {"startTime": start_ms, "endTime": end_ms, "status": 6, "limit": 200},
        )
        items: list[BinanceMovementItem] = []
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
                BinanceMovementItem(
                    external_id=f"binance:wd:{wid}",
                    occurred_at=occurred_at,
                    direction="OUT",
                    amount=amount,
                    currency=coin,
                    channel="BINANCE_WITHDRAW",
                    description=f"Retiro {coin} ({row.get('network', '')})".strip(),
                    counterparty=row.get("address"),
                    reference=str(row.get("txId") or wid),
                    raw_payload=row,
                )
            )
        return items

    async def fetch_pay_transactions(
        self, session: aiohttp.ClientSession, start_ms: int, end_ms: int
    ) -> list[BinanceMovementItem]:
        data = await self._signed_request(
            session,
            "GET",
            "/sapi/v1/pay/transactions",
            {"startTime": start_ms, "endTime": end_ms, "limit": 100},
        )
        items: list[BinanceMovementItem] = []
        for row in (data or {}).get("data", []) if isinstance(data, dict) else []:
            raw_amount = float(row.get("amount") or 0)
            if raw_amount == 0:
                continue
            direction = "IN" if raw_amount > 0 else "OUT"
            amount = abs(raw_amount)
            currency = str(row.get("currency") or "USDT").upper()
            order_id = str(row.get("orderId") or row.get("transactionId") or "")
            ts_ms = int(row.get("transactionTime") or int(time.time() * 1000))
            counterparty_info = row.get("payerInfo") if direction == "IN" else row.get("receiverInfo")
            counterparty = counterparty_info.get("name") if isinstance(counterparty_info, dict) else None
            items.append(
                BinanceMovementItem(
                    external_id=f"binance:pay:{order_id}",
                    occurred_at=datetime.fromtimestamp(ts_ms / 1000.0, tz=timezone.utc),
                    direction=direction,
                    amount=amount,
                    currency=currency,
                    channel="BINANCE_PAY",
                    description=f"Binance Pay {row.get('orderType', '')} {row.get('note', '') or ''}".strip(),
                    counterparty=counterparty,
                    reference=order_id,
                    raw_payload=row,
                )
            )
        return items

    async def fetch_usdt_balance(self, session: aiohttp.ClientSession) -> Optional[float]:
        """Suma balance disponible de USDT en Spot + Funding."""
        total = 0.0
        found_any = False
        try:
            spot = await self._signed_request(session, "GET", "/api/v3/account", {})
            for b in (spot or {}).get("balances", []):
                if str(b.get("asset", "")).upper() == "USDT":
                    total += float(b.get("free") or 0) + float(b.get("locked") or 0)
                    found_any = True
        except Exception:
            pass
        try:
            funding = await self._signed_request(session, "POST", "/sapi/v1/asset/get-funding-asset", {"asset": "USDT"})
            for b in funding if isinstance(funding, list) else []:
                if str(b.get("asset", "")).upper() == "USDT":
                    total += float(b.get("free") or 0) + float(b.get("locked") or 0) + float(b.get("freeze") or 0)
                    found_any = True
        except Exception:
            pass
        try:
            p2p_funds = await self._signed_request(session, "POST", "/sapi/v1/asset/get-p2p-asset", {"asset": "USDT"})
            for b in p2p_funds if isinstance(p2p_funds, list) else []:
                if str(b.get("asset", "")).upper() == "USDT":
                    total += float(b.get("free") or 0) + float(b.get("locked") or 0) + float(b.get("freeze") or 0)
                    found_any = True
        except Exception:
            pass
        return round(total, 4) if found_any else None

    async def fetch_all(self, days: int = 14) -> tuple[list[BinanceMovementItem], Optional[float]]:
        now = datetime.now(timezone.utc)
        end_ms = int(now.timestamp() * 1000)
        start_ms = int((now - timedelta(days=days)).timestamp() * 1000)

        async with aiohttp.ClientSession() as session:
            movements: list[BinanceMovementItem] = []
            for fetcher in (
                self.fetch_p2p_orders,
                self.fetch_deposits,
                self.fetch_withdrawals,
                self.fetch_pay_transactions,
            ):
                movements.extend(await fetcher(session, start_ms, end_ms))
            balance = await self.fetch_usdt_balance(session)
        return movements, balance
