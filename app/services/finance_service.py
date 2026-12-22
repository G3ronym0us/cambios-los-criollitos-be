"""
Servicio principal de Finanzas Personales:
- Conversión automática de cualquier moneda a USDT usando ExchangeRate
- Clasificación automática (reglas editables + heurísticas + cruce con pagos del bot)
- Ingesta idempotente desde Binance API, script local Banesco/BDV o CSV
- Resumen semanal en USDT (lunes a domingo, Caracas) incluyendo ganancias por cambios
"""

from datetime import date, datetime, time, timedelta, timezone
from typing import Optional
from zoneinfo import ZoneInfo

from sqlalchemy.orm import Session

from app.models.finance import (
    FinanceAccount,
    FinanceClassificationRule,
    FinanceMovement,
)
from app.repositories.finance_repository import FinanceRepository
from app.services.bank_statement_parsers import ParsedBankMovement, parse_bank_statement
from app.services.binance_account_service import BinanceAccountClient, BinanceMovementItem


CARACAS_TZ = ZoneInfo("America/Caracas")
DAY_LABELS_ES = ["Lun", "Mar", "Mié", "Jue", "Vie", "Sáb", "Dom"]


def week_bounds_caracas(week_start: Optional[date] = None) -> tuple[date, date, datetime, datetime]:
    """Devuelve (lunes, domingo, start_utc, end_utc) en hora de Caracas."""
    if week_start is None:
        today_ve = datetime.now(CARACAS_TZ).date()
        monday = today_ve - timedelta(days=today_ve.weekday())
    else:
        monday = week_start - timedelta(days=week_start.weekday())
    sunday = monday + timedelta(days=6)
    start_utc = datetime.combine(monday, time.min, tzinfo=CARACAS_TZ).astimezone(timezone.utc)
    end_utc = datetime.combine(sunday, time.max, tzinfo=CARACAS_TZ).astimezone(timezone.utc)
    return monday, sunday, start_utc, end_utc


class FinanceService:
    def __init__(self, db: Session):
        self.db = db
        self.repo = FinanceRepository(db)

    def convert_to_usdt(self, amount: float, currency: str) -> tuple[float, Optional[float]]:
        cur = (currency or "USDT").upper().strip()
        if cur in {"USDT", "USD", "USDC", "BUSD"}:
            return (round(float(amount), 4), 1.0)
        rate_info = self.repo.get_latest_usdt_rate(cur)
        if rate_info is None:
            return (0.0, None)
        rate, inverse = rate_info
        usdt = (amount / rate) if inverse else (amount * rate)
        return (round(float(usdt), 4), rate)

    def classify_movement(
        self,
        *,
        provider: str,
        channel: str,
        direction: str,
        description: str,
        counterparty: Optional[str],
        rules: list[FinanceClassificationRule],
    ) -> tuple[str, Optional[str]]:
        prov = (provider or "").upper()
        chan = (channel or "OTHER").upper()
        dir_ = (direction or "OUT").upper()
        haystack = f"{description or ''} {counterparty or ''}".lower()

        # 1. Reglas personalizadas del usuario (orden por prioridad)
        for r in rules:
            if r.provider and r.provider.upper() != prov:
                continue
            if r.channel and r.channel.upper() != chan:
                continue
            if r.direction and r.direction.upper() != dir_:
                continue
            if r.keyword and r.keyword.lower() not in haystack:
                continue
            return (r.classification, r.category)

        # 2. Heurísticas seguras por defecto
        if chan == "CARD_POS" and dir_ == "OUT":
            return ("EXPENSE_PERSONAL", "Tarjeta / Punto de venta")
        if chan == "FEE" and dir_ == "OUT":
            return ("EXPENSE_PERSONAL", "Comisiones bancarias")
        if chan == "BINANCE_P2P":
            return ("BUSINESS_FLOW", "Binance P2P")
        return ("UNCLASSIFIED", None)

    def ingest_items(
        self,
        *,
        account: FinanceAccount,
        items: list[dict],
        source: str,
        reported_balance: Optional[float] = None,
    ) -> tuple[int, int]:
        """Inserta movimientos idempotentes (deduplicados por external_id) y actualiza saldo."""
        rules = self.repo.list_rules(active_only=True)
        fetched = len(items)
        inserted = 0

        for item in items:
            ext_id = str(item["external_id"]).strip()
            if not ext_id:
                continue
            existing = self.repo.get_movement_by_external_id(account.id, ext_id)
            if existing is not None:
                continue

            amount = abs(float(item["amount"]))
            currency = str(item.get("currency") or account.currency).upper()
            direction = str(item["direction"]).upper()
            channel = str(item.get("channel") or "OTHER").upper()
            description = item.get("description") or ""
            counterparty = item.get("counterparty")
            occurred_at = item["occurred_at"]
            if isinstance(occurred_at, str):
                occurred_at = datetime.fromisoformat(occurred_at.replace("Z", "+00:00"))
            if occurred_at.tzinfo is None:
                occurred_at = occurred_at.replace(tzinfo=timezone.utc)

            amount_usdt, rate_used = self.convert_to_usdt(amount, currency)
            classification = item.get("classification")
            category = item.get("category")
            if not classification:
                classification, category = self.classify_movement(
                    provider=account.provider,
                    channel=channel,
                    direction=direction,
                    description=description,
                    counterparty=counterparty,
                    rules=rules,
                )

            mov = FinanceMovement(
                account_id=account.id,
                external_id=ext_id,
                occurred_at=occurred_at,
                direction=direction,
                amount=amount,
                currency=currency,
                amount_usdt=amount_usdt,
                usdt_rate_used=rate_used,
                channel=channel,
                classification=classification,
                category=category,
                description=description,
                counterparty=counterparty,
                reference=item.get("reference"),
                is_manual=bool(item.get("is_manual", False)),
                classification_locked=bool(item.get("classification_locked", False)),
                raw_payload=item.get("raw_payload"),
            )
            self.repo.create_movement(mov)
            inserted += 1

        now = datetime.now(timezone.utc)
        bal_usdt = None
        if reported_balance is not None:
            bal_usdt, _ = self.convert_to_usdt(reported_balance, account.currency)
        self.repo.update_account(
            account,
            current_balance=reported_balance if reported_balance is not None else account.current_balance,
            current_balance_usdt=bal_usdt if bal_usdt is not None else account.current_balance_usdt,
            last_synced_at=now,
        )
        self.repo.record_sync_run(
            account_id=account.id,
            provider=account.provider,
            source=source,
            status="SUCCESS",
            fetched_count=fetched,
            inserted_count=inserted,
        )
        if inserted > 0:
            self.reconcile_binance_and_banks()
        return fetched, inserted

    def reconcile_binance_and_banks(self, days: int = 30) -> dict:
        """
        Cruza movimientos de Binance P2P (en VES) con movimientos bancarios (Banesco, BDV, etc.):
        - Binance P2P SELL (OUT) <-> Banco IN por el mismo monto en VES (±0.5% o ±1 Bs) en ±1 día
        - Binance P2P BUY (IN)   <-> Banco OUT por el mismo monto en VES (±0.5% o ±1 Bs) en ±1 día

        Marca ambos lados como `TRANSFER_INTERNAL` (salvo que el usuario los haya bloqueado
        manualmente) y guarda el vínculo cruzado en `matched_operation_uuid`.
        """
        since = datetime.now(timezone.utc) - timedelta(days=days)
        all_movs = self.repo.list_movements_in_range(since, datetime.now(timezone.utc) + timedelta(days=1))

        p2p_movs: list[tuple[FinanceMovement, float, date]] = []
        bank_movs: list[tuple[FinanceMovement, date]] = []

        for m in all_movs:
            acc = m.account
            if not acc:
                continue
            ts = m.occurred_at if m.occurred_at.tzinfo else m.occurred_at.replace(tzinfo=timezone.utc)
            day_ve = ts.astimezone(CARACAS_TZ).date()
            if acc.provider == "BINANCE" and m.channel == "BINANCE_P2P":
                raw = m.raw_payload or {}
                fiat = str(raw.get("fiat") or "").upper()
                if fiat != "VES":
                    continue
                try:
                    fiat_amt = float(raw.get("totalPrice") or 0)
                except (TypeError, ValueError):
                    continue
                if fiat_amt > 0:
                    p2p_movs.append((m, fiat_amt, day_ve))
            elif acc.account_type == "BANK" and m.currency == "VES" and m.channel != "FEE":
                bank_movs.append((m, day_ve))

        used_bank_ids: set[int] = set()
        used_p2p_ids: set[int] = set()
        # Respetar cruces ya existentes
        for m, _, _ in p2p_movs:
            if m.matched_operation_uuid:
                used_p2p_ids.add(m.id)
        for m, _ in bank_movs:
            if m.matched_operation_uuid:
                used_bank_ids.add(m.id)

        # Construir candidatos (menor diferencia de fecha, luego menor diferencia de monto)
        candidates: list[tuple[int, float, FinanceMovement, float, FinanceMovement]] = []
        for pm, fiat_amt, p_day in p2p_movs:
            if pm.id in used_p2p_ids:
                continue
            expected_bank_dir = "IN" if pm.direction == "OUT" else "OUT"
            tol = max(1.0, fiat_amt * 0.005)
            for bm, b_day in bank_movs:
                if bm.id in used_bank_ids:
                    continue
                if bm.direction != expected_bank_dir:
                    continue
                # Hasta 3 días de diferencia: Banesco contabiliza fin de semana / después de 10pm el siguiente día hábil
                day_diff = abs((p_day - b_day).days)
                if day_diff > 3:
                    continue
                amt_diff = abs(bm.amount - fiat_amt)
                if amt_diff <= tol:
                    candidates.append((day_diff, amt_diff, pm, fiat_amt, bm))

        candidates.sort(key=lambda x: (x[0], x[1]))
        matched_pairs: list[dict] = []
        total_usdt = 0.0

        for _dd, _ad, pm, fiat_amt, bm in candidates:
            if pm.id in used_p2p_ids or bm.id in used_bank_ids:
                continue
            used_p2p_ids.add(pm.id)
            used_bank_ids.add(bm.id)
            bank_provider = bm.account.provider if bm.account else "BANCO"
            cat = f"Cruce Binance ↔ {bank_provider}"

            pm.matched_operation_uuid = bm.uuid
            if not pm.classification_locked:
                pm.classification = "TRANSFER_INTERNAL"
                pm.category = cat

            bm.matched_operation_uuid = pm.uuid
            if not bm.classification_locked:
                bm.classification = "TRANSFER_INTERNAL"
                bm.category = cat

            total_usdt += float(pm.amount_usdt or 0.0)
            matched_pairs.append(
                {
                    "binance_uuid": pm.uuid,
                    "bank_uuid": bm.uuid,
                    "bank_provider": bank_provider,
                    "binance_direction": pm.direction,
                    "bank_direction": bm.direction,
                    "amount_usdt": round(float(pm.amount_usdt or 0.0), 2),
                    "amount_ves": round(float(bm.amount), 2),
                    "binance_ref": pm.reference,
                    "bank_ref": bm.reference,
                    "occurred_at": pm.occurred_at.isoformat(),
                }
            )

        if matched_pairs:
            self.db.commit()

        return {
            "matched_count": len(matched_pairs),
            "matched_usdt_total": round(total_usdt, 2),
            "pairs": matched_pairs,
        }

    def import_bank_csv(self, account: FinanceAccount, csv_content: str) -> tuple[int, int]:
        parsed: list[ParsedBankMovement] = parse_bank_statement(
            account.provider, csv_content, currency=account.currency
        )
        items = [
            {
                "external_id": p.external_id,
                "occurred_at": p.occurred_at,
                "direction": p.direction,
                "amount": p.amount,
                "currency": p.currency,
                "channel": p.channel,
                "description": p.description,
                "reference": p.reference,
                "counterparty": p.counterparty,
                "raw_payload": p.raw_payload,
            }
            for p in parsed
        ]
        return self.ingest_items(account=account, items=items, source="CSV_IMPORT")

    async def sync_binance(self, days: int = 14) -> tuple[int, int, Optional[float]]:
        account = self.repo.get_account_by_provider("BINANCE")
        if account is None:
            account = self.repo.create_account(
                provider="BINANCE",
                account_type="CRYPTO",
                label="Binance (USDT)",
                currency="USDT",
            )
        try:
            client = BinanceAccountClient()
            raw_items, usdt_balance = await client.fetch_all(days=days)
            items = [
                {
                    "external_id": m.external_id,
                    "occurred_at": m.occurred_at,
                    "direction": m.direction,
                    "amount": m.amount,
                    "currency": m.currency,
                    "channel": m.channel,
                    "description": m.description,
                    "counterparty": m.counterparty,
                    "reference": m.reference,
                    "raw_payload": m.raw_payload,
                }
                for m in raw_items
            ]
            fetched, inserted = self.ingest_items(
                account=account,
                items=items,
                source="BINANCE_API",
                reported_balance=usdt_balance,
            )
            return fetched, inserted, usdt_balance
        except Exception as exc:
            self.repo.record_sync_run(
                account_id=account.id,
                provider="BINANCE",
                source="BINANCE_API",
                status="ERROR",
                error_message=str(exc),
            )
            raise

    def get_weekly_summary(self, *, user_id: int, week_start: Optional[date] = None) -> dict:
        monday, sunday, start_utc, end_utc = week_bounds_caracas(week_start)
        movements = self.repo.list_movements_in_range(start_utc, end_utc)
        exchange_profits = self.repo.get_user_exchange_profits_usdt(user_id, start_utc, end_utc)

        # Daily buckets Mon..Sun
        daily: list[dict] = []
        for offset in range(7):
            d = monday + timedelta(days=offset)
            daily.append(
                {
                    "date": d.isoformat(),
                    "label": DAY_LABELS_ES[offset],
                    "income_usdt": 0.0,
                    "expenses_usdt": 0.0,
                    "net_usdt": 0.0,
                }
            )
        daily_by_date = {row["date"]: row for row in daily}

        exchange_profits_usdt = 0.0
        for ts, profit_usdt in exchange_profits:
            exchange_profits_usdt += profit_usdt
            ts_aware = ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc)
            day_key = ts_aware.astimezone(CARACAS_TZ).date().isoformat()
            if day_key in daily_by_date:
                daily_by_date[day_key]["income_usdt"] += profit_usdt

        other_income_usdt = 0.0
        expenses_usdt = 0.0
        business_in_usdt = 0.0
        business_out_usdt = 0.0
        unclassified_count = 0
        expenses_by_category: dict[str, float] = {}

        for m in movements:
            ts_aware = m.occurred_at if m.occurred_at.tzinfo else m.occurred_at.replace(tzinfo=timezone.utc)
            day_key = ts_aware.astimezone(CARACAS_TZ).date().isoformat()
            usdt = float(m.amount_usdt or 0.0)

            if m.classification == "EXPENSE_PERSONAL" and m.direction == "OUT":
                expenses_usdt += usdt
                cat = m.category or "Sin categoría"
                expenses_by_category[cat] = expenses_by_category.get(cat, 0.0) + usdt
                if day_key in daily_by_date:
                    daily_by_date[day_key]["expenses_usdt"] += usdt
            elif m.classification in {"INCOME_OTHER", "INCOME_EXCHANGE"} and m.direction == "IN":
                if m.classification == "INCOME_EXCHANGE":
                    exchange_profits_usdt += usdt
                else:
                    other_income_usdt += usdt
                if day_key in daily_by_date:
                    daily_by_date[day_key]["income_usdt"] += usdt
            elif m.classification == "BUSINESS_FLOW":
                if m.direction == "IN":
                    business_in_usdt += usdt
                else:
                    business_out_usdt += usdt
            elif m.classification == "UNCLASSIFIED":
                unclassified_count += 1

        for row in daily:
            row["income_usdt"] = round(row["income_usdt"], 2)
            row["expenses_usdt"] = round(row["expenses_usdt"], 2)
            row["net_usdt"] = round(row["income_usdt"] - row["expenses_usdt"], 2)

        total_income = round(exchange_profits_usdt + other_income_usdt, 2)
        total_expenses = round(expenses_usdt, 2)
        net_usdt = round(total_income - total_expenses, 2)

        if total_expenses > total_income:
            health_status = "OVERSPENDING"
        elif total_income > 0 and (total_expenses / total_income) >= 0.8:
            health_status = "WARNING"
        else:
            health_status = "HEALTHY"

        burn_ratio = round(total_expenses / total_income, 4) if total_income > 0 else (1.0 if total_expenses > 0 else 0.0)

        categories = sorted(
            [{"category": k, "amount_usdt": round(v, 2)} for k, v in expenses_by_category.items()],
            key=lambda x: x["amount_usdt"],
            reverse=True,
        )

        accounts = self.repo.list_accounts(active_only=True)
        return {
            "week_start": monday.isoformat(),
            "week_end": sunday.isoformat(),
            "currency": "USDT",
            "exchange_profits_usdt": round(exchange_profits_usdt, 2),
            "other_income_usdt": round(other_income_usdt, 2),
            "total_income_usdt": total_income,
            "total_expenses_usdt": total_expenses,
            "net_usdt": net_usdt,
            "burn_ratio": burn_ratio,
            "health_status": health_status,
            "business_flow_in_usdt": round(business_in_usdt, 2),
            "business_flow_out_usdt": round(business_out_usdt, 2),
            "unclassified_count": unclassified_count,
            "daily": daily,
            "expenses_by_category": categories,
            "accounts": accounts,
        }
