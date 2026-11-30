from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

from redis.asyncio import Redis

from app.core.redis_client import get_durable_json, get_json
from app.research.derive import derive_event_fields
from app.services.referral_reward_service import append_reward_entry
from app.research.events import (
    CONSENT_TRANSITION_EVENTS,
    INSTITUTIONAL_EVENTS,
    POSTTEST_OPEN_EVENT,
    append_research_event,
    event_matches_consent_cycle,
    user_has_research_consent,
)
from app.research.survey_engine import handle_survey_trigger_event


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
            newly_qualified = await derive_event_fields(
                redis, user_id, event, props, event_id=event_id, receipt_id=receipt_id, occurred_at=occurred_at,
                consent=(user_data or {}).get("research_consent"),
            )
            if newly_qualified:
                await _record_referral_activation(redis, user_id, event_id=event_id)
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


async def _record_referral_activation(
    redis: Redis,
    invitee_id: str,
    *,
    event_id: str | None = None,
) -> None:
    invitee = await get_json(redis, f"user:{invitee_id}") or {}
    inviter_id = invitee.get("referred_by")
    if not inviter_id:
        return

    inviter = await get_json(redis, f"user:{inviter_id}") or {}
    incentive = inviter.get("referral_incentive") or "none"

    await emit_server_event(
        redis,
        inviter_id,
        "referral.qualified_activation",
        {
            "invitee_id": invitee_id,
            "referral_incentive": incentive,
            "source_event_id": event_id,
        },
    )
    await append_reward_entry(
        redis,
        inviter_id,
        incentive_type=incentive,
        trigger_event="referral.qualified_activation",
        status="recorded",
        props={"invitee_id": invitee_id},
    )
