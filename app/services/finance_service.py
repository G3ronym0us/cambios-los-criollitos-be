"""
Servicio principal de Finanzas Personales:
- Conversión automática de cualquier moneda a USDT usando ExchangeRate
- Clasificación automática (reglas editables + heurísticas + cruce con pagos del bot)
- Ingesta idempotente desde Binance API, script local Banesco/BDV o CSV
- Resumen semanal en USDT (lunes a domingo, Caracas) incluyendo ganancias por cambios
"""

import uuid as _uuid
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
        if cur == "USD_BCV":
            bcv = self.repo.get_latest_bcv_usd_rate()
            if not bcv:
                return (0.0, None)
            ves_amount = float(amount) * bcv
            usdt, _ves_rate = self.convert_to_usdt(ves_amount, "VES")
            return (round(float(usdt), 4), bcv)
        rate_info = self.repo.get_latest_usdt_rate(cur)
        if rate_info is None:
            return (0.0, None)
        rate, inverse = rate_info
        usdt = (amount / rate) if inverse else (amount * rate)
        return (round(float(usdt), 4), rate)

    @staticmethod
    def infer_account_pocket(account: FinanceAccount) -> str:
        atype = (account.account_type or "").upper()
        cur = (account.currency or "").upper()
        if atype == "CASH":
            return "CASH"
        if cur == "VES":
            return "BS"
        if cur in {"USDT", "USDC", "BUSD"} or atype == "CRYPTO":
            return "USDT"
        return "USD_DIG"

    @staticmethod
    def infer_obligation_pocket(currency: str) -> str:
        cur = (currency or "USDT").upper()
        if cur == "USD":
            return "CASH"
        if cur == "USD_BCV":
            return "USD_BCV"
        if cur == "VES":
            return "BS"
        if cur == "COP":
            return "COP"
        return "USDT"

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

    # ---------- Balance Sheet, Obligations & Quick Daily Entry ----------

    def serialize_obligation(self, ob) -> dict:
        cur = (ob.currency or "USDT").upper()
        amt = float(ob.amount or 0.0)
        amt_usdt, rate_used = self.convert_to_usdt(amt, cur)
        ves_equiv: Optional[float] = None
        if cur == "USD_BCV" and rate_used:
            ves_equiv = round(amt * rate_used, 2)
        recent_adj = [
            {
                "uuid": a.uuid,
                "delta": float(a.delta),
                "previous_amount": float(a.previous_amount),
                "new_amount": float(a.new_amount),
                "note": a.note,
                "created_at": a.created_at,
            }
            for a in (ob.adjustments or [])[:5]
        ]
        return {
            "uuid": ob.uuid,
            "side": ob.side,
            "person_name": ob.person_name,
            "currency": cur,
            "amount": round(amt, 4),
            "amount_usdt": round(amt_usdt, 2),
            "rate_used": rate_used,
            "ves_equivalent": ves_equiv,
            "pocket": ob.pocket,
            "notes": ob.notes,
            "is_active": bool(ob.is_active),
            "updated_at": ob.updated_at,
            "recent_adjustments": recent_adj,
        }

    def get_balance_sheet(self) -> dict:
        ves_info = self.repo.get_latest_usdt_rate("VES")
        cop_info = self.repo.get_latest_usdt_rate("COP")
        bcv_usd = self.repo.get_latest_bcv_usd_rate()

        auto_providers = {"BANESCO", "BDV", "BINANCE"}
        raw_accounts = self.repo.list_accounts(active_only=True)
        accounts_out: list[dict] = []

        pocket_avail: dict[str, float] = {"CASH": 0.0, "USDT": 0.0, "BS": 0.0, "USD_DIG": 0.0}
        liquid_usdt = 0.0

        for acc in raw_accounts:
            bal = float(acc.current_balance or 0.0)
            bal_usdt, _ = self.convert_to_usdt(bal, acc.currency)
            pocket = self.infer_account_pocket(acc)
            origin = "AUTO" if (acc.provider or "").upper() in auto_providers else "MANUAL"
            liquid_usdt += bal_usdt
            pocket_avail[pocket] = pocket_avail.get(pocket, 0.0) + bal_usdt
            accounts_out.append(
                {
                    "uuid": acc.uuid,
                    "provider": acc.provider,
                    "account_type": acc.account_type,
                    "label": acc.label,
                    "currency": acc.currency,
                    "pocket": pocket,
                    "origin": origin,
                    "current_balance": round(bal, 4),
                    "current_balance_usdt": round(bal_usdt, 2),
                    "last_synced_at": acc.last_synced_at,
                    "is_active": bool(acc.is_active),
                }
            )

        raw_obs = self.repo.list_obligations(active_only=False)
        obligations_out: list[dict] = []
        receivables_usdt = 0.0
        liabilities_usdt = 0.0
        pocket_liab: dict[str, float] = {"CASH": 0.0, "USDT": 0.0, "BS": 0.0}

        for ob in raw_obs:
            item = self.serialize_obligation(ob)
            obligations_out.append(item)
            if not ob.is_active:
                continue
            u = float(item["amount_usdt"])
            if ob.side == "RECEIVABLE":
                receivables_usdt += u
            else:
                liabilities_usdt += u
                pk = (ob.pocket or "").upper()
                if pk == "CASH":
                    pocket_liab["CASH"] += u
                elif pk in {"BS", "USD_BCV"}:
                    pocket_liab["BS"] += u
                else:
                    pocket_liab["USDT"] += u

        pocket_meta = [
            ("CASH", "Efectivo Físico"),
            ("USDT", "Crypto / USDT"),
            ("BS", "Bancos en Bs / BCV"),
        ]
        pockets_out: list[dict] = []
        alerts_out: list[dict] = []

        for pk_key, pk_label in pocket_meta:
            avail = round(pocket_avail.get(pk_key, 0.0), 2)
            liab = round(pocket_liab.get(pk_key, 0.0), 2)
            net = round(avail - liab, 2)
            cov = 100 if liab <= 0 else min(100, max(0, round((avail / liab) * 100)))
            status_val = "OK" if net >= 0 else "DEFICIT"
            pockets_out.append(
                {
                    "pocket": pk_key,
                    "label": pk_label,
                    "available_usdt": avail,
                    "liability_usdt": liab,
                    "net_usdt": net,
                    "coverage_pct": cov,
                    "status": status_val,
                }
            )
            if net < 0:
                tone = "error" if pk_key == "CASH" else "warning"
                alerts_out.append(
                    {
                        "tone": tone,
                        "title": f"{pk_label} corto por -${abs(net):,.2f} USDT",
                        "message": f"Tienes ${avail:,.2f} disponibles frente a ${liab:,.2f} de custodias/compromisos en este bolsillo.",
                    }
                )

        gross_assets = round(liquid_usdt + receivables_usdt, 2)
        net_worth = round(gross_assets - liabilities_usdt, 2)

        return {
            "liquid_usdt": round(liquid_usdt, 2),
            "receivables_usdt": round(receivables_usdt, 2),
            "liabilities_usdt": round(liabilities_usdt, 2),
            "gross_assets_usdt": gross_assets,
            "net_worth_usdt": net_worth,
            "rates": {
                "ves_per_usdt": ves_info[0] if ves_info else None,
                "cop_per_usdt": cop_info[0] if cop_info else None,
                "bcv_ves_per_usd": bcv_usd,
            },
            "pockets": pockets_out,
            "alerts": alerts_out,
            "accounts": accounts_out,
            "obligations": obligations_out,
        }

    def create_snapshot(self, label: Optional[str] = None):
        bs = self.get_balance_sheet()
        if not label or not label.strip():
            today_str = datetime.now(CARACAS_TZ).strftime("%d-%m-%Y %H:%M")
            label = f"Corte {today_str}"
        return self.repo.create_snapshot(
            label=label,
            liquid_usdt=bs["liquid_usdt"],
            receivables_usdt=bs["receivables_usdt"],
            liabilities_usdt=bs["liabilities_usdt"],
            net_worth_usdt=bs["net_worth_usdt"],
            ves_rate=bs["rates"]["ves_per_usdt"],
            cop_rate=bs["rates"]["cop_per_usdt"],
            bcv_rate=bs["rates"]["bcv_ves_per_usd"],
            breakdown_json={
                "pockets": bs["pockets"],
                "accounts": [
                    {"label": a["label"], "currency": a["currency"], "balance": a["current_balance"], "usdt": a["current_balance_usdt"]}
                    for a in bs["accounts"]
                ],
                "obligations": [
                    {"person": o["person_name"], "side": o["side"], "currency": o["currency"], "amount": o["amount"], "usdt": o["amount_usdt"]}
                    for o in bs["obligations"]
                    if o["is_active"]
                ],
            },
        )

    def _resolve_account_for_quick_entry(self, account_uuid: Optional[str], currency: str) -> FinanceAccount:
        if account_uuid:
            acc = self.repo.get_account_by_uuid(account_uuid)
            if acc is not None:
                return acc
        accounts = self.repo.list_accounts(active_only=True)
        cur = (currency or "USDT").upper()
        for acc in accounts:
            if acc.currency.upper() == cur:
                return acc
        if cur == "COP":
            for acc in accounts:
                if acc.provider.upper() == "BINANCE":
                    return acc
        if accounts:
            return accounts[0]
        return self.repo.create_account(
            provider="MANUAL",
            account_type="WALLET",
            label="Caja General (USDT)",
            currency="USDT",
            current_balance=0.0,
            current_balance_usdt=0.0,
        )

    def create_quick_entry(self, payload) -> dict:
        occurred = payload.occurred_at or datetime.now(timezone.utc)
        cur = (payload.currency or "COP").upper()
        amt = float(payload.amount)
        vol_usdt, _ = self.convert_to_usdt(amt, cur)
        acc = self._resolve_account_for_quick_entry(payload.account_uuid, cur)
        created_uuids: list[str] = []
        my_profit_usdt = 0.0
        partner_profit_usdt = 0.0
        updated_ob_uuid: Optional[str] = None

        if payload.kind in {"EXCHANGE_COL", "EXCHANGE_OTHER"}:
            my_pct = float(payload.my_profit_pct)
            partner_pct = float(payload.partner_profit_pct) if payload.kind == "EXCHANGE_COL" else 0.0
            my_profit_usdt = round(vol_usdt * (my_pct / 100.0), 4)
            partner_profit_usdt = round(vol_usdt * (partner_pct / 100.0), 4)
            cat_flow = "Cambios Colombia" if payload.kind == "EXCHANGE_COL" else (payload.category or "Cambios")
            desc_base = (payload.description or "").strip() or (
                f"Cambio Colombia {amt:,.2f} {cur}" if payload.kind == "EXCHANGE_COL" else f"Cambio {amt:,.2f} {cur}"
            )
            ext_flow = f"quick:flow:{_uuid.uuid4()}"
            items_to_ingest = [
                {
                    "external_id": ext_flow,
                    "occurred_at": occurred,
                    "direction": "IN",
                    "amount": amt,
                    "currency": cur,
                    "channel": "OTHER",
                    "classification": "BUSINESS_FLOW",
                    "category": cat_flow,
                    "description": desc_base,
                    "is_manual": True,
                    "classification_locked": True,
                    "raw_payload": {
                        "quick_kind": payload.kind,
                        "my_profit_pct": my_pct,
                        "partner_profit_pct": partner_pct,
                        "partner_profit_usdt": partner_profit_usdt,
                    },
                }
            ]
            ext_profit = None
            if my_profit_usdt > 0:
                ext_profit = f"quick:profit:{_uuid.uuid4()}"
                items_to_ingest.append(
                    {
                        "external_id": ext_profit,
                        "occurred_at": occurred,
                        "direction": "IN",
                        "amount": my_profit_usdt,
                        "currency": "USDT",
                        "channel": "OTHER",
                        "classification": "INCOME_EXCHANGE",
                        "category": f"Ganancia {cat_flow} ({my_pct:g}%)",
                        "description": f"{desc_base} · Tu {my_pct:g}%",
                        "is_manual": True,
                        "classification_locked": True,
                        "raw_payload": {
                            "quick_kind": payload.kind,
                            "source_volume": amt,
                            "source_currency": cur,
                            "my_profit_pct": my_pct,
                            "partner_profit_pct": partner_pct,
                        },
                    }
                )
            self.ingest_items(account=acc, source="QUICK_ENTRY", items=items_to_ingest)
            for eid in [ext_flow, ext_profit]:
                if eid:
                    m = self.repo.get_movement_by_external_id(acc.id, eid)
                    if m:
                        created_uuids.append(m.uuid)

        elif payload.kind == "EXPENSE_PERSONAL":
            ext_exp = f"quick:exp:{_uuid.uuid4()}"
            self.ingest_items(
                account=acc,
                source="QUICK_ENTRY",
                items=[
                    {
                        "external_id": ext_exp,
                        "occurred_at": occurred,
                        "direction": "OUT",
                        "amount": amt,
                        "currency": cur,
                        "channel": "OTHER",
                        "classification": "EXPENSE_PERSONAL",
                        "category": (payload.category or "").strip() or "Gasto personal",
                        "description": (payload.description or "").strip() or "Gasto personal",
                        "is_manual": True,
                        "classification_locked": True,
                    }
                ],
            )
            m = self.repo.get_movement_by_external_id(acc.id, ext_exp)
            if m:
                created_uuids.append(m.uuid)

        elif payload.kind == "CUSTODY":
            ext_cust = f"quick:cust:{_uuid.uuid4()}"
            ob_dir = payload.obligation_direction or "SUB"
            mov_dir = "OUT" if ob_dir == "SUB" else "IN"
            if payload.obligation_uuid:
                ob = self.repo.get_obligation_by_uuid(payload.obligation_uuid)
                if ob is not None:
                    delta = -amt if ob_dir == "SUB" else amt
                    self.repo.adjust_obligation(ob, delta=delta, note=payload.description)
                    updated_ob_uuid = ob.uuid
            self.ingest_items(
                account=acc,
                source="QUICK_ENTRY",
                items=[
                    {
                        "external_id": ext_cust,
                        "occurred_at": occurred,
                        "direction": mov_dir,
                        "amount": amt,
                        "currency": cur,
                        "channel": "OTHER",
                        "classification": "TRANSFER_INTERNAL",
                        "category": (payload.category or "").strip() or "Custodia / Préstamo",
                        "description": (payload.description or "").strip() or "Movimiento de custodia",
                        "is_manual": True,
                        "classification_locked": True,
                    }
                ],
            )
            m = self.repo.get_movement_by_external_id(acc.id, ext_cust)
            if m:
                created_uuids.append(m.uuid)

        return {
            "kind": payload.kind,
            "volume_usdt": round(vol_usdt, 2),
            "my_profit_usdt": round(my_profit_usdt, 2),
            "partner_profit_usdt": round(partner_profit_usdt, 2),
            "created_movement_uuids": created_uuids,
            "updated_obligation_uuid": updated_ob_uuid,
        }
