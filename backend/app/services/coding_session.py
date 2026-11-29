"""Build and update coding practice sessions."""

from __future__ import annotations

import random
from datetime import datetime, timezone
from typing import Any

from redis.asyncio import Redis

from app.core.index_store import get_all_question_ids
from app.core.redis_client import get_json, set_json
from app.data.coding_seed import CODING_FOLLOWUP_TEMPLATES, SEED_CODING_QUESTIONS
from app.models.schemas import (
    CodingAttemptRecord,
    CodingExplainUpdate,
    CodingSessionCreate,
    InterviewSessionCreate,
    SessionResponse,
    UserInDB,
)
from app.research.pipeline import emit_server_event
from app.services.session_access import require_accessible_session
from app.services.session_service import create_interview_session


async def _load_coding_questions(redis: Redis) -> list[dict]:
    question_ids = await get_all_question_ids(redis)
    pool: list[dict] = []
    for qid in question_ids:
        q = await get_json(redis, f"question:{qid}")
        if q and q.get("type") == "coding":
            pool.append(q)
    if not pool:
        pool = list(SEED_CODING_QUESTIONS)
    return pool


def _question_to_round_item(q: dict) -> dict:
    return {
        "id": q["id"],
        "title": q["title"],
        "category": q.get("category") or "编程题",
        "difficulty": q.get("difficulty") or "中等",
        "type": "coding",
        "coding_language": q.get("coding_language") or "javascript",
        "entry_point": q.get("entry_point") or "solution",
        "problem_statement": q.get("problem_statement") or q.get("title"),
        "signature": q.get("signature") or q.get("starter_code") or "",
        "starter_code": q.get("starter_code") or q.get("signature") or "",
        "samples": q.get("samples") or [],
        "hidden_tests": q.get("hidden_tests") or [],
        "follow_ups": q.get("follow_ups") or CODING_FOLLOWUP_TEMPLATES,
        "tags": q.get("tags") or [],
        "score": None,
        "tests_passed": None,
        "tests_total": None,
    }


async def build_coding_session(
    redis: Redis,
    *,
    mode: str,
    question_id: str | None = None,
    duration_minutes: int | None = None,
) -> tuple[list[dict], dict[str, Any]]:
    pool = await _load_coding_questions(redis)
    by_id = {q["id"]: q for q in pool}

    mode_key = (mode or "interview").lower()
    if mode_key not in ("interview", "exam"):
        mode_key = "interview"

    selected: list[dict] = []
    if question_id and question_id in by_id:
        selected = [by_id[question_id]]
    elif mode_key == "interview":
        selected = [random.choice(pool)]
    else:
        count = min(4, max(3, len(pool)))
        selected = random.sample(pool, k=min(count, len(pool)))

    questions = [_question_to_round_item(q) for q in selected]
    if mode_key == "interview":
        dur = duration_minutes or 40
        if dur < 30:
            dur = 30
        if dur > 45:
            dur = 45
    else:
        dur = duration_minutes or 120

    rounds = [
        {
            "name": "编程题",
            "type": "coding",
            "question_count": len(questions),
            "questions": questions,
        }
    ]

    coding_meta: dict[str, Any] = {
        "mode": mode_key,
        "duration_minutes": dur,
        "question_ids": [q["id"] for q in questions],
        "current_question_index": 0,
        "followups_enabled": mode_key == "interview",
        "followup_templates": CODING_FOLLOWUP_TEMPLATES,
    }
    return rounds, coding_meta


def score_coding_from_attempts(session: dict) -> float | None:
    rounds = session.get("rounds") or []
    scores: list[float] = []
    for rnd in rounds:
        for q in rnd.get("questions") or []:
            passed = q.get("tests_passed")
            total = q.get("tests_total")
            if isinstance(passed, int) and isinstance(total, int) and total > 0:
                scores.append(round(100.0 * passed / total, 1))
                q["score"] = scores[-1]
    if not scores:
        return None
    return round(sum(scores) / len(scores), 1)


async def create_coding_session(
    payload: CodingSessionCreate,
    current_user: UserInDB,
    redis: Redis,
) -> SessionResponse:
    rounds, coding_meta = await build_coding_session(
        redis,
        mode=payload.mode,
        question_id=payload.question_id,
        duration_minutes=payload.duration_minutes,
    )
    topic = "编程面试模拟" if coding_meta["mode"] == "interview" else "编程笔试模拟"
    return await create_interview_session(
        redis,
        current_user,
        InterviewSessionCreate(
            type="coding",
            topic=topic,
            difficulty=payload.difficulty,
            question_id=payload.question_id,
            metadata={
                "coding": coding_meta,
                "source": payload.source or "coding_lobby",
            },
        ),
        coding_rounds=rounds,
    )


async def record_coding_attempt(
    session_id: str,
    payload: CodingAttemptRecord,
    current_user: UserInDB,
    redis: Redis,
) -> dict:
    session = await require_accessible_session(redis, session_id, current_user, forbidden_detail="Forbidden")

    now = datetime.now(timezone.utc).isoformat()
    attempt = {
        **payload.model_dump(),
        "recorded_at": now,
    }
    session.setdefault("code_attempts", []).append(attempt)

    rounds = session.get("rounds") or []
    for rnd in rounds:
        for q in rnd.get("questions") or []:
            if q.get("id") == payload.question_id:
                q["tests_passed"] = payload.tests_passed
                q["tests_total"] = payload.tests_total
                q["last_language"] = payload.language
                if payload.tests_total and payload.tests_total > 0:
                    q["score"] = round(100.0 * payload.tests_passed / payload.tests_total, 1)

    session["updated_at"] = now
    await set_json(redis, f"session:{session_id}", session)

    event_name = "coding.run" if payload.kind == "run" else "coding.submit"
    await emit_server_event(
        redis,
        current_user.id,
        event_name,
        {
            "session_id": session_id,
            "question_id": payload.question_id,
            "language": payload.language,
            "tests_passed": payload.tests_passed,
            "tests_total": payload.tests_total,
            "kind": payload.kind,
        },
    )
    return {"ok": True, "attempt": attempt}


async def patch_explain_transcript(
    session_id: str,
    payload: CodingExplainUpdate,
    current_user: UserInDB,
    redis: Redis,
) -> SessionResponse:
    session = await require_accessible_session(redis, session_id, current_user, forbidden_detail="Forbidden")

    session["explain_transcript"] = payload.transcript
    if payload.speech_metrics:
        coding = session.setdefault("metadata", {}).setdefault("coding", {})
        coding["explain_speech_metrics"] = payload.speech_metrics
    session["updated_at"] = datetime.now(timezone.utc).isoformat()
    await set_json(redis, f"session:{session_id}", session)

    word_count = len((payload.transcript or "").split())
    await emit_server_event(
        redis,
        current_user.id,
        "coding.explain_words",
        {
            "session_id": session_id,
            "word_count": word_count,
            "char_count": len(payload.transcript or ""),
        },
    )
    return SessionResponse.model_validate(session)


async def complete_coding_session(
    session_id: str,
    current_user: UserInDB,
    redis: Redis,
) -> SessionResponse:
    session = await require_accessible_session(redis, session_id, current_user, forbidden_detail="Forbidden")

    now = datetime.now(timezone.utc).isoformat()
    session["status"] = "completed"
    session["completed_at"] = now
    session["updated_at"] = now
    final = score_coding_from_attempts(session)
    session["score"] = final
    session["score_status"] = "ok" if final is not None else "insufficient"
    coding = (session.get("metadata") or {}).get("coding") or {}
    session["duration_minutes"] = coding.get("duration_minutes")
    await set_json(redis, f"session:{session_id}", session)
    return SessionResponse.model_validate(session)
