"""Own job description validation and resume matching."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any
from uuid import uuid4

from fastapi import HTTPException, status
from redis.asyncio import Redis

from app.core.document_updates import DocumentUpdateConflict
from app.core.job_store import job_records
from app.core.redis_client import get_json
from app.services.jd_parser import (
    compute_skill_match,
    default_jd_parser,
    extract_resume_skill_terms,
    infer_job_title,
)

SHORT_JD_CHARS = 50


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _require_job_owner(job: dict[str, Any] | None, user_id: str) -> dict[str, Any]:
    if job is None or job.get("deleted") is True:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Job description not found")
    if job.get("user_id") != user_id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Access denied")
    return job


async def get_job_for_user(redis: Redis, user_id: str, job_id: str) -> dict[str, Any]:
    return _require_job_owner(await job_records.load(redis, job_id), user_id)


async def create_job(
    user_id: str,
    *,
    raw_text: str,
    title: str | None = None,
    keywords: list[str] | None = None,
) -> dict[str, Any]:
    text = (raw_text or "").strip()
    if not text:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="JD text is required")

    parsed_keywords = keywords if keywords is not None else default_jd_parser.extract_keywords(text)
    parsed_keywords = [k.strip() for k in parsed_keywords if k and str(k).strip()]

    job_id = uuid4().hex
    now = _now_iso()
    resolved_title = (title or infer_job_title(text) or "").strip() or None

    record = {
        "id": job_id,
        "user_id": user_id,
        "title": resolved_title or "",
        "raw_text": text,
        "keywords": parsed_keywords,
        "created_at": now,
        "updated_at": now,
    }

    await job_records.create(record)
    return _public_job_view(record)


async def list_jobs(user_id: str) -> list[dict[str, Any]]:
    jobs = await job_records.list_owned(user_id)
    jobs.sort(key=lambda job: (job.get("created_at") or "", job["id"]), reverse=True)
    return [_public_job_view(job) for job in jobs]


async def delete_job(redis: Redis, user_id: str, job_id: str) -> None:
    await get_job_for_user(redis, user_id, job_id)
    try:
        deleted = await job_records.erase(redis, user_id, job_id)
    except DocumentUpdateConflict:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Job description is being updated") from None
    if not deleted:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Job description not found")


def _public_job_view(job: dict[str, Any]) -> dict[str, Any]:
    raw_text = job.get("raw_text") or ""
    keywords = job.get("keywords") or []
    return {
        "id": job["id"],
        "title": job.get("title") or None,
        "raw_text": raw_text,
        "keywords": keywords,
        "created_at": job.get("created_at") or "",
        "updated_at": job.get("updated_at") or "",
        "short_text_warning": len(raw_text.strip()) < SHORT_JD_CHARS,
        "needs_manual_keywords": len(keywords) == 0 and bool(raw_text.strip()),
    }


async def match_job_to_resume(
    redis: Redis,
    user_id: str,
    job: dict[str, Any],
    resume_id: str,
) -> dict[str, Any]:
    _require_job_owner(job, user_id)
    resume = await get_json(redis, f"resume:{resume_id}")
    if resume is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Resume not found")
    if resume.get("user_id") != user_id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Access denied")

    jd_keywords = job.get("keywords") or []
    resume_terms = extract_resume_skill_terms(resume)
    return {
        "job_id": job["id"],
        "resume_id": resume_id,
        **compute_skill_match(jd_keywords, resume_terms),
    }


def build_gap_fill_session_question(keyword: str) -> dict[str, Any]:
    from uuid import uuid4

    kw = keyword.strip()
    qid = f"JDG{uuid4().hex[:6].upper()}"
    return {
        "id": qid,
        "type": "resume_specific",
        "title": f"【补位题】岗位要求涉及「{kw}」，请结合真实经历说明掌握程度与具体案例（勿编造未参与的项目）。",
        "category": "行为题",
        "keywords": [kw],
        "jd_align": "gap_fill",
        "source_project": None,
        "answer": None,
        "score": None,
        "logic_score": None,
        "logic_rule_version": None,
        "answer_valid": None,
        "invalid_reason": None,
    }


def annotate_overlap_deep_dig(question_item: dict[str, Any], overlap_terms: set[str]) -> None:
    q_keywords = {str(k).strip().lower() for k in (question_item.get("keywords") or [])}
    if q_keywords & {t.lower() for t in overlap_terms}:
        question_item["jd_align"] = "overlap"
        question_item["jd_deep_dig"] = True
