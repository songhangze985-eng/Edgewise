from __future__ import annotations

from datetime import datetime, timezone
from typing import Any
from uuid import uuid4

from redis.asyncio import Redis

from app.core.document_updates import update_cached_document
from app.core.mongo_client import mongo_store
from app.core.redis_client import get_durable_json, get_json, refresh_json_cache
from app.core.storage_keys import EXPERIENCE_KEY_PREFIX
from app.data.question_difficulty import DIFFICULTY_LABELS
from app.research.events import append_research_event
from app.services.experience_sanitize import strip_private_contact, validate_experience_payload

_REDIS_REVIEW_QUEUE = "experiences:pending"


def _experience_key(experience_id: str) -> str:
    return EXPERIENCE_KEY_PREFIX + experience_id


def _public_questions(raw: list[Any]) -> list[str]:
    out: list[str] = []
    for item in raw or []:
        text = strip_private_contact(str(item).strip())
        if text:
            out.append(text)
    return out


def _serialize_public(record: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": record["id"],
        "company": record.get("company") or "",
        "role": record.get("role") or "",
        "stage": record.get("stage") or "",
        "date_month": record.get("date_month") or "",
        "questions": _public_questions(record.get("questions") or []),
        "status": record.get("status") or "pending",
        "created_at": record.get("created_at") or "",
        "approved_at": record.get("approved_at"),
    }


def _serialize_pending(record: dict[str, Any]) -> dict[str, Any]:
    return {**_serialize_public(record), "author_id": record.get("author_id")}


async def create_experience(
    redis: Redis,
    user_id: str,
    *,
    company: str,
    role: str,
    stage: str,
    date_month: str,
    questions: list[str],
) -> dict[str, Any]:
    cleaned_questions = [strip_private_contact(q.strip()) for q in questions if q and q.strip()]
    if len(cleaned_questions) < 1:
        raise ValueError("questions_required")
    validate_experience_payload(
        company=company,
        role=role,
        stage=stage,
        date_month=date_month,
        questions=cleaned_questions,
    )
    now = datetime.now(timezone.utc).isoformat()
    experience_id = uuid4().hex[:16]
    record = {
        "id": experience_id,
        "company": strip_private_contact(company.strip()),
        "role": strip_private_contact(role.strip()),
        "stage": strip_private_contact(stage.strip()),
        "date_month": strip_private_contact(date_month.strip()),
        "questions": cleaned_questions,
        "status": "pending",
        "author_id": user_id,
        "created_at": now,
        "updated_at": now,
        "approved_at": None,
        "review_note": None,
    }
    key = _experience_key(experience_id)
    await mongo_store.upsert_by_cache_key(key, record)
    await refresh_json_cache(redis, key)
    await redis.zadd(_REDIS_REVIEW_QUEUE, {experience_id: datetime.fromisoformat(now).timestamp()})
    await append_research_event(
        redis,
        user_id,
        "experience.submitted",
        props={"experience_id": experience_id, "question_count": len(cleaned_questions)},
        skip_consent_check=True,
    )
    return _serialize_public(record)


async def get_experience_record(redis: Redis, experience_id: str) -> dict[str, Any] | None:
    return await get_durable_json(redis, _experience_key(experience_id))


async def get_experience_for_viewer(
    redis: Redis,
    experience_id: str,
    *,
    viewer_id: str | None,
    is_admin: bool,
) -> dict[str, Any] | None:
    record = await get_experience_record(redis, experience_id)
    if not record:
        return None
    status = record.get("status") or "pending"
    if status != "approved":
        if not is_admin and record.get("author_id") != viewer_id:
            return None
    return _serialize_public(record)


async def _list_by_status(status: str, *, date_field: str, limit: int) -> list[dict[str, Any]]:
    # ':' and ';' are adjacent, so this range selects only the existing experience keys.
    return await mongo_store.collection("resumes_jobs").find_many(
        {"_id": {"$gte": EXPERIENCE_KEY_PREFIX, "$lt": EXPERIENCE_KEY_PREFIX[:-1] + ";"}, "status": status},
        sort=((date_field, -1), ("_id", -1)), limit=limit,
    )


async def list_approved_experiences(
    *,
    company: str | None = None,
    role: str | None = None,
    stage: str | None = None,
    limit: int = 100,
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    company_q = (company or "").strip().lower()
    role_q = (role or "").strip().lower()
    stage_q = (stage or "").strip().lower()
    for record in await _list_by_status("approved", date_field="approved_at", limit=limit):
        if company_q and company_q not in (record.get("company") or "").lower():
            continue
        if role_q and role_q not in (record.get("role") or "").lower():
            continue
        if stage_q and stage_q not in (record.get("stage") or "").lower():
            continue
        rows.append(_serialize_public(record))
    return rows


async def list_pending_experiences(*, limit: int = 50) -> list[dict[str, Any]]:
    records = await _list_by_status("pending", date_field="created_at", limit=limit)
    return [_serialize_pending(record) for record in records]


async def list_redis_pending_experiences(redis: Redis, *, limit: int = 50) -> list[dict[str, Any]]:
    """Read the compatibility queue for standalone Autoloop deployments with only Redis access."""
    ids = await redis.zrevrange(_REDIS_REVIEW_QUEUE, 0, limit - 1)
    rows: list[dict[str, Any]] = []
    for experience_id in ids:
        record = await get_json(redis, _experience_key(experience_id))
        if not record or record.get("status") != "pending":
            continue
        rows.append(_serialize_pending(record))
    return rows


async def review_experience(
    redis: Redis,
    admin_id: str,
    experience_id: str,
    *,
    decision: str,
    note: str | None = None,
) -> dict[str, Any]:
    now = datetime.now(timezone.utc).isoformat()

    def apply(record):
        if record.get("status") != "pending":
            raise ValueError("not_pending")
        if decision not in ("approved", "rejected"):
            raise ValueError("invalid_decision")
        record["status"] = decision
        if decision == "approved":
            record["approved_at"] = now
        record.update(review_note=(note or "").strip() or None, reviewed_by=admin_id, updated_at=now)

    updated = await update_cached_document(redis, _experience_key(experience_id), apply)
    if updated is None:
        raise ValueError("not_found")
    await redis.zrem(_REDIS_REVIEW_QUEUE, experience_id)
    return _serialize_public(updated[0])


def build_experience_practice_rounds(prompts: list[str]) -> list[dict[str, Any]]:
    questions: list[dict[str, Any]] = []
    for index, raw in enumerate(prompts[:8]):
        title = strip_private_contact(str(raw).strip())
        if not title:
            continue
        questions.append(
            {
                "id": f"exp-practice-{index}",
                "title": title,
                "type": "general",
                "category": "面经",
                "difficulty": DIFFICULTY_LABELS["medium"],
            }
        )
    if not questions:
        return []
    return [
        {
            "name": "面经练习",
            "index": 0,
            "questions": questions,
        }
    ]
