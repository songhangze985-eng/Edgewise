from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from typing import Any
from uuid import uuid4

from fastapi import HTTPException
from redis.asyncio import Redis

from app.core.document_updates import DocumentUpdateConflict, Unchanged
from app.models.schemas import ResearchFollowupUpdate, UserInDB
from app.models.session_records import SESSION_RESEARCH_DELIVERIES, session_without_research_deliveries
from app.services.session_access import update_accessible_session
from app.services.session_research_delivery import (
    deliver_pending_session_events, prepare_session_events,
)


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
        deliveries = session.get(SESSION_RESEARCH_DELIVERIES) or {}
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

        delivery = await prepare_session_events(redis, session["user_id"], now, events, fingerprint=fingerprint)
        if delivery is not None:
            deliveries[key] = delivery
        if submission_id and key not in deliveries:
            deliveries[key] = {"fingerprint": fingerprint}
        if deliveries:
            session[SESSION_RESEARCH_DELIVERIES] = deliveries
        metadata["research_path"] = path
        session["metadata"] = metadata
        session["updated_at"] = now

    session, _ = await update_accessible_session(redis, session_id, user, apply)
    try:
        session = await deliver_pending_session_events(redis, session, user_id=session["user_id"])
    except DocumentUpdateConflict:
        raise HTTPException(status_code=409, detail="Session is being updated") from None
    if session is None:
        raise HTTPException(status_code=404, detail="Session not found")
    if (session.get(SESSION_RESEARCH_DELIVERIES) or {}).get(key, {}).get("events"):
        raise HTTPException(status_code=503, detail="Research follow-up saved, event delivery pending")
    return session_without_research_deliveries(session)
