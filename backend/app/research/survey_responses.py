"""Commit questionnaire responses and finish their recoverable side effects."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from fastapi import HTTPException
from redis.asyncio import Redis

from app.core.redis_client import get_durable_json
from app.research.event_delivery import deliver_research_event
from app.research.events import user_has_research_consent
from app.research.keys import SURVEY_ITEMS_VERSION, survey_storage_id
from app.research.survey_answers import (
    archive_replaced_answer,
    claim_survey_answer,
    commit_survey_answer,
    confirm_survey_answer,
    publish_survey_answer_cache,
)
from app.research.survey_engine import discard_answered_survey_item, get_legacy_survey_skip_counts


async def record_survey_response(
    redis: Redis,
    user_id: str,
    item_id: str,
    *,
    value: str | int | None = None,
    skipped: bool = False,
    status_override: str | None = None,
    expected_user_data: dict[str, Any] | None = None,
    submission_receipt_id: str | None = None,
    offer_event_id: str | None = None,
) -> dict[str, Any]:
    user_data = await get_durable_json(redis, f"user:{user_id}") or {}
    consent = user_data.get("research_consent") or {}
    storage_id = survey_storage_id(user_id, user_data)
    if expected_user_data is not None and (
        not user_has_research_consent(user_data)
        or storage_id != survey_storage_id(user_id, expected_user_data)
        or consent.get("accepted_at") != (expected_user_data.get("research_consent") or {}).get("accepted_at")
    ):
        raise HTTPException(status_code=409, detail="问卷同意周期已变更，请重新打开问卷")

    if submission_receipt_id is not None:
        await claim_survey_answer(submission_receipt_id, item_id)
    await archive_replaced_answer(redis, user_id, item_id, storage_id=storage_id, consent=consent)
    now = datetime.now(timezone.utc).isoformat()
    record = {
        "status": status_override or ("no_response" if skipped else "answered"),
        "survey_version": SURVEY_ITEMS_VERSION,
        "consent_accepted_at": consent.get("accepted_at"),
    }
    if skipped:
        record["skipped_at"] = now
    else:
        record.update({"answered_at": now, "value": value})
    if offer_event_id is not None:
        record["offer_event_id"] = offer_event_id
    legacy_skip_counts = await get_legacy_survey_skip_counts(redis, storage_id) if skipped else {}
    saved = await commit_survey_answer(
        user_id, storage_id, item_id, record, consent=consent, receipt_id=submission_receipt_id,
        legacy_skip_counts=legacy_skip_counts,
    )
    if saved is None:
        raise HTTPException(status_code=503, detail="Survey submission could not be confirmed")
    if saved.effects_pending:
        await publish_survey_answer_cache(redis, storage_id, item_id)
        await _deliver_response_event(redis, user_id, item_id, saved.record, submission_receipt_id)
        await discard_answered_survey_item(redis, user_id, user_data, item_id)
    if submission_receipt_id is not None and saved.needs_confirmation:
        if not await confirm_survey_answer(submission_receipt_id, item_id, saved.record):
            raise HTTPException(status_code=503, detail="Survey submission could not be confirmed")
    return saved.record


async def _deliver_response_event(
    redis: Redis, user_id: str, item_id: str, record: dict[str, Any], receipt_id: str | None,
) -> None:
    skipped = "skipped_at" in record
    props = {
        "item_id": item_id, "survey_version": record["survey_version"],
        "_consent_accepted_at": record["consent_accepted_at"],
    }
    props.update({"status": record["status"]} if skipped else {"value": record["value"]})
    outcome = await deliver_research_event(
        redis, user_id,
        {
            "event": "survey.skip" if skipped else "survey.answer",
            "ts": record["skipped_at" if skipped else "answered_at"],
            "props": props,
        },
        receipt_id=f"research:survey-response:{receipt_id}:{item_id}" if receipt_id else None,
        dispatch=False,
    )
    if outcome["status"] not in ("accepted", "duplicate") and outcome.get("reason") != "consent_required":
        raise HTTPException(status_code=503, detail="Survey response saved, event delivery pending")
