"""Institution admission, roles and sharing consent."""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any

from fastapi import HTTPException
from redis.asyncio import Redis

from app.core.document_updates import DocumentUpdateConflict, Unchanged, update_cached_document, update_document
from app.core.mongo_client import ORG_MEMBERSHIP_DOC_TYPE, mongo_store
from app.core.redis_client import get_durable_json, refresh_json_cache
from app.research.event_delivery import deliver_research_event
from app.research.events import ORG_JOINED_EVENT, user_has_research_consent
from app.services.org_directory import get_org

VALID_SHARE_SCOPES = frozenset({"session", "all"})
_JOINED_STATES = ("publishing", "joined")
logger = logging.getLogger(__name__)


def _consent_key(user_id: str) -> str:
    return f"user:{user_id}:org_consent"


def _membership_id(org_id: str, user_id: str) -> str:
    return f"org:membership:{org_id}:{user_id}"


def _legacy_members_key(org_id: str) -> str:
    return f"org:{org_id}:members"


async def restore_legacy_org_memberships(user_id: str | None = None, *, org_id: str | None = None) -> None:
    memberships = mongo_store.collection("system_indexes")
    restored_count = 0

    async def restore(proven_org: Any, proven_user: Any) -> None:
        nonlocal restored_count
        if not isinstance(proven_org, str) or not proven_org or not isinstance(proven_user, str) or not proven_user:
            return
        inserted = await memberships.insert_if_absent(_membership_id(proven_org, proven_user), {
            "doc_type": ORG_MEMBERSHIP_DOC_TYPE, "org_id": proven_org, "user_id": proven_user, "state": "joined",
        })
        restored_count += int(inserted)

    event_filters: dict[str, Any] = {
        "event": ORG_JOINED_EVENT, "_append_receipt": {"$exists": False},
        "props.org_id": org_id if org_id is not None else {"$exists": True},
    }
    account_filters: dict[str, Any] = {"org_joined_at": {"$exists": True}}
    if user_id is not None:
        event_filters["user_id"] = user_id
        account_filters["_id"] = f"user:{user_id}"

    # The historical server emitted this event after saving the account.
    async for event in mongo_store.collection("research_events").iter_documents(event_filters):
        props = event.get("props")
        if isinstance(props, dict):
            await restore(props.get("org_id"), event.get("user_id"))

    users = mongo_store.collection("users")
    async for account in users.iter_documents(account_filters):
        account_id = account.get("id")
        joined_at = account.get("org_joined_at")
        if not account_id or account["_id"] != f"user:{account_id}" or joined_at == account.get("org_role_assigned_at"):
            continue
        try:
            if datetime.fromisoformat(joined_at).utcoffset() is None:
                continue
        except (ValueError, TypeError):
            continue

        proven_org = account.get("org_id") if account.get("org_role") == "member" else None
        if not proven_org:
            # A later role assignment can replace the profile's institution.
            consent = await users.find_one({"_id": _consent_key(account_id)})
            if consent and consent.get("accepted_at") == joined_at:
                proven_org = consent.get("org_id")
        if org_id is None or org_id == proven_org:
            await restore(proven_org, account_id)
    if restored_count:
        logger.info("Restored %d institution memberships from historical evidence", restored_count)


async def _get_membership(org_id: str, user_id: str) -> dict[str, Any] | None:
    return await mongo_store.collection("system_indexes").find_one({"_id": _membership_id(org_id, user_id)})


async def org_join_is_pending(org_id: str, user_id: str) -> bool:
    membership = await _get_membership(org_id, user_id)
    return membership is not None and membership["state"] == "joining"


async def is_org_member(redis: Redis, org_id: str, user_id: str) -> bool:
    membership = await _get_membership(org_id, user_id)
    if membership is not None:
        return membership["state"] in _JOINED_STATES
    return bool(await redis.sismember(_legacy_members_key(org_id), user_id))


async def get_org_member_ids(redis: Redis, org_id: str) -> set[str]:
    members = set(await redis.smembers(_legacy_members_key(org_id)))
    async for membership in mongo_store.collection("system_indexes").iter_documents({
        "doc_type": ORG_MEMBERSHIP_DOC_TYPE, "org_id": org_id,
    }):
        if membership["state"] in _JOINED_STATES:
            members.add(membership["user_id"])
        else:
            members.discard(membership["user_id"])
    return members


def _mentor_org_ids(account: dict[str, Any]) -> set[str]:
    if "org_mentor_org_ids" in account:
        return set(account["org_mentor_org_ids"])
    if account.get("org_role") == "mentor" and account.get("org_id"):
        return {account["org_id"]}
    return set()


async def user_org_role(
    redis: Redis, user_id: str, org_id: str, *, account: dict[str, Any] | None = None,
) -> str | None:
    if account is None:
        account = await get_durable_json(redis, f"user:{user_id}")
    if (account and org_id in _mentor_org_ids(account)) or await redis.sismember(f"org:{org_id}:mentors", user_id):
        return "mentor"
    org = await get_org(redis, org_id)
    if org and user_id in (org.get("admin_user_ids") or []):
        return "admin"
    if await is_org_member(redis, org_id, user_id):
        return "member"
    return None


async def add_org_mentor(redis: Redis, org_id: str, mentor_user_id: str) -> None:
    org = await get_org(redis, org_id)
    if not org:
        raise HTTPException(status_code=404, detail="机构不存在")

    def assign(account: dict[str, Any]) -> None:
        now = datetime.now(timezone.utc).isoformat()
        account.update({
            "org_mentor_org_ids": sorted(_mentor_org_ids(account) | {org_id}),
            "org_id": org_id,
            "org_role": "mentor",
            "org_role_assigned_at": now,
            "updated_at": now,
        })

    await update_cached_document(redis, f"user:{mentor_user_id}", assign)


async def join_org_membership(
    redis: Redis,
    user_id: str,
    org_id: str,
    org: dict[str, Any],
    *,
    cohort: str,
    share_with_mentor: bool,
    share_scope: str,
) -> dict[str, Any]:
    memberships = mongo_store.collection("system_indexes")
    doc_id = _membership_id(org_id, user_id)
    membership = await _get_membership(org_id, user_id)
    if membership is None:
        if await redis.sismember(_legacy_members_key(org_id), user_id):
            raise HTTPException(status_code=400, detail="您已加入该机构")
        await restore_legacy_org_memberships(user_id, org_id=org_id)
        membership = await _get_membership(org_id, user_id)

    if membership is None:
        user = await get_durable_json(redis, f"user:{user_id}")
        if user is None:
            raise HTTPException(status_code=404, detail="用户不存在")
        research_cycle = user["research_consent"].get("accepted_at") if user_has_research_consent(user) else None
        now = datetime.now(timezone.utc).isoformat()
        distinction = {field: org.get(field) for field in ("fee_paid", "invite_method", "human_coaching")}
        consent = {
            "org_id": org_id,
            "share_with_mentor": bool(share_with_mentor),
            "share_scope": share_scope,
            "cohort": cohort.strip(),
            "accepted_at": now,
            "updated_at": now,
            "research_distinction": {
                "fee_paid": bool(distinction["fee_paid"]),
                "invite_method": distinction["invite_method"] or "admin_invite",
                "human_coaching": bool(distinction["human_coaching"]),
            },
        }
        await memberships.insert_if_absent(doc_id, {
            "doc_type": ORG_MEMBERSHIP_DOC_TYPE, "org_id": org_id, "user_id": user_id, "state": "joining",
            "consent": consent,
            "event": {
                "event": ORG_JOINED_EVENT,
                "ts": now,
                "consent_cycle": research_cycle,
                "props": {"org_id": org_id, "cohort": consent["cohort"], **distinction},
            },
        })
        membership = await _get_membership(org_id, user_id)
        if membership is None:
            raise HTTPException(status_code=503, detail="机构加入状态待确认")

    joined = await _finish_join(redis, membership)
    if not joined:
        raise HTTPException(status_code=400, detail="您已加入该机构")
    return {"org_id": org_id, "consent": membership["consent"]}


async def _finish_join(redis: Redis, membership: dict[str, Any]) -> bool:
    memberships = mongo_store.collection("system_indexes")
    user_id = membership["user_id"]
    user_key = f"user:{user_id}"
    consent_key = _consent_key(user_id)
    claimed = False
    if membership["state"] == "joining":
        consent = membership["consent"]
        event = membership["event"]
        accepted_at = event["ts"]

        def save_consent(current: dict[str, Any]) -> None | Unchanged[None]:
            if (current.get("accepted_at") or "") >= accepted_at:
                return Unchanged(None)
            current.update(consent)

        def save_profile(current: dict[str, Any]) -> None | Unchanged[None]:
            role_assigned_at = current.get("org_role_assigned_at") or current.get("org_joined_at") or ""
            if role_assigned_at >= accepted_at:
                return Unchanged(None)
            if "org_mentor_org_ids" not in current and current.get("org_role") == "mentor":
                current["org_mentor_org_ids"] = sorted(_mentor_org_ids(current))
            current.update({
                "org_id": membership["org_id"],
                "org_role": "member",
                "org_role_assigned_at": accepted_at,
                "org_joined_at": accepted_at,
                "org_invite_method": event["props"]["invite_method"],
                "org_fee_paid": event["props"]["fee_paid"],
                "org_human_coaching": event["props"]["human_coaching"],
                "updated_at": datetime.now(timezone.utc).isoformat(),
            })

        await update_document(redis, consent_key, save_consent, initial={})
        if await update_document(redis, user_key, save_profile) is None:
            raise HTTPException(status_code=404, detail="用户不存在")
        committed = await memberships.update_one(
            {"_id": membership["_id"], "state": "joining"}, {"$set": {"state": "publishing"}}, upsert=False,
        )
        claimed = bool(committed["matched_count"])

    if claimed or membership["state"] == "publishing":
        try:
            await refresh_json_cache(redis, user_key)
            await refresh_json_cache(redis, consent_key)
            # This event has no derived fields or survey triggers.
            outcome = await deliver_research_event(
                redis, user_id, membership["event"], receipt_id=f"research:{membership['_id']}", dispatch=False,
            )
            if outcome["status"] in ("accepted", "duplicate"):
                await memberships.update_one(
                    {"_id": membership["_id"], "state": "publishing"},
                    {"$set": {"state": "joined", "consent": None, "event": None}}, upsert=False,
                )
        except Exception:
            logger.exception("Institution join publication remains pending for %s", membership["_id"])
    return claimed


async def replay_pending_org_joins(redis: Redis, user_id: str | None = None) -> None:
    filters: dict[str, Any] = {"doc_type": ORG_MEMBERSHIP_DOC_TYPE, "state": {"$in": ["joining", "publishing"]}}
    if user_id is not None:
        filters["user_id"] = user_id
    async for membership in mongo_store.collection("system_indexes").iter_documents(filters):
        try:
            await _finish_join(redis, membership)
        except Exception:
            logger.exception("Institution join remains pending for %s", membership["_id"])


async def get_org_consent(redis: Redis, user_id: str, *, org_id: str | None = None) -> dict[str, Any] | None:
    consent = await get_durable_json(redis, _consent_key(user_id))
    if not consent:
        return None
    consent_org_id = consent.get("org_id")
    if org_id is not None and consent_org_id != org_id:
        return None
    if consent_org_id and await org_join_is_pending(consent_org_id, user_id):
        return None
    return consent


async def update_org_consent(
    redis: Redis,
    user_id: str,
    *,
    share_with_mentor: bool | None = None,
    share_scope: str | None = None,
    cohort: str | None = None,
) -> dict[str, Any]:
    async def change(consent: dict[str, Any]) -> None:
        org_id = consent.get("org_id")
        if not consent or (org_id and await org_join_is_pending(org_id, user_id)):
            raise HTTPException(status_code=400, detail="尚未加入机构")
        if share_scope is not None and share_scope not in VALID_SHARE_SCOPES:
            raise HTTPException(status_code=400, detail="无效的分享范围")
        if share_with_mentor is not None:
            consent["share_with_mentor"] = bool(share_with_mentor)
        if share_scope is not None:
            consent["share_scope"] = share_scope
        if cohort is not None:
            consent["cohort"] = cohort.strip()
        consent["updated_at"] = datetime.now(timezone.utc).isoformat()

    try:
        updated = await update_cached_document(redis, _consent_key(user_id), change)
    except DocumentUpdateConflict:
        raise HTTPException(status_code=409, detail="机构同意正在更新") from None
    if updated is None:
        raise HTTPException(status_code=400, detail="尚未加入机构")
    return updated[0]
