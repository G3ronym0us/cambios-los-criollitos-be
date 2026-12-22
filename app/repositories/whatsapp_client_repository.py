"""
Acceso a datos de clientes del bot (`whatsapp_clients` + `whatsapp_client_phones`).

Fuente única de verdad para teléfonos de clientes:
- Un cliente (`WhatsAppClient`) puede tener múltiples teléfonos en `whatsapp_client_phones`
  (relación muchos-a-uno), manteniendo `WhatsAppClient.phone` sincronizado con su teléfono
  principal para compatibilidad con entidades (`entity:*`), anónimos (`anon:*`) y grupos.
- Toda búsqueda por teléfono normaliza a dígitos y resuelve tanto por teléfono principal
  como por teléfonos adicionales.
"""

import re
from typing import List, Optional, Sequence, Tuple
from uuid import UUID

from sqlalchemy import or_
from sqlalchemy.orm import Session, selectinload

from app.models.whatsapp_client import WhatsAppClient
from app.models.whatsapp_client_phone import WhatsAppClientPhone


def is_special_client_phone(raw: Optional[str]) -> bool:
    """Identificadores internos que NO son teléfonos reales (entidades, anónimos, grupos)."""
    if not raw:
        return True
    s = raw.strip()
    return s.startswith("entity:") or s.startswith("anon:") or s.endswith("@g.us")


def normalize_client_phone(raw: Optional[str]) -> Optional[str]:
    """Normaliza un teléfono o JID de WhatsApp a solo dígitos (6..20). None si no aplica."""
    if not raw or is_special_client_phone(raw):
        return None
    cleaned = re.sub(r"@(?:c\.us|lid|g\.us)$", "", raw.strip(), flags=re.IGNORECASE)
    digits = re.sub(r"\D+", "", cleaned)
    if 6 <= len(digits) <= 20:
        return digits
    return None


def require_valid_phone(raw: str) -> str:
    """Normaliza un teléfono real o lanza ValueError."""
    digits = normalize_client_phone(raw)
    if not digits:
        raise ValueError(f"Número de teléfono inválido: {raw!r}")
    return digits


class WhatsAppClientRepository:
    def __init__(self, db: Session):
        self.db = db

    def _filtered_query(
        self,
        search: Optional[str] = None,
        is_blocked: Optional[bool] = None,
        is_tracked: Optional[bool] = None,
        has_pending: Optional[bool] = None,
        pending_client_ids: Optional[Sequence[int]] = None,
    ):
        q = self.db.query(WhatsAppClient).options(
            selectinload(WhatsAppClient.phones),
            selectinload(WhatsAppClient.preferred_pair),
            selectinload(WhatsAppClient.accounts),
        )
        if search:
            term = search.strip()
            like = f"%{term}%"
            digits = re.sub(r"\D+", "", term)
            clauses = [
                WhatsAppClient.display_name.ilike(like),
                WhatsAppClient.phone.ilike(like),
                WhatsAppClient.phones.any(WhatsAppClientPhone.phone.ilike(like)),
                WhatsAppClient.phones.any(WhatsAppClientPhone.label.ilike(like)),
            ]
            if digits and digits != term:
                digits_like = f"%{digits}%"
                clauses.append(WhatsAppClient.phone.ilike(digits_like))
                clauses.append(WhatsAppClient.phones.any(WhatsAppClientPhone.phone.ilike(digits_like)))
            q = q.filter(or_(*clauses))
        if is_blocked is not None:
            q = q.filter(WhatsAppClient.is_blocked == is_blocked)
        if is_tracked is not None:
            q = q.filter(WhatsAppClient.is_tracked == is_tracked)
        if has_pending is not None:
            # Quién debe algo lo decide `ClientPendingService` —es su regla, no la del
            # acceso a datos—; aquí sólo se aplica la lista que trae.
            ids = list(pending_client_ids or [])
            if has_pending:
                q = q.filter(WhatsAppClient.id.in_(ids)) if ids else q.filter(False)
            elif ids:
                q = q.filter(~WhatsAppClient.id.in_(ids))
        return q

    def list(
        self,
        skip: int = 0,
        limit: int = 100,
        search: Optional[str] = None,
        is_blocked: Optional[bool] = None,
        is_tracked: Optional[bool] = None,
        has_pending: Optional[bool] = None,
        pending_client_ids: Optional[Sequence[int]] = None,
    ) -> Tuple[List[WhatsAppClient], int]:
        q = self._filtered_query(
            search, is_blocked, is_tracked, has_pending, pending_client_ids
        )
        total = q.count()
        items = (
            q.order_by(WhatsAppClient.last_seen_at.desc().nullslast())
            .offset(skip)
            .limit(limit)
            .all()
        )
        return items, total

    def get_by_uuid(self, client_uuid: UUID) -> Optional[WhatsAppClient]:
        return (
            self.db.query(WhatsAppClient)
            .options(
                selectinload(WhatsAppClient.phones),
                selectinload(WhatsAppClient.preferred_pair),
                selectinload(WhatsAppClient.accounts),
            )
            .filter(WhatsAppClient.uuid == client_uuid)
            .first()
        )

    def get_by_phone(self, raw_phone: str) -> Optional[WhatsAppClient]:
        """
        Resuelve un `WhatsAppClient` por cualquiera de sus teléfonos:
        1. Coincidencia exacta en `whatsapp_clients.phone` (cubre `entity:*`, `anon:*`, `@g.us`).
        2. Teléfono normalizado en `whatsapp_client_phones.phone` (relación muchos-a-uno).
        3. Variantes de formato en `whatsapp_clients.phone` (`digits`, `+{digits}`, `{digits}@c.us`).
        4. Fallback legacy: si el número está en `user_whatsapp_phones` o `users`/`fund_group_members`,
           busca la ficha de cliente asociada a cualquiera de los otros teléfonos de ese socio.
        """
        raw = (raw_phone or "").strip()
        if not raw:
            return None

        # 1. Exact match
        direct = self.db.query(WhatsAppClient).filter(WhatsAppClient.phone == raw).first()
        if direct is not None:
            return direct

        digits = normalize_client_phone(raw)
        if not digits:
            return None

        # 2. Many-to-one lookup in whatsapp_client_phones
        phone_row = (
            self.db.query(WhatsAppClientPhone)
            .filter(WhatsAppClientPhone.phone == digits)
            .first()
        )
        if phone_row is not None and phone_row.client is not None:
            return phone_row.client

        # 3. Format variants on whatsapp_clients.phone
        variant = (
            self.db.query(WhatsAppClient)
            .filter(
                WhatsAppClient.phone.in_([digits, f"+{digits}", f"{digits}@c.us"])
            )
            .first()
        )
        if variant is not None:
            return variant

        # 4. Partner alias fallback (user_whatsapp_phones -> same user's client)
        return self._find_partner_client_fallback(digits)

    def _find_partner_client_fallback(self, digits: str) -> Optional[WhatsAppClient]:
        from app.models.bot_config import UserWhatsAppPhone
        from app.models.fund import FundGroupMember
        from app.models.user import User

        try:
            alias = (
                self.db.query(UserWhatsAppPhone)
                .filter(UserWhatsAppPhone.phone == digits)
                .first()
            )
        except Exception:
            return None
        if alias is None:
            return None

        user = self.db.query(User).filter(User.id == alias.user_id).first()
        candidates: list[str] = []
        if user and user.phone_number:
            d = normalize_client_phone(user.phone_number)
            if d:
                candidates.append(d)
        members = (
            self.db.query(FundGroupMember)
            .filter(FundGroupMember.user_id == alias.user_id)
            .all()
        )
        for m in members:
            d = normalize_client_phone(m.whatsapp_phone)
            if d and d not in candidates:
                candidates.append(d)

        for cand in candidates:
            phone_row = (
                self.db.query(WhatsAppClientPhone)
                .filter(WhatsAppClientPhone.phone == cand)
                .first()
            )
            if phone_row is not None and phone_row.client is not None:
                return phone_row.client
            direct = (
                self.db.query(WhatsAppClient)
                .filter(WhatsAppClient.phone.in_([cand, f"+{cand}", f"{cand}@c.us"]))
                .first()
            )
            if direct is not None:
                return direct
        return None

    def ensure_primary_phone_row(self, client: WhatsAppClient) -> Optional[WhatsAppClientPhone]:
        """Garantiza que un cliente con teléfono real tenga su fila primaria en `whatsapp_client_phones`."""
        digits = normalize_client_phone(client.phone)
        if not digits:
            return None
        existing = (
            self.db.query(WhatsAppClientPhone)
            .filter(WhatsAppClientPhone.phone == digits)
            .first()
        )
        if existing is not None:
            return existing
        has_primary = any(p.is_primary for p in client.phones)
        row = WhatsAppClientPhone(
            client_id=client.id,
            phone=digits,
            label=None,
            is_primary=not has_primary,
        )
        self.db.add(row)
        self.db.flush()
        return row

    def all_normalized_phones(self, client: WhatsAppClient) -> list[str]:
        """Todos los teléfonos normalizados de este cliente (primario + adicionales), sin duplicados."""
        seen: list[str] = []
        primary = normalize_client_phone(client.phone)
        if primary:
            seen.append(primary)
        for p in client.phones:
            d = normalize_client_phone(p.phone)
            if d and d not in seen:
                seen.append(d)
        return seen

    def create_phone_client(
        self,
        *,
        phone: str,
        display_name: Optional[str] = None,
        preferred_pair_id: Optional[int] = None,
        is_tracked: bool = True,
    ) -> WhatsAppClient:
        digits = require_valid_phone(phone)
        existing = self.get_by_phone(digits)
        if existing is not None:
            owner = existing.display_name or existing.phone
            raise ValueError(f"El teléfono {digits} ya pertenece al cliente {owner}")

        client = WhatsAppClient(
            phone=digits,
            display_name=(display_name or "").strip() or None,
            preferred_pair_id=preferred_pair_id,
            is_tracked=bool(is_tracked),
            is_blocked=False,
        )
        self.db.add(client)
        self.db.flush()
        self.db.add(
            WhatsAppClientPhone(
                client_id=client.id,
                phone=digits,
                label=None,
                is_primary=True,
            )
        )
        self.db.commit()
        self.db.refresh(client)
        return client

    def add_phone(
        self,
        client: WhatsAppClient,
        phone: str,
        label: Optional[str] = None,
        is_primary: bool = False,
    ) -> WhatsAppClientPhone:
        if is_special_client_phone(client.phone):
            raise ValueError("Los clientes-entidad o grupos no admiten teléfonos de WhatsApp")

        digits = require_valid_phone(phone)
        self.ensure_primary_phone_row(client)

        existing = (
            self.db.query(WhatsAppClientPhone)
            .filter(WhatsAppClientPhone.phone == digits)
            .first()
        )
        if existing is not None:
            if existing.client_id == client.id:
                raise ValueError(f"El teléfono {digits} ya está registrado en este cliente")
            owner = existing.client.display_name or existing.client.phone
            raise ValueError(f"El teléfono {digits} ya pertenece al cliente {owner}")

        conflict_client = (
            self.db.query(WhatsAppClient)
            .filter(
                WhatsAppClient.id != client.id,
                WhatsAppClient.phone.in_([digits, f"+{digits}", f"{digits}@c.us"]),
            )
            .first()
        )
        if conflict_client is not None:
            owner = conflict_client.display_name or conflict_client.phone
            raise ValueError(f"El teléfono {digits} ya pertenece al cliente {owner}")

        if is_primary:
            for existing_row in client.phones:
                existing_row.is_primary = False
            client.phone = digits

        row = WhatsAppClientPhone(
            client_id=client.id,
            phone=digits,
            label=(label or "").strip() or None,
            is_primary=bool(is_primary),
        )
        self.db.add(row)
        self.db.commit()
        self.db.refresh(row)
        return row

    def update_phone(
        self,
        client: WhatsAppClient,
        phone_uuid: str,
        *,
        label: Optional[str] = None,
        update_label: bool = False,
        is_primary: Optional[bool] = None,
    ) -> Optional[WhatsAppClientPhone]:
        row = (
            self.db.query(WhatsAppClientPhone)
            .filter(
                WhatsAppClientPhone.client_id == client.id,
                WhatsAppClientPhone.uuid == str(phone_uuid),
            )
            .first()
        )
        if row is None:
            return None

        if update_label:
            row.label = (label or "").strip() or None

        if is_primary is True and not row.is_primary:
            for other in client.phones:
                other.is_primary = other.id == row.id
            client.phone = row.phone

        self.db.commit()
        self.db.refresh(row)
        return row

    def delete_phone(self, client: WhatsAppClient, phone_uuid: str) -> bool:
        row = (
            self.db.query(WhatsAppClientPhone)
            .filter(
                WhatsAppClientPhone.client_id == client.id,
                WhatsAppClientPhone.uuid == str(phone_uuid),
            )
            .first()
        )
        if row is None:
            return False
        if row.is_primary:
            raise ValueError("No puedes eliminar el teléfono principal; primero marca otro como principal")
        self.db.delete(row)
        self.db.commit()
        return True

    def list_monitored_clients(self) -> List[WhatsAppClient]:
        """Clientes activos para el bot: `is_tracked = True` y `is_blocked = False`."""
        return (
            self.db.query(WhatsAppClient)
            .options(
                selectinload(WhatsAppClient.phones),
                selectinload(WhatsAppClient.preferred_pair),
            )
            .filter(
                WhatsAppClient.is_tracked.is_(True),
                WhatsAppClient.is_blocked.is_(False),
            )
            .order_by(WhatsAppClient.display_name.asc().nullslast(), WhatsAppClient.id.asc())
            .all()
        )

    def partner_info_by_client_ids(self, clients: Sequence[WhatsAppClient]) -> dict[int, dict]:
        """
        Devuelve `{client.id: {"username": ..., "group_name": ...}}` para los clientes que
        corresponden a un socio activo en `fund_group_members`.
        """
        if not clients:
            return {}
        from app.models.bot_config import UserWhatsAppPhone
        from app.models.fund import FundGroup, FundGroupMember

        try:
            members = (
                self.db.query(FundGroupMember)
                .join(FundGroup, FundGroupMember.group_id == FundGroup.id)
                .filter(FundGroup.is_active.is_(True))
                .all()
            )
        except Exception:
            return {}

        aliases_by_user: dict[int, list[str]] = {}
        try:
            for row in self.db.query(UserWhatsAppPhone).all():
                d = normalize_client_phone(row.phone)
                if d:
                    aliases_by_user.setdefault(row.user_id, []).append(d)
        except Exception:
            pass

        phone_to_partner: dict[str, dict] = {}
        for m in members:
            if not m.user:
                continue
            info = {
                "username": m.user.username,
                "group_name": m.group.name if m.group else "",
            }
            candidate_phones: list[str] = []
            for raw in (m.whatsapp_phone, m.user.phone_number, *aliases_by_user.get(m.user_id, [])):
                d = normalize_client_phone(raw)
                if d and d not in candidate_phones:
                    candidate_phones.append(d)
            for p in candidate_phones:
                if p in phone_to_partner:
                    existing_group = phone_to_partner[p]["group_name"]
                    if info["group_name"] and info["group_name"] not in existing_group:
                        phone_to_partner[p] = {
                            "username": info["username"],
                            "group_name": f"{existing_group}, {info['group_name']}" if existing_group else info["group_name"],
                        }
                else:
                    phone_to_partner[p] = info

        result: dict[int, dict] = {}
        for c in clients:
            for p in self.all_normalized_phones(c):
                if p in phone_to_partner:
                    result[c.id] = phone_to_partner[p]
                    break
        return result
