import re
import uuid as _uuid
from datetime import datetime, timezone
from typing import Optional

from sqlalchemy.orm import Session

from app.models.bot_config import UserWhatsAppPhone, WhatsAppBotConfig
from app.models.user import User


VALID_MONITOR_MODES = {"allowlist", "all"}
VALID_COMMANDS = {"reconnect", "reset_session"}
VALID_CONNECTION_STATUSES = {"CONNECTED", "QR_READY", "CONNECTING", "DISCONNECTED", "OFFLINE"}


def normalize_phone(raw: str) -> str:
    """Normaliza un número de teléfono o JID de WhatsApp a solo dígitos."""
    cleaned = re.sub(r"@(?:c\.us|lid|g\.us)$", "", (raw or "").strip(), flags=re.IGNORECASE)
    digits = re.sub(r"\D+", "", cleaned)
    if len(digits) < 6 or len(digits) > 20:
        raise ValueError(f"Número de teléfono inválido: {raw!r}")
    return digits


class BotConfigRepository:
    def __init__(self, db: Session):
        self.db = db

    def get_or_create_config(self) -> WhatsAppBotConfig:
        cfg = self.db.query(WhatsAppBotConfig).filter(WhatsAppBotConfig.id == 1).first()
        if cfg is None:
            cfg = WhatsAppBotConfig(
                id=1,
                is_paused=False,
                monitor_mode="allowlist",
                allowed_phones=[],
                monitor_groups=False,
                connection_status="OFFLINE",
            )
            self.db.add(cfg)
            self.db.commit()
            self.db.refresh(cfg)
        return cfg

    def update_config(
        self,
        *,
        is_paused: Optional[bool] = None,
        monitor_mode: Optional[str] = None,
        allowed_phones: Optional[list[dict]] = None,
        monitor_groups: Optional[bool] = None,
    ) -> WhatsAppBotConfig:
        cfg = self.get_or_create_config()
        if is_paused is not None:
            cfg.is_paused = bool(is_paused)
        if monitor_mode is not None:
            if monitor_mode not in VALID_MONITOR_MODES:
                raise ValueError(f"monitor_mode inválido: {monitor_mode!r}")
            cfg.monitor_mode = monitor_mode
        if monitor_groups is not None:
            cfg.monitor_groups = bool(monitor_groups)
        if allowed_phones is not None:
            seen: set[str] = set()
            normalized_entries: list[dict] = []
            for item in allowed_phones:
                phone = normalize_phone(item["phone"])
                if phone in seen:
                    continue
                seen.add(phone)
                label = (item.get("label") or "").strip() or None
                normalized_entries.append({"phone": phone, "label": label})
            cfg.allowed_phones = normalized_entries

        cfg.updated_at = datetime.now(timezone.utc)
        self.db.commit()
        self.db.refresh(cfg)
        return cfg

    def report_status(
        self,
        *,
        connection_status: str,
        qr_code: Optional[str] = None,
        connected_phone: Optional[str] = None,
        ack_command: Optional[str] = None,
    ) -> WhatsAppBotConfig:
        if connection_status not in VALID_CONNECTION_STATUSES:
            raise ValueError(f"connection_status inválido: {connection_status!r}")
        cfg = self.get_or_create_config()
        now = datetime.now(timezone.utc)
        cfg.connection_status = connection_status
        cfg.last_heartbeat_at = now

        if connection_status == "QR_READY" and qr_code:
            if qr_code != cfg.qr_code:
                cfg.qr_updated_at = now
            cfg.qr_code = qr_code
        elif connection_status == "CONNECTED":
            cfg.qr_code = None
            cfg.qr_updated_at = None
            if connected_phone:
                try:
                    cfg.connected_phone = normalize_phone(connected_phone)
                except ValueError:
                    cfg.connected_phone = connected_phone
        elif connection_status in {"DISCONNECTED", "OFFLINE"}:
            cfg.qr_code = None

        if ack_command and cfg.pending_command == ack_command:
            cfg.pending_command = None

        self.db.commit()
        self.db.refresh(cfg)
        return cfg

    def enqueue_command(self, command: str) -> WhatsAppBotConfig:
        if command not in VALID_COMMANDS:
            raise ValueError(f"Comando inválido: {command!r}")
        cfg = self.get_or_create_config()
        cfg.pending_command = command
        cfg.updated_at = datetime.now(timezone.utc)
        self.db.commit()
        self.db.refresh(cfg)
        return cfg

    def list_partner_phones(self) -> list[UserWhatsAppPhone]:
        return (
            self.db.query(UserWhatsAppPhone)
            .order_by(UserWhatsAppPhone.id.asc())
            .all()
        )

    def add_partner_phone(
        self,
        user_id: int,
        phone: str,
        label: Optional[str] = None,
    ) -> UserWhatsAppPhone:
        normalized = normalize_phone(phone)

        existing_alias = (
            self.db.query(UserWhatsAppPhone)
            .filter(UserWhatsAppPhone.phone == normalized)
            .first()
        )
        if existing_alias is not None:
            raise ValueError(f"El teléfono {normalized} ya está registrado como alias")

        users_with_phone = (
            self.db.query(User)
            .filter(User.phone_number.isnot(None))
            .all()
        )
        for u in users_with_phone:
            try:
                u_norm = normalize_phone(u.phone_number)
            except ValueError:
                continue
            if u_norm == normalized:
                raise ValueError(
                    f"El teléfono {normalized} ya es el número principal de {u.username}"
                )

        row = UserWhatsAppPhone(
            user_id=user_id,
            phone=normalized,
            label=(label or "").strip() or None,
        )
        self.db.add(row)
        self.db.commit()
        self.db.refresh(row)
        return row

    def delete_partner_phone(self, user_id: int, phone_uuid: str) -> bool:
        row = (
            self.db.query(UserWhatsAppPhone)
            .filter(
                UserWhatsAppPhone.user_id == user_id,
                UserWhatsAppPhone.uuid == phone_uuid,
            )
            .first()
        )
        if row is None:
            return False
        self.db.delete(row)
        self.db.commit()
        return True

    def get_user_by_uuid(self, user_uuid: str) -> Optional[User]:
        try:
            parsed = _uuid.UUID(str(user_uuid))
        except ValueError:
            return None
        return self.db.query(User).filter(User.uuid == parsed).first()

    def list_monitored_clients_summary(self) -> list[dict]:
        """
        Clientes actualmente activos para el bot (`is_tracked=True`, `is_blocked=False`),
        con todos sus teléfonos (`whatsapp_client_phones`), par por defecto y vínculo de socio.
        """
        from app.repositories.whatsapp_client_repository import (
            WhatsAppClientRepository,
            normalize_client_phone,
        )

        client_repo = WhatsAppClientRepository(self.db)
        clients = client_repo.list_monitored_clients()
        partner_info = client_repo.partner_info_by_client_ids(clients)

        result: list[dict] = []
        for c in clients:
            phones_list: list[dict] = []
            seen_digits: set[str] = set()
            for p in c.phones:
                d = normalize_client_phone(p.phone)
                if not d or d in seen_digits:
                    continue
                seen_digits.add(d)
                phones_list.append(
                    {
                        "uuid": p.uuid,
                        "phone": d,
                        "label": p.label,
                        "is_primary": bool(p.is_primary),
                    }
                )
            primary_digits = normalize_client_phone(c.phone)
            if primary_digits and primary_digits not in seen_digits:
                phones_list.insert(
                    0,
                    {
                        "uuid": str(c.uuid),
                        "phone": primary_digits,
                        "label": None,
                        "is_primary": True,
                    },
                )
            if not phones_list:
                # Entidades / grupos sin teléfono real no entran a la allowlist de teléfonos
                continue
            pinfo = partner_info.get(c.id)
            result.append(
                {
                    "uuid": str(c.uuid),
                    "display_name": c.display_name,
                    "primary_phone": primary_digits or phones_list[0]["phone"],
                    "phones": phones_list,
                    "preferred_pair_symbol": c.preferred_pair.pair_symbol if c.preferred_pair else None,
                    "partner_username": pinfo["username"] if pinfo else None,
                    "partner_group_name": pinfo["group_name"] if pinfo else None,
                }
            )
        return result

    def list_effective_allowed_phones(self) -> list[dict]:
        """
        Lista plana de teléfonos permitidos derivada directamente de los clientes activos
        (`is_tracked=True`, `is_blocked=False`) y todos sus teléfonos en `whatsapp_client_phones`.
        """
        seen: set[str] = set()
        entries: list[dict] = []
        for client in self.list_monitored_clients_summary():
            base_label = client.get("display_name") or client.get("partner_username")
            for p in client.get("phones", []):
                digits = p["phone"]
                if digits in seen:
                    continue
                seen.add(digits)
                extra_label = p.get("label")
                if base_label and extra_label:
                    label = f"{base_label} ({extra_label})"
                else:
                    label = base_label or extra_label
                entries.append({"phone": digits, "label": label})
        return entries

    def list_partners_summary(self) -> list[dict]:
        """Devuelve socios (miembros de fondos activos) con su teléfono principal y aliases."""
        from app.models.fund import FundGroup, FundGroupMember

        aliases_by_user: dict[int, list[dict]] = {}
        for row in self.list_partner_phones():
            aliases_by_user.setdefault(row.user_id, []).append(
                {"uuid": row.uuid, "phone": row.phone, "label": row.label}
            )

        members = (
            self.db.query(FundGroupMember)
            .join(FundGroup, FundGroupMember.group_id == FundGroup.id)
            .filter(FundGroup.is_active.is_(True))
            .all()
        )
        seen_users: dict[int, dict] = {}
        for m in members:
            if not m.user:
                continue
            if m.user_id in seen_users:
                if m.group and m.group.name not in seen_users[m.user_id]["group_name"]:
                    seen_users[m.user_id]["group_name"] += f", {m.group.name}"
                continue
            seen_users[m.user_id] = {
                "user_uuid": str(m.user.uuid),
                "username": m.user.username,
                "group_name": m.group.name if m.group else "",
                "primary_phone": m.whatsapp_phone or m.user.phone_number,
                "extra_phones": aliases_by_user.get(m.user_id, []),
            }
        return list(seen_users.values())
