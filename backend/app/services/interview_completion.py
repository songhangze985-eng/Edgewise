from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from redis.asyncio import Redis

from app.core.redis_client import set_json
from app.data.interview_rounds import ROUND_WEIGHTS
from app.models.schemas import InterviewSessionComplete, SessionResponse, UserInDB
from app.research.pipeline import emit_server_event
from app.services.answer_validity import assess_answer
from app.services.lgd_scorer import score_lgd_discussion
from app.services.practice_completion import mark_practice_completed
from app.services.research_service import record_session_completion
from app.services.resume_access import checked_resume_metadata
from app.services.session_access import build_session_response, update_accessible_session


def _compute_weighted_final(rounds: list[dict]) -> float | None:
    scored = [(i, r) for i, r in enumerate(rounds) if isinstance(r.get("score"), (int, float))]
    if not scored:
        return None
    total_weight = 0.0
    weighted = 0.0
    for idx, rnd in scored:
        w = ROUND_WEIGHTS[idx] if idx < len(ROUND_WEIGHTS) else ROUND_WEIGHTS[-1]
        total_weight += w
        weighted += w * float(rnd["score"])
    if total_weight <= 0:
        return None
    return round(weighted / total_weight, 1)


def _aggregate_logicality(rounds: list[dict]) -> float:
    totals: list[float] = []
    for rnd in rounds:
        for q in rnd.get("questions") or []:
            ls = q.get("logic_score") or {}
            if isinstance(ls, dict) and isinstance(ls.get("total"), (int, float)):
                totals.append(float(ls["total"]))
    if not totals:
        return 0.0
    return round(sum(totals) / len(totals), 1)


def _compute_score_status(rounds: list[dict] | None) -> str:
    if not rounds:
        return "insufficient"
    answered = 0
    valid_count = 0
    for rnd in rounds:
        for q in rnd.get("questions") or []:
            ans = q.get("answer")
            if ans is None or not str(ans).strip():
                continue
            answered += 1
            if q.get("answer_valid") is True:
                valid_count += 1
    if answered == 0 or valid_count == 0:
        return "insufficient"
    return "ok"


def _score_status_from_transcript(transcript: list[dict] | None) -> str:
    if not transcript:
        return "insufficient"
    user_lines = [str(m.get("text") or "").strip() for m in transcript if m.get("role") == "user"]
    user_lines = [t for t in user_lines if t]
    if not user_lines:
        return "insufficient"
    if all(not assess_answer(t)["answer_valid"] for t in user_lines):
        return "insufficient"
    return "ok"


async def _apply_interview_completion(
    redis: Redis, session: dict[str, Any], payload: InterviewSessionComplete,
) -> dict | None:
    now = datetime.now(timezone.utc).isoformat()
    client_metadata = payload.metadata or {}
    supplied_rounds = client_metadata.get("rounds")
    rounds = supplied_rounds or session.get("rounds") or []
    if supplied_rounds:
        session["rounds"] = supplied_rounds
    final_from_rounds = _compute_weighted_final(rounds) if rounds else None
    transcript = payload.transcript or payload.messages
    score_status = _compute_score_status(rounds) if rounds else _score_status_from_transcript(transcript)
    if client_metadata.get("score_status"):
        score_status = client_metadata["score_status"]
    if score_status == "insufficient":
        session["score"] = None
    else:
        session["score"] = final_from_rounds if final_from_rounds is not None else payload.score
    session["score_status"] = score_status
    session["duration_minutes"] = payload.duration_minutes
    mark_practice_completed(session, now=now)
    dimensions = dict(payload.dimensions or {})
    if rounds:
        logicality = _aggregate_logicality(rounds)
        dimensions["logicality"] = logicality
        dimensions.setdefault("logic", logicality)
        metadata_round_scores = [
            {"name": r.get("name"), "score": r.get("score"), "completed_count": r.get("completed_count")}
            for r in rounds
            if r.get("score") is not None
        ]
    else:
        metadata_round_scores = []
    metadata = {
        **session.get("metadata", {}),
        "dimensions": dimensions,
        "round_scores": metadata_round_scores,
        "score_status": score_status,
    }
    research_path = dict(metadata.get("research_path") or {})
    research_path["answered_at"] = now
    metadata["research_path"] = research_path
    if client_metadata:
        metadata = {**metadata, **client_metadata}
        metadata["research_path"] = {**research_path, **(metadata.get("research_path") or {})}
        if supplied_rounds:
            metadata["round_scores"] = metadata_round_scores
    # Keep the entry references recorded at creation across completion updates.
    entry_fields = ("copilot_attribution", "task_entry_click_id")
    original_metadata = session.get("metadata") or {}
    for field in (*entry_fields, "day14_followup"):
        metadata.pop(field, None)
        if value := original_metadata.get(field):
            metadata[field] = value
    if any(original_metadata.get(field) for field in entry_fields):
        metadata.pop("task_id", None)
        if original_metadata.get("task_id"):
            metadata["task_id"] = original_metadata["task_id"]
    if transcript:
        metadata["transcript"] = transcript
        metadata["messages"] = payload.messages or transcript

    lgd_metrics = None
    if session.get("type") == "lgd" and transcript:
        lgd_meta = metadata.get("lgd") or {}
        lgd_metrics = score_lgd_discussion(
            transcript,
            user_role=metadata.get("user_role") or lgd_meta.get("user_role"),
            participant_count=int(metadata.get("participant_count") or lgd_meta.get("participant_count") or 8),
            user_was_reporter=metadata.get("user_was_reporter") if metadata.get("user_was_reporter") is not None else lgd_meta.get("user_was_reporter"),
        )
        session["lgd_metrics"] = lgd_metrics
        metadata["lgd_metrics"] = lgd_metrics
        if lgd_metrics.get("lgd_report"):
            metadata["lgd_report"] = lgd_metrics["lgd_report"]
        if lgd_metrics.get("timeline"):
            metadata["lgd_timeline"] = lgd_metrics["timeline"]
        if not lgd_metrics.get("spoke"):
            score_status = "insufficient"
            session["score"] = None
        else:
            score_status = _score_status_from_transcript(transcript)
            if score_status == "ok" and session.get("score") is None and lgd_metrics.get("overall_score") is not None:
                session["score"] = lgd_metrics["overall_score"]
        dims_suggested = lgd_metrics.get("dimensions_suggested") or {}
        for key, val in dims_suggested.items():
            if isinstance(val, (int, float)) and key not in dimensions:
                dimensions[key] = float(val)
        metadata["dimensions"] = dimensions
        metadata["score_status"] = score_status
        session["score_status"] = score_status
    session["metadata"] = await checked_resume_metadata(
        redis, session.get("user_id"), metadata,
        previous_attachment=original_metadata if "resume_id" in client_metadata else None,
    )
    return lgd_metrics


async def complete_interview_session(
    redis: Redis,
    session_id: str,
    current_user: UserInDB,
    payload: InterviewSessionComplete,
) -> SessionResponse:
    session, lgd_metrics = await update_accessible_session(
        redis, session_id, current_user, lambda record: _apply_interview_completion(redis, record, payload),
    )
    if lgd_metrics is not None:
        if lgd_report := lgd_metrics.get("lgd_report"):
            await set_json(redis, f"lgd_report:{session['user_id']}", lgd_report)
        await emit_server_event(
            redis,
            session["user_id"],
            "lgd.metrics",
            {
                "session_id": session_id,
                "spoke": lgd_metrics.get("spoke"),
                "overall_score": lgd_metrics.get("overall_score"),
            },
        )
    metadata = session["metadata"]
    score_status = session["score_status"]
    await record_session_completion(redis, session)
    await emit_server_event(
        redis,
        session["user_id"],
        "interview.complete",
        {
            "session_id": session_id,
            "metadata": metadata,
            "score_status": score_status,
        },
    )
    if score_status == "insufficient":
        await emit_server_event(
            redis,
            session["user_id"],
            "report.insufficient",
            {"session_id": session_id},
        )
    return await build_session_response(redis, session)
