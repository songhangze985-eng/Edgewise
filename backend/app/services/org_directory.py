"""Institution records and invitation code allocation."""

from __future__ import annotations

import secrets
from datetime import datetime, timezone
from typing import Any
from uuid import uuid4

from fastapi import HTTPException
from redis.asyncio import Redis

from app.core.mongo_client import ORG_DIRECTORY_DOC_TYPE, mongo_store
from app.core.redis_client import get_durable_json

_CATALOG_PREFIX = "org:directory:"


def _invite_code() -> str:
    return secrets.token_urlsafe(6).replace("-", "").replace("_", "")[:8].upper()


def _legacy_org_key(org_id: str) -> str:
    return f"org:{org_id}"


def _legacy_invite_key(code: str) -> str:
    return f"org:invite_code:{code}"


def _public_record(record: dict[str, Any]) -> dict[str, Any]:
    return {field: value for field, value in record.items() if not field.startswith("_")}


def _is_legacy_record(record: dict[str, Any]) -> bool:
    return bool(record.get("id")) and record["_id"] == _legacy_org_key(record["id"])


async def _legacy_code_records(code: str) -> list[dict[str, Any]]:
    return [
        _public_record(record)
        async for record in mongo_store.collection("resumes_jobs").iter_documents({"invite_code": code})
        if _is_legacy_record(record)
    ]


async def get_org(redis: Redis, org_id: str) -> dict[str, Any] | None:
    record = await mongo_store.collection("resumes_jobs").find_one({"_doc_type": ORG_DIRECTORY_DOC_TYPE, "id": org_id})
    if record is not None:
        return _public_record(record)
    historical = await get_durable_json(redis, _legacy_org_key(org_id))
    if historical and historical.get("id", org_id) == org_id:
        return {**historical, "id": org_id}
    return None


async def get_org_by_invite_code(redis: Redis, code: str) -> dict[str, Any]:
    normalized = code.strip().upper()
    if normalized:
        record = await mongo_store.collection("resumes_jobs").find_one({"_id": f"{_CATALOG_PREFIX}{normalized}"})
        if record is not None and record.get("_doc_type") == ORG_DIRECTORY_DOC_TYPE:
            return _public_record(record)

        historical = await _legacy_code_records(normalized)
        org_id = await redis.get(_legacy_invite_key(normalized))
        if org_id:
            for candidate in historical:
                if candidate["id"] == org_id:
                    return candidate
            org = await get_org(redis, org_id)
            if org is not None:
                previous_code = (org.get("invite_code") or "").strip().upper()
                if previous_code in ("", normalized):
                    return org
            elif not historical:
                raise HTTPException(status_code=404, detail="机构不存在")
        if len(historical) == 1:
            return historical[0]
    raise HTTPException(status_code=404, detail="邀请码无效")


async def create_org(
    redis: Redis,
    *,
    name: str,
    pilot_period: str,
    service_description: str,
    fee_paid: bool = False,
    invite_method: str = "admin_invite",
    human_coaching: bool = False,
    admin_user_ids: list[str] | None = None,
) -> dict[str, Any]:
    now = datetime.now(timezone.utc).isoformat()
    record = {
        "id": uuid4().hex[:16],
        "name": name.strip(),
        "pilot_period": pilot_period.strip(),
        "service_description": service_description.strip(),
        "fee_paid": bool(fee_paid),
        "invite_method": invite_method.strip() or "admin_invite",
        "human_coaching": bool(human_coaching),
        "admin_user_ids": list(admin_user_ids or []),
        "created_at": now,
        "updated_at": now,
    }
    collection = mongo_store.collection("resumes_jobs")
    for _ in range(10):
        code = _invite_code()
        if not code or await redis.exists(_legacy_invite_key(code)) or await _legacy_code_records(code):
            continue
        record["invite_code"] = code
        if await collection.insert_if_absent(f"{_CATALOG_PREFIX}{code}", {**record, "_doc_type": ORG_DIRECTORY_DOC_TYPE}):
            return record
    raise HTTPException(status_code=500, detail="Could not allocate org invite code")


async def list_orgs(redis: Redis) -> list[dict[str, Any]]:
    directory: dict[str, dict[str, Any]] = {}
    collection = mongo_store.collection("resumes_jobs")
    async for record in collection.iter_documents({"invite_code": {"$exists": True}}):
        if record.get("_doc_type") == ORG_DIRECTORY_DOC_TYPE:
            directory[record["id"]] = _public_record(record)
        elif _is_legacy_record(record):
            directory.setdefault(record["id"], _public_record(record))

    for org_id in await redis.smembers("orgs:all"):
        if org_id not in directory and (org := await get_org(redis, org_id)) is not None:
            directory[org_id] = org
    return [directory[org_id] for org_id in sorted(directory)]
