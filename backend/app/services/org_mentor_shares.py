"""Institution-scoped permission to display a member's practice summaries."""

from __future__ import annotations

from typing import Any

from fastapi import HTTPException
from redis.asyncio import Redis

from app.core.index_store import get_user_session_ids
from app.core.mongo_client import ORG_MENTOR_SHARE_DOC_TYPE, mongo_store
from app.core.redis_client import get_durable_json, get_json
from app.research.events import ORG_MENTOR_SHARE_EVENT
from app.services.org_activity_events import build_org_activity_event, publish_pending_org_activity
from app.services.org_memberships import get_org_consent


def _legacy_event_filter(user_id: str, org_id: str) -> dict[str, Any]:
    # Historical server events named the recipient institution after recording a share.
    return {
        "user_id": user_id, "event": ORG_MENTOR_SHARE_EVENT, "props.org_id": org_id,
        "_append_receipt": {"$exists": False},
    }


async def get_manual_shared_session_ids(user_id: str, org_id: str) -> set[str]:
    filters = {"doc_type": ORG_MENTOR_SHARE_DOC_TYPE, "user_id": user_id, "org_id": org_id}
    sessions = {
        record["session_id"] async for record in mongo_store.collection("system_indexes").iter_documents(filters)
    }
    history = mongo_store.collection("research_events")
    async for event in history.iter_documents(_legacy_event_filter(user_id, org_id)):
        session_id = (event.get("props") or {}).get("session_id")
        if isinstance(session_id, str) and session_id:
            sessions.add(session_id)
    return sessions


async def share_session_with_mentor(redis: Redis, user_id: str, session_id: str) -> dict[str, Any]:
    consent = await get_org_consent(redis, user_id)
    if not consent or not consent.get("org_id"):
        raise HTTPException(status_code=400, detail="尚未加入机构")
    if not consent.get("share_with_mentor"):
        raise HTTPException(status_code=400, detail="请先在机构同意中开启与指导者分享")

    session = await get_durable_json(redis, f"session:{session_id}")
    if not session or session.get("user_id") != user_id:
        raise HTTPException(status_code=404, detail="会话不存在")

    org_id = consent["org_id"]
    shares = mongo_store.collection("system_indexes")
    share_id = f"org:mentor-share:{org_id}:{user_id}:{session_id}"
    share = await shares.find_one({"_id": share_id})
    if share is None:
        historical = await mongo_store.collection("research_events").find_one({
            **_legacy_event_filter(user_id, org_id), "props.session_id": session_id,
        })
        event = None
        if historical is None:
            event = await build_org_activity_event(redis, user_id, ORG_MENTOR_SHARE_EVENT, {
                "org_id": org_id, "session_id": session_id, "share_scope": consent.get("share_scope"),
            })
        await shares.insert_if_absent(share_id, {
            "doc_type": ORG_MENTOR_SHARE_DOC_TYPE, "org_id": org_id, "user_id": user_id, "session_id": session_id,
            "event": event, "event_pending": event is not None,
        })
        share = await shares.find_one({"_id": share_id})
        if share is None:
            raise HTTPException(status_code=503, detail="会话分享状态待确认")
    await publish_pending_org_activity(redis, share)
    return {"session_id": session_id, "shared": True}


async def get_mentor_visible_sessions(
    redis: Redis, user_id: str, consent: dict[str, Any],
) -> list[dict[str, Any]]:
    if not consent.get("share_with_mentor"):
        return []
    include_all_completed = consent.get("share_scope") == "all"
    if include_all_completed:
        session_ids = await get_user_session_ids(redis, user_id, start=0, stop=49)
    else:
        session_ids = sorted(await get_manual_shared_session_ids(user_id, consent["org_id"]))
    sessions = []
    for session_id in session_ids:
        session = await get_json(redis, f"session:{session_id}")
        if session and session.get("user_id") == user_id and (
            not include_all_completed or session.get("status") == "completed"
        ):
            sessions.append(session)
    return sessions
