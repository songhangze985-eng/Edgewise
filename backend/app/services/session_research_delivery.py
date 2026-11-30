"""Record research events with practice mutations and recover their delivery."""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any, TypeVar
from uuid import uuid4

from redis.asyncio import Redis

from app.core.document_updates import Unchanged, update_cached_document
from app.core.mongo_client import mongo_store
from app.core.redis_client import get_durable_json
from app.models.schemas import UserInDB
from app.models.session_records import SESSION_RESEARCH_DELIVERIES
from app.research.event_delivery import deliver_research_event
from app.research.events import user_has_research_consent
from app.services.session_access import update_accessible_session

_Result = TypeVar("_Result")
SessionEvents = list[tuple[str, dict[str, Any]]]
logger = logging.getLogger(__name__)


async def prepare_session_events(
    redis: Redis, user_id: str, occurred_at: str, events: SessionEvents,
    *, fingerprint: str | None = None, dispatch: bool = True,
) -> dict[str, Any] | None:
    if not events:
        return None
    owner = await get_durable_json(redis, f"user:{user_id}")
    if not user_has_research_consent(owner):
        return None
    delivery = {
        "fingerprint": fingerprint, "ts": occurred_at, "events": events,
        "consent_cycle": owner["research_consent"].get("accepted_at"),
    }
    if not dispatch:
        delivery["dispatch"] = False
    return delivery


async def update_practice_with_events(
    redis: Redis, session_id: str, user: UserInDB,
    change: Callable[[dict[str, Any]], tuple[_Result, SessionEvents]],
) -> _Result:
    key = f"practice-{uuid4().hex}"

    async def apply(session: dict[str, Any]) -> _Result:
        response, events = change(session)
        delivery = await prepare_session_events(
            redis, session["user_id"], session["updated_at"], events, dispatch=False,
        )
        if delivery is not None:
            deliveries = session.get(SESSION_RESEARCH_DELIVERIES) or {}
            deliveries[key] = delivery
            session[SESSION_RESEARCH_DELIVERIES] = deliveries
        return response

    session, response = await update_accessible_session(redis, session_id, user, apply)
    try:
        await deliver_pending_session_events(redis, session)
    except Exception:
        logger.exception("Research delivery interrupted for practice session %s", session_id)
    return response


async def replay_pending_session_events(redis: Redis, user_id: str | None = None) -> None:
    filters: dict[str, Any] = {SESSION_RESEARCH_DELIVERIES: {"$exists": True, "$ne": {}}}
    if user_id is not None:
        filters["user_id"] = user_id
    async for session in mongo_store.collection("sessions").iter_documents(filters):
        try:
            await deliver_pending_session_events(redis, session)
        except Exception:
            logger.exception("Research delivery interrupted for practice session %s", session.get("id"))


async def deliver_pending_session_events(redis: Redis, session: dict[str, Any]) -> dict[str, Any] | None:
    completed: set[str] = set()
    for delivery_key, delivery in (session.get(SESSION_RESEARCH_DELIVERIES) or {}).items():
        if delivery.get("events") and await _deliver_batch(redis, session, delivery_key, delivery):
            completed.add(delivery_key)

    if not completed:
        return session

    def acknowledge(current: dict[str, Any]) -> None | Unchanged[None]:
        if current.get("user_id") != session["user_id"]:
            return Unchanged(None)
        deliveries = current.get(SESSION_RESEARCH_DELIVERIES) or {}
        pending = [key for key in completed if deliveries.get(key, {}).get("events")]
        if not pending:
            return Unchanged(None)
        for key in pending:
            fingerprint = deliveries[key]["fingerprint"]
            if fingerprint is None:
                del deliveries[key]
            else:
                deliveries[key] = {"fingerprint": fingerprint}

    updated = await update_cached_document(redis, f"session:{session['id']}", acknowledge)
    if updated is None or updated[0].get("user_id") != session["user_id"]:
        return None
    return updated[0]


async def _deliver_batch(redis: Redis, session: dict[str, Any], key: str, delivery: dict[str, Any]) -> bool:
    user_id, session_id = session["user_id"], session["id"]
    cycle = delivery["consent_cycle"]
    dispatch = delivery.get("dispatch", True)
    if dispatch:
        owner = await get_durable_json(redis, f"user:{user_id}")
        if not user_has_research_consent(owner) or owner["research_consent"].get("accepted_at") != cycle:
            return True

    receipt_kind = "followup-event" if dispatch else "practice-event"
    for event, details in delivery["events"]:
        item = {"event": event, "ts": delivery["ts"], "props": {**details, "session_id": session_id}}
        if dispatch:
            item["props"]["_consent_accepted_at"] = cycle
        else:
            item["consent_cycle"] = cycle
        outcome = await deliver_research_event(
            redis, user_id, item, receipt_id=f"research:{receipt_kind}:{session_id}:{key}:{event}", dispatch=dispatch,
        )
        if outcome["status"] not in ("accepted", "duplicate") and outcome.get("reason") != "consent_required":
            return False
    return True
