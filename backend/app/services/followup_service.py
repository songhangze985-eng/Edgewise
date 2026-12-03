"""Persist and generate interview follow-up chains on session questions."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from fastapi import HTTPException, status
from redis.asyncio import Redis

from app.data.interview_rounds import OPEN_QUESTION_TYPES
from app.core.document_updates import Unchanged
from app.core.redis_client import get_json
from app.models.schemas import UserInDB
from app.research.pipeline import emit_server_event
from app.services.session_access import update_accessible_session
from app.services.answer_validity import assess_answer
from app.services.followup_engine import (
    _build_context_text,
    default_followup_provider,
    effective_max_layers,
    followup_experiment_limits,
    gap_is_filled,
    next_followup_layer,
    pick_followup_gap,
    revision_probe_gap,
    revision_probe_text,
)
from app.services.session_questions import find_session_question, is_assigned_practice
from app.services.resume_access import load_owned_resume


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


async def _resume_snippet(redis: Redis, session: dict[str, Any]) -> str | None:
    meta = session.get("metadata") or {}
    resume_id = meta.get("resume_id")
    if not resume_id:
        return None
    resume = await load_owned_resume(redis, session.get("user_id"), resume_id)
    if not resume:
        return None
    preview = (resume.get("preview_text") or "").strip()
    if preview:
        return preview[:120]
    parsed = resume.get("parsed_data") or {}
    projects = parsed.get("projects") or []
    if projects and isinstance(projects[0], dict):
        name = (projects[0].get("name") or projects[0].get("title") or "").strip()
        if name:
            return name[:80]
    return None


def _pending_followup(followups: list[dict[str, Any]]) -> dict[str, Any] | None:
    if not followups:
        return None
    last = followups[-1]
    if (last.get("text") or "").strip() and not (last.get("answer") or "").strip():
        return last
    return None


@dataclass
class _FollowupRound:
    question: dict[str, Any]
    followups: list[dict[str, Any]]
    main_answer: str
    assigned: bool
    max_layers: int
    merge_revision_probe: bool

    @property
    def enabled(self) -> bool:
        return (
            self.max_layers > 0
            and (self.question.get("type") or "professional") in OPEN_QUESTION_TYPES
            and bool(self.main_answer)
            and self.question.get("answer_valid") is not False
        )

    def response(self, pending=None):
        followup = None if pending is None else {
            "layer": int(pending.get("layer") or 1),
            "gap_type": pending.get("gap_type"),
            "text": pending.get("text"),
        }
        return {"followup": followup, "followups": self.followups, "assigned": self.assigned}


async def handle_question_followup(
    redis: Redis,
    session_id: str,
    qid: str,
    current_user: UserInDB,
    *,
    round_index: int,
    question_index: int,
    answer_text: str | None = None,
    layer: int | None = None,
    stt_failed: bool = False,
    speech: dict[str, Any] | None = None,
    delivery: dict[str, Any] | None = None,
) -> dict[str, Any]:
    props = {
        "session_id": session_id,
        "question_id": qid,
        "round_index": round_index,
        "question_index": question_index,
    }
    answer_target = None

    async def read_round(session):
        located = find_session_question(
            session, qid, round_index=round_index, question_index=question_index,
        )
        if located is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Question not found in session")
        _, _, question = located
        user_data = await get_json(redis, f"user:{session['user_id']}") or {}
        meta = session.get("metadata") or {}
        limits = followup_experiment_limits(user_data, meta)
        max_layers = effective_max_layers(
            followup_intensity=meta.get("followup_intensity"),
            difficulty=session.get("difficulty"),
            experiment_max=limits.get("max_layers"),
            enabled=bool(limits.get("enabled")),
        )
        return _FollowupRound(
            question, list(question.get("followups") or []), (question.get("answer") or "").strip(),
            is_assigned_practice(session), max_layers, bool(limits.get("merge_revision_probe")),
        )

    async def save_answer(session):
        nonlocal answer_target
        state = await read_round(session)
        if not state.enabled:
            return Unchanged((state.response(), None, False))
        pending = _pending_followup(state.followups)
        if pending is None and state.followups and not (state.followups[-1].get("answer") or "").strip():
            pending = state.followups[-1]
        if pending is None:
            if answer_target is not None or layer is not None:
                raise HTTPException(status_code=409, detail="Follow-up is no longer pending")
            raise HTTPException(status_code=400, detail="No pending follow-up to answer")

        pending_layer = int(pending.get("layer") or 1)
        target = (pending_layer, pending.get("text"), pending.get("ts"), pending.get("answered_at"))
        if (layer is not None and layer != pending_layer) or (answer_target is not None and answer_target != target):
            raise HTTPException(status_code=409, detail="Follow-up is no longer pending")
        answer_target = target
        text = (answer_text or "").strip()
        valid = assess_answer(text, stt_failed=stt_failed)["answer_valid"]
        ts = _now_iso()
        pending.update(answer=text or None, answered_at=ts, answer_valid=valid, stt_failed=stt_failed)
        if speech is not None:
            pending["speech"] = speech
        if delivery is not None:
            pending["delivery"] = delivery
        state.question["followups"] = state.followups
        session["updated_at"] = ts

        gap = pending.get("gap_type")
        event = {**props, "assigned": state.assigned, "layer": pending.get("layer"), "valid": valid}
        if valid:
            event["gap_type"] = gap
        advance = valid and (
            not gap or gap_is_filled(
                _build_context_text(state.main_answer, state.followups), gap,
                question_title=state.question.get("title") or "", keywords=state.question.get("keywords") or [],
            )
        )
        return state.response(), event, advance

    async def generate_prompt(session):
        state = await read_round(session)
        if not state.enabled:
            return Unchanged((state.response(), None))
        pending = _pending_followup(state.followups)
        if pending is not None:
            return Unchanged((state.response(pending), None))

        next_layer = next_followup_layer(state.followups)
        answered_layers = sum(bool((row.get("answer") or "").strip()) for row in state.followups)
        if answered_layers >= state.max_layers or next_layer > state.max_layers:
            return Unchanged((state.response(), None))

        question = state.question
        context = _build_context_text(state.main_answer, state.followups)
        title = question.get("title") or ""
        keywords = question.get("keywords") or []
        exclude = {str(row["gap_type"]) for row in state.followups if row.get("gap_type")}
        if state.merge_revision_probe and (probed := revision_probe_gap(question)):
            exclude.add(probed)
        gap = pick_followup_gap(context, question_title=title, keywords=keywords, exclude=exclude)
        if not gap:
            return Unchanged((state.response(), None))

        text = default_followup_provider.build(
            layer=next_layer, gap_type=gap, question_title=title, answer_context=context,
            keywords=keywords, resume_snippet=await _resume_snippet(redis, session),
        )
        if not text:
            return Unchanged((state.response(), None))
        if state.merge_revision_probe and next_layer == 1:
            probe_text = revision_probe_text(question)
            if probe_text and probe_text.strip() == text.strip():
                return Unchanged((state.response(), None))

        ts = _now_iso()
        entry = {"layer": next_layer, "gap_type": gap, "text": text, "answer": None, "ts": ts}
        state.followups.append(entry)
        question["followups"] = state.followups
        session["updated_at"] = ts
        return state.response(entry), state.main_answer

    if answer_text is not None:
        session, (response, event, advance) = await update_accessible_session(
            redis, session_id, current_user, save_answer,
        )
        if event is not None and not response["assigned"]:
            await emit_server_event(redis, session["user_id"], "followup.answered", event)
        if not advance:
            return response

    session, (response, main_answer) = await update_accessible_session(
        redis, session_id, current_user, generate_prompt,
    )
    if main_answer is None:
        return response

    from app.services.conversation_memory_service import append_conversation_turn

    followup = response["followup"]
    layer = followup["layer"]
    gap = followup["gap_type"]
    memory_meta = {"session_id": session_id, "question_id": qid, "layer": layer}
    for role, content in (("user", main_answer), ("assistant", followup["text"])):
        await append_conversation_turn(
            redis, session["user_id"], scope="interview_1v1", role=role, content=content,
            intent=gap, extra_meta=memory_meta,
        )
    if not response["assigned"]:
        await emit_server_event(redis, session["user_id"], "followup.shown", {
            **props, "assigned": response["assigned"], "layer": layer, "gap_type": gap,
        })
    return response
