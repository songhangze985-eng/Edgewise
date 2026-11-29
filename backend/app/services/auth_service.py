from __future__ import annotations

from datetime import datetime, timezone
from typing import Any
from uuid import uuid4

from fastapi import HTTPException, status
from redis.asyncio import Redis

from app.config import settings
from app.core.document_updates import update_cached_document
from app.core.index_store import index_user_registration, lookup_user_id_by_email
from app.core.redis_client import get_json, set_json
from app.core.security import create_access_token, hash_password, verify_password
from app.models.schemas import TokenResponse, UserInDB, UserLogin, UserPublic, UserRegister
from app.services.referral_service import ensure_user_invite_code
from app.research.pipeline import emit_server_event

DEFAULT_TIER = "Free"
DEFAULT_TIER_LABEL = "青铜免费版"
DEFAULT_CREDITS = 500


def _normalize_email(email: str) -> str:
    normalized = email.strip().lower()
    if "@" not in normalized or normalized.startswith("@") or normalized.endswith("@"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid email address",
        )
    return normalized


def _build_initials(name: str) -> str:
    compact_name = "".join(name.strip().split())
    if not compact_name:
        return "EW"
    return compact_name[:2].upper()


def _user_record_for_model(user_data: dict[str, Any]) -> dict[str, Any]:
    allowed = set(UserInDB.model_fields.keys())
    return {key: user_data[key] for key in allowed if key in user_data}


def _to_public_user(user_data: dict[str, Any]) -> UserPublic:
    allowed = set(UserPublic.model_fields.keys())
    public_payload = {key: user_data[key] for key in allowed if key in user_data}
    return UserPublic.model_validate(public_payload)


async def get_user_by_id(redis: Redis, user_id: str) -> UserInDB | None:
    user_data = await get_json(redis, f"user:{user_id}")
    if user_data is None:
        return None
    return UserInDB.model_validate(_user_record_for_model(user_data))


async def get_user_by_email(redis: Redis, email: str) -> UserInDB | None:
    normalized_email = _normalize_email(email)
    user_id = await lookup_user_id_by_email(redis, normalized_email)
    if not user_id:
        return None
    return await get_user_by_id(redis, user_id)


async def register_user(redis: Redis, payload: UserRegister) -> UserPublic:
    normalized_email = _normalize_email(payload.email)
    existing_user = await lookup_user_id_by_email(redis, normalized_email)
    if existing_user:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Email already registered",
        )

    name = payload.name.strip()
    if not name:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Name cannot be empty",
        )

    now = datetime.now(timezone.utc).isoformat()
    user_id = uuid4().hex

    user_record = {
        "id": user_id,
        "email": normalized_email,
        "name": name,
        "initials": _build_initials(name),
        "tier": DEFAULT_TIER,
        "tier_label": DEFAULT_TIER_LABEL,
        "credits": DEFAULT_CREDITS,
        "join_date": now[:10],
        "is_admin": False,
        "created_at": now,
        "updated_at": now,
        "password_hash": hash_password(payload.password),
    }

    await set_json(redis, f"user:{user_id}", user_record)
    await index_user_registration(redis, user_id=user_id, email=normalized_email)
    user_record = await ensure_user_invite_code(redis, user_record)
    await emit_server_event(redis, user_id, "auth.register", {"email_domain": normalized_email.split("@")[-1]})

    return _to_public_user(user_record)


async def authenticate_user(redis: Redis, payload: UserLogin) -> TokenResponse:
    user = await get_user_by_email(redis, payload.email)
    if user is None or not verify_password(payload.password, user.password_hash):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Incorrect email or password",
        )

    token, _ = create_access_token(
        subject=user.id,
        email=user.email,
        is_admin=user.is_admin,
    )

    user_record = await get_json(redis, f"user:{user.id}")
    if user_record is None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="User not found")
    await ensure_user_invite_code(redis, user_record)

    def record_login(record: dict[str, Any]) -> None:
        record["updated_at"] = datetime.now(timezone.utc).isoformat()

    updated = await update_cached_document(redis, f"user:{user.id}", record_login)
    if updated is None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="User not found")
    user_record, _, _ = updated

    return TokenResponse(
        access_token=token,
        expires_in=settings.JWT_EXPIRE_MINUTES * 60,
        user=_to_public_user(user_record),
    )


async def invalidate_token(redis: Redis, token_payload: dict[str, Any]) -> None:
    jti = token_payload.get("jti")
    exp = token_payload.get("exp")
    if not jti or not exp:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Token payload is missing required claims",
        )

    now_timestamp = int(datetime.now(timezone.utc).timestamp())
    ttl = max(int(exp) - now_timestamp, 1)
    await redis.set(f"token:blacklist:{jti}", "1", ex=ttl)
