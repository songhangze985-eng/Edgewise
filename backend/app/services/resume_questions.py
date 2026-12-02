"""Generate resume-specific interview questions from parsed resume data."""

from __future__ import annotations

import re
from datetime import datetime, timezone
from uuid import uuid4

from redis.asyncio import Redis

from app.core.redis_client import get_json, load_question_catalog
from app.core.resume_question_store import active_resume_questions, replace_resume_questions
from app.data.question_difficulty import DIFFICULTY_LABELS
from app.models.schemas import ResumeParsedData
from app.services.question_record import build_question_record, can_read_question
from app.services.resume_access import load_owned_resume

MAX_QUESTIONS_PER_PROJECT = 2

METRIC_PATTERN = re.compile(r"\d+%|\d+万|\d+人|\d+倍|提升|降低|增长")


def _project_keywords(project: dict, skills: list[str]) -> list[str]:
    keywords: list[str] = []
    name = (project.get("name") or "").strip()
    desc = (project.get("desc") or "").strip()
    if name:
        keywords.append(name)
    for skill in skills:
        if skill and (skill in desc or skill.lower() in desc.lower()):
            keywords.append(skill)
    for token in re.findall(r"[A-Za-z][A-Za-z0-9+#.]{1,20}|[\u4e00-\u9fff]{2,6}", desc):
        if token not in keywords and len(keywords) < 8:
            keywords.append(token)
    return keywords[:8]


def _extract_metric(desc: str) -> str | None:
    if not desc:
        return None
    match = METRIC_PATTERN.search(desc)
    if match:
        start = max(0, match.start() - 10)
        end = min(len(desc), match.end() + 15)
        return desc[start:end].strip()
    return None


def _tech_from_desc(desc: str, skills: list[str]) -> str | None:
    for skill in skills:
        if skill and skill in desc:
            return skill
    tech = re.search(r"[A-Za-z][A-Za-z0-9+#.]{1,20}", desc or "")
    return tech.group(0) if tech else None


def build_questions_from_resume(resume_record: dict) -> list[dict]:
    parsed_raw = resume_record.get("parsed_data") or {}
    parsed = ResumeParsedData.model_validate(parsed_raw)
    skills = parsed.skills or []
    out: list[dict] = []

    for project in parsed.projects or []:
        pdata = project.model_dump() if hasattr(project, "model_dump") else project
        name = (pdata.get("name") or "").strip()
        desc = (pdata.get("desc") or "").strip()
        if not name:
            continue

        keywords = _project_keywords(pdata, skills)
        candidates: list[dict] = []

        candidates.append(
            {
                "title": f"在 {name} 中，你遇到的最大技术难题是什么？你是怎么解决的？",
                "template_id": "tech_challenge",
            }
        )
        tech = _tech_from_desc(desc, skills)
        if tech:
            candidates.append(
                {
                    "title": f"你在 {name} 里具体负责哪一部分？{tech} 是你自己选的吗，为什么？",
                    "template_id": "ownership_tech",
                }
            )
        metric = _extract_metric(desc)
        if metric:
            candidates.append(
                {
                    "title": f"{metric} 这个结果是怎么衡量出来的？",
                    "template_id": "metric_how",
                }
            )
        candidates.append(
            {
                "title": f"如果重做 {name}，你会改掉哪个决定？",
                "template_id": "redo_decision",
            }
        )

        for item in candidates[:MAX_QUESTIONS_PER_PROJECT]:
            out.append(
                {
                    "title": item["title"],
                    "source_project": name,
                    "keywords": keywords,
                    "template_id": item["template_id"],
                }
            )

    return out


async def regenerate_user_resume_questions(
    redis: Redis,
    user_id: str,
    resume_id: str,
) -> list[str]:
    """Replace user's resume_specific questions; returns new question ids."""
    resume = await load_owned_resume(redis, user_id, resume_id)
    if resume is None:
        return []

    payloads = build_questions_from_resume(resume)
    now = datetime.now(timezone.utc).isoformat()
    questions = []

    for payload in payloads:
        question_id = f"RS{uuid4().hex.upper()}"
        record = build_question_record(
            {
                "id": question_id,
                "title": payload["title"],
                "category": "通用题",
                "difficulty": DIFFICULTY_LABELS["medium"],
                "type": "resume_specific",
                "user_id": user_id,
                "source_project": payload["source_project"],
                "keywords": payload.get("keywords", []),
                "assessment_points": "验证简历项目真实性、个人贡献与技术深度。",
                "answer_structure": "背景 → 你的职责 → 关键行动 → 可验证的结果。",
                "tags": ["简历专属", payload["source_project"]],
                "created_at": now,
            },
        )
        questions.append(record)

    return await replace_resume_questions(redis, resume, questions)


async def visible_question_catalog(
    redis: Redis, owner_id: str | None, *, detail_id: str | None = None,
) -> dict[str, dict]:
    rows = await load_question_catalog(redis)
    batch = await active_resume_questions(owner_id) if owner_id else None
    legacy_owner = owner_id if batch is None else None
    visible = {q["id"]: q for q in rows if can_read_question(q, legacy_owner)}
    personal = {q["id"]: q for q in batch or []}
    if detail_id is not None and detail_id not in personal:
        # Resolve direct links even when an old document has no catalog entry.
        q = await get_json(redis, f"question:{detail_id}")
        if q and can_read_question(q, legacy_owner):
            visible[detail_id] = q
        else:
            visible.pop(detail_id, None)
    visible.update(personal)
    return dict(sorted(visible.items()))
