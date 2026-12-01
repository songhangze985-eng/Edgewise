from __future__ import annotations

from datetime import datetime, timezone
from uuid import uuid4


def can_read_question(question: dict, owner_id: str | None) -> bool:
    return question.get("type") != "resume_specific" or (
        owner_id is not None and question.get("user_id") == owner_id
    )


def suggest_related_questions(source: dict, candidates: list[dict]) -> list[dict]:
    question_id = source.get("id")
    category = source["category"]
    difficulty = source["difficulty"]
    owner_id = source.get("user_id") if source.get("type") == "resume_specific" else None
    related_items: list[dict] = []
    for question in candidates:
        if question["id"] == question_id or not can_read_question(question, owner_id):
            continue
        if question["category"] == category or question["difficulty"] == difficulty:
            related_items.append({"id": question["id"], "title": question["title"]})
        if len(related_items) >= 3:
            break

    return related_items


def build_question_record(payload: dict, existing_questions: list[dict] | None = None) -> dict:
    now = datetime.now(timezone.utc).isoformat()
    question_id = payload.get("id") or uuid4().hex[:8].upper()
    category = payload["category"]
    title = payload["title"]
    difficulty = payload["difficulty"]

    if category == "行为题":
        star = payload.get("star") or {
            "s": "简述项目或场景背景，明确挑战和上下文。",
            "t": "说明你承担的职责、目标和衡量标准。",
            "a": "重点描述你的关键动作、决策与协作方式。",
            "r": "量化结果并补充你的复盘与迁移能力。",
        }
    else:
        star = payload.get("star") or {
            "s": "快速定义问题边界和已知条件。",
            "t": "说明你要解决的核心目标或判断标准。",
            "a": "分步骤展开分析、拆解框架和推理过程。",
            "r": "给出结论、风险和下一步验证思路。",
        }

    qtype = payload.get("type") or "professional"
    record = {
        "id": question_id,
        "title": title,
        "category": category,
        "difficulty": difficulty,
        "type": qtype,
        "lang": payload.get("lang") or "zh-CN",
        "tags": payload.get("tags", []),
        "count": payload.get("count", 0),
        "collected": payload.get("collected", False),
        "history": payload.get("history", []),
        "related": payload.get("related") or suggest_related_questions({**payload, "id": question_id}, existing_questions or []),
        "created_at": payload.get("created_at", now),
        "updated_at": now,
        "follow_ups": payload.get("follow_ups") or [],
        "keywords": payload.get("keywords") or [],
        "source_project": payload.get("source_project"),
        "user_id": payload.get("user_id"),
    }
    if qtype in ("general", "resume_specific", "structured"):
        record["assessment_points"] = payload.get("assessment_points") or "考察表达结构、经历深度与岗位匹配度。"
        record["answer_structure"] = payload.get("answer_structure") or "开场定位 → 核心经历 → 与岗位的连接 → 简短总结。"
        record["ideal"] = None
        record["star"] = None
        if qtype == "structured":
            record["structured_category"] = payload.get("structured_category") or "analysis"
            record["source_label"] = payload.get("source_label") or "谈锋自编练习题"
    elif qtype == "coding":
        record["ideal"] = None
        record["star"] = None
        record["problem_statement"] = payload.get("problem_statement") or title
        record["signature"] = payload.get("signature") or ""
        record["starter_code"] = payload.get("starter_code") or payload.get("signature") or ""
        record["coding_language"] = payload.get("coding_language") or "javascript"
        record["entry_point"] = payload.get("entry_point") or "solution"
        record["samples"] = payload.get("samples") or []
        record["hidden_tests"] = payload.get("hidden_tests") or []
        record["assessment_points"] = payload.get("assessment_points") or "考察算法实现、复杂度分析与边界处理。"
        record["answer_structure"] = payload.get("answer_structure") or "思路口述 → 编码 → 样例自测 → 复杂度与边界说明。"
    else:
        record["ideal"] = payload.get("ideal") or (
            f"回答《{title}》时，建议先给出结构化框架，再结合真实经历或案例量化结果。"
        )
        record["star"] = star
        record["assessment_points"] = payload.get("assessment_points")
        record["answer_structure"] = payload.get("answer_structure")
    return record
