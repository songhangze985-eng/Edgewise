from __future__ import annotations

import csv
import hashlib
import io
import json
import random
from datetime import datetime, timedelta, timezone
from typing import Any
from uuid import uuid4

from fastapi import HTTPException, status
from redis.asyncio import Redis

from app.core.document_updates import DocumentUpdateConflict, Unchanged, update_cached_document
from app.core.index_store import get_all_user_ids, get_user_session_ids, index_add_user_session
from app.core.mongo_client import mongo_store
from app.core.redis_client import get_json, refresh_json_cache, set_json
from app.data.posttest_probes import POSTTEST_PROBES
from app.models.schemas import (
    ExperimentAssignmentView,
    ExperimentFactorsView,
    ResearchConsentUpdate,
    ResearchConsentView,
    ResearchExperimentContext,
    ResearchInviteView,
    ResearchPosttestStatus,
    UserInDB,
)
from app.research.admin_stats.privacy import export_user_pseudonym
from app.research.blind_review import enqueue_posttest_for_blind_review, get_posttest_review_export
from app.research.auto_fields import set_auto_fields
from app.research.events import current_cycle_posttest_dates
from app.research.pipeline import emit_server_event
from app.research.survey_engine import clear_survey_on_withdraw
from app.services.referral_reward_service import apply_experiment_referral_incentive
from app.services.session_access import require_accessible_session
from app.services.referral_service import ensure_user_invite_code

PRODUCT_VERSION = "1.0.0-mvp"
RESEARCH_CONSENT_VERSION = "2026-11-03-full"
EXPERIMENT_ARMS = ("00", "01", "10", "11")
POSTTEST_DAYS = 7
FOLLOWUP_TASK_DAYS = 14

TOUCHPOINT_KEYS = (
    "utm_source",
    "utm_medium",
    "utm_campaign",
    "entry",
    "task_id",
    "entry_channel",
    "experiment_arm",
)


def user_research_eligible(user_data: dict[str, Any]) -> bool:
    consent = user_data.get("research_consent") or {}
    return bool(consent.get("accepted") and not consent.get("withdrawn_at"))


def parse_experiment_arm(arm: str) -> dict[str, Any]:
    normalized = arm.strip()
    if normalized not in EXPERIMENT_ARMS:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="experiment_arm must be one of 00, 01, 10, 11",
        )
    return {
        "arm": normalized,
        "factors": {
            "continuity": int(normalized[0]),
            "participation": int(normalized[1]),
        },
    }


_ASSIGN_ARM_LUA = """
local prior = redis.call('GET', KEYS[5])
if prior then return {string.sub(prior, 1, 2), string.sub(prior, 4)} end
if redis.call('EXISTS', KEYS[6]) == 0 then
    for i = 1, 4 do
        local current = tonumber(redis.call('GET', KEYS[i]) or '0')
        local restored = tonumber(ARGV[i + 6])
        redis.call('SET', KEYS[i], math.max(current, restored))
    end
    redis.call('SET', KEYS[6], '1')
else
    for i = 1, 4 do
        if redis.call('EXISTS', KEYS[i]) == 0 then return {'__COUNTS_MISSING__', ''} end
    end
end
local selected = ARGV[1]
local source = ARGV[2]
if selected == '' then
    local best = nil
    for i = 3, 6 do
        local arm = ARGV[i]
        local count = tonumber(redis.call('GET', 'research:arm_count:' .. arm) or '0')
        if best == nil or count < best then
            selected, best = arm, count
        end
    end
end
redis.call('INCR', 'research:arm_count:' .. selected)
redis.call('SET', KEYS[5], selected .. '|' .. source)
return {selected, source}
"""


async def _pick_balanced_arm(redis: Redis, user_id: str, *, override_arm: str | None, source: str) -> tuple[str, str]:
    arms = list(EXPERIMENT_ARMS)
    random.shuffle(arms)
    keys = [f"research:arm_count:{arm}" for arm in EXPERIMENT_ARMS]
    keys.append(f"research:arm_assignment:{user_id}")
    keys.append("research:arm_counts:initialized")
    restored = [0, 0, 0, 0]
    if not await redis.exists(keys[5]):
        users = mongo_store.collection("users")
        restored = [await users.count_documents({"experiment_assignment.arm": arm}) for arm in EXPERIMENT_ARMS]
    arm, assigned_source = await redis.eval(_ASSIGN_ARM_LUA, len(keys), *keys, override_arm or "", source, *arms, *restored)
    if arm == "__COUNTS_MISSING__":
        raise HTTPException(status_code=503, detail="Experiment counts are incomplete; recovery is required")
    return str(arm), str(assigned_source)


def _assignment_record(arm: str, *, source: str, assigned_at: str) -> dict[str, Any]:
    parsed = parse_experiment_arm(arm)
    return {
        "arm": parsed["arm"],
        "factors": parsed["factors"],
        "assigned_at": assigned_at,
        "source": source,
    }


def _schedule_research_dates(assigned_at: str) -> tuple[str, str]:
    assigned_dt = datetime.fromisoformat(assigned_at.replace("Z", "+00:00"))
    posttest = assigned_dt + timedelta(days=POSTTEST_DAYS)
    followup = assigned_dt + timedelta(days=FOLLOWUP_TASK_DAYS)
    return posttest.isoformat(), followup.isoformat()


async def assign_experiment_arm(
    redis: Redis,
    user_id: str,
    *,
    override_arm: str | None = None,
    source: str = "random_balanced",
) -> dict[str, Any]:
    selected: dict[str, Any] | None = None

    async def change(record: dict[str, Any]) -> bool | Unchanged[bool]:
        nonlocal selected
        now = datetime.now(timezone.utc).isoformat()
        new_assignment = not (record.get("experiment_assignment") or {}).get("arm")
        if new_assignment:
            if selected is None:
                override = override_arm.strip() if override_arm else None
                if override is not None:
                    parse_experiment_arm(override)
                arm, origin = await _pick_balanced_arm(
                    redis, user_id, override_arm=override,
                    source="query_override" if override_arm else source,
                )
                selected = _assignment_record(arm, source=origin, assigned_at=now)
            record["experiment_assignment"] = selected
            posttest_due, followup_due = _schedule_research_dates(selected["assigned_at"])
            record["posttest_due_at"] = posttest_due
            record["followup_task_due_at"] = followup_due
        assigned_incentive = apply_experiment_referral_incentive(record, now)
        if not (new_assignment or assigned_incentive):
            return Unchanged(False)
        record["updated_at"] = now
        return new_assignment

    updated = await update_cached_document(redis, f"user:{user_id}", change)
    if updated is None:
        raise HTTPException(status_code=404, detail="User not found")
    record, new_assignment, _ = updated
    assignment = record["experiment_assignment"]
    if new_assignment:
        await emit_server_event(
            redis, user_id, "research.arm.assigned",
            {"arm": assignment["arm"], "factors": assignment["factors"]},
        )
    return assignment


async def accelerate_research_dates(redis: Redis, user_id: str) -> dict[str, Any] | None:
    def change(record: dict[str, Any]) -> None:
        now = datetime.now(timezone.utc).isoformat()
        record["posttest_due_at"] = now
        record["followup_task_due_at"] = now
        record["updated_at"] = now

    updated = await update_cached_document(redis, f"user:{user_id}", change)
    return updated[0] if updated is not None else None


def experiment_participation_mode(user_data: dict[str, Any]) -> str | None:
    assignment = user_data.get("experiment_assignment") or {}
    factors = assignment.get("factors") or {}
    participation = factors.get("participation")
    if participation == 0:
        return "demo"
    if participation == 1:
        return "active"
    return None


def experiment_task_continuity(user_data: dict[str, Any]) -> str | None:
    assignment = user_data.get("experiment_assignment") or {}
    factors = assignment.get("factors") or {}
    continuity = factors.get("continuity")
    if continuity == 1:
        return "linked"
    if continuity == 0:
        return "free"
    return None


def extract_touchpoint(client_metadata: dict[str, Any]) -> dict[str, Any]:
    nested = client_metadata.get("touchpoint")
    if isinstance(nested, dict):
        source = {**nested}
    else:
        source = {}
    for key in TOUCHPOINT_KEYS:
        if key in client_metadata and client_metadata[key] is not None:
            source[key] = client_metadata[key]
    research_touchpoint = client_metadata.get("research_touchpoint")
    if isinstance(research_touchpoint, dict):
        for key, value in research_touchpoint.items():
            if value is not None:
                source[key] = value
    return {key: source[key] for key in TOUCHPOINT_KEYS if source.get(key) is not None}


def build_session_research_metadata(
    user_data: dict[str, Any],
    client_metadata: dict[str, Any] | None = None,
) -> dict[str, Any]:
    client_metadata = client_metadata or {}
    touchpoint = extract_touchpoint(client_metadata)
    now = datetime.now(timezone.utc).isoformat()
    task_id = touchpoint.get("task_id") or client_metadata.get("task_id")
    entry_channel = touchpoint.get("entry_channel") or touchpoint.get("entry") or touchpoint.get("utm_source")
    meta: dict[str, Any] = {
        "research_eligible": user_research_eligible(user_data),
        "product_version": PRODUCT_VERSION,
        "research_path": {"started_at": now},
    }
    if touchpoint:
        meta["touchpoint"] = touchpoint
    if task_id:
        meta["task_id"] = task_id
    if entry_channel:
        meta["entry_channel"] = entry_channel

    assignment = user_data.get("experiment_assignment") or {}
    arm = touchpoint.get("experiment_arm") or assignment.get("arm")
    if arm:
        meta["experiment_arm"] = arm

    source = client_metadata.get("source") or client_metadata.get("research_session_source")
    if source:
        meta["source"] = source

    participation_mode = client_metadata.get("participation_mode") or experiment_participation_mode(user_data)
    if client_metadata.get("participation_mode"):
        participation_mode = client_metadata["participation_mode"]
    elif source == "day14_voluntary":
        participation_mode = "active"
    elif source == "research_posttest":
        participation_mode = "active"

    if participation_mode:
        meta["participation_mode"] = participation_mode

    task_continuity = client_metadata.get("task_continuity") or experiment_task_continuity(user_data)
    if task_continuity:
        meta["task_continuity"] = task_continuity

    if client_metadata.get("counts_toward_activation") is not None:
        meta["counts_toward_activation"] = client_metadata["counts_toward_activation"]
    elif source == "day14_voluntary":
        meta["counts_toward_activation"] = True
    elif source == "research_posttest":
        meta["counts_toward_activation"] = False
    elif source == "experiment_assigned_practice" or participation_mode == "demo":
        meta["counts_toward_activation"] = False
    else:
        meta["counts_toward_activation"] = True

    if user_data.get("referred_by"):
        meta["referred_by"] = user_data["referred_by"]
    if user_data.get("invite_code"):
        meta["invite_code"] = user_data["invite_code"]
    if user_data.get("referral_incentive"):
        meta["referral_incentive"] = user_data["referral_incentive"]

    if client_metadata.get("posttest_probe_id"):
        meta["posttest_probe_id"] = client_metadata["posttest_probe_id"]
        meta["posttest"] = True

    return meta


def merge_client_metadata_for_session(
    user_data: dict[str, Any],
    client_metadata: dict[str, Any],
) -> dict[str, Any]:
    research_fields = build_session_research_metadata(user_data, client_metadata)
    reserved = set(TOUCHPOINT_KEYS) | {"touchpoint", "research_touchpoint", "task_id", "entry_channel"}
    passthrough = {k: v for k, v in client_metadata.items() if k not in reserved}
    return {**passthrough, **research_fields}


async def get_research_consent(redis: Redis, user: UserInDB) -> ResearchConsentView:
    user_data = await get_json(redis, f"user:{user.id}")
    if user_data is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")
    consent = user_data.get("research_consent")
    if not consent:
        return ResearchConsentView(
            accepted=None,
            accepted_at=None,
            withdrawn_at=None,
            version=RESEARCH_CONSENT_VERSION,
        )
    return ResearchConsentView.model_validate(
        {
            "accepted": consent.get("accepted"),
            "accepted_at": consent.get("accepted_at"),
            "withdrawn_at": consent.get("withdrawn_at"),
            "had_declined": consent.get("had_declined"),
            "version": consent.get("version", RESEARCH_CONSENT_VERSION),
        }
    )


async def set_research_consent(
    redis: Redis,
    user: UserInDB,
    payload: ResearchConsentUpdate,
) -> ResearchConsentView:
    key = f"user:{user.id}"
    if payload.accepted:
        user_data = await get_json(redis, key)
        if user_data is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")
        user_data = await ensure_user_invite_code(redis, user_data)
        if payload.experiment_arm or not user_data.get("experiment_assignment"):
            await assign_experiment_arm(
                redis,
                user.id,
                override_arm=payload.experiment_arm,
                source="query_override" if payload.experiment_arm else "consent_accept",
            )

    def change(record: dict[str, Any]) -> dict[str, Any]:
        now = datetime.now(timezone.utc).isoformat()
        previous = record.get("research_consent") or {}
        cycle = previous.get("accepted_at") if payload.accepted and user_research_eligible(record) else None
        had_declined = bool(previous.get("had_declined")) or previous.get("accepted") is False
        consent = {
            "accepted": payload.accepted,
            "accepted_at": cycle or now,
            "version": RESEARCH_CONSENT_VERSION,
            "had_declined": had_declined or not payload.accepted,
            "withdrawn_at": None if payload.accepted else now,
        }
        record["research_consent"] = consent
        record["updated_at"] = now
        return consent

    try:
        updated = await update_cached_document(redis, key, change)
    except DocumentUpdateConflict:
        raise HTTPException(status_code=409, detail="User is being updated") from None
    if updated is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")
    _, consent_record, _ = updated

    from app.research.admin_stats.cache import invalidate_stats_cache

    await invalidate_stats_cache(redis)

    if payload.accepted:
        await emit_server_event(redis, user.id, "research.consent.granted", {"version": RESEARCH_CONSENT_VERSION})
    else:
        await emit_server_event(redis, user.id, "research.consent.withdrawn", {})
        await clear_survey_on_withdraw(redis, user.id)

    return ResearchConsentView.model_validate(consent_record)


async def get_experiment_context(redis: Redis, user: UserInDB) -> ResearchExperimentContext:
    user_data = await get_json(redis, f"user:{user.id}")
    if user_data is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")

    assignment_raw = user_data.get("experiment_assignment")
    assignment = None
    if assignment_raw:
        assignment = ExperimentAssignmentView.model_validate(
            {
                **assignment_raw,
                "factors": ExperimentFactorsView.model_validate(assignment_raw.get("factors") or {}),
            }
        )

    continuity_prefill: dict[str, Any] = {}
    anchor = user_data.get("continuity_anchor") or {}
    if anchor:
        continuity_prefill = {
            "difficulty": anchor.get("difficulty"),
            "position": anchor.get("position"),
            "question_ids": anchor.get("question_ids"),
            "task_id": anchor.get("task_id"),
            "topic": anchor.get("topic"),
        }

    return ResearchExperimentContext(
        assignment=assignment,
        participation_mode=experiment_participation_mode(user_data),
        task_continuity=experiment_task_continuity(user_data),
        continuity_prefill=continuity_prefill,
        experiment_practice_completed=bool(user_data.get("experiment_practice_completed_at")),
    )


def _parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def open_day14_followup(user_data: dict[str, Any], at: datetime) -> dict[str, str] | None:
    if not user_research_eligible(user_data):
        return None
    consent = user_data["research_consent"].get("accepted_at")
    due = user_data.get("followup_task_due_at")
    try:
        if datetime.fromisoformat(consent) <= datetime.fromisoformat(due) <= at:
            return {"consent_accepted_at": consent, "due_at": due}
    except (TypeError, ValueError):
        pass
    return None


def _pick_posttest_probe(user_data: dict[str, Any]) -> dict[str, str]:
    user_hash = int(hashlib.sha256(user_data["id"].encode()).hexdigest(), 16)
    return POSTTEST_PROBES[user_hash % len(POSTTEST_PROBES)]


async def get_posttest_status(
    redis: Redis,
    user: UserInDB,
    *,
    accelerate: bool = False,
) -> ResearchPosttestStatus:
    user_data = await _read_posttest_user(redis, user.id)
    if user_data is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")

    if not user_research_eligible(user_data):
        return ResearchPosttestStatus()

    if accelerate:
        user_data = await accelerate_research_dates(redis, user.id)
        if user_data is None or not user_research_eligible(user_data):
            return ResearchPosttestStatus()

    return _posttest_status(user_data)


def _posttest_status(user_data: dict[str, Any]) -> ResearchPosttestStatus:
    now = datetime.now(timezone.utc)
    due_at = _parse_iso(user_data.get("posttest_due_at"))
    completed_at = user_data.get("posttest_completed_at")

    due = bool(due_at and now >= due_at and not completed_at)
    completed = bool(completed_at)
    followup_open = open_day14_followup(user_data, now) is not None

    probe = _pick_posttest_probe(user_data) if due and not completed else None

    return ResearchPosttestStatus(
        due=due,
        overdue=due,
        completed=completed,
        due_at=user_data.get("posttest_due_at"),
        completed_at=completed_at,
        followup_task_open=followup_open,
        followup_task_due_at=user_data.get("followup_task_due_at"),
        probe=probe,
    )


async def _read_posttest_user(redis: Redis, user_id: str) -> dict[str, Any] | None:
    key = f"user:{user_id}"
    record = await mongo_store.find_by_cache_key(key)
    return record if record is not None else await get_json(redis, key)


def _require_posttest_cycle(user: dict[str, Any] | None, cycle: str | None) -> dict[str, Any]:
    record = user or {}
    consent = record.get("research_consent") or {}
    if not user_research_eligible(record) or consent.get("accepted_at") != cycle:
        raise HTTPException(status_code=409, detail="后测所属同意周期已变更")
    return consent


async def _finish_posttest_submission(
    redis: Redis, session: dict[str, Any], answer: str, cycle: str | None,
) -> dict[str, Any]:
    user_id, session_id = session["user_id"], session["id"]
    key = f"user:{user_id}"
    latest = await _read_posttest_user(redis, user_id) or {}
    consent = _require_posttest_cycle(latest, cycle)
    if latest.get("posttest_session_id") != session_id:
        completed_at = session["completed_at"]
        await index_add_user_session(redis, user_id, session_id, datetime.fromisoformat(completed_at).timestamp())
        await enqueue_posttest_for_blind_review(
            redis, user_id, answer, posttest_session_id=session_id, consent=consent,
        )
        await set_auto_fields(
            redis, user_id, {"J1": answer, "posttest_answer": answer, "posttest_status": "done"}, consent=consent,
        )

        def complete(record: dict[str, Any]) -> None | Unchanged[None]:
            _require_posttest_cycle(record, cycle)
            if record.get("posttest_session_id") == session_id:
                return Unchanged(None)
            record["posttest_completed_at"] = completed_at
            record["posttest_session_id"] = session_id
            record["updated_at"] = datetime.now(timezone.utc).isoformat()

        saved = await update_cached_document(redis, key, complete)
        if saved is None:
            _require_posttest_cycle(None, cycle)

    cached = await get_json(redis, key) or {}
    if cached.get("posttest_session_id") != session_id:
        await refresh_json_cache(redis, key)
    await mongo_store.collection("system_indexes").update_one(
        {"_id": f"research:posttest-submission:{user_id}", "session_id": session_id,
         "status": {"$ne": "completed"}},
        {"$set": {"status": "completed"}},
        upsert=False,
    )
    return session


async def _saved_posttest_session(user_id: str, receipt: dict[str, Any]) -> dict[str, Any] | None:
    session_id = receipt["session_id"]
    session = await mongo_store.find_by_cache_key(f"session:{session_id}")
    if (
        session and session.get("id") == session_id and session.get("user_id") == user_id
        and session.get("type") == "research_posttest" and session.get("status") == "completed"
        and session.get("completed_at") == receipt["started_at"]
    ):
        return session
    return None


async def get_stalled_posttest_receipt_counts() -> dict[str, int]:
    counts = {"stalled_total": 0, "session_unconfirmed": 0, "resumable": 0, "consent_unavailable": 0}
    cutoff = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()
    receipts = mongo_store.collection("system_indexes")
    async for receipt in receipts.iter_documents({
        "doc_type": "posttest_submission_receipt",
        "status": {"$ne": "completed"},
        "started_at": {"$lte": cutoff},
    }):
        user_id = receipt["user_id"]
        user = await mongo_store.find_by_cache_key(f"user:{user_id}") or {}
        if user.get("posttest_session_id") == receipt["session_id"]:
            continue
        counts["stalled_total"] += 1
        if not user_research_eligible(user) or user["research_consent"].get("accepted_at") != receipt["consent_accepted_at"]:
            counts["consent_unavailable"] += 1
        elif await _saved_posttest_session(user_id, receipt) is not None:
            counts["resumable"] += 1
        else:
            counts["session_unconfirmed"] += 1
    return counts


async def _resume_posttest_submission(
    redis: Redis, user_id: str, receipt: dict[str, Any] | None, fingerprint: str, answer: str,
) -> dict[str, Any]:
    user_data = await _read_posttest_user(redis, user_id) or {}
    if not user_research_eligible(user_data):
        raise HTTPException(status_code=403, detail="Research consent required")
    if receipt is not None:
        cycle = (user_data.get("research_consent") or {}).get("accepted_at")
        if receipt["consent_accepted_at"] != cycle or receipt["fingerprint"] != fingerprint:
            raise HTTPException(status_code=409, detail="已有不同的后测提交")
        session = await _saved_posttest_session(user_id, receipt)
        if session is not None:
            return await _finish_posttest_submission(redis, session, answer, cycle)
    raise HTTPException(status_code=503, detail="暂无法确认后测是否已保存")


async def submit_posttest_answer(
    redis: Redis,
    user: UserInDB,
    answer: str,
) -> dict[str, Any]:
    user_data = await _read_posttest_user(redis, user.id)
    if user_data is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")
    if not user_research_eligible(user_data):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Research consent required")
    trimmed = answer.strip()
    fingerprint = hashlib.sha256(trimmed.encode()).hexdigest()
    receipts = mongo_store.collection("system_indexes")
    receipt_id = f"research:posttest-submission:{user.id}"
    receipt = await receipts.find_one({"_id": receipt_id})
    if receipt is not None:
        return await _resume_posttest_submission(redis, user.id, receipt, fingerprint, trimmed)
    if user_data.get("posttest_completed_at"):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Posttest already completed")

    status_view = _posttest_status(user_data)
    if not status_view.due and not user.is_admin:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Posttest is not due yet")

    probe = status_view.probe or _pick_posttest_probe(user_data)
    now = datetime.now(timezone.utc)
    now_iso = now.isoformat()
    created_at, date_value, time_value = now_iso, now.date().isoformat(), now.strftime("%H:%M")
    session_id = uuid4().hex
    cycle = (user_data.get("research_consent") or {}).get("accepted_at")
    _require_posttest_cycle(await _read_posttest_user(redis, user.id), cycle)
    if not await receipts.insert_if_absent(receipt_id, {
        "doc_type": "posttest_submission_receipt",
        "status": "processing",
        "user_id": user.id,
        "consent_accepted_at": cycle,
        "session_id": session_id,
        "fingerprint": fingerprint,
        "started_at": now_iso,
    }):
        receipt = await receipts.find_one({"_id": receipt_id})
        return await _resume_posttest_submission(redis, user.id, receipt, fingerprint, trimmed)

    await emit_server_event(redis, user.id, "posttest.open", {
        "due_at": user_data.get("posttest_due_at"), "_consent_accepted_at": cycle,
    })
    assignment = user_data.get("experiment_assignment") or {}
    transcript = [
        {"role": "system", "text": "研究追访：匹配难度独立追问（Day 7）"},
        {"role": "interviewer", "text": probe["title"]},
        {"role": "user", "text": trimmed},
    ]
    metadata = build_session_research_metadata(
        user_data,
        {
            "source": "research_posttest",
            "participation_mode": "active",
            "counts_toward_activation": False,
            "posttest_probe_id": probe["id"],
            "posttest": True,
        },
    )
    metadata["research_path"]["answered_at"] = now_iso
    metadata["transcript"] = transcript
    metadata["messages"] = transcript

    session_record = {
        "id": session_id,
        "user_id": user.id,
        "type": "research_posttest",
        "position": None,
        "difficulty": probe.get("difficulty"),
        "topic": f"研究追访 · {probe['title'][:40]}",
        "question_id": probe["id"],
        "status": "completed",
        "score": None,
        "duration_minutes": 1,
        "date": date_value,
        "time": time_value,
        "created_at": now_iso,
        "updated_at": now_iso,
        "completed_at": now_iso,
        "metadata": metadata,
    }
    if assignment.get("arm"):
        session_record["metadata"]["experiment_arm"] = assignment["arm"]

    await set_json(redis, f"session:{session_id}", session_record)
    return await _finish_posttest_submission(redis, session_record, trimmed, cycle)


async def get_research_invite(redis: Redis, user: UserInDB) -> ResearchInviteView:
    user_data = await get_json(redis, f"user:{user.id}")
    if user_data is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")
    user_data = await ensure_user_invite_code(redis, user_data)
    code = user_data["invite_code"]
    incentive = user_data.get("referral_incentive") or "none"
    return ResearchInviteView(
        invite_code=code,
        invite_path=f"/invite/{code}",
        referral_incentive=incentive,
    )


async def record_session_completion(redis: Redis, session: dict[str, Any]) -> None:
    metadata = session.get("metadata") or {}
    assigned = metadata.get("source") == "experiment_assigned_practice"
    linked = metadata.get("task_continuity") == "linked"
    if not (assigned or linked):
        return
    completed_at = session.get("completed_at") or datetime.now(timezone.utc).isoformat()

    def change(record: dict[str, Any]) -> None | Unchanged[None]:
        first_assigned = assigned and not record.get("experiment_practice_completed_at")
        if first_assigned:
            record["experiment_practice_completed_at"] = completed_at
        if linked:
            record["continuity_anchor"] = {
                "difficulty": session.get("difficulty"),
                "position": session.get("position"),
                "question_ids": metadata.get("question_ids"),
                "task_id": metadata.get("task_id"),
                "topic": session.get("topic"),
            }
        if not (first_assigned or linked):
            return Unchanged(None)
        record["updated_at"] = datetime.now(timezone.utc).isoformat()

    key = f"user:{session['user_id']}"
    await update_cached_document(redis, key, change)


async def apply_research_followup(
    redis: Redis,
    session_id: str,
    current_user: UserInDB,
    payload: dict[str, Any],
) -> dict[str, Any]:
    session = await require_accessible_session(redis, session_id, current_user)

    if session.get("status") != "completed":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Research follow-up is only available for completed sessions",
        )

    now = datetime.now(timezone.utc).isoformat()
    metadata = session.get("metadata") or {}
    research_path = dict(metadata.get("research_path") or {})

    if payload.get("viewed_feedback") is True and not research_path.get("viewed_feedback_at"):
        research_path["viewed_feedback_at"] = now
        await emit_server_event(
            redis,
            session["user_id"],
            "feedback.view",
            {"session_id": session_id},
        )
    if "revised" in payload and payload["revised"] is not None:
        research_path["revised"] = payload["revised"]
        research_path["followup_submitted_at"] = now
        if payload["revised"] is True:
            await emit_server_event(
                redis,
                session["user_id"],
                "answer.revise",
                {"session_id": session_id},
            )
    if payload.get("declined_revision_reason") is not None:
        research_path["declined_revision_reason"] = payload["declined_revision_reason"]
        await emit_server_event(
            redis,
            session["user_id"],
            "feedback.reject",
            {"session_id": session_id, "reason": payload["declined_revision_reason"]},
        )

    metadata["research_path"] = research_path
    session["metadata"] = metadata
    session["updated_at"] = now
    await set_json(redis, f"session:{session_id}", session)
    return session


def _transcript_length(metadata: dict[str, Any]) -> int:
    transcript = metadata.get("transcript") or metadata.get("messages") or []
    if not isinstance(transcript, list):
        return 0
    total = 0
    for item in transcript:
        if isinstance(item, dict):
            text = item.get("text") or item.get("content") or ""
            total += len(str(text))
    return total


async def record_first_valid_answer(
    redis: Redis,
    session: dict[str, Any],
    received_at: datetime,
    round_index: int,
    question_index: int,
) -> None:
    if (session.get("metadata") or {}).get("research_eligible") is not True:
        return
    user_id = session["user_id"]
    user = await get_json(redis, f"user:{user_id}") or {}
    if not user_research_eligible(user):
        return
    try:
        consent_at = _parse_iso(user["research_consent"].get("accepted_at"))
        created_at = _parse_iso(session.get("created_at"))
        if not consent_at or not created_at or consent_at.utcoffset() is None or created_at.utcoffset() is None:
            return
    except (AttributeError, TypeError, ValueError):
        return
    if not consent_at <= created_at <= received_at:
        return

    await mongo_store.collection("system_indexes").insert_if_absent(
        f"research:first_valid_answer:{session['id']}",
        {
            "doc_type": "research_first_valid_answer",
            "user_id": user_id,
            "session_created_at": created_at.isoformat(),
            "answer_received_at": received_at.isoformat(),
            "round_index": round_index,
            "question_index": question_index,
            "source": "score_answer_validity_check",
        },
    )


async def _first_valid_answer_for_export(session_id: str, user_id: str) -> dict[str, Any] | None:
    doc = await mongo_store.collection("system_indexes").find_one({
        "_id": f"research:first_valid_answer:{session_id}", "user_id": user_id,
    })
    if not doc:
        return None
    return {key: doc.get(key) for key in (
        "session_created_at", "answer_received_at", "round_index", "question_index", "source",
    )}


async def _task_entry_for_export(
    session: dict[str, Any], user_data: dict[str, Any],
) -> dict[str, Any] | None:
    metadata = session.get("metadata") or {}
    click_id, task_id = metadata.get("task_entry_click_id"), metadata.get("task_id")
    cycle = (user_data.get("research_consent") or {}).get("accepted_at")
    if not click_id or not task_id or not cycle:
        return None
    criteria = {
        "user_id": user_data["id"],
        "props.task_entry_click_id": click_id,
        "props.task_id": task_id,
        "props._consent_accepted_at": cycle,
    }
    events = mongo_store.collection("research_events")
    click = await events.find_one({**criteria, "event": "task_page.cta_clicked"})
    if not click:
        return None
    try:
        clicked_at = _parse_iso(click.get("ts"))
        created_at = _parse_iso(session.get("created_at"))
        consent_at = _parse_iso(cycle)
        if not clicked_at or not created_at or not consent_at or not consent_at <= clicked_at <= created_at:
            return None
    except (AttributeError, TypeError, ValueError):
        return None
    steps = await events.find_one({**criteria, "event": "task.steps_to_start", "props.session_id": session["id"]})
    steps_value = ((steps or {}).get("props") or {}).get("steps")
    return {
        "task_id": task_id,
        "cta_client_timestamp": click["ts"],
        "cta_event_id": click.get("stream_entry_id"),
        "steps_to_session_start": steps_value if type(steps_value) is int and steps_value in (2, 3) else None,
    }


async def _iter_consented_sessions(redis: Redis) -> list[dict[str, Any]]:
    user_ids = await get_all_user_ids(redis)
    rows: list[dict[str, Any]] = []

    for user_id in user_ids:
        user_data = await get_json(redis, f"user:{user_id}")
        if not user_data:
            continue
        consent = user_data.get("research_consent") or {}
        if not consent.get("accepted") or consent.get("withdrawn_at"):
            continue

        try:
            accepted_at = _parse_iso(consent.get("accepted_at"))
        except (TypeError, ValueError, AttributeError):
            continue
        if not accepted_at or accepted_at.utcoffset() is None:
            continue

        session_ids = await get_user_session_ids(redis, user_id)
        for session_id in session_ids:
            session = await get_json(redis, f"session:{session_id}")
            if not session or session.get("status") != "completed":
                continue
            if (session.get("metadata") or {}).get("research_eligible") is not True:
                continue
            try:
                created_at = _parse_iso(session.get("created_at"))
            except (TypeError, ValueError, AttributeError):
                continue
            if not created_at or created_at.utcoffset() is None or created_at < accepted_at:
                continue
            rows.append({"user": user_data, "session": session})

    rows.sort(key=lambda row: row["session"].get("completed_at") or row["session"].get("created_at", ""))
    return rows


async def export_research_jsonl(redis: Redis, *, anonymize: bool) -> str:
    rows = await _iter_consented_sessions(redis)
    lines: list[str] = []
    for row in rows:
        user_data = row["user"]
        session = row["session"]
        metadata = session.get("metadata") or {}
        touchpoint = metadata.get("touchpoint") or {}
        consent = user_data.get("research_consent") or {}
        assignment = user_data.get("experiment_assignment") or {}
        document = {
            "session": session,
            "research_export": {
                "user_id": export_user_pseudonym(user_data["id"]) if anonymize else user_data["id"],
                "consent_version": consent.get("version"),
                "consent_accepted_at": consent.get("accepted_at"),
                "consent_withdrawn_at": consent.get("withdrawn_at"),
                "touchpoint": touchpoint,
                "task_id": metadata.get("task_id"),
                "entry_channel": metadata.get("entry_channel"),
                "product_version": metadata.get("product_version"),
                "experiment_arm": metadata.get("experiment_arm") or assignment.get("arm"),
                "experiment_assignment": assignment,
                "research_eligible": metadata.get("research_eligible"),
                "counts_toward_activation": metadata.get("counts_toward_activation"),
                "participation_mode": metadata.get("participation_mode"),
                "task_continuity": metadata.get("task_continuity"),
                "source": metadata.get("source"),
                "posttest": metadata.get("posttest"),
                "posttest_probe_id": metadata.get("posttest_probe_id"),
                **current_cycle_posttest_dates(user_data),
                "followup_task_due_at": user_data.get("followup_task_due_at"),
                "referred_by": metadata.get("referred_by") or user_data.get("referred_by"),
                "invite_code": metadata.get("invite_code") or user_data.get("invite_code"),
                "referral_incentive": metadata.get("referral_incentive")
                or user_data.get("referral_incentive"),
                "research_path": metadata.get("research_path"),
                "transcript_length": _transcript_length(metadata),
                "copilot_attribution": metadata.get("copilot_attribution"),
                "task_entry": await _task_entry_for_export(session, user_data),
                "first_valid_answer": await _first_valid_answer_for_export(session["id"], user_data["id"]),
                "posttest_blind_reviews": await get_posttest_review_export(session["id"]) if metadata.get("posttest") else None,
            },
        }
        if anonymize:
            # The complete session and free-form metadata can contain direct identifiers.
            document["session"] = {
                key: session.get(key)
                for key in ("id", "type", "score", "duration_minutes", "status", "created_at", "completed_at")
            }
            document["session"]["user_id"] = export_user_pseudonym(user_data["id"])
            research_export = document["research_export"]
            referred_by = research_export.get("referred_by")
            research_export["referred_by"] = export_user_pseudonym(str(referred_by)) if referred_by else None
            research_export["invite_code"] = None
            research_export["touchpoint"] = None
            research_export["research_path"] = None
            research_export["experiment_assignment"] = {
                key: assignment.get(key) for key in ("arm", "factors", "source", "assigned_at")
            }
        lines.append(json.dumps(document, ensure_ascii=False))
    return "\n".join(lines) + ("\n" if lines else "")


async def export_research_csv(redis: Redis, *, anonymize: bool) -> str:
    rows = await _iter_consented_sessions(redis)
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(
        [
            "session_id",
            "user_id",
            "type",
            "topic",
            "score",
            "duration_minutes",
            "dimensions_json",
            "transcript_length",
            "utm_source",
            "utm_medium",
            "utm_campaign",
            "entry",
            "task_id",
            "entry_channel",
            "product_version",
            "experiment_arm",
            "research_eligible",
            "counts_toward_activation",
            "participation_mode",
            "task_continuity",
            "source",
            "posttest",
            "posttest_probe_id",
            "referred_by",
            "invite_code",
            "referral_incentive",
            "consent_version",
            "started_at",
            "answered_at",
            "viewed_feedback_at",
            "revised",
            "declined_revision_reason",
            "created_at",
            "completed_at",
            "first_valid_answer_received_at",
            "copilot_triage_id",
            "copilot_recommendation_recorded_at",
            "task_cta_client_timestamp",
            "task_steps_to_session_start",
            "posttest_blind_reviews_json",
        ]
    )

    for row in rows:
        user_data = row["user"]
        session = row["session"]
        metadata = session.get("metadata") or {}
        touchpoint = metadata.get("touchpoint") or {}
        consent = user_data.get("research_consent") or {}
        research_path = metadata.get("research_path") or {}
        dimensions = metadata.get("dimensions") or {}
        if anonymize:
            touchpoint = {}
        user_col = export_user_pseudonym(user_data["id"]) if anonymize else user_data["id"]

        first_answer = await _first_valid_answer_for_export(session["id"], user_data["id"])
        task_entry = await _task_entry_for_export(session, user_data) or {}
        writer.writerow(
            [
                session.get("id"),
                user_col,
                session.get("type"),
                None if anonymize else session.get("topic"),
                session.get("score"),
                session.get("duration_minutes"),
                None if anonymize else json.dumps(dimensions, ensure_ascii=False),
                _transcript_length(metadata),
                touchpoint.get("utm_source"),
                touchpoint.get("utm_medium"),
                touchpoint.get("utm_campaign"),
                touchpoint.get("entry"),
                metadata.get("task_id") or touchpoint.get("task_id"),
                metadata.get("entry_channel"),
                metadata.get("product_version"),
                metadata.get("experiment_arm"),
                metadata.get("research_eligible"),
                metadata.get("counts_toward_activation"),
                metadata.get("participation_mode"),
                metadata.get("task_continuity"),
                metadata.get("source"),
                metadata.get("posttest"),
                metadata.get("posttest_probe_id"),
                (export_user_pseudonym(str(metadata.get("referred_by") or user_data.get("referred_by"))) if (metadata.get("referred_by") or user_data.get("referred_by")) else None) if anonymize else (metadata.get("referred_by") or user_data.get("referred_by")),
                None if anonymize else (metadata.get("invite_code") or user_data.get("invite_code")),
                metadata.get("referral_incentive") or user_data.get("referral_incentive"),
                consent.get("version"),
                research_path.get("started_at"),
                research_path.get("answered_at"),
                research_path.get("viewed_feedback_at"),
                research_path.get("revised"),
                None if anonymize else research_path.get("declined_revision_reason"),
                session.get("created_at"),
                session.get("completed_at"),
                (first_answer or {}).get("answer_received_at"),
                (metadata.get("copilot_attribution") or {}).get("triage_id"),
                (metadata.get("copilot_attribution") or {}).get("recommendation_recorded_at"),
                task_entry.get("cta_client_timestamp"),
                task_entry.get("steps_to_session_start"),
                json.dumps(await get_posttest_review_export(session["id"]), ensure_ascii=False) if metadata.get("posttest") else None,
            ]
        )

    return buffer.getvalue()
