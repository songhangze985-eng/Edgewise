from __future__ import annotations

from datetime import datetime, timezone
from typing import Any
from uuid import UUID, uuid4

from fastapi import HTTPException, status
from redis.asyncio import Redis

from app.core.index_store import index_add_user_session
from app.core.redis_client import get_json, set_json
from app.models.schemas import InterviewSessionCreate, SessionResponse, UserInDB
from app.research.pipeline import emit_server_event
from app.services.session_access import build_session_response, require_accessible_session, update_accessible_session
from app.services.copilot_triage import get_copilot_practice_attribution
from app.services.interview_rounds import build_session_rounds, normalize_round_configs
from app.services.job_service import build_job_resume_match, get_job_for_user
from app.services.research_service import merge_client_metadata_for_session, open_day14_followup
from app.services.resume_access import checked_resume_metadata, load_owned_resume
from app.services.structured_session import build_structured_session_rounds


def _now_strings() -> tuple[str, str, str]:
    now = datetime.now(timezone.utc)
    return now.isoformat(), now.date().isoformat(), now.strftime("%H:%M")


def _build_session_topic(payload: InterviewSessionCreate) -> str:
    if payload.topic:
        return payload.topic
    if payload.position:
        return f"{payload.position} 模拟面试"
    return "AI 面试训练"


async def create_interview_session(
    redis: Redis,
    current_user: UserInDB,
    payload: InterviewSessionCreate,
    *,
    coding_rounds: list[dict] | None = None,
) -> SessionResponse:
    created_at, date_value, time_value = _now_strings()
    session_id = uuid4().hex
    user_data = await get_json(redis, f"user:{current_user.id}") or current_user.model_dump()
    metadata = merge_client_metadata_for_session(user_data, payload.metadata)
    metadata.pop("day14_followup", None)
    if metadata.get("source") == "day14_voluntary":
        followup = open_day14_followup(user_data, datetime.fromisoformat(created_at))
        if payload.type != "interview" or followup is None:
            raise HTTPException(status_code=409, detail="当前同意周期的后续练习尚未开放")
        metadata["day14_followup"] = followup
    metadata.pop("copilot_attribution", None)
    click_id = metadata.pop("task_entry_click_id", None)
    if metadata.get("task_id") and isinstance(click_id, str):
        try:
            if str(UUID(click_id)) == click_id:
                metadata["task_entry_click_id"] = click_id
        except ValueError:
            pass
    triage_id = metadata.pop("copilot_triage_id", None)
    if payload.type == "interview" and triage_id is not None:
        attribution = await get_copilot_practice_attribution(user_data, triage_id, metadata.get("task_id"))
        if attribution is not None:
            metadata["copilot_attribution"] = attribution
    if payload.job_id:
        metadata["job_id"] = payload.job_id
    experiment_arm = metadata.get("experiment_arm") or (
        (user_data.get("experiment_assignment") or {}).get("arm")
    )

    round_configs = normalize_round_configs(
        [r.model_dump() for r in payload.rounds] if payload.rounds else None,
        experiment_arm=experiment_arm,
    )
    resume_id = metadata.get("resume_id")
    job_id = metadata.get("job_id") or payload.job_id
    session_position = payload.position
    jd_match: dict[str, Any] | None = None
    resume_record = None

    if job_id:
        job = await get_job_for_user(redis, current_user.id, job_id)
        if not session_position and (job.get("title") or "").strip():
            session_position = job["title"].strip()
        if resume_id:
            resume_record = await load_owned_resume(redis, current_user.id, resume_id, required=True)
            jd_match = build_job_resume_match(job, resume_record, resume_id)
    elif resume_id:
        resume_record = await load_owned_resume(redis, current_user.id, resume_id)
    if resume_record is None:
        resume_id = None
        metadata.pop("resume_id", None)

    session_rounds = coding_rounds
    rounds_notice: str | None = None

    exp_prompts = metadata.get("experience_practice_questions")
    if (
        payload.type == "interview"
        and isinstance(exp_prompts, list)
        and exp_prompts
    ):
        from app.services.experience_service import build_experience_practice_rounds

        session_rounds = build_experience_practice_rounds(exp_prompts)

    if payload.type == "interview":
        from app.services.single_interview_taxonomy import (
            build_60_40_curated_question_plan,
            build_lgd_report_json,
            build_resume_handoff_json,
            generate_post_deep_dive_handoff_probes,
        )

        saved_lgd_report = (
            metadata.get("lgd_report")
            or (metadata.get("context_handoff") or {}).get("lgd_report_json")
            or await get_json(redis, f"lgd_report:{current_user.id}")
        )
        resume_handoff = build_resume_handoff_json(
            resume_record,
            position=session_position or "AI 产品经理 / Agent 应用工程师",
            dossier=metadata.get("candidate_dossier"),
        )
        lgd_handoff = saved_lgd_report if isinstance(saved_lgd_report, dict) else build_lgd_report_json([])
        handoff_bundle = generate_post_deep_dive_handoff_probes(
            resume_json=resume_handoff,
            lgd_report_json=lgd_handoff,
        )
        metadata["context_handoff"] = handoff_bundle

        if (
            metadata.get("taxonomy_mode") == "60_40_blueprint"
            and metadata.get("mode") != "structured"
            and metadata.get("mode") != "one_way"
            and metadata.get("source") != "experiment_assigned_practice"
            and not session_rounds
        ):
            curated_qs = build_60_40_curated_question_plan(
                position=session_position or "AI 产品经理 / Agent 应用工程师",
                resume_json=resume_handoff,
                lgd_report_json=lgd_handoff,
            )
            session_rounds = [
                {
                    "name": "一轮 · 60%标准结构化评估（破冰/深挖/工具/行为）",
                    "type": "standard",
                    "reverse_qa": False,
                    "questions": [q for q in curated_qs if q.get("taxonomy_class") == "standard"],
                    "completed_count": 0,
                    "score": None,
                    "reverse_qa_items": [],
                },
                {
                    "name": "二轮 · 40%非标准高阶压测（LGD联动/压力反驳/MVP场景/费米/反问）",
                    "type": "standard",
                    "reverse_qa": True,
                    "questions": [q for q in curated_qs if q.get("taxonomy_class") == "non_standard"],
                    "completed_count": 0,
                    "score": None,
                    "reverse_qa_items": [],
                },
            ]

    if payload.type == "interview" and metadata.get("mode") == "structured":
        structured_cfg = metadata.get("structured") or {}
        session_rounds, rounds_notice = await build_structured_session_rounds(redis, structured_cfg)
        if session_rounds:
            metadata["structured"] = {
                **structured_cfg,
                "question_ids": [
                    q["id"]
                    for rnd in session_rounds
                    for q in (rnd.get("questions") or [])
                ],
            }
    elif payload.type == "interview" and not metadata.get("question_ids") and not session_rounds:
        session_rounds, rounds_notice = await build_session_rounds(
            redis,
            current_user.id,
            round_configs,
            resume_id=resume_id,
            difficulty=payload.difficulty,
            interview_type=metadata.get("interview_type"),
            position=session_position,
            jd_match=jd_match,
            negotiation_prefs=metadata.get("negotiation_prefs"),
            session_lang=metadata.get("lang"),
        )
        if rounds_notice:
            metadata["rounds_notice"] = rounds_notice
            if "放宽" in rounds_notice:
                await emit_server_event(
                    redis,
                    current_user.id,
                    "question.pool_relaxed",
                    {
                        "session_id": session_id,
                        "notice": rounds_notice,
                        "interview_type": metadata.get("interview_type"),
                        "position": payload.position,
                        "difficulty": payload.difficulty,
                    },
                )

    session_record = {
        "id": session_id,
        "user_id": current_user.id,
        "type": payload.type,
        "position": session_position,
        "difficulty": payload.difficulty,
        "topic": payload.topic or (f"{session_position} 模拟面试" if session_position else _build_session_topic(payload)),
        "question_id": payload.question_id,
        "status": "in_progress",
        "score": None,
        "duration_minutes": None,
        "date": date_value,
        "time": time_value,
        "created_at": created_at,
        "updated_at": created_at,
        "completed_at": None,
        "rounds": session_rounds,
        "metadata": metadata,
    }

    if coding_rounds is not None:
        session_record["code_attempts"] = []
        session_record["explain_transcript"] = ""

    await set_json(redis, f"session:{session_id}", session_record)
    await index_add_user_session(
        redis,
        current_user.id,
        session_id,
        datetime.now(timezone.utc).timestamp(),
    )
    metadata = session_record.get("metadata") or {}
    await emit_server_event(
        redis,
        current_user.id,
        "interview.session.created",
        {
            "session_id": session_id,
            "task_id": metadata.get("task_id"),
            "position": session_record.get("position"),
        },
    )
    if metadata.get("lang"):
        await emit_server_event(
            redis,
            current_user.id,
            "interview.lang",
            {
                "session_id": session_id,
                "lang": metadata.get("lang"),
            },
        )
    if session_rounds and coding_rounds is None:
        await emit_server_event(
            redis,
            current_user.id,
            "interview.rounds.configured",
            {
                "session_id": session_id,
                "round_count": len(session_rounds),
                "rounds": [
                    {
                        "name": r["name"],
                        "question_count": len(r.get("questions") or []),
                    }
                    for r in session_rounds
                ],
            },
        )
    return await build_session_response(redis, session_record)


async def patch_interview_session_metadata(
    redis: Redis,
    session_id: str,
    current_user: UserInDB,
    metadata_patch: dict[str, Any],
) -> SessionResponse:
    async def apply(session):
        if session.get("status") == "completed":
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Cannot update metadata for a completed session",
            )

        now = datetime.now(timezone.utc).isoformat()
        updates = {key: value for key, value in metadata_patch.items() if key != "day14_followup"}
        previous = session.get("metadata") or {}
        session["metadata"] = await checked_resume_metadata(
            redis, session.get("user_id"), {**previous, **updates},
            previous_attachment=previous if "resume_id" in updates else None,
        )
        session["updated_at"] = now

    session, _ = await update_accessible_session(redis, session_id, current_user, apply)
    return await build_session_response(redis, session)
