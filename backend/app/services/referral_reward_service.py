"""Referral incentive assignment and reward ledger."""

from __future__ import annotations

import hashlib
import json
from typing import Any

from redis.asyncio import Redis

from app.research.events import REFERRAL_QUALIFIED_ACTIVATION_EVENT
from app.research.experiment_config import FORCED_BY_ARM

REFERRAL_INCENTIVE_OPTIONS = ("task_equity", "cash", "none")


_APPEND_QUALIFIED_REWARD = """
if redis.call('SISMEMBER', KEYS[2], ARGV[1]) == 0 then
    redis.call('RPUSH', KEYS[1], ARGV[2])
    redis.call('SADD', KEYS[2], ARGV[1])
end
"""


def pick_referral_incentive_for_user(user_id: str) -> str:
    digest = int(hashlib.sha256(user_id.encode()).hexdigest(), 16)
    return REFERRAL_INCENTIVE_OPTIONS[digest % len(REFERRAL_INCENTIVE_OPTIONS)]


def apply_experiment_referral_incentive(user_data: dict[str, Any], assigned_at: str) -> bool:
    """Assign the forced incentive as part of an experiment assignment update."""
    if not FORCED_BY_ARM.get("referral_incentive") or user_data.get("referral_incentive_assigned"):
        return False
    incentive = pick_referral_incentive_for_user(user_data["id"])
    user_data["referral_incentive"] = incentive
    user_data["referral_incentive_assigned"] = True
    user_data["referral_incentive_assignment"] = {
        "type": incentive,
        "assigned_at": assigned_at,
        "source": "user_hash_bucket",
    }
    return True


async def record_qualified_referral_reward(
    redis: Redis, inviter_id: str, invitee_id: str, *, activation_key: str, incentive: str, occurred_at: str,
) -> None:
    entry = {
        "incentive_type": incentive,
        "trigger_event": REFERRAL_QUALIFIED_ACTIVATION_EVENT,
        "status": "recorded",
        "ts": occurred_at,
        "props": {"invitee_id": invitee_id},
    }
    key = f"research:reward:{inviter_id}"
    await redis.eval(
        _APPEND_QUALIFIED_REWARD, 2, key, f"{key}:activation_receipts", activation_key,
        json.dumps(entry, ensure_ascii=False),
    )
