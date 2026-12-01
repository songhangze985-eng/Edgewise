from __future__ import annotations

from datetime import datetime, timezone
from typing import Any
from uuid import uuid4

from redis.asyncio import Redis

from app.core.document_updates import DocumentUpdateConflict, update_document
from app.core.story_store import load_story_for_owner, story_records
from app.research.events import append_research_event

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


async def _emit_theme_coverage(redis: Redis, user_id: str) -> None:
    stories = await story_records.list_owned(user_id)
    coverage = theme_coverage_counts(stories)
    await append_research_event(
        redis,
        user_id,
        "story.theme_coverage",
        props={"coverage": coverage, "story_count": len(stories)},
        skip_consent_check=True,
    )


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
    await story_records.create(record)
    await append_research_event(
        redis,
        user_id,
        "story.created",
        props={"story_id": story_id, "source": source, "theme_count": len(record["themes"])},
        skip_consent_check=True,
    )
    await _emit_theme_coverage(redis, user_id)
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

    def apply(record):
        if record.get("user_id") != user_id or record.get("doc_type") != story_records.doc_type:
            raise ValueError("not_found")
        for field, value in (("title", title), ("S", situation), ("T", task), ("A", action), ("R", result)):
            if value is not None:
                record[field] = value.strip()
        if themes is not None:
            record["themes"] = _normalize_themes(themes)
        record["updated_at"] = datetime.now(timezone.utc).isoformat()

    try:
        updated = await update_document(redis, story_records.key(story_id), apply)
    except DocumentUpdateConflict as exc:
        raise ValueError("conflict") from exc
    if updated is None:
        raise ValueError("not_found")
    await _emit_theme_coverage(redis, user_id)
    return _serialize(updated[0])


async def delete_story(redis: Redis, user_id: str, story_id: str) -> None:
    if await load_story_for_owner(redis, user_id, story_id) is None:
        raise ValueError("not_found")
    try:
        deleted = await story_records.erase(redis, user_id, story_id)
    except DocumentUpdateConflict as exc:
        raise ValueError("conflict") from exc
    if not deleted:
        raise ValueError("not_found")
    await _emit_theme_coverage(redis, user_id)
