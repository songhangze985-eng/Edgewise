"""Create and edit a user's interview schedule."""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any
from uuid import uuid4

from fastapi import HTTPException, status
from redis.asyncio import Redis
from redis.exceptions import RedisError

from app.core.document_updates import DocumentUpdateConflict, Unchanged, update_document
from app.core.mongo_client import mongo_store
from app.core.schedule_store import (
    list_schedule_records, load_schedule, remove_legacy_schedule, schedule_key, schedule_time_score,
)
from app.core.storage_keys import SCHEDULE_DOC_TYPE
from app.services.job_service import get_job_for_user

logger = logging.getLogger(__name__)

SCHEDULE_STAGES = (
    "测评",
    "AI面试",
    "笔试",
    "一面",
    "二面",
    "主管面",
    "HR面",
    "谈薪",
)

SCHEDULE_RESULTS = ("待定", "通过", "未通过", "放弃")


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _time_fields(at: str) -> dict[str, Any]:
    value = at.strip()
    if not value:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Interview time is required")
    try:
        score = schedule_time_score(value)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid datetime") from exc
    return {"at": value, "at_score": score}


def _company(value: str) -> str:
    company = value.strip()
    if not company:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Company is required")
    return company


def _stage(value: str) -> str:
    stage = value.strip()
    if stage not in SCHEDULE_STAGES:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid stage")
    return stage


def _result(value: str) -> str:
    if value not in SCHEDULE_RESULTS:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid result")
    return value


def _public_view(record: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": record["id"],
        "company": record.get("company") or "",
        "stage": record.get("stage") or "",
        "at": record.get("at") or "",
        "job_id": record.get("job_id") or None,
        "result": record.get("result") or "待定",
        "note": record.get("note") or "",
        "created_at": record.get("created_at") or "",
        "updated_at": record.get("updated_at") or "",
    }


def _require_owner(row: dict[str, Any] | None, user_id: str) -> dict[str, Any]:
    if row is None or row.get("deleted") is True:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Schedule entry not found")
    if row.get("user_id") != user_id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Access denied")
    return row


async def create_schedule(
    redis: Redis,
    user_id: str,
    *,
    company: str,
    stage: str,
    at: str,
    job_id: str | None = None,
    result: str = "待定",
    note: str | None = None,
) -> dict[str, Any]:
    name = _company(company or "")
    stage_val = _stage(stage or "")
    result_val = _result(result or "待定")
    time_fields = _time_fields(at or "")
    if job_id:
        await get_job_for_user(redis, user_id, job_id)

    schedule_id = uuid4().hex
    now = _now_iso()
    record = {
        "doc_type": SCHEDULE_DOC_TYPE,
        "id": schedule_id,
        "user_id": user_id,
        "company": name,
        "stage": stage_val,
        **time_fields,
        "job_id": job_id or "",
        "result": result_val,
        "note": (note or "").strip(),
        "created_at": now,
        "updated_at": now,
    }

    await mongo_store.upsert_by_cache_key(schedule_key(schedule_id), record)
    return _public_view(record)


async def list_schedules(user_id: str) -> list[dict[str, Any]]:
    return [_public_view(row) for row in await list_schedule_records(user_id)]


async def update_schedule(
    redis: Redis,
    user_id: str,
    schedule_id: str,
    *,
    company: str | None = None,
    stage: str | None = None,
    at: str | None = None,
    job_id: str | None = None,
    clear_job_id: bool = False,
    result: str | None = None,
    note: str | None = None,
) -> dict[str, Any]:
    _require_owner(await load_schedule(redis, schedule_id), user_id)
    updates: dict[str, Any] = {}
    if company is not None:
        updates["company"] = _company(company)
    if stage is not None:
        updates["stage"] = _stage(stage)
    if at is not None:
        updates.update(_time_fields(at))
    if clear_job_id:
        updates["job_id"] = ""
    elif job_id is not None:
        if job_id:
            await get_job_for_user(redis, user_id, job_id)
        updates["job_id"] = job_id
    if result is not None:
        updates["result"] = _result(result)
    if note is not None:
        updates["note"] = note.strip()

    def apply(row):
        _require_owner(row, user_id)
        if not updates:
            return Unchanged(None)
        row.update(updates, updated_at=_now_iso())

    try:
        updated = await update_document(redis, schedule_key(schedule_id), apply)
    except DocumentUpdateConflict:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Schedule entry is being updated") from None
    return _public_view(_require_owner(updated[0] if updated else None, user_id))


async def delete_schedule(redis: Redis, user_id: str, schedule_id: str) -> None:
    _require_owner(await load_schedule(redis, schedule_id), user_id)

    def erase(row):
        _require_owner(row, user_id)
        row.clear()
        row["deleted"] = True

    try:
        deleted = await update_document(redis, schedule_key(schedule_id), erase)
    except DocumentUpdateConflict:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Schedule entry is being updated") from None
    if deleted is None:
        _require_owner(None, user_id)
    try:
        await remove_legacy_schedule(redis, user_id, schedule_id)
    except RedisError:
        logger.warning("Legacy schedule %s will be removed during migration", schedule_id, exc_info=True)
