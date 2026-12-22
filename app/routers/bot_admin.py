"""Router de administración para configurar y monitorear el bot de WhatsApp."""

from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Response, status
from sqlalchemy.orm import Session

from app.core.dependencies import get_moderator_user
from app.database.connection import get_db
from app.models.user import User
from app.repositories.bot_config_repository import BotConfigRepository
from app.schemas.bot_config import (
    AdminBotActionRequest,
    AdminBotActionResponse,
    AdminBotConfigResponse,
    AdminBotConfigUpdateRequest,
    AllowedPhoneEntry,
    MonitoredClientSummary,
    PartnerExtraPhoneCreateRequest,
    PartnerExtraPhoneResponse,
    PartnerSummaryResponse,
)

HEARTBEAT_STALE_SECONDS = 90

router = APIRouter(prefix="/admin/bot", tags=["Bot Admin"])


def _build_admin_response(repo: BotConfigRepository) -> AdminBotConfigResponse:
    cfg = repo.get_or_create_config()
    now = datetime.now(timezone.utc)
    hb = cfg.last_heartbeat_at
    if hb is not None and hb.tzinfo is None:
        hb = hb.replace(tzinfo=timezone.utc)

    is_stale = hb is None or (now - hb).total_seconds() > HEARTBEAT_STALE_SECONDS
    effective_status = "OFFLINE" if is_stale else cfg.connection_status
    qr_code = cfg.qr_code if (not is_stale and effective_status == "QR_READY") else None

    monitored = [
        MonitoredClientSummary(**item)
        for item in repo.list_monitored_clients_summary()
    ]
    allowed = [
        AllowedPhoneEntry(phone=e["phone"], label=e.get("label"))
        for e in repo.list_effective_allowed_phones()
    ]
    partners = [PartnerSummaryResponse(**p) for p in repo.list_partners_summary()]

    return AdminBotConfigResponse(
        is_paused=bool(cfg.is_paused),
        monitor_mode=cfg.monitor_mode,
        allowed_phones=allowed,
        monitored_clients=monitored,
        monitor_groups=bool(cfg.monitor_groups),
        connection_status=cfg.connection_status,
        effective_status=effective_status,
        qr_code=qr_code,
        qr_updated_at=cfg.qr_updated_at if qr_code else None,
        connected_phone=cfg.connected_phone,
        last_heartbeat_at=cfg.last_heartbeat_at,
        pending_command=cfg.pending_command,
        updated_at=cfg.updated_at,
        partners=partners,
    )


@router.get("/config", response_model=AdminBotConfigResponse)
def get_admin_bot_config(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_moderator_user),
):
    repo = BotConfigRepository(db)
    return _build_admin_response(repo)


@router.patch("/config", response_model=AdminBotConfigResponse)
def update_admin_bot_config(
    payload: AdminBotConfigUpdateRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_moderator_user),
):
    repo = BotConfigRepository(db)
    try:
        repo.update_config(
            is_paused=payload.is_paused,
            monitor_mode=payload.monitor_mode,
            allowed_phones=(
                [item.model_dump() for item in payload.allowed_phones]
                if payload.allowed_phones is not None
                else None
            ),
            monitor_groups=payload.monitor_groups,
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))
    return _build_admin_response(repo)


@router.post("/actions", response_model=AdminBotActionResponse)
def trigger_bot_action(
    payload: AdminBotActionRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_moderator_user),
):
    repo = BotConfigRepository(db)
    try:
        cfg = repo.enqueue_command(payload.action)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))
    return AdminBotActionResponse(pending_command=cfg.pending_command)


@router.post(
    "/partners/{user_uuid}/phones",
    response_model=PartnerExtraPhoneResponse,
    status_code=status.HTTP_201_CREATED,
)
def add_partner_extra_phone(
    user_uuid: str,
    payload: PartnerExtraPhoneCreateRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_moderator_user),
):
    repo = BotConfigRepository(db)
    user = repo.get_user_by_uuid(user_uuid)
    if user is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Usuario no encontrado")
    try:
        row = repo.add_partner_phone(user.id, payload.phone, payload.label)
    except ValueError as exc:
        msg = str(exc)
        code = (
            status.HTTP_409_CONFLICT
            if "ya está registrado" in msg or "ya es el número principal" in msg
            else status.HTTP_400_BAD_REQUEST
        )
        raise HTTPException(status_code=code, detail=msg)
    return PartnerExtraPhoneResponse(uuid=row.uuid, phone=row.phone, label=row.label)


@router.delete(
    "/partners/{user_uuid}/phones/{phone_uuid}",
    status_code=status.HTTP_204_NO_CONTENT,
)
def delete_partner_extra_phone(
    user_uuid: str,
    phone_uuid: str,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_moderator_user),
):
    repo = BotConfigRepository(db)
    user = repo.get_user_by_uuid(user_uuid)
    if user is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Usuario no encontrado")
    deleted = repo.delete_partner_phone(user.id, phone_uuid)
    if not deleted:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Teléfono no encontrado")
    return Response(status_code=status.HTTP_204_NO_CONTENT)
