"""Binding evidence shared by research reports and the legacy projection."""

from typing import Any

from redis.asyncio import Redis

from app.core.redis_client import get_durable_json

REFERRAL_BINDING = "referral_binding"


def referral_binding_key(inviter_id: str, invitee_id: str) -> str:
    return f"research:invite_event:{inviter_id}:{invitee_id}"


async def read_referral_binding(
    redis: Redis, inviter_id: str, invitee_id: str, invitee: dict[str, Any],
) -> dict[str, Any]:
    binding = invitee.get(REFERRAL_BINDING)
    if binding and binding.get("inviter_id") == inviter_id and binding.get("invitee_id") == invitee_id:
        return binding
    return await get_durable_json(redis, referral_binding_key(inviter_id, invitee_id)) or {}
