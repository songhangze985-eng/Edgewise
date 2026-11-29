from __future__ import annotations

import hashlib
import json
import logging
from datetime import datetime, timezone
from typing import Any
from uuid import uuid4

from fastapi import HTTPException
from redis.asyncio import Redis

from app.core.document_updates import DocumentUpdateConflict, Unchanged, update_cached_document
from app.core.mongo_client import mongo_store
from app.core.redis_client import get_durable_json
from app.models.schemas import ResearchFollowupUpdate, UserInDB
from app.research.event_delivery import deliver_research_event
from app.research.events import user_has_research_consent
from app.services.session_access import update_accessible_session

FOLLOWUP_DELIVERIES = "research_followup_deliveries"
logger = logging.getLogger(__name__)


async def apply_research_followup(
    redis: Redis, session_id: str, user: UserInDB, payload: ResearchFollowupUpdate,
) -> dict[str, Any]:
    submission_id = payload.submission_id
    key = f"request-{submission_id}" if submission_id else f"legacy-{uuid4().hex}"
    values = payload.model_dump(exclude_none=True, exclude={"submission_id"})
    fingerprint = hashlib.sha256(json.dumps(values, sort_keys=True).encode()).hexdigest() if submission_id else None

    async def apply(session: dict[str, Any]) -> None | Unchanged[None]:
        if session.get("status") != "completed":
            raise HTTPException(status_code=400, detail="Research follow-up is only available for completed sessions")
        deliveries = session.get(FOLLOWUP_DELIVERIES) or {}
        previous = deliveries.get(key)
        if previous is not None:
            if previous["fingerprint"] != fingerprint:
                raise HTTPException(status_code=409, detail="Research follow-up submission ID was already used")
            return Unchanged(None)

        now = datetime.now(timezone.utc).isoformat()
        metadata = session.get("metadata") or {}
        path = dict(metadata.get("research_path") or {})
        events: list[tuple[str, dict[str, Any]]] = []
        if payload.viewed_feedback is True and not path.get("viewed_feedback_at"):
            path["viewed_feedback_at"] = now
            events.append(("feedback.view", {}))
        if payload.revised is not None:
            path["revised"] = payload.revised
            path["followup_submitted_at"] = now
            if payload.revised:
                events.append(("answer.revise", {}))
        if payload.declined_revision_reason is not None:
            path["declined_revision_reason"] = payload.declined_revision_reason
            events.append(("feedback.reject", {"reason": payload.declined_revision_reason}))

        if events:
            owner = await get_durable_json(redis, f"user:{session['user_id']}")
            if user_has_research_consent(owner):
                deliveries[key] = {
                    "fingerprint": fingerprint, "ts": now, "events": events,
                    "consent_cycle": owner["research_consent"].get("accepted_at"),
                }
        if submission_id and key not in deliveries:
            deliveries[key] = {"fingerprint": fingerprint}
        if deliveries:
            session[FOLLOWUP_DELIVERIES] = deliveries
        metadata["research_path"] = path
        session["metadata"] = metadata
        session["updated_at"] = now

    session, _ = await update_accessible_session(redis, session_id, user, apply)
    try:
        session = await _deliver_pending_followups(redis, session)
    except DocumentUpdateConflict:
        raise HTTPException(status_code=409, detail="Session is being updated") from None
    if session is None:
        raise HTTPException(status_code=404, detail="Session not found")
    if (session.get(FOLLOWUP_DELIVERIES) or {}).get(key, {}).get("events"):
        raise HTTPException(status_code=503, detail="Research follow-up saved, event delivery pending")
    return session_without_followup_deliveries(session)


async def replay_pending_followups(redis: Redis, user_id: str | None = None) -> None:
    filters: dict[str, Any] = {"status": "completed", FOLLOWUP_DELIVERIES: {"$exists": True}}
    if user_id is not None:
        filters["user_id"] = user_id
    async for session in mongo_store.collection("sessions").iter_documents(filters):
        try:
            await _deliver_pending_followups(redis, session)
        except Exception:
            logger.exception("Research follow-up recovery interrupted for session %s", session.get("id"))


async def _deliver_pending_followups(redis: Redis, session: dict[str, Any]) -> dict[str, Any] | None:
    completed: set[str] = set()
    for delivery_key, delivery in (session.get(FOLLOWUP_DELIVERIES) or {}).items():
        if delivery.get("events") and await _deliver_followup(redis, session, delivery_key, delivery):
            completed.add(delivery_key)

    if not completed:
        return session

    def acknowledge(current: dict[str, Any]) -> None | Unchanged[None]:
        if current.get("user_id") != session["user_id"]:
            return Unchanged(None)
        deliveries = current.get(FOLLOWUP_DELIVERIES) or {}
        pending = [key for key in completed if deliveries.get(key, {}).get("events")]
        if not pending:
            return Unchanged(None)
        for delivered_key in pending:
            entry = deliveries[delivered_key]
            if entry["fingerprint"] is None:
                del deliveries[delivered_key]
            else:
                deliveries[delivered_key] = {"fingerprint": entry["fingerprint"]}

    updated = await update_cached_document(redis, f"session:{session['id']}", acknowledge)
    if updated is None or updated[0].get("user_id") != session["user_id"]:
        return None
    return updated[0]


async def _deliver_followup(
    redis: Redis, session: dict[str, Any], key: str, delivery: dict[str, Any],
) -> bool:
    user_id, session_id = session["user_id"], session["id"]
    owner = await get_durable_json(redis, f"user:{user_id}")
    if not user_has_research_consent(owner):
        return True
    cycle = owner["research_consent"].get("accepted_at")
    if cycle != delivery["consent_cycle"]:
        return True

    for event, details in delivery["events"]:
        item = {
            "event": event, "ts": delivery["ts"],
            "props": {**details, "session_id": session_id, "_consent_accepted_at": cycle},
        }
        outcome = await deliver_research_event(
            redis, user_id, item, receipt_id=f"research:followup-event:{session_id}:{key}:{event}",
        )
        if outcome["status"] not in ("accepted", "duplicate") and outcome.get("reason") != "consent_required":
            return False
    return True


def session_without_followup_deliveries(session: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in session.items() if key != FOLLOWUP_DELIVERIES}
