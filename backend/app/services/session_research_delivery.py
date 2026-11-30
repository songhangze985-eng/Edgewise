"""Record research events with practice mutations and recover their delivery."""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from inspect import isawaitable
from typing import Any, TypeVar
from uuid import uuid4

from redis.asyncio import Redis

from app.core.document_updates import Unchanged, update_cached_document
from app.core.mongo_client import mongo_store
from app.core.redis_client import get_durable_json
from app.models.schemas import UserInDB
from app.models.session_records import SESSION_RESEARCH_ACTORS, SESSION_RESEARCH_DELIVERIES
from app.research.pipeline import deliver_research_event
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
    account = await get_durable_json(redis, f"user:{user_id}")
    if not user_has_research_consent(account):
        return None
    delivery = {
        "fingerprint": fingerprint, "ts": occurred_at, "events": events,
        "consent_cycle": account["research_consent"].get("accepted_at"),
    }
    if not dispatch:
        delivery["dispatch"] = False
    return delivery


async def update_practice_with_events(
    redis: Redis, session_id: str, user: UserInDB,
    change: Callable[[dict[str, Any]], tuple[_Result, SessionEvents] | Awaitable[tuple[_Result, SessionEvents]]],
    *, dispatch: bool = False, attribute_to_actor: bool = False,
    forbidden_detail: str = "You do not have access to this session",
) -> tuple[dict[str, Any], _Result]:
    key = f"practice-{uuid4().hex}"

    async def apply(session: dict[str, Any]) -> _Result:
        result = change(session)
        response, events = await result if isawaitable(result) else result
        actor_id = user.id if attribute_to_actor else session["user_id"]
        delivery = await prepare_session_events(
            redis, actor_id, session["updated_at"], events, dispatch=dispatch,
        )
        if delivery is not None:
            if actor_id != session["user_id"]:
                delivery["user_id"] = actor_id
            deliveries = session.get(SESSION_RESEARCH_DELIVERIES) or {}
            deliveries[key] = delivery
            _save_deliveries(session, deliveries)
        return response

    session, response = await update_accessible_session(redis, session_id, user, apply, forbidden_detail=forbidden_detail)
    try:
        await deliver_pending_session_events(
            redis, session, user_id=user.id if attribute_to_actor else session["user_id"],
        )
    except Exception:
        logger.exception("Research delivery interrupted for practice session %s", session_id)
    return session, response


def _save_deliveries(session: dict[str, Any], deliveries: dict[str, Any]) -> None:
    session[SESSION_RESEARCH_DELIVERIES] = deliveries
    actors = {entry["user_id"] for entry in deliveries.values() if "user_id" in entry}
    if actors or SESSION_RESEARCH_ACTORS in session:
        session[SESSION_RESEARCH_ACTORS] = sorted(actors)


async def replay_pending_session_events(redis: Redis, user_id: str | None = None) -> None:
    filters: dict[str, Any] = {SESSION_RESEARCH_DELIVERIES: {"$exists": True, "$ne": {}}}
    scopes = ({},) if user_id is None else (
        {"user_id": user_id},
        {"user_id": {"$ne": user_id}, SESSION_RESEARCH_ACTORS: {"$in": [user_id]}},
    )
    sessions = mongo_store.collection("sessions")
    for scope in scopes:
        async for session in sessions.iter_documents({**filters, **scope}):
            try:
                await deliver_pending_session_events(redis, session, user_id=user_id)
            except Exception:
                logger.exception("Research delivery interrupted for practice session %s", session.get("id"))


async def deliver_pending_session_events(
    redis: Redis, session: dict[str, Any], *, user_id: str | None = None,
) -> dict[str, Any] | None:
    completed: set[str] = set()
    for delivery_key, delivery in (session.get(SESSION_RESEARCH_DELIVERIES) or {}).items():
        if user_id is not None and delivery.get("user_id", session["user_id"]) != user_id:
            continue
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
        _save_deliveries(current, deliveries)

    updated = await update_cached_document(redis, f"session:{session['id']}", acknowledge)
    if updated is None or updated[0].get("user_id") != session["user_id"]:
        return None
    return updated[0]


async def _deliver_batch(redis: Redis, session: dict[str, Any], key: str, delivery: dict[str, Any]) -> bool:
    user_id, session_id = delivery.get("user_id", session["user_id"]), session["id"]
    cycle = delivery["consent_cycle"]
    dispatch = delivery.get("dispatch", True)
    practice = key.startswith("practice-")
    if not practice:
        owner = await get_durable_json(redis, f"user:{user_id}")
        if not user_has_research_consent(owner) or owner["research_consent"].get("accepted_at") != cycle:
            return True

    receipt_kind = "practice-event" if practice else "followup-event"
    for event, details in delivery["events"]:
        item = {"event": event, "ts": delivery["ts"], "props": {**details, "session_id": session_id}}
        if practice:
            item["consent_cycle"] = cycle
        else:
            item["props"]["_consent_accepted_at"] = cycle
        outcome = await deliver_research_event(
            redis, user_id, item, receipt_id=f"research:{receipt_kind}:{session_id}:{key}:{event}", dispatch=dispatch,
        )
        if outcome["status"] not in ("accepted", "duplicate") and outcome.get("reason") != "consent_required":
            return False
    return True
