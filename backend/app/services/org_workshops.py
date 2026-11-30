"""Institution workshops and their durable completion records."""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any
from uuid import uuid4

from fastapi import HTTPException
from redis.asyncio import Redis

from app.core.mongo_client import ORG_WORKSHOP_COMPLETION_DOC_TYPE, key_to_collection_and_id, mongo_store
from app.core.redis_client import get_durable_json, get_json, set_json
from app.research.event_delivery import deliver_research_event
from app.research.events import WORKSHOP_COMPLETED_EVENT, user_has_research_consent
from app.services.org_directory import get_org
from app.services.org_memberships import is_org_member

_WORKSHOP_MODES = frozenset({"revision", "pair"})
_WORKSHOP_PREFIX = "org:workshop:"
logger = logging.getLogger(__name__)


def _legacy_completion_key(workshop_id: str) -> str:
    return f"{_WORKSHOP_PREFIX}{workshop_id}:completed"


async def add_workshop(
    redis: Redis,
    org_id: str,
    *,
    title: str,
    description: str,
    mode: str,
    task_slug: str = "",
) -> dict[str, Any]:
    if not await get_org(redis, org_id):
        raise HTTPException(status_code=404, detail="机构不存在")
    if mode not in _WORKSHOP_MODES:
        raise HTTPException(status_code=400, detail="无效的工作坊模式")
    workshop_id = uuid4().hex[:12]
    workshop = {
        "id": workshop_id,
        "org_id": org_id,
        "title": title.strip(),
        "description": description.strip(),
        "mode": mode,
        "task_slug": task_slug.strip(),
        "created_at": datetime.now(timezone.utc).isoformat(),
    }
    await set_json(redis, f"{_WORKSHOP_PREFIX}{workshop_id}", workshop)
    return workshop


async def get_org_workshops(redis: Redis, org_id: str) -> list[dict[str, Any]]:
    collection, _ = key_to_collection_and_id(_WORKSHOP_PREFIX)
    stored: dict[str, dict[str, Any]] = {}
    async for workshop in mongo_store.collection(collection).iter_documents({"org_id": org_id}):
        document_id = workshop["_id"]
        if isinstance(document_id, str) and document_id.startswith(_WORKSHOP_PREFIX):
            workshop_id = document_id.removeprefix(_WORKSHOP_PREFIX)
            stored[workshop_id] = {**workshop, "id": workshop_id}

    legacy_order: dict[str, dict[str, Any]] = {}
    for workshop_id in await redis.lrange(f"org:{org_id}:workshops", 0, -1):
        if workshop_id in legacy_order:
            continue
        workshop = stored.pop(workshop_id, None)
        if workshop is None:
            workshop = await get_json(redis, f"{_WORKSHOP_PREFIX}{workshop_id}")
        if workshop and workshop.get("org_id") in (None, org_id):
            legacy_order[workshop_id] = {**workshop, "id": workshop_id}

    return [*legacy_order.values(), *sorted(stored.values(), key=lambda row: (row.get("created_at") or "", row["id"]))]


async def get_workshop_completions(
    redis: Redis, org_id: str, workshop_ids: list[str], *, user_id: str | None = None,
) -> set[tuple[str, str]]:
    if not workshop_ids:
        return set()
    filters: dict[str, Any] = {
        "doc_type": ORG_WORKSHOP_COMPLETION_DOC_TYPE, "org_id": org_id, "workshop_id": {"$in": workshop_ids},
    }
    if user_id is not None:
        filters["user_id"] = user_id
    completions = {
        (row["workshop_id"], row["user_id"])
        async for row in mongo_store.collection("system_indexes").iter_documents(filters)
    }
    for workshop_id in workshop_ids:
        legacy_key = _legacy_completion_key(workshop_id)
        if user_id is None:
            completions.update((workshop_id, member_id) for member_id in await redis.smembers(legacy_key))
        elif (workshop_id, user_id) not in completions and await redis.sismember(legacy_key, user_id):
            completions.add((workshop_id, user_id))
    return completions


async def complete_workshop(redis: Redis, user_id: str, workshop_id: str) -> dict[str, Any]:
    workshop = await get_durable_json(redis, f"{_WORKSHOP_PREFIX}{workshop_id}")
    if not workshop:
        raise HTTPException(status_code=404, detail="工作坊不存在")
    org_id = workshop.get("org_id")
    if not org_id or not await is_org_member(redis, org_id, user_id):
        raise HTTPException(status_code=403, detail="仅机构成员可标记完成")

    completions = mongo_store.collection("system_indexes")
    completion_id = f"org:workshop-completion:{workshop_id}:{user_id}"
    completion = await completions.find_one({"_id": completion_id})
    if completion is None:
        event = None
        if not await redis.sismember(_legacy_completion_key(workshop_id), user_id):
            account = await get_durable_json(redis, f"user:{user_id}")
            cycle = account["research_consent"].get("accepted_at") if user_has_research_consent(account) else None
            event = {
                "event": WORKSHOP_COMPLETED_EVENT,
                "ts": datetime.now(timezone.utc).isoformat(),
                "consent_cycle": cycle,
                "props": {"org_id": org_id, "workshop_id": workshop_id, "mode": workshop.get("mode")},
            }
        await completions.insert_if_absent(completion_id, {
            "doc_type": ORG_WORKSHOP_COMPLETION_DOC_TYPE, "org_id": org_id, "workshop_id": workshop_id,
            "user_id": user_id, "event": event, "event_pending": event is not None,
        })
        completion = await completions.find_one({"_id": completion_id})
        if completion is None:
            raise HTTPException(status_code=503, detail="工作坊完成状态待确认")
    if completion["event_pending"]:
        await _publish_completion(redis, completion)
    return {"workshop_id": workshop_id, "completed": True}


async def _publish_completion(redis: Redis, completion: dict[str, Any]) -> None:
    try:
        outcome = await deliver_research_event(
            redis, completion["user_id"], completion["event"],
            receipt_id=f"research:{completion['_id']}", dispatch=False,
        )
        if outcome["status"] in ("accepted", "duplicate"):
            await mongo_store.collection("system_indexes").update_one(
                {"_id": completion["_id"], "event_pending": True},
                {"$set": {"event": None, "event_pending": False}}, upsert=False,
            )
    except Exception:
        logger.exception("Workshop completion event remains pending for %s", completion["_id"])


async def replay_pending_workshop_completions(redis: Redis, user_id: str | None = None) -> None:
    filters: dict[str, Any] = {"doc_type": ORG_WORKSHOP_COMPLETION_DOC_TYPE, "event_pending": True}
    if user_id is not None:
        filters["user_id"] = user_id
    async for completion in mongo_store.collection("system_indexes").iter_documents(filters):
        await _publish_completion(redis, completion)
