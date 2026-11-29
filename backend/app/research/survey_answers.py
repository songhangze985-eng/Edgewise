"""Survey answer storage, including reads of the historical account-level formats."""

from __future__ import annotations

import hashlib
import json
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


async def save_survey_answer(
    redis: Redis, user_id: str, storage_id: str, item_id: str, record: dict[str, Any], *, receipt_id: str | None,
) -> None:
    key = survey_answers_key(storage_id)
    surveys = mongo_store.collection("surveys")
    proof_path = f"_submission_receipts.{item_id}"
    recorded_at = record.get("answered_at") or record.get("skipped_at")
    metadata = {"_cache_key": key, "_collection": "surveys", "user_id": user_id, "doc_type": "survey_answers"}
    updates = {
        **metadata, f"answers.{item_id}": record,
        proof_path: {"id": receipt_id, "recorded_at": recorded_at} if receipt_id else None,
    }
    while True:
        current = await surveys.find_one({"_id": key})
        if current is None:
            await surveys.insert_if_absent(key, metadata)
            continue
        proof = (current.get("_submission_receipts") or {}).get(item_id) or {}
        previous = _answer_proven_by_receipt(current, item_id, proof.get("id"))
        if previous is not None:
            await confirm_survey_answer(proof["id"], item_id, previous)
        # A concurrent write can install a new proof after the confirmation above.
        result = await surveys.update_one(
            {"_id": key, f"{proof_path}.id": proof.get("id"), f"{proof_path}.recorded_at": proof.get("recorded_at")},
            {"$set": updates},
            upsert=False,
        )
        if result["matched_count"]:
            break
    await redis.hset(survey_hash_key(storage_id), item_id, json.dumps(record, ensure_ascii=False))


async def confirm_survey_answer(receipt_id: str, item_id: str, record: dict[str, Any]) -> bool:
    path = f"responses.{item_id}"
    summary = {key: value for key, value in record.items() if key != "value"}
    surveys = mongo_store.collection("surveys")
    result = await surveys.update_one(
        {"_id": receipt_id, path: "processing"}, {"$set": {path: summary}}, upsert=False,
    )
    if result["matched_count"]:
        return True
    receipt = await surveys.find_one({"_id": receipt_id}) or {}
    return (receipt.get("responses") or {}).get(item_id) == summary


def _answer_proven_by_receipt(
    durable: dict[str, Any], item_id: str, receipt_id: str | None,
) -> dict[str, Any] | None:
    proof = (durable.get("_submission_receipts") or {}).get(item_id) or {}
    answer = (durable.get("answers") or {}).get(item_id) or {}
    recorded_at = answer.get("answered_at") or answer.get("skipped_at")
    if receipt_id and recorded_at and proof.get("id") == receipt_id and proof.get("recorded_at") == recorded_at:
        return answer
    return None


async def find_survey_answer_for_receipt(
    user_id: str, user_data: dict[str, Any], item_id: str, receipt_id: str,
) -> dict[str, Any] | None:
    storage_id = survey_storage_id(user_id, user_data)
    consent = user_data.get("research_consent") or {}
    surveys = mongo_store.collection("surveys")
    storage_ids = (storage_id,) if storage_id == user_id else (storage_id, user_id)
    for candidate_id in storage_ids:
        durable = await surveys.find_one({"_id": survey_answers_key(candidate_id)}) or {}
        answer = _answer_proven_by_receipt(durable, item_id, receipt_id)
        if _matches_cycle(answer, consent):
            return answer
    return None
