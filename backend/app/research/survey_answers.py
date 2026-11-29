"""Survey answer storage, including reads of the historical account-level formats."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Any

from redis.asyncio import Redis

from app.core.mongo_client import mongo_store
from app.core.redis_client import get_durable_json
from app.research.keys import survey_answers_key, survey_hash_key, survey_storage_id


def _matches_cycle(answer: Any, consent: dict[str, Any]) -> bool:
    if not isinstance(answer, dict):
        return False
    cycle = answer.get("consent_accepted_at")
    if cycle is None:
        return not consent.get("had_declined")
    return cycle == consent.get("accepted_at")


async def _read_answer_map(
    redis: Redis, storage_id: str, *, legacy_user: bool = False,
) -> dict[str, Any]:
    key = survey_answers_key(storage_id)
    doc = await mongo_store.find_by_cache_key(key)
    if doc is None and legacy_user:
        legacy = await mongo_store.list_collection_docs(
            "surveys", {"user_id": storage_id, "item_id": {"$exists": True}}, limit=10000,
        )
        answers = {
            item["item_id"]: {k: v for k, v in item.items() if k not in ("user_id", "item_id")}
            for item in legacy if item.get("item_id") and item.get("status")
        }
        if answers:
            await mongo_store.collection("surveys").insert_if_absent(key, {
                "_cache_key": key, "_collection": "surveys", "user_id": storage_id,
                "doc_type": "survey_answers", "answers": answers,
            })
            doc = await mongo_store.find_by_cache_key(key)

    result = {}
    for item_id, value in (await redis.hgetall(survey_hash_key(storage_id))).items():
        try:
            result[item_id] = json.loads(value)
        except (json.JSONDecodeError, TypeError):
            continue
    result.update((doc or {}).get("answers") or {})
    return result


async def _answers_for_scope(
    redis: Redis, user_id: str, storage_id: str,
) -> dict[str, Any]:
    answers = await _read_answer_map(redis, user_id, legacy_user=True)
    if storage_id != user_id:
        answers.update(await _read_answer_map(redis, storage_id))
    return answers


async def get_survey_answers(
    redis: Redis, user_id: str, *, user_data: dict[str, Any] | None = None,
) -> dict[str, Any]:
    if user_data is None:
        user_data = await get_durable_json(redis, f"user:{user_id}") or {}
    consent = user_data.get("research_consent") or {}
    answers = await _answers_for_scope(redis, user_id, survey_storage_id(user_id, user_data))
    return {item_id: answer for item_id, answer in answers.items() if _matches_cycle(answer, consent)}


async def get_survey_answer(
    redis: Redis, user_id: str, item_id: str, *, storage_id: str, consent: dict[str, Any],
) -> dict[str, Any] | None:
    answer = (await _answers_for_scope(redis, user_id, storage_id)).get(item_id)
    if answer is None:
        answer = await mongo_store.find_by_cache_key(f"survey:answer:{user_id}:{item_id}")
        if _matches_cycle(answer, consent):
            await redis.hset(survey_hash_key(storage_id), item_id, json.dumps(answer, ensure_ascii=False))
    return answer if _matches_cycle(answer, consent) else None


async def archive_replaced_answer(
    redis: Redis, user_id: str, item_id: str, *, storage_id: str, consent: dict[str, Any],
) -> None:
    if storage_id != user_id:
        return
    previous = (await _read_answer_map(redis, user_id, legacy_user=True)).get(item_id)
    if previous is None:
        previous = await mongo_store.find_by_cache_key(f"survey:answer:{user_id}:{item_id}")
    if previous is not None and not _matches_cycle(previous, consent):
        snapshot = {"user_id": user_id, "survey_item": item_id, "answer": previous, "doc_type": "survey_answer_archive"}
        digest = hashlib.sha256(json.dumps(snapshot, sort_keys=True).encode()).hexdigest()
        await mongo_store.collection("surveys").insert_if_absent(f"survey:archive:{digest}", snapshot)


async def get_survey_skip_counts(storage_id: str) -> dict[str, int]:
    doc = await mongo_store.collection("surveys").find_one({"_id": survey_answers_key(storage_id)}) or {}
    return doc.get("_skip_counts") or {}


MAX_CONSECUTIVE_SKIPS = 2


@dataclass(frozen=True)
class SavedSurveyAnswer:
    record: dict[str, Any]
    effects_pending: bool
    needs_confirmation: bool = True


def _answer_proven_by_receipt(
    durable: dict[str, Any], item_id: str, receipt_id: str | None,
) -> SavedSurveyAnswer | None:
    proof = (durable.get("_submission_receipts") or {}).get(item_id) or {}
    answer = (durable.get("answers") or {}).get(item_id) or {}
    recorded_at = answer.get("answered_at") or answer.get("skipped_at")
    if receipt_id and recorded_at and proof.get("id") == receipt_id and proof.get("recorded_at") == recorded_at:
        return SavedSurveyAnswer(answer, proof.get("effects_pending") is True)
    return None


def _answer_from_receipt(receipt: dict, item_id: str, value: Any) -> SavedSurveyAnswer | None:
    saved = (receipt.get("responses") or {}).get(item_id)
    if not isinstance(saved, dict):
        return None
    record = {key: item for key, item in saved.items() if key != "_effects_pending"}
    if "answered_at" in record:
        record["value"] = value
    pending = saved.get("_effects_pending") is True
    return SavedSurveyAnswer(record, pending, needs_confirmation=pending)


async def claim_survey_answer(receipt_id: str, item_id: str) -> None:
    path = f"responses.{item_id}"
    await mongo_store.collection("surveys").update_one(
        {"_id": receipt_id, path: None},
        {"$set": {path: "processing", f"_replayable_items.{item_id}": True}},
        upsert=False,
    )


async def commit_survey_answer(
    user_id: str, storage_id: str, item_id: str, record: dict[str, Any], *,
    consent: dict[str, Any], receipt_id: str | None, legacy_skip_counts: dict[str, int],
) -> SavedSurveyAnswer | None:
    key = survey_answers_key(storage_id)
    surveys = mongo_store.collection("surveys")
    proof_path = f"_submission_receipts.{item_id}"
    count_path = f"_skip_counts.{item_id}"
    recorded_at = record.get("answered_at") or record.get("skipped_at")
    metadata = {"_cache_key": key, "_collection": "surveys", "user_id": user_id, "doc_type": "survey_answers"}
    while True:
        current = await surveys.find_one({"_id": key})
        if receipt_id is not None:
            receipt = await surveys.find_one({"_id": receipt_id}) or {}
            saved = _answer_from_receipt(receipt, item_id, record.get("value"))
            if saved is not None:
                return saved
            saved = _answer_proven_by_receipt(current or {}, item_id, receipt_id)
            if saved and _matches_cycle(saved.record, consent):
                return saved
            if storage_id != user_id:
                legacy = await surveys.find_one({"_id": survey_answers_key(user_id)}) or {}
                saved = _answer_proven_by_receipt(legacy, item_id, receipt_id)
                if saved and _matches_cycle(saved.record, consent):
                    return saved
            if not (receipt.get("_replayable_items") or {}).get(item_id):
                # Old processing receipts can be replayed only if the answer was saved.
                return None
        if current is None:
            await surveys.insert_if_absent(key, metadata)
            continue

        proof = (current.get("_submission_receipts") or {}).get(item_id) or {}
        previous = _answer_proven_by_receipt(current, item_id, proof.get("id"))
        if previous is not None:
            if previous.effects_pending:
                await _write_survey_receipt(proof["id"], item_id, previous.record, effects_pending=True)
            else:
                await confirm_survey_answer(proof["id"], item_id, previous.record)

        # Guard the proof being replaced and the count used to determine refusal.
        query = {"_id": key, f"{proof_path}.id": proof.get("id"), f"{proof_path}.recorded_at": proof.get("recorded_at")}
        updates = {
            **metadata, proof_path: (
                {"id": receipt_id, "recorded_at": recorded_at, "effects_pending": True} if receipt_id else None
            ),
        }
        answer = record
        if "skipped_at" in record:
            counts = current.get("_skip_counts")
            if counts is None:
                count = int(legacy_skip_counts.get(item_id) or 0) + 1
                query["_skip_counts"] = None
                updates["_skip_counts"] = {**legacy_skip_counts, item_id: count}
            else:
                previous_count = counts.get(item_id)
                count = int(previous_count or 0) + 1
                query[count_path] = previous_count
                updates[count_path] = count
            if count >= MAX_CONSECUTIVE_SKIPS:
                answer = {**record, "status": "declined"}
        updates[f"answers.{item_id}"] = answer
        result = await surveys.update_one(query, {"$set": updates}, upsert=False)
        if result["matched_count"]:
            return SavedSurveyAnswer(answer, True)


async def publish_survey_answer_cache(redis: Redis, storage_id: str, item_id: str) -> None:
    doc = await mongo_store.find_by_cache_key(survey_answers_key(storage_id)) or {}
    record = (doc.get("answers") or {}).get(item_id)
    if record is not None:
        await redis.hset(survey_hash_key(storage_id), item_id, json.dumps(record, ensure_ascii=False))


async def _write_survey_receipt(
    receipt_id: str, item_id: str, record: dict[str, Any], *, effects_pending: bool,
) -> bool:
    path = f"responses.{item_id}"
    summary = {key: value for key, value in record.items() if key != "value"}
    if effects_pending:
        summary["_effects_pending"] = True
    surveys = mongo_store.collection("surveys")
    result = await surveys.update_one(
        {"_id": receipt_id, path: "processing"}, {"$set": {path: summary}}, upsert=False,
    )
    if effects_pending or result["matched_count"]:
        return bool(result["matched_count"])
    result = await surveys.update_one(
        {"_id": receipt_id, f"{path}._effects_pending": True}, {"$set": {path: summary}}, upsert=False,
    )
    if result["matched_count"]:
        return True
    receipt = await surveys.find_one({"_id": receipt_id}) or {}
    return (receipt.get("responses") or {}).get(item_id) == summary


async def confirm_survey_answer(receipt_id: str, item_id: str, record: dict[str, Any]) -> bool:
    return await _write_survey_receipt(receipt_id, item_id, record, effects_pending=False)
