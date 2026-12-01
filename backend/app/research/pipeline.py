from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from typing import Any

from redis.asyncio import Redis

from app.core.redis_client import get_durable_json, get_json
from app.research.auto_fields import acknowledge_qualified_activation, pending_qualified_activations
from app.research.derive import derive_event_fields
from app.research.event_delivery import deliver_event_with_receipt
from app.research.events import (
    CONSENT_TRANSITION_EVENTS,
    INSTITUTIONAL_EVENTS,
    POSTTEST_OPEN_EVENT,
    REFERRAL_QUALIFIED_ACTIVATION_EVENT,
    append_research_event,
    event_matches_consent_cycle,
    user_has_research_consent,
)
from app.research.survey_engine import handle_survey_trigger_event
from app.services.referral_reward_service import record_qualified_referral_reward
from app.services.task_stats_service import record_qualified_task_activation

logger = logging.getLogger(__name__)


async def on_research_event(
    redis: Redis,
    user_id: str,
    event: str,
    *,
    props: dict[str, Any] | None = None,
    event_id: str | None = None,
    occurred_at: str | None = None,
    skip_append: bool = False,
    skip_derivation: bool = False,
    receipt_id: str | None = None,
    before_survey: Callable[[], Awaitable[bool]] | None = None,
) -> str | None:
    props = props or {}
    if not skip_append:
        exempt = event in CONSENT_TRANSITION_EVENTS or event in (
            "research.arm.assigned",
            "auth.register",
        )

        async def bind_consent(_event_id: str, _timestamp: str, cycle: str | None) -> None:
            nonlocal props
            props = {**props, "_consent_accepted_at": cycle}

        event_id = await append_research_event(
            redis,
            user_id,
            event,
            props=props,
            skip_consent_check=exempt,
            on_stream_append=None if exempt else bind_consent,
        )
        if event_id is None:
            return None

    key = f"user:{user_id}"
    if "_consent_accepted_at" not in props:
        user_data = await get_json(redis, key)
    else:
        user_data = await get_durable_json(redis, key)
        if not event_matches_consent_cycle(props, (user_data or {}).get("research_consent") or {}):
            return event_id
    if (
        user_has_research_consent(user_data)
        or event in CONSENT_TRANSITION_EVENTS
        or event in INSTITUTIONAL_EVENTS
        or event in ("research.arm.assigned", POSTTEST_OPEN_EVENT)
    ):
        if not skip_derivation:
            activation = await derive_event_fields(
                redis, user_id, event, props, event_id=event_id, receipt_id=receipt_id, occurred_at=occurred_at,
                consent=(user_data or {}).get("research_consent"), inviter_id=(user_data or {}).get("referred_by"),
            )
            if activation:
                await _deliver_qualified_activation(redis, activation)
        if before_survey is not None and not await before_survey():
            return None
        await handle_survey_trigger_event(redis, user_id, event, props, event_id=event_id, receipt_id=receipt_id)

    return event_id


async def emit_server_event(
    redis: Redis,
    user_id: str,
    event: str,
    props: dict[str, Any] | None = None,
) -> None:
    await on_research_event(redis, user_id, event, props=props or {})


async def deliver_research_event(
    redis: Redis, user_id: str, item: dict[str, Any], *, receipt_id: str | None, dispatch: bool = True,
) -> dict[str, Any]:
    return await deliver_event_with_receipt(
        redis, user_id, item, receipt_id=receipt_id, dispatch=on_research_event if dispatch else None,
    )


async def replay_pending_qualified_activations(redis: Redis, user_id: str | None = None) -> None:
    async for activation in pending_qualified_activations(user_id):
        await _deliver_qualified_activation(redis, activation)


async def deliver_committed_story_event(
    redis: Redis, user_id: str, item: dict[str, Any], *, receipt_id: str,
) -> dict[str, Any]:
    return await deliver_event_with_receipt(
        redis, user_id, item, receipt_id=receipt_id, dispatch=None, committed_story_event=True,
    )


async def _deliver_qualified_activation(redis: Redis, activation: dict[str, Any]) -> None:
    key, invitee_id = activation["key"], activation["user_id"]
    try:
        if activation["task_slug"]:
            await record_qualified_task_activation(redis, activation["task_slug"], key)
        referral = activation.get("referral")
        if referral:
            inviter_id, incentive = referral["inviter_id"], referral["incentive"]
            if "cycles" in referral:
                item = {
                    "event": REFERRAL_QUALIFIED_ACTIVATION_EVENT,
                    "ts": activation["occurred_at"],
                    "consent_cycle": referral["cycles"]["_consent_accepted_at"],
                    "props": {
                        "invitee_id": invitee_id, "referral_incentive": incentive,
                        "source_event_id": activation["source_event_id"], **referral["cycles"],
                    },
                }
                outcome = await deliver_research_event(redis, inviter_id, item, receipt_id=f"research:activation:{key}")
                if outcome["status"] not in ("accepted", "duplicate") and outcome.get("reason") != "consent_required":
                    return
            await record_qualified_referral_reward(
                redis, inviter_id, invitee_id, activation_key=key, incentive=incentive,
                occurred_at=activation["occurred_at"],
            )
        await acknowledge_qualified_activation(key)
    except Exception:
        logger.exception("Qualified activation remains pending for %s", key)
