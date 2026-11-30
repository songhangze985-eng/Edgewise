"""Persist answer attempts and revision decisions on interview session questions."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any
from uuid import uuid4

from fastapi import HTTPException, status
from redis.asyncio import Redis

from app.core.storage_keys import USER_REVISION_STATS_SUFFIX
from app.models.schemas import UserInDB
from app.services.session_access import update_accessible_session
from app.services.session_questions import find_session_question, is_assigned_practice
from app.services.answer_validity import assess_answer
from app.services.logic_scorer import score_logic_answer
from app.services.professional_scorer import score_professional_answer
from app.services.revision_feedback import OPEN_TYPES, default_feedback_provider
from app.services.session_research_delivery import update_practice_with_events


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


async def _bump_revision_stats(
    redis: Redis,
    user_id: str,
    *,
    field: str,
    increment: int = 1,
) -> None:
    key = f"user:{user_id}{USER_REVISION_STATS_SUFFIX}"
    await redis.hincrby(key, field, increment)
    await redis.hset(key, "updated_at", _now_iso())


def _recompute_round_score(round_data: dict) -> None:
    scores = [
        float(q["score"])
        for q in round_data.get("questions") or []
        if q.get("answer") is not None
        and str(q.get("answer")).strip()
        and isinstance(q.get("score"), (int, float))
    ]
    round_data["completed_count"] = len(scores)
    round_data["score"] = round(sum(scores) / len(scores), 1) if scores else None


def _apply_answer_score(question: dict, answer_text: str, *, stt_failed: bool = False) -> None:
    qtype = question.get("type") or "professional"
    validity = assess_answer(answer_text, stt_failed=stt_failed)
    question["answer"] = answer_text
    question["answer_valid"] = validity["answer_valid"]
    question["invalid_reason"] = validity["invalid_reason"]

    if not validity["answer_valid"]:
        if validity["score"] is None:
            question["score"] = None
            question["logic_score"] = None
            question["logic_rule_version"] = None
        elif qtype in OPEN_TYPES:
            logic = score_logic_answer(
                answer_text,
                question_title=question.get("title") or "",
                keywords=question.get("keywords") or [],
                lang=question.get("lang"),
            )
            question["logic_score"] = logic
            question["logic_rule_version"] = logic["logic_rule_version"]
            question["score"] = float(logic["total"])
        else:
            question["score"] = float(validity["score"])
            question["logic_score"] = None
            question["logic_rule_version"] = None
    elif qtype in OPEN_TYPES:
        logic = score_logic_answer(
            answer_text,
            question_title=question.get("title") or "",
            keywords=question.get("keywords") or [],
            lang=question.get("lang"),
        )
        question["logic_score"] = logic
        question["logic_rule_version"] = logic["logic_rule_version"]
        question["score"] = float(logic["total"])
    else:
        score, _reason = score_professional_answer(answer_text)
        question["score"] = score
        question["logic_score"] = None
        question["logic_rule_version"] = None


async def record_question_attempt(
    redis: Redis,
    session_id: str,
    qid: str,
    current_user: UserInDB,
    *,
    round_index: int,
    question_index: int,
    answer_text: str,
    stt_failed: bool = False,
    speech: dict[str, Any] | None = None,
    delivery: dict[str, Any] | None = None,
) -> dict[str, Any]:
    attempt_id = uuid4().hex

    def apply(session):
        located = find_session_question(
            session,
            qid,
            round_index=round_index,
            question_index=question_index,
        )
        if located is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Question not found in session")

        ri, qi, question = located
        qtype = question.get("type") or "professional"
        assigned = is_assigned_practice(session)

        attempts: list[dict[str, Any]] = list(question.get("attempts") or [])
        ts = _now_iso()
        attempt = {
            "id": attempt_id,
            "answer_text": answer_text,
            "stt_failed": stt_failed,
            "created_at": ts,
            "kind": "initial" if not attempts else "resubmit",
        }
        if speech is not None:
            attempt["speech"] = speech
        if delivery is not None:
            attempt["delivery"] = delivery
        attempts.append(attempt)
        question["attempts"] = attempts

        _apply_answer_score(question, answer_text, stt_failed=stt_failed)
        if speech is not None:
            question["speech"] = speech
        if delivery is not None:
            question["delivery"] = delivery

        feedback = None
        revision: dict[str, Any] | None = question.get("revision")
        if revision is None and qtype in OPEN_TYPES and (answer_text or "").strip() and not stt_failed:
            try:
                feedback = default_feedback_provider.build(
                    answer_text=answer_text,
                    question_title=question.get("title") or "",
                    keywords=question.get("keywords") or [],
                    question_type=qtype,
                )
            except Exception:
                feedback = None

            if feedback:
                revision = {
                    "status": "feedback_ready",
                    "assigned": assigned,
                    "initial_answer": answer_text,
                    "feedback": feedback,
                    "feedback_shown_at": None,
                    "decision": None,
                    "decline_reason": None,
                    "revised_answer": None,
                    "probe_answer": None,
                    "skipped": False,
                    "created_at": ts,
                }
                question["revision"] = revision

        rounds = session.get("rounds") or []
        _recompute_round_score(rounds[ri])
        session["rounds"] = rounds
        session["updated_at"] = ts

        return {
            "session_id": session_id,
            "question_id": qid,
            "round_index": ri,
            "question_index": qi,
            "attempt_id": attempt_id,
            "score": question.get("score"),
            "logic_score": question.get("logic_score"),
            "feedback": feedback,
            "revision": revision,
            "assigned": assigned,
        }

    session, response = await update_accessible_session(redis, session_id, current_user, apply)
    await _bump_revision_stats(redis, session["user_id"], field="attempts_total")
    if response["feedback"]:
        await _bump_revision_stats(redis, session["user_id"], field="feedback_generated")

    return response


async def apply_revision_decision(
    redis: Redis,
    session_id: str,
    qid: str,
    current_user: UserInDB,
    *,
    round_index: int,
    question_index: int,
    decision: str,
    revised_text: str | None = None,
    decline_reason: str | None = None,
    probe_answer: str | None = None,
    feedback_viewed: bool = False,
    skip: bool = False,
) -> dict[str, Any]:
    def apply(session):
        located = find_session_question(
            session, qid, round_index=round_index, question_index=question_index,
        )
        if located is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Question not found in session")

        ri, qi, question = located
        assigned = is_assigned_practice(session)
        ts = _now_iso()
        revision: dict[str, Any] = dict(question.get("revision") or {})
        session["updated_at"] = ts
        if skip or not revision:
            question["revision"] = None
            response = {"session_id": session_id, "question_id": qid, "revision": None, "assigned": assigned}
            return (response, None), []

        if feedback_viewed and not revision.get("feedback_shown_at"):
            revision["feedback_shown_at"] = ts
        props = {
            "session_id": session_id,
            "question_id": qid,
            "round_index": ri,
            "question_index": qi,
            "assigned": assigned,
            "gap_key": (revision.get("feedback") or {}).get("gap_key"),
        }

        if decision == "decline":
            reason = (decline_reason or "").strip()
            if not reason:
                raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Decline requires a reason")
            revision.update(decision="decline", decline_reason=reason, status="declined", completed_at=ts)
            counter = "declined_total"
            decision_events = [("feedback.reject", {**props, "reason": reason})]
        elif decision == "revise":
            text = (revised_text or "").strip()
            if not text:
                raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Revised answer required")
            revision.update(decision="revise", revised_answer=text, status="revised", completed_at=ts)
            attempts = list(question.get("attempts") or [])
            attempts.append({
                "id": uuid4().hex, "answer_text": text, "stt_failed": False,
                "created_at": ts, "kind": "revision",
            })
            question["attempts"] = attempts
            _apply_answer_score(question, text, stt_failed=False)
            counter = "revised_total"
            decision_events = [("revision.submitted", props), ("answer.revise", props)]
        else:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid decision")

        probe_text = (probe_answer or "").strip()
        if probe_text:
            revision["probe_answer"] = probe_text
        question["revision"] = revision
        _recompute_round_score(session["rounds"][ri])

        events = []
        if not assigned:
            events = [("revision.decision", {**props, "decision": decision}), *decision_events]
            if probe_text:
                events.extend([
                    ("revision.probe_answered", {**props, "source": f"after_{decision}"}),
                    ("interview.followup.answer", props),
                ])
            if feedback_viewed:
                events.extend([("revision.feedback_shown", props), ("feedback.view", props)])
        response = {
            "session_id": session_id,
            "question_id": qid,
            "round_index": ri,
            "question_index": qi,
            "revision": revision,
            "score": question.get("score"),
            "logic_score": question.get("logic_score"),
            "assigned": assigned,
        }
        return (response, counter), events

    session, (response, counter) = await update_practice_with_events(
        redis, session_id, current_user, apply, dispatch=True,
    )
    if counter is not None:
        await _bump_revision_stats(redis, session["user_id"], field=counter)
    return response
