"""Institutional org / university workshop membership and consent."""

from __future__ import annotations

from typing import Any

from fastapi import HTTPException, status
from redis.asyncio import Redis

from app.core.redis_client import get_durable_json, get_json
from app.models.schemas import UserInDB
from app.services.org_aggregate import build_org_aggregate
from app.services.org_directory import get_org, get_org_by_invite_code, list_orgs
from app.services.org_memberships import (
    VALID_SHARE_SCOPES,
    get_org_consent,
    get_org_member_ids,
    join_org_membership,
    org_join_is_pending,
    user_org_role,
)
from app.services.org_mentor_shares import get_manual_shared_session_ids, get_mentor_visible_sessions
from app.services.org_workshops import get_org_workshops, get_workshop_completions


async def assert_org_admin_or_platform(
    redis: Redis, user: UserInDB, org_id: str
) -> None:
    if user.is_admin:
        return
    role = await user_org_role(redis, user.id, org_id)
    if role != "admin":
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="需要机构管理员权限")


async def list_orgs_admin(redis: Redis) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for org in await list_orgs(redis):
        org_id = org["id"]
        member_count = len(await get_org_member_ids(redis, org_id))
        rows.append(
            {
                "id": org_id,
                "name": org.get("name"),
                "pilot_period": org.get("pilot_period"),
                "invite_code": org.get("invite_code"),
                "fee_paid": org.get("fee_paid"),
                "invite_method": org.get("invite_method"),
                "human_coaching": org.get("human_coaching"),
                "member_count": member_count,
                "created_at": org.get("created_at"),
            }
        )
    rows.sort(key=lambda r: r.get("created_at") or "", reverse=True)
    return rows


async def preview_join(redis: Redis, code: str) -> dict[str, Any]:
    org = await get_org_by_invite_code(redis, code)
    return {
        "org_id": org["id"],
        "name": org.get("name") or "",
        "pilot_period": org.get("pilot_period") or "",
        "service_description": org.get("service_description") or "",
        "invite_code": code.strip().upper(),
    }


async def join_org(
    redis: Redis,
    user: UserInDB,
    code: str,
    *,
    cohort: str,
    org_consent_accepted: bool,
    share_with_mentor: bool,
    share_scope: str,
) -> dict[str, Any]:
    if not org_consent_accepted:
        raise HTTPException(status_code=400, detail="请先阅读并确认机构数据说明")
    if share_scope not in VALID_SHARE_SCOPES:
        raise HTTPException(status_code=400, detail="无效的分享范围")

    org = await get_org_by_invite_code(redis, code)
    return await join_org_membership(
        redis, user.id, org["id"], org, cohort=cohort, share_with_mentor=share_with_mentor, share_scope=share_scope,
    )


async def get_membership(redis: Redis, user_id: str) -> dict[str, Any] | None:
    user_data = await get_durable_json(redis, f"user:{user_id}")
    consent = await get_org_consent(redis, user_id)
    if not user_data or not user_data.get("org_id"):
        if not consent:
            return None
        org_id = consent.get("org_id")
    else:
        org_id = user_data.get("org_id")
        if user_data.get("org_role") == "member" and await org_join_is_pending(org_id, user_id):
            return None
    org = await get_org(redis, org_id) if org_id else None
    role = user_data.get("org_role") if user_data else None
    if org_id and not role:
        role = await user_org_role(redis, user_id, org_id, account=user_data)
    shared = await get_manual_shared_session_ids(user_id, org_id) if org_id else set()
    workshops: list[dict[str, Any]] = []
    if org_id and role == "member":
        catalog = await get_org_workshops(redis, org_id)
        completions = await get_workshop_completions(redis, org_id, [ws["id"] for ws in catalog], user_id=user_id)
        for ws in catalog:
            workshops.append(
                {
                    "id": ws["id"],
                    "title": ws.get("title") or "",
                    "mode": ws.get("mode") or "revision",
                    "task_slug": ws.get("task_slug") or "",
                    "completed": (ws["id"], user_id) in completions,
                }
            )
    return {
        "org_id": org_id,
        "org_name": (org or {}).get("name") or "",
        "role": role,
        "consent": consent,
        "shared_session_ids": sorted(shared),
        "workshops": workshops,
    }


def _mentor_safe_session(session: dict[str, Any]) -> dict[str, Any]:
    """No scores, rankings, or hiring-style reports."""
    rounds = session.get("rounds") or []
    questions_summary: list[dict[str, Any]] = []
    for rnd in rounds:
        for q in rnd.get("questions") or []:
            rev = q.get("revision") or {}
            questions_summary.append(
                {
                    "title": q.get("title") or q.get("text") or "题目",
                    "revision_decision": rev.get("decision"),
                    "attempt_count": len(q.get("attempts") or []),
                }
            )
    metadata = session.get("metadata") or {}
    return {
        "session_id": session.get("id"),
        "session_type": metadata.get("interview_type") or session.get("type") or "interview",
        "completed_at": session.get("completed_at"),
        "question_count": len(questions_summary),
        "questions": questions_summary,
        "note": "仅展示学生同意分享的练习摘要，不含分数与录用建议。",
    }


async def list_mentor_shared_sessions(redis: Redis, mentor: UserInDB) -> list[dict[str, Any]]:
    user_data = await get_durable_json(redis, f"user:{mentor.id}")
    org_id = getattr(mentor, "org_id", None) or (user_data or {}).get("org_id")
    if not org_id:
        raise HTTPException(status_code=400, detail="未关联机构")
    role = await user_org_role(redis, mentor.id, org_id, account=user_data)
    if role not in ("mentor", "admin") and not (user_data and user_data.get("is_admin")):
        raise HTTPException(status_code=403, detail="需要指导者权限")

    member_ids = await get_org_member_ids(redis, org_id)
    rows: list[dict[str, Any]] = []
    for mid in member_ids:
        consent = await get_org_consent(redis, mid, org_id=org_id)
        if not consent:
            continue
        sessions = await get_mentor_visible_sessions(redis, mid, consent)
        if not sessions:
            continue
        member_user = await get_json(redis, f"user:{mid}")
        label = (member_user or {}).get("name") or mid[:8]
        for session in sessions:
            row = _mentor_safe_session(session)
            row["member_label"] = label
            rows.append(row)
    rows.sort(key=lambda r: r.get("completed_at") or "", reverse=True)
    return rows


async def get_aggregate_for_user(redis: Redis, user: UserInDB, org_id: str) -> dict[str, Any]:
    await assert_org_admin_or_platform(redis, user, org_id)
    try:
        return await build_org_aggregate(redis, org_id)
    except ValueError as exc:
        if str(exc) == "org_not_found":
            raise HTTPException(status_code=404, detail="机构不存在") from exc
        raise
