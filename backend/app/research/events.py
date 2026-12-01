from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from redis.asyncio import Redis

from app.core.mongo_client import mongo_store
from app.core.redis_client import get_durable_json, get_json
from app.research.keys import event_stream_key

_APPEND_CLIENT_STREAM_EVENT = """
local existing = redis.call('GET', KEYS[2])
if existing then
    return existing
end
local now = redis.call('TIME')
local now_ms = now[1] * 1000 + math.floor(now[2] / 1000)
if now_ms >= tonumber(ARGV[5]) then
    return nil
end
local entry_id = redis.call('XADD', KEYS[1], '*',
    'event', ARGV[1], 'ts', ARGV[2], 'props', ARGV[3],
    'append_receipt', KEYS[2], 'append_consent_cycle', ARGV[4])
local receipt = cjson.encode({entry_id, ARGV[2], ARGV[4]})
redis.call('SET', KEYS[2], receipt, 'PXAT', ARGV[5])
return receipt
"""


class StreamAppendWindowElapsed(Exception):
    pass


@dataclass(frozen=True)
class RecordedStreamAppend:
    entry_id: str
    timestamp: str
    consent_cycle: str | None


async def find_recorded_stream_append(
    redis: Redis, user_id: str, receipt_key: str, *, after: str | None,
) -> RecordedStreamAppend | None:
    stored = await mongo_store.collection("research_events").find_one({
        "user_id": user_id, "_append_receipt": receipt_key,
    })
    if stored:
        return RecordedStreamAppend(stored["stream_entry_id"], stored["ts"], stored.get("consent_cycle"))
    if after is None:
        return None
    key = event_stream_key(user_id)
    tail = await redis.xrevrange(key, count=1)
    if not tail:
        return None
    # Read a fixed slice bounded by the tail at admission and at recovery.
    last = tail[0][0]
    while True:
        entries = await redis.xrange(key, min=f"({after}", max=last, count=500)
        for entry_id, fields in entries:
            if fields.get("append_receipt") == receipt_key:
                return RecordedStreamAppend(entry_id, fields["ts"], fields.get("append_consent_cycle") or None)
        if len(entries) < 500:
            return None
        after = entries[-1][0]


REVISION_ACTION_EVENTS = frozenset({"answer.revise", "feedback.reject", "revision.decision", "revision.submitted"})
REVISION_PROBE_EVENTS = frozenset({"interview.followup.answer", "revision.probe_answered"})
REVISION_FEEDBACK_SHOWN_EVENT = "revision.feedback_shown"
FEEDBACK_VIEW_EVENTS = frozenset({"feedback.view", REVISION_FEEDBACK_SHOWN_EVENT})
STORY_ACTIVITY_EVENTS = frozenset({"story.created", "story.theme_coverage"})

ALLOWED_CLIENT_EVENTS = REVISION_ACTION_EVENTS | REVISION_PROBE_EVENTS | FEEDBACK_VIEW_EVENTS | STORY_ACTIVITY_EVENTS | frozenset(
    {
        "landing.visit",
        "auth.register",
        "nav.change",
        "interview.lobby.start",
        "interview.session.created",
        "interview.answer.submit",
        "demo.view.start",
        "demo.view.stop",
        "report.view",
        "form.field.refill",
        "share.click",
        "referral.link.create",
        "referral.link.send",
        "agent.message.user",
        "agent.reply",
        "agent.opt_out",
        "stt.error",
        "page.visibility",
        "survey.answer",
        "survey.skip",
        "survey.shown",
        "interview.complete",
        "report.insufficient",
        "question.invalid",
        "question.pool_relaxed",
        "demo.viewed",
        "followup.shown",
        "followup.answered",
        "followup.skipped",
        "negotiation.turn",
        "reverse_qa.count",
        "round.hr.completed",
        "share.card_created",
        "share.card_opened",
        "share.card_revoked",
        "share.probe_started",
        "pair.created",
        "pair.answered",
        "pair.visibility",
        "task_page.viewed",
        "task_page.cta_clicked",
        "task.started",
        "task.steps_to_start",
        "copilot.triage_response",
        "copilot.triage_rejected",
        "copilot.micro_task_done",
        "copilot.handoff_human",
        "structured.started",
        "structured.category_score",
        "coding.run",
        "coding.submit",
        "coding.explain_words",
        "assessment.completed",
        "experience.practice_clicked",
        "series.episode_viewed",
        "series.task_started",
        "case.step_completed",
    }
)

CONSENT_TRANSITION_EVENTS = frozenset({"research.consent.granted", "research.consent.withdrawn"})
POSTTEST_OPEN_EVENT = "posttest.open"
REFERRAL_BOUND_EVENT = "referral.bound"
REFERRAL_QUALIFIED_ACTIVATION_EVENT = "referral.qualified_activation"
ORG_JOINED_EVENT = "org.joined"
ORG_MENTOR_SHARE_EVENT = "org.mentor_share"
WORKSHOP_COMPLETED_EVENT = "workshop.completed"
INSTITUTIONAL_EVENTS = frozenset({ORG_JOINED_EVENT, ORG_MENTOR_SHARE_EVENT, WORKSHOP_COMPLETED_EVENT})


SERVER_EVENTS = CONSENT_TRANSITION_EVENTS | INSTITUTIONAL_EVENTS | STORY_ACTIVITY_EVENTS | frozenset(
    {
        "research.arm.assigned",
        POSTTEST_OPEN_EVENT,
        "copilot.triage",
        "survey.enqueued",
        "survey.offered",
        "interview.session.created",
        "interview.complete",
        "interview.answer.first_submit",
        "payment.paid",
        "payment.refunded",
        REFERRAL_BOUND_EVENT,
        "report.insufficient",
        "question.invalid",
        "question.pool_relaxed",
        "round.hr.completed",
        "negotiation.turn",
        "negotiation.turns",
        "reverse_qa.count",
        "share.card_created",
        "share.card_revoked",
        REFERRAL_QUALIFIED_ACTIVATION_EVENT,
        "structured.category_score",
        "coding.run",
        "coding.submit",
        "coding.explain_words",
        "assessment.completed",
        "experience.submitted",
        "case.step_completed",
    }
)


def user_has_research_consent(user_data: dict[str, Any] | None) -> bool:
    if not user_data:
        return False
    consent = user_data.get("research_consent") or {}
    return consent.get("accepted") is True and not consent.get("withdrawn_at")


def current_cycle_posttest_dates(user_data: dict[str, Any]) -> dict[str, str | None]:
    dates: dict[str, str | None] = {"posttest_due_at": None, "posttest_completed_at": None}
    if not user_has_research_consent(user_data):
        return dates
    try:
        cutoff = datetime.fromisoformat(user_data["research_consent"]["accepted_at"])
    except (KeyError, TypeError, ValueError):
        return dates
    now = datetime.now(timezone.utc)
    if cutoff.utcoffset() is None or cutoff > now:
        return dates
    for field in dates:
        raw = user_data.get(field)
        try:
            timestamp = datetime.fromisoformat(raw)
            if timestamp >= cutoff and (field == "posttest_due_at" or timestamp <= now):
                dates[field] = raw
        except (TypeError, ValueError):
            continue
    return dates


def completed_research_practice_at(
    session: dict[str, Any], user_id: str, accepted_at: datetime,
) -> datetime | None:
    if (
        session.get("user_id") != user_id
        or session.get("status") != "completed"
        or session.get("type") == "research_posttest"
        or (session.get("metadata") or {}).get("research_eligible") is not True
    ):
        return None
    try:
        created_at = datetime.fromisoformat(session["created_at"])
        completed_at = datetime.fromisoformat(session["completed_at"])
        return completed_at if accepted_at <= created_at <= completed_at else None
    except (KeyError, TypeError, ValueError):
        return None


async def session_matches_consent_cycle(
    redis: Redis, user_id: str, props: dict[str, Any], consent: dict[str, Any],
) -> bool:
    session_id = props.get("session_id")
    if not consent.get("had_declined") or session_id is None:
        return True
    if not isinstance(session_id, str) or not session_id:
        return False
    session = await get_json(redis, f"session:{session_id}")
    if not session or session.get("user_id") != user_id:
        return False
    if (session.get("metadata") or {}).get("research_eligible") is not True:
        return False
    try:
        start = datetime.fromisoformat(consent["accepted_at"])
        created = datetime.fromisoformat(session["created_at"])
        return start.utcoffset() is not None and created.utcoffset() is not None and created >= start
    except (KeyError, TypeError, ValueError):
        return False


def research_event_document(
    user_id: str, event: str | None, props: dict[str, Any], entry_id: str, timestamp: str | None,
    consent_cycle: str | None, source: str | None = None, *, append_receipt: str | None = None,
) -> dict[str, Any]:
    return {
        "_id": f"{user_id}:{entry_id}",
        "user_id": user_id,
        "stream_entry_id": entry_id,
        **({"event_source": source} if source else {}),
        **({"consent_cycle": consent_cycle} if consent_cycle else {}),
        **({"_append_receipt": append_receipt} if append_receipt else {}),
        "event": event,
        "ts": timestamp,
        "props": props,
    }


async def persist_stream_event(
    user_id: str, event: str, props: dict[str, Any], entry_id: str, timestamp: str,
    consent_cycle: str | None, source: str | None = None, *, append_receipt: str | None = None,
) -> None:
    await mongo_store.insert_document("research_events", research_event_document(
        user_id, event, props, entry_id, timestamp, consent_cycle, source, append_receipt=append_receipt,
    ))


def event_matches_consent_cycle(props: dict[str, Any], consent: dict[str, Any]) -> bool:
    reported = props.get("_consent_accepted_at")
    if reported is not None:
        return reported == consent.get("accepted_at")
    return "_consent_accepted_at" not in props or not consent.get("had_declined")


async def append_research_event(
    redis: Redis,
    user_id: str,
    event: str,
    *,
    props: dict[str, Any] | None = None,
    ts: str | None = None,
    skip_consent_check: bool = False,
    recorded_consent_cycle: str | None = None,
    require_exact_consent_cycle: bool = False,
    source: str | None = None,
    on_stream_append: Callable[[str, str, str | None], Awaitable[None]] | None = None,
    stream_receipt: tuple[str, int] | None = None,
) -> str | None:
    """Append to research:event stream. Returns Redis stream entry id or None if skipped."""
    if event not in ALLOWED_CLIENT_EVENTS and event not in SERVER_EVENTS:
        return None

    props = props or {}
    consent_cycle = None
    if skip_consent_check:
        if event in CONSENT_TRANSITION_EVENTS:
            consent_cycle = props.get("_consent_accepted_at")
        elif event in INSTITUTIONAL_EVENTS:
            consent_cycle = recorded_consent_cycle
    else:
        key = f"user:{user_id}"
        if require_exact_consent_cycle or "_consent_accepted_at" in props:
            user_data = await get_durable_json(redis, key)
        else:
            user_data = await get_json(redis, key)
        if not user_has_research_consent(user_data):
            if (
                event not in CONSENT_TRANSITION_EVENTS
                and event not in INSTITUTIONAL_EVENTS
                and event != "research.arm.assigned"
            ):
                return None
        else:
            consent = user_data["research_consent"]
            consent_cycle = consent.get("accepted_at")
            if require_exact_consent_cycle and consent_cycle != recorded_consent_cycle:
                return None
            if not event_matches_consent_cycle(props, consent):
                return None
            if not await session_matches_consent_cycle(redis, user_id, props, consent):
                return None

    if event in (REFERRAL_BOUND_EVENT, REFERRAL_QUALIFIED_ACTIVATION_EVENT):
        invitee_id = props.get("invitee_id")
        if not isinstance(invitee_id, str) or not invitee_id:
            return None
        invitee_key = f"user:{invitee_id}"
        bound_cycle = "_invitee_consent_accepted_at"
        invitee = (
            await get_durable_json(redis, invitee_key) if bound_cycle in props else await get_json(redis, invitee_key)
        ) or {}
        if invitee.get("referred_by") != user_id or not user_has_research_consent(invitee):
            return None
        if bound_cycle in props and not event_matches_consent_cycle(
            {"_consent_accepted_at": props[bound_cycle]}, invitee["research_consent"],
        ):
            return None

    timestamp = ts or datetime.now(timezone.utc).isoformat()
    payload = {
        "event": event,
        "ts": timestamp,
        "props": json.dumps(props, ensure_ascii=False),
    }
    stream_key = event_stream_key(user_id)
    if stream_receipt is None:
        entry_id = await redis.xadd(stream_key, payload)
    else:
        receipt_key, deadline = stream_receipt
        result = await redis.eval(
            _APPEND_CLIENT_STREAM_EVENT, 2, stream_key, receipt_key,
            event, timestamp, payload["props"], consent_cycle or "", deadline,
        )
        if result is None:
            raise StreamAppendWindowElapsed
        entry_id, timestamp, redis_cycle = json.loads(result)
        consent_cycle = redis_cycle or None
    if on_stream_append is not None:
        await on_stream_append(entry_id, timestamp, consent_cycle)
    await persist_stream_event(
        user_id, event, props, entry_id, timestamp, consent_cycle, source,
        append_receipt=stream_receipt[0] if stream_receipt else None,
    )
    return entry_id


async def read_event_stream(
    redis: Redis,
    user_id: str,
    *,
    count: int = 500,
) -> list[dict[str, Any]]:
    raw = await redis.xrevrange(event_stream_key(user_id), count=count)
    events: dict[str, dict[str, Any]] = {}
    stored = await mongo_store.collection("research_events").find_recent_events(user_id, count)
    for entry in stored:
        entry_id = entry.get("stream_entry_id")
        if entry_id:
            events[entry_id] = {
                "id": entry_id,
                "event": entry.get("event"),
                "ts": entry.get("ts"),
                "props": entry.get("props") or {},
                "consent_cycle": entry.get("consent_cycle"),
            }
    for entry_id, fields in raw:
        if entry_id in events:
            continue
        props_raw = fields.get("props") or "{}"
        try:
            props = json.loads(props_raw)
        except json.JSONDecodeError:
            props = {}
        events[entry_id] = {
                "id": entry_id,
                "event": fields.get("event"),
                "ts": fields.get("ts"),
                "props": props,
            }

    ids = sorted(events, key=lambda entry_id: stream_position(entry_id) or (0, 0))[-count:]
    return [events[entry_id] for entry_id in ids]


def stream_position(entry_id: str | None) -> tuple[int, int] | None:
    if isinstance(entry_id, str):
        try:
            ms, sequence = entry_id.split("-", 1)
            return int(ms), int(sequence)
        except ValueError:
            pass
    return None


def event_times_in_consent_cycle(entry: dict[str, Any], cycle: str) -> tuple[datetime, datetime] | None:
    props = entry.get("props")
    if not isinstance(props, dict):
        return None
    tagged = entry.get("consent_cycle") or props.get("_consent_accepted_at") or props.get("consent_accepted_at")
    if tagged is not None and tagged != cycle:
        return None
    try:
        occurred = datetime.fromisoformat(entry["ts"])
        cutoff = datetime.fromisoformat(cycle)
        entry_id = entry.get("stream_entry_id") or entry.get("id")
        received = datetime.fromtimestamp(int(entry_id.split("-", 1)[0]) / 1000, tz=timezone.utc)
        if occurred >= cutoff and received >= cutoff:
            return occurred, received
    except (AttributeError, KeyError, OSError, OverflowError, TypeError, ValueError):
        pass
    return None


async def get_survey_offer(user_id: str, cycle: str | None, offer_id: Any) -> dict[str, Any] | None:
    if not isinstance(offer_id, str) or len(offer_id) > 50:
        return None
    ms, separator, sequence = offer_id.partition("-")
    if not separator or not ms.isdecimal() or not sequence.isdecimal():
        return None
    offer = await mongo_store.collection("research_events").find_one({
        "_id": f"{user_id}:{offer_id}", "user_id": user_id, "event": "survey.offered",
    })
    if not offer or offer.get("consent_cycle") != cycle:
        return None
    props = offer.get("props")
    return props if isinstance(props, dict) else None
