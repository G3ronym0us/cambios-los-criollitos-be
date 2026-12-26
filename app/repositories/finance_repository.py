from datetime import datetime, timezone
from typing import Optional

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.models.bcv_rate import BcvRate
from app.models.exchange_rate import ExchangeRate
from app.models.finance import (
    FinanceAccount,
    FinanceClassificationRule,
    FinanceMovement,
    FinanceObligation,
    FinanceObligationAdjustment,
    FinanceSnapshot,
    FinanceSyncRun,
)
from app.models.transaction import Transaction, TransactionProfitSplit, TransactionStatus


class FinanceRepository:
    def __init__(self, db: Session):
        self.db = db

    # ---- Accounts ----

    def list_accounts(self, active_only: bool = True) -> list[FinanceAccount]:
        q = self.db.query(FinanceAccount)
        if active_only:
            q = q.filter(FinanceAccount.is_active.is_(True))
        return q.order_by(FinanceAccount.id.asc()).all()

    def get_account_by_uuid(self, account_uuid: str) -> Optional[FinanceAccount]:
        return self.db.query(FinanceAccount).filter(FinanceAccount.uuid == account_uuid).first()

    def get_account_by_provider(self, provider: str) -> Optional[FinanceAccount]:
        return (
            self.db.query(FinanceAccount)
            .filter(FinanceAccount.provider == provider.upper(), FinanceAccount.is_active.is_(True))
            .order_by(FinanceAccount.id.asc())
            .first()
        )

    def create_account(
        self,
        *,
        provider: str,
        account_type: str,
        label: str,
        currency: str,
        account_number_last4: Optional[str] = None,
        current_balance: Optional[float] = None,
        current_balance_usdt: Optional[float] = None,
    ) -> FinanceAccount:
        acc = FinanceAccount(
            provider=provider.upper().strip(),
            account_type=account_type.upper().strip(),
            label=label.strip(),
            currency=currency.upper().strip(),
            account_number_last4=(account_number_last4 or "").strip() or None,
            current_balance=current_balance,
            current_balance_usdt=current_balance_usdt,
        )
        self.db.add(acc)
        self.db.commit()
        self.db.refresh(acc)
        return acc

    def update_account(
        self,
        acc: FinanceAccount,
        *,
        label: Optional[str] = None,
        account_number_last4: Optional[str] = None,
        current_balance: Optional[float] = None,
        current_balance_usdt: Optional[float] = None,
        is_active: Optional[bool] = None,
        last_synced_at: Optional[datetime] = None,
    ) -> FinanceAccount:
        if label is not None:
            acc.label = label.strip()
        if account_number_last4 is not None:
            acc.account_number_last4 = account_number_last4.strip() or None
        if current_balance is not None:
            acc.current_balance = current_balance
        if current_balance_usdt is not None:
            acc.current_balance_usdt = current_balance_usdt
        if is_active is not None:
            acc.is_active = is_active
        if last_synced_at is not None:
            acc.last_synced_at = last_synced_at
        acc.updated_at = datetime.now(timezone.utc)
        self.db.commit()
        self.db.refresh(acc)
        return acc

    # ---- Movements ----

    def get_movement_by_uuid(self, movement_uuid: str) -> Optional[FinanceMovement]:
        return self.db.query(FinanceMovement).filter(FinanceMovement.uuid == movement_uuid).first()

    def get_movement_by_external_id(self, account_id: int, external_id: str) -> Optional[FinanceMovement]:
        return (
            self.db.query(FinanceMovement)
            .filter(
                FinanceMovement.account_id == account_id,
                FinanceMovement.external_id == external_id,
            )
            .first()
        )

    def create_movement(self, movement: FinanceMovement) -> FinanceMovement:
        self.db.add(movement)
        self.db.commit()
        self.db.refresh(movement)
        return movement

    def update_movement(
        self,
        mov: FinanceMovement,
        *,
        classification: Optional[str] = None,
        category: Optional[str] = None,
        description: Optional[str] = None,
        classification_locked: Optional[bool] = None,
    ) -> FinanceMovement:
        if classification is not None:
            mov.classification = classification
        if category is not None:
            mov.category = category.strip() or None
        if description is not None:
            mov.description = description.strip() or None
        if classification_locked is not None:
            mov.classification_locked = classification_locked
        mov.updated_at = datetime.now(timezone.utc)
        self.db.commit()
        self.db.refresh(mov)
        return mov

    def list_movements(
        self,
        *,
        account_id: Optional[int] = None,
        classification: Optional[str] = None,
        channel: Optional[str] = None,
        direction: Optional[str] = None,
        date_from: Optional[datetime] = None,
        date_to: Optional[datetime] = None,
        search: Optional[str] = None,
        limit: int = 100,
        offset: int = 0,
    ) -> tuple[list[FinanceMovement], int]:
        q = self.db.query(FinanceMovement)
        if account_id is not None:
            q = q.filter(FinanceMovement.account_id == account_id)
        if classification:
            q = q.filter(FinanceMovement.classification == classification)
        if channel:
            q = q.filter(FinanceMovement.channel == channel)
        if direction:
            q = q.filter(FinanceMovement.direction == direction)
        if date_from is not None:
            q = q.filter(FinanceMovement.occurred_at >= date_from)
        if date_to is not None:
            q = q.filter(FinanceMovement.occurred_at <= date_to)
        if search:
            like = f"%{search.strip()}%"
            q = q.filter(
                (FinanceMovement.description.ilike(like))
                | (FinanceMovement.counterparty.ilike(like))
                | (FinanceMovement.reference.ilike(like))
                | (FinanceMovement.category.ilike(like))
            )
        total = q.count()
        items = (
            q.order_by(FinanceMovement.occurred_at.desc(), FinanceMovement.id.desc())
            .offset(offset)
            .limit(limit)
            .all()
        )
        return items, total

    def list_movements_in_range(
        self, start: datetime, end: datetime
    ) -> list[FinanceMovement]:
        return (
            self.db.query(FinanceMovement)
            .filter(
                FinanceMovement.occurred_at >= start,
                FinanceMovement.occurred_at <= end,
            )
            .order_by(FinanceMovement.occurred_at.asc())
            .all()
        )

    # ---- Rules ----

    def list_rules(self, active_only: bool = True) -> list[FinanceClassificationRule]:
        q = self.db.query(FinanceClassificationRule)
        if active_only:
            q = q.filter(FinanceClassificationRule.is_active.is_(True))
        return q.order_by(FinanceClassificationRule.priority.asc(), FinanceClassificationRule.id.asc()).all()

    def create_rule(
        self,
        *,
        name: str,
        provider: Optional[str],
        channel: Optional[str],
        direction: Optional[str],
        keyword: Optional[str],
        classification: str,
        category: Optional[str],
        priority: int = 100,
    ) -> FinanceClassificationRule:
        rule = FinanceClassificationRule(
            name=name.strip(),
            provider=provider.upper().strip() if provider else None,
            channel=channel.upper().strip() if channel else None,
            direction=direction.upper().strip() if direction else None,
            keyword=keyword.strip() if keyword else None,
            classification=classification.upper().strip(),
            category=category.strip() if category else None,
            priority=priority,
        )
        self.db.add(rule)
        self.db.commit()
        self.db.refresh(rule)
        return rule

    def delete_rule(self, rule_uuid: str) -> bool:
        row = (
            self.db.query(FinanceClassificationRule)
            .filter(FinanceClassificationRule.uuid == rule_uuid)
            .first()
        )
        if row is None:
            return False
        self.db.delete(row)
        self.db.commit()
        return True

    # ---- Sync Runs ----

    def record_sync_run(
        self,
        *,
        account_id: Optional[int],
        provider: str,
        source: str,
        status: str,
        fetched_count: int = 0,
        inserted_count: int = 0,
        error_message: Optional[str] = None,
    ) -> FinanceSyncRun:
        now = datetime.now(timezone.utc)
        run = FinanceSyncRun(
            account_id=account_id,
            provider=provider.upper(),
            source=source.upper(),
            status=status.upper(),
            fetched_count=fetched_count,
            inserted_count=inserted_count,
            error_message=error_message,
            started_at=now,
            finished_at=now,
        )
        self.db.add(run)
        self.db.commit()
        self.db.refresh(run)
        return run

    def list_sync_runs(self, limit: int = 20) -> list[FinanceSyncRun]:
        return (
            self.db.query(FinanceSyncRun)
            .order_by(FinanceSyncRun.started_at.desc(), FinanceSyncRun.id.desc())
            .limit(limit)
            .all()
        )

    # ---- Rates & Exchange Profits ----

    def get_latest_usdt_rate(self, currency: str) -> Optional[tuple[float, bool]]:
        """
        Devuelve (rate, inverse) para convertir `currency -> USDT`.
        En este repo, `VES -> USDT` lleva `inverse_percentage=True` (USDT = VES / rate),
        mientras `USDT -> VES` lleva `inverse_percentage=False` (VES = USDT * rate).
        """
        cur = currency.upper().strip()
        if cur in {"USDT", "USD", "USDC", "BUSD"}:
            return (1.0, False)

        direct = (
            self.db.query(ExchangeRate)
            .filter(
                ExchangeRate.from_currency == cur,
                ExchangeRate.to_currency == "USDT",
                ExchangeRate.is_active.is_(True),
            )
            .order_by(ExchangeRate.created_at.desc())
            .first()
        )
        if direct and direct.rate and direct.rate > 0:
            return (float(direct.rate), bool(direct.inverse_percentage))

        reverse = (
            self.db.query(ExchangeRate)
            .filter(
                ExchangeRate.from_currency == "USDT",
                ExchangeRate.to_currency == cur,
                ExchangeRate.is_active.is_(True),
            )
            .order_by(ExchangeRate.created_at.desc())
            .first()
        )
        if reverse and reverse.rate and reverse.rate > 0:
            # Si USDT -> cur multiplica (inverse=False), entonces cur -> USDT divide (inverse=True)
            return (float(reverse.rate), not bool(reverse.inverse_percentage))
        return None

    def get_user_exchange_profits_usdt(
        self, user_id: int, start: datetime, end: datetime
    ) -> list[tuple[datetime, float]]:
        """Ganancias de cambios (en USDT) del usuario en [start, end] desde TransactionProfitSplit."""
        ts_col = func.coalesce(Transaction.completed_at, Transaction.created_at)
        rows = (
            self.db.query(ts_col, TransactionProfitSplit.profit_amount_usdt)
            .join(Transaction, TransactionProfitSplit.transaction_id == Transaction.id)
            .filter(
                TransactionProfitSplit.user_id == user_id,
                Transaction.status == TransactionStatus.COMPLETED,
                TransactionProfitSplit.profit_amount_usdt.isnot(None),
                ts_col >= start,
                ts_col <= end,
            )
            .all()
        )
        return [(ts, float(val)) for ts, val in rows if ts is not None and val is not None]

    def get_latest_bcv_usd_rate(self) -> Optional[float]:
        row = (
            self.db.query(BcvRate)
            .filter(BcvRate.currency == "USD")
            .order_by(BcvRate.fetched_at.desc(), BcvRate.id.desc())
            .first()
        )
        if row is None:
            row = self.db.query(BcvRate).order_by(BcvRate.fetched_at.desc(), BcvRate.id.desc()).first()
        return float(row.rate) if row and row.rate and row.rate > 0 else None

    # ---- Obligations (Receivables & Custodies/Liabilities) ----

    def list_obligations(self, active_only: bool = False) -> list[FinanceObligation]:
        q = self.db.query(FinanceObligation)
        if active_only:
            q = q.filter(FinanceObligation.is_active.is_(True))
        return q.order_by(FinanceObligation.side.asc(), FinanceObligation.id.asc()).all()

    def get_obligation_by_uuid(self, obligation_uuid: str) -> Optional[FinanceObligation]:
        return self.db.query(FinanceObligation).filter(FinanceObligation.uuid == obligation_uuid).first()

    def create_obligation(
        self,
        *,
        side: str,
        person_name: str,
        currency: str,
        amount: float,
        pocket: str,
        notes: Optional[str] = None,
    ) -> FinanceObligation:
        ob = FinanceObligation(
            side=side.upper().strip(),
            person_name=person_name.strip(),
            currency=currency.upper().strip(),
            amount=round(float(amount), 4),
            pocket=pocket.upper().strip(),
            notes=(notes or "").strip() or None,
            is_active=True,
        )
        self.db.add(ob)
        self.db.commit()
        self.db.refresh(ob)
        return ob

    def update_obligation(
        self,
        ob: FinanceObligation,
        *,
        person_name: Optional[str] = None,
        currency: Optional[str] = None,
        amount: Optional[float] = None,
        pocket: Optional[str] = None,
        notes: Optional[str] = None,
        is_active: Optional[bool] = None,
    ) -> FinanceObligation:
        if person_name is not None:
            ob.person_name = person_name.strip()
        if currency is not None:
            ob.currency = currency.upper().strip()
        if amount is not None:
            ob.amount = round(float(amount), 4)
        if pocket is not None:
            ob.pocket = pocket.upper().strip()
        if notes is not None:
            ob.notes = notes.strip() or None
        if is_active is not None:
            ob.is_active = is_active
        ob.updated_at = datetime.now(timezone.utc)
        self.db.commit()
        self.db.refresh(ob)
        return ob

    def adjust_obligation(
        self,
        ob: FinanceObligation,
        *,
        delta: float,
        note: Optional[str] = None,
    ) -> tuple[FinanceObligation, FinanceObligationAdjustment]:
        prev = float(ob.amount or 0.0)
        new_amt = round(max(0.0, prev + float(delta)), 4)
        ob.amount = new_amt
        ob.updated_at = datetime.now(timezone.utc)
        adj = FinanceObligationAdjustment(
            obligation_id=ob.id,
            delta=round(float(delta), 4),
            previous_amount=prev,
            new_amount=new_amt,
            note=(note or "").strip() or None,
        )
        self.db.add(adj)
        self.db.commit()
        self.db.refresh(ob)
        self.db.refresh(adj)
        return ob, adj

    def delete_obligation(self, obligation_uuid: str) -> bool:
        ob = self.get_obligation_by_uuid(obligation_uuid)
        if ob is None:
            return False
        self.db.delete(ob)
        self.db.commit()
        return True

    # ---- Snapshots ----

    def list_snapshots(self, limit: int = 30) -> list[FinanceSnapshot]:
        return (
            self.db.query(FinanceSnapshot)
            .order_by(FinanceSnapshot.snapshot_at.desc(), FinanceSnapshot.id.desc())
            .limit(limit)
            .all()
        )

    def create_snapshot(
        self,
        *,
        label: str,
        liquid_usdt: float,
        receivables_usdt: float,
        liabilities_usdt: float,
        net_worth_usdt: float,
        ves_rate: Optional[float],
        cop_rate: Optional[float],
        bcv_rate: Optional[float],
        breakdown_json: Optional[dict] = None,
    ) -> FinanceSnapshot:
        snap = FinanceSnapshot(
            label=label.strip(),
            snapshot_at=datetime.now(timezone.utc),
            liquid_usdt=round(float(liquid_usdt), 2),
            receivables_usdt=round(float(receivables_usdt), 2),
            liabilities_usdt=round(float(liabilities_usdt), 2),
            net_worth_usdt=round(float(net_worth_usdt), 2),
            ves_rate=ves_rate,
            cop_rate=cop_rate,
            bcv_rate=bcv_rate,
            breakdown_json=breakdown_json,
        )
        self.db.add(snap)
        self.db.commit()
        self.db.refresh(snap)
        return snap
