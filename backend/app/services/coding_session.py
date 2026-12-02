"""Build and update coding practice sessions."""

from __future__ import annotations

import random
from datetime import datetime, timezone
from typing import Any

from redis.asyncio import Redis

from app.core.redis_client import load_question_catalog
from app.data.coding_seed import CODING_FOLLOWUP_TEMPLATES, SEED_CODING_QUESTIONS
from app.data.question_difficulty import DIFFICULTY_LABELS
from app.models.schemas import (
    CodingAttemptRecord,
    CodingExplainUpdate,
    CodingSessionCreate,
    InterviewSessionCreate,
    SessionResponse,
    UserInDB,
)
from app.services.practice_completion import mark_practice_completed
from app.services.session_access import build_session_response, update_accessible_session
from app.services.session_research_delivery import update_practice_with_events
from app.services.session_service import create_interview_session


def _question_to_round_item(q: dict) -> dict:
    return {
        "id": q["id"],
        "title": q["title"],
        "category": q.get("category") or "编程题",
        "difficulty": q.get("difficulty") or DIFFICULTY_LABELS["medium"],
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
    pool = [row for row in await load_question_catalog(redis) if row.get("type") == "coding"]
    if not pool:
        pool = list(SEED_CODING_QUESTIONS)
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
    now = datetime.now(timezone.utc).isoformat()
    attempt = {
        **payload.model_dump(),
        "recorded_at": now,
    }

    def apply(session):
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

        session["updated_at"] = datetime.now(timezone.utc).isoformat()
        event_name = "coding.run" if payload.kind == "run" else "coding.submit"
        return {"ok": True, "attempt": attempt}, [(event_name, {
            "question_id": payload.question_id,
            "language": payload.language,
            "tests_passed": payload.tests_passed,
            "tests_total": payload.tests_total,
            "kind": payload.kind,
        })]

    _, response = await update_practice_with_events(
        redis, session_id, current_user, apply, attribute_to_actor=True, forbidden_detail="Forbidden",
    )
    return response


async def patch_explain_transcript(
    session_id: str,
    payload: CodingExplainUpdate,
    current_user: UserInDB,
    redis: Redis,
) -> SessionResponse:
    def apply(session):
        session["explain_transcript"] = payload.transcript
        if payload.speech_metrics:
            coding = session.setdefault("metadata", {}).setdefault("coding", {})
            coding["explain_speech_metrics"] = payload.speech_metrics
        session["updated_at"] = datetime.now(timezone.utc).isoformat()
        return None, [("coding.explain_words", {
            "word_count": len((payload.transcript or "").split()),
            "char_count": len(payload.transcript or ""),
        })]

    session, _ = await update_practice_with_events(
        redis, session_id, current_user, apply, attribute_to_actor=True, forbidden_detail="Forbidden",
    )
    return await build_session_response(redis, session)


async def complete_coding_session(
    session_id: str,
    current_user: UserInDB,
    redis: Redis,
) -> SessionResponse:
    def apply(session):
        now = datetime.now(timezone.utc).isoformat()
        mark_practice_completed(session, now=now)
        final = score_coding_from_attempts(session)
        session["score"] = final
        session["score_status"] = "ok" if final is not None else "insufficient"
        coding = (session.get("metadata") or {}).get("coding") or {}
        session["duration_minutes"] = coding.get("duration_minutes")

    session, _ = await update_accessible_session(redis, session_id, current_user, apply, forbidden_detail="Forbidden")
    return await build_session_response(redis, session)
