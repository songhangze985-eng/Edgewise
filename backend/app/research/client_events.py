"""Validate client events and resume their receipt through storage and dispatch."""
from __future__ import annotations

import hashlib
import json
import logging
from datetime import datetime, timedelta, timezone
from typing import Any

from pydantic import ValidationError
from redis.asyncio import Redis

from app.core.mongo_client import mongo_store
from app.core.redis_client import get_json
from app.models.schemas import ResearchClientEvent
from app.research import pipeline
from app.research.derive import counter_derivation_is_saved
from app.research.events import (
    ALLOWED_CLIENT_EVENTS,
    StreamAppendWindowElapsed,
    append_research_event,
    get_survey_offer,
    persist_stream_event,
    session_matches_consent_cycle,
    user_has_research_consent,
)

logger = logging.getLogger("app.research.events")
CLIENT_STREAM_APPEND_WINDOW = timedelta(days=1)


async def ingest_client_events(
    redis: Redis,
    user_id: str,
    events: list[Any],
    *,
    outcomes: list[dict[str, Any]] | None = None,
) -> list[str]:
    ids: list[str] = []
    for item in events:
        try:
            item = ResearchClientEvent.model_validate(item).model_dump()
        except ValidationError:
            if outcomes is not None:
                outcomes.append({"status": "rejected", "reason": "invalid_event"})
            continue
        event_name = item.get("event")
        if not event_name or event_name not in ALLOWED_CLIENT_EVENTS:
            if outcomes is not None:
                outcomes.append({"status": "rejected", "reason": "event_not_allowed"})
            continue
        props = item.get("props") if isinstance(item.get("props"), dict) else {}
        user_data = await get_json(redis, f"user:{user_id}")
        consent = (user_data or {}).get("research_consent") or {}
        if user_has_research_consent(user_data):
            cycle = props.get("_consent_accepted_at")
            if (cycle is not None and cycle != consent.get("accepted_at")) or (cycle is None and consent.get("had_declined")):
                if outcomes is not None:
                    outcomes.append({"status": "rejected", "reason": "consent_cycle_mismatch"})
                continue
            if not await session_matches_consent_cycle(redis, user_id, props, consent):
                if outcomes is not None:
                    outcomes.append({"status": "rejected", "reason": "session_outside_consent_cycle"})
                continue
        else:
            if outcomes is not None:
                outcomes.append({"status": "rejected", "reason": "consent_required"})
            continue

        if event_name == "survey.shown" and "offer_event_id" in props:
            if not await _matches_survey_offer(user_id, consent.get("accepted_at"), props):
                if outcomes is not None:
                    outcomes.append({"status": "rejected", "reason": "survey_offer_mismatch"})
                continue

        outcome = await _process_client_event(redis, user_id, item)
        if outcome.get("event_id"):
            ids.append(outcome["event_id"])
        if outcomes is not None:
            outcomes.append(outcome)
    return ids


async def _matches_survey_offer(user_id: str, cycle: str | None, props: dict[str, Any]) -> bool:
    offered = await get_survey_offer(user_id, cycle, props["offer_event_id"])
    return bool(
        offered and offered.get("item_ids") == props.get("item_ids")
        and offered.get("survey_version") == props.get("survey_version")
    )


async def get_stalled_event_receipt_counts() -> dict[str, int]:
    receipts = mongo_store.collection("system_indexes")
    cutoff = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()
    stalled = {"doc_type": "research_event_receipt", "status": "processing", "started_at": {"$lte": cutoff}}
    return {
        "stalled_total": await receipts.count_documents(stalled),
        "awaiting_stream": await receipts.count_documents({**stalled, "phase": "awaiting_stream"}),
        "awaiting_event_storage": await receipts.count_documents({**stalled, "phase": "stream_appended"}),
        "awaiting_dispatch": await receipts.count_documents({**stalled, "phase": "event_stored"}),
        "dispatch_unconfirmed": await receipts.count_documents({**stalled, "phase": "dispatching"}),
        "awaiting_survey": await receipts.count_documents({**stalled, "phase": "derived"}),
        "survey_unconfirmed": await receipts.count_documents({**stalled, "phase": "triggering_survey"}),
        "event_storage_unconfirmed": await receipts.count_documents({**stalled, "phase": "storing_event"}),
        "legacy_unknown": await receipts.count_documents({**stalled, "phase": None}),
    }


async def _process_client_event(redis: Redis, user_id: str, item: dict[str, Any]) -> dict[str, Any]:
    event_name, ts, props = item["event"], item["ts"], item["props"]
    client_id = props.get("_client_event_id")
    if client_id is not None and (not isinstance(client_id, str) or not 1 <= len(client_id) <= 80):
        return {"status": "rejected", "reason": "invalid_client_event_id"}

    unconfirmed = {"status": "retry", "reason": "processing_unconfirmed"}
    receipt_id = None
    entry_id = None
    saved_append = None
    resume_survey = False
    replay_display = False
    verify_derivation = False
    counter_saved = False
    stream_receipt = None
    receipts = mongo_store.collection("system_indexes")
    if client_id is not None:
        identity = json.dumps([user_id, client_id])
        receipt_id = "research:receipt:" + hashlib.sha256(identity.encode()).hexdigest()
        fingerprint = hashlib.sha256(json.dumps(item, sort_keys=True).encode()).hexdigest()
        started_at = datetime.now(timezone.utc)
        if not await receipts.insert_if_absent(receipt_id, {
            "doc_type": "research_event_receipt",
            "fingerprint": fingerprint,
            "status": "processing",
            "phase": "awaiting_stream",
            "started_at": started_at.isoformat(),
        }):
            receipt = await receipts.find_one({"_id": receipt_id})
            if not receipt:
                return unconfirmed
            if receipt.get("fingerprint") != fingerprint:
                return {"status": "rejected", "reason": "client_event_id_conflict"}
            if receipt.get("status") == "accepted":
                return {"status": "duplicate", "event_id": receipt["event_id"]}
            if receipt.get("status") == "rejected":
                return {"status": "rejected", "reason": receipt["reason"]}
            if receipt.get("phase") == "awaiting_stream":
                started_at = datetime.fromisoformat(receipt["started_at"])
            elif receipt.get("phase") == "triggering_survey" and event_name == "survey.shown" and receipt.get("event_id"):
                entry_id = receipt["event_id"]
                resume_survey = replay_display = True
            elif receipt.get("phase") in ("stream_appended", "event_stored", "dispatching", "derived") and receipt.get("event_id"):
                entry_id = receipt["event_id"]
                if receipt["phase"] == "stream_appended":
                    saved_append = receipt
                resume_survey = receipt["phase"] == "derived"
                verify_derivation = receipt["phase"] == "dispatching"
                counter_saved = receipt.get("counter_saved") is True
            else:
                return unconfirmed
        deadline = int((started_at + CLIENT_STREAM_APPEND_WINDOW).timestamp() * 1000)
        stream_receipt = (f"{receipt_id}:stream", deadline)

    async def record_stream_append(event_id: str, timestamp: str, cycle: str | None) -> None:
        await receipts.update_one(
            {"_id": receipt_id, "status": "processing", "phase": "awaiting_stream"},
            {"$set": {
                "event_id": event_id, "event_timestamp": timestamp, "event_consent_cycle": cycle,
                "phase": "stream_appended",
            }},
            upsert=False,
        )

    try:
        needs_storage_checkpoint = entry_id is None or saved_append is not None
        if entry_id is None:
            entry_id = await append_research_event(
                redis, user_id, event_name, props=props, ts=ts,
                on_stream_append=record_stream_append if receipt_id else None,
                stream_receipt=stream_receipt,
            )
        elif saved_append is not None:
            await persist_stream_event(
                user_id, event_name, props, entry_id,
                saved_append["event_timestamp"], saved_append.get("event_consent_cycle"),
            )
        if entry_id:
            if verify_derivation:
                if not counter_saved and not await counter_derivation_is_saved(redis, user_id, event_name, entry_id):
                    return unconfirmed
                checkpoint = await receipts.update_one(
                    {"_id": receipt_id, "status": "processing", "phase": "dispatching"},
                    {"$set": {"phase": "derived"}},
                    upsert=False,
                )
                if not checkpoint["matched_count"]:
                    return unconfirmed
                resume_survey = True
            if receipt_id and needs_storage_checkpoint:
                await receipts.update_one(
                    {"_id": receipt_id, "phase": "stream_appended"},
                    {"$set": {"phase": "event_stored"}},
                    upsert=False,
                )
            if receipt_id and not resume_survey:
                claim = await receipts.update_one(
                    {"_id": receipt_id, "status": "processing", "phase": "event_stored"},
                    {"$set": {"phase": "dispatching"}}, upsert=False,
                )
                if not claim["matched_count"]:
                    return unconfirmed

            async def claim_survey() -> bool:
                if not resume_survey:
                    checkpoint = await receipts.update_one(
                        {"_id": receipt_id, "status": "processing", "phase": "dispatching"},
                        {"$set": {"phase": "derived"}}, upsert=False,
                    )
                    if not checkpoint["matched_count"]:
                        return False
                claim = await receipts.update_one(
                    {"_id": receipt_id, "status": "processing", "phase": "derived"},
                    {"$set": {"phase": "triggering_survey"}}, upsert=False,
                )
                return bool(claim["matched_count"])

            dispatched_id = await pipeline.on_research_event(
                redis, user_id, event_name, props=props, event_id=entry_id, skip_append=True,
                skip_derivation=resume_survey, receipt_id=receipt_id,
                before_survey=claim_survey if receipt_id and not replay_display else None,
            )
            if receipt_id and not dispatched_id:
                return unconfirmed
            outcome = {"status": "accepted", "event_id": entry_id}
        else:
            outcome = {"status": "rejected", "reason": "consent_required"}
        if receipt_id:
            query = {"_id": receipt_id, "status": "processing"}
            if not entry_id:
                query["phase"] = "awaiting_stream"
            result = await receipts.update_one(query, {"$set": outcome}, upsert=False)
            if not result["matched_count"]:
                return unconfirmed
        return outcome
    except StreamAppendWindowElapsed:
        return unconfirmed
    except Exception:
        if not receipt_id:
            raise
        logger.exception("Research event processing interrupted for receipt %s", receipt_id)
        return unconfirmed
