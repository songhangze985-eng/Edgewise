"""Durable receipt and dispatch for admitted research events."""
from __future__ import annotations

import hashlib
import json
import logging
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta, timezone
from typing import Any

from redis.asyncio import Redis

from app.core.mongo_client import mongo_store
from app.research.derive import REPLAYABLE_DERIVATION_EVENTS
from app.research.events import (
    CONSENT_TRANSITION_EVENTS,
    INSTITUTIONAL_EVENTS,
    REVISION_ACTION_EVENTS,
    STORY_ACTIVITY_EVENTS,
    RecordedStreamAppend,
    StreamAppendWindowElapsed,
    append_research_event,
    find_recorded_stream_append,
    persist_stream_event,
)
from app.research.keys import event_stream_key
from app.research.survey_engine import SURVEY_COUNTER_RECEIPT_EVENTS, can_replay_survey_event

logger = logging.getLogger("app.research.events")
STREAM_APPEND_WINDOW = timedelta(days=1)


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


async def deliver_event_with_receipt(
    redis: Redis, user_id: str, item: dict[str, Any], *, receipt_id: str | None,
    dispatch: Callable[..., Awaitable[str | None]] | None,
    committed_story_event: bool = False,
) -> dict[str, Any]:
    event_name, ts, props = item["event"], item["ts"], item["props"]
    if committed_story_event and (event_name not in STORY_ACTIVITY_EVENTS or dispatch is not None):
        raise ValueError("Committed story events must be story activity appended without dispatch")
    dispatch_props = props
    unconfirmed = {"status": "retry", "reason": "processing_unconfirmed"}
    entry_id = None
    saved_append = None
    resume_survey = False
    replaying_survey = False
    repeat_derivation = False
    stream_receipt = None
    receipt_key = None
    retrying_append = False
    append_after = None
    receipts = mongo_store.collection("system_indexes")
    if receipt_id is not None:
        receipt_key = f"{receipt_id}:stream"
        fingerprint = hashlib.sha256(json.dumps(item, sort_keys=True).encode()).hexdigest()
        receipt = await receipts.find_one({"_id": receipt_id})
        created = False
        if receipt is None:
            try:
                tail = await redis.xrevrange(event_stream_key(user_id), count=1)
            except Exception:
                logger.exception("Could not read the research event stream before claiming receipt %s", receipt_id)
                return unconfirmed
            record = {
                "doc_type": "research_event_receipt",
                "fingerprint": fingerprint,
                "status": "processing",
                "phase": "awaiting_stream",
                "started_at": datetime.now(timezone.utc).isoformat(),
                "append_after": tail[0][0] if tail else "0-0",
            }
            created = await receipts.insert_if_absent(receipt_id, record)
            receipt = record if created else await receipts.find_one({"_id": receipt_id})
        if not receipt:
            return unconfirmed
        if not created:
            if receipt.get("fingerprint") != fingerprint:
                return {"status": "rejected", "reason": "event_receipt_conflict"}
            if receipt.get("status") == "accepted":
                return {"status": "duplicate", "event_id": receipt["event_id"]}
            if receipt.get("status") == "rejected":
                return {"status": "rejected", "reason": receipt["reason"]}
            if "event_consent_cycle" in receipt:
                dispatch_props = {**props, "_consent_accepted_at": receipt["event_consent_cycle"]}
            if receipt.get("phase") == "awaiting_stream":
                retrying_append = True
                append_after = receipt.get("append_after")
            elif receipt.get("phase") == "triggering_survey" and receipt.get("event_id") and can_replay_survey_event(
                event_name, counter_receipt=receipt.get("survey_counter_receipt") is True,
            ):
                entry_id = receipt["event_id"]
                resume_survey = replaying_survey = True
            elif receipt.get("phase") in ("stream_appended", "event_stored", "dispatching", "derived") and receipt.get("event_id"):
                entry_id = receipt["event_id"]
                if receipt["phase"] == "stream_appended":
                    saved_append = RecordedStreamAppend(
                        entry_id, receipt["event_timestamp"], receipt.get("event_consent_cycle"),
                    )
                resume_survey = receipt["phase"] == "derived"
                if receipt["phase"] == "dispatching":
                    restartable_revision = (
                        event_name in REVISION_ACTION_EVENTS and receipt.get("revision_counter_receipt") is True
                    )
                    if event_name not in REPLAYABLE_DERIVATION_EVENTS and not restartable_revision:
                        return unconfirmed
                    repeat_derivation = True
            else:
                return unconfirmed
        if receipt.get("phase") == "awaiting_stream":
            started_at = datetime.fromisoformat(receipt["started_at"])
            deadline = int((started_at + STREAM_APPEND_WINDOW).timestamp() * 1000)
            stream_receipt = (receipt_key, deadline)

    async def record_stream_append(event_id: str, timestamp: str, cycle: str | None) -> None:
        nonlocal dispatch_props
        dispatch_props = {**props, "_consent_accepted_at": cycle}
        if receipt_id is None:
            return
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
        if retrying_append and stream_receipt and not await redis.get(stream_receipt[0]):
            saved_append = await find_recorded_stream_append(redis, user_id, stream_receipt[0], after=append_after)
            if saved_append is not None:
                entry_id = saved_append.entry_id
                await record_stream_append(entry_id, saved_append.timestamp, saved_append.consent_cycle)
        if entry_id is None:
            has_recorded_cycle = "consent_cycle" in item
            admitted_org_event = event_name in INSTITUTIONAL_EVENTS and has_recorded_cycle
            entry_id = await append_research_event(
                redis, user_id, event_name, props=props, ts=ts,
                skip_consent_check=event_name in CONSENT_TRANSITION_EVENTS or admitted_org_event or committed_story_event,
                recorded_consent_cycle=item.get("consent_cycle"),
                require_exact_consent_cycle=has_recorded_cycle and not admitted_org_event,
                on_stream_append=record_stream_append,
                stream_receipt=stream_receipt,
            )
        elif saved_append is not None:
            await persist_stream_event(
                user_id, event_name, props, entry_id,
                saved_append.timestamp, saved_append.consent_cycle, append_receipt=receipt_key,
            )
        if entry_id and dispatch is not None:
            if receipt_id and needs_storage_checkpoint:
                await receipts.update_one(
                    {"_id": receipt_id, "phase": "stream_appended"},
                    {"$set": {"phase": "event_stored"}},
                    upsert=False,
                )
            if receipt_id and not resume_survey and not repeat_derivation:
                derivation_checkpoint: dict[str, Any] = {"phase": "dispatching"}
                if event_name in REVISION_ACTION_EVENTS:
                    derivation_checkpoint["revision_counter_receipt"] = True
                claim = await receipts.update_one(
                    {"_id": receipt_id, "status": "processing", "phase": "event_stored"},
                    {"$set": derivation_checkpoint}, upsert=False,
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
                survey_checkpoint = {"phase": "triggering_survey"}
                if event_name in SURVEY_COUNTER_RECEIPT_EVENTS:
                    survey_checkpoint["survey_counter_receipt"] = True
                claim = await receipts.update_one(
                    {"_id": receipt_id, "status": "processing", "phase": "derived"},
                    {"$set": survey_checkpoint}, upsert=False,
                )
                return bool(claim["matched_count"])

            dispatched_id = await dispatch(
                redis, user_id, event_name, props=dispatch_props, event_id=entry_id, skip_append=True,
                occurred_at=ts,
                skip_derivation=resume_survey, receipt_id=receipt_id,
                before_survey=claim_survey if receipt_id and not replaying_survey else None,
            )
            if receipt_id and not dispatched_id:
                return unconfirmed
        if entry_id:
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
