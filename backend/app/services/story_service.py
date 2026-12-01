from __future__ import annotations

from datetime import datetime, timezone
from typing import Any
from uuid import uuid4

from redis.asyncio import Redis

from app.core.document_updates import DocumentUpdateConflict, update_document
from app.core.storage_keys import STORY_EVENT_OWNER, STORY_EVENT_QUEUE
from app.core.story_store import load_story_for_owner, story_records
from app.services.story_research_events import publish_story_events

STORY_THEME_IDS = frozenset(
    {
        "leadership",
        "conflict",
        "failure",
        "teamwork",
        "pressure",
        "innovation",
    }
)


def _normalize_themes(raw: list[Any] | None) -> list[str]:
    if not raw:
        return []
    out: list[str] = []
    for item in raw:
        key = str(item).strip()
        if key in STORY_THEME_IDS and key not in out:
            out.append(key)
    return out


def _serialize(record: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": record["id"],
        "title": record.get("title") or "",
        "S": record.get("S") or "",
        "T": record.get("T") or "",
        "A": record.get("A") or "",
        "R": record.get("R") or "",
        "themes": _normalize_themes(record.get("themes")),
        "source_session": record.get("source_session"),
        "created_at": record.get("created_at") or "",
        "updated_at": record.get("updated_at") or "",
    }


def theme_coverage_counts(stories: list[dict[str, Any]]) -> dict[str, int]:
    counts = {theme: 0 for theme in STORY_THEME_IDS}
    for row in stories:
        for theme in _normalize_themes(row.get("themes")):
            counts[theme] = counts.get(theme, 0) + 1
    return counts


async def _stage_story_events(
    record: dict[str, Any], user_id: str, story_id: str, batch_id: str, occurred_at: str,
    *, created_props: dict[str, Any] | None = None,
) -> None:
    stories = [row for row in await story_records.list_owned(user_id) if row["id"] != story_id]
    if record.get("deleted") is not True:
        stories.append(record)
    items = []
    if created_props is not None:
        items.append({"event": "story.created", "props": created_props, "ts": occurred_at})
    items.append({
        "event": "story.theme_coverage", "ts": occurred_at,
        "props": {"coverage": theme_coverage_counts(stories), "story_count": len(stories)},
    })
    record[STORY_EVENT_OWNER] = user_id
    record[STORY_EVENT_QUEUE] = [*(record.get(STORY_EVENT_QUEUE) or []), {"id": batch_id, "events": items}]


async def list_user_stories(user_id: str) -> list[dict[str, Any]]:
    rows = await story_records.list_owned(user_id)
    rows.sort(key=lambda row: (row.get("updated_at") or row.get("created_at") or "", row["id"]), reverse=True)
    return [_serialize(row) for row in rows]


async def create_story(
    redis: Redis,
    user_id: str,
    *,
    title: str,
    situation: str,
    task: str,
    action: str,
    result: str,
    themes: list[str] | None = None,
    source_session: str | None = None,
    source: str = "manual",
) -> dict[str, Any]:
    now = datetime.now(timezone.utc).isoformat()
    story_id = uuid4().hex[:16]
    record = {
        "id": story_id,
        "user_id": user_id,
        "title": title.strip(),
        "S": situation.strip(),
        "T": task.strip(),
        "A": action.strip(),
        "R": result.strip(),
        "themes": _normalize_themes(themes),
        "source_session": source_session.strip() if source_session else None,
        "created_at": now,
        "updated_at": now,
    }
    await _stage_story_events(
        record, user_id, story_id, uuid4().hex, now,
        created_props={"story_id": story_id, "source": source, "theme_count": len(record["themes"])},
    )
    await story_records.create(record)
    await publish_story_events(redis, story_records.key(story_id))
    return _serialize(record)


async def update_story(
    redis: Redis,
    user_id: str,
    story_id: str,
    *,
    title: str | None = None,
    situation: str | None = None,
    task: str | None = None,
    action: str | None = None,
    result: str | None = None,
    themes: list[str] | None = None,
) -> dict[str, Any]:
    if await load_story_for_owner(redis, user_id, story_id) is None:
        raise ValueError("not_found")

    batch_id = uuid4().hex

    async def apply(record):
        if record.get("user_id") != user_id or record.get("doc_type") != story_records.doc_type:
            raise ValueError("not_found")
        for field, value in (("title", title), ("S", situation), ("T", task), ("A", action), ("R", result)):
            if value is not None:
                record[field] = value.strip()
        if themes is not None:
            record["themes"] = _normalize_themes(themes)
        record["updated_at"] = datetime.now(timezone.utc).isoformat()
        await _stage_story_events(record, user_id, story_id, batch_id, record["updated_at"])

    try:
        updated = await update_document(redis, story_records.key(story_id), apply)
    except DocumentUpdateConflict as exc:
        raise ValueError("conflict") from exc
    if updated is None:
        raise ValueError("not_found")
    await publish_story_events(redis, story_records.key(story_id))
    return _serialize(updated[0])


async def delete_story(redis: Redis, user_id: str, story_id: str) -> None:
    if await load_story_for_owner(redis, user_id, story_id) is None:
        raise ValueError("not_found")
    batch_id = uuid4().hex

    async def stage_deletion(tombstone, previous):
        if STORY_EVENT_QUEUE in previous:
            tombstone[STORY_EVENT_QUEUE] = previous[STORY_EVENT_QUEUE]
        await _stage_story_events(tombstone, user_id, story_id, batch_id, datetime.now(timezone.utc).isoformat())

    try:
        deleted = await story_records.erase(redis, user_id, story_id, after_erase=stage_deletion)
    except DocumentUpdateConflict as exc:
        raise ValueError("conflict") from exc
    if not deleted:
        raise ValueError("not_found")
    await publish_story_events(redis, story_records.key(story_id))
