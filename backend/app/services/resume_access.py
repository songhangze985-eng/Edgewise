"""Access stored resumes for the account that owns the workflow."""

from typing import Any

from fastapi import HTTPException, status
from redis.asyncio import Redis

from app.core.redis_client import get_durable_json
from app.core.storage_keys import RESUME_KEY_PREFIX


async def load_owned_resume(
    redis: Redis, owner_id: str | None, resume_id: object, *, required: bool = False,
) -> dict[str, Any] | None:
    record = None
    if owner_id and isinstance(resume_id, str) and resume_id:
        record = await get_durable_json(redis, RESUME_KEY_PREFIX + resume_id)
    if record is not None and record.get("user_id") == owner_id:
        return record
    if required:
        if record is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Resume not found")
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Access denied")
    return None


def _without_resume_handoff(metadata: dict[str, Any]) -> dict[str, Any]:
    result = dict(metadata)
    handoff = result.pop("context_handoff", None)
    result.pop("handoff_probes_triggered", None)
    if isinstance(handoff, dict):
        lgd_fields = {key: handoff[key] for key in ("lgd_report_json", "lgd_cross_stage_probe") if key in handoff}
        if lgd_fields:
            result["context_handoff"] = lgd_fields
    return result


def _saved_resume_id(metadata: dict[str, Any]) -> object:
    handoff = metadata.get("context_handoff")
    saved = handoff.get("resume_json") if isinstance(handoff, dict) else None
    return saved.get("resume_id") if isinstance(saved, dict) else None


async def load_resume_handoff_context(
    redis: Redis, owner_id: str | None, metadata: dict[str, Any],
) -> tuple[dict[str, Any] | None, bool]:
    attached_id = metadata.get("resume_id")
    saved_id = _saved_resume_id(metadata)
    reference = attached_id or saved_id
    record = await load_owned_resume(redis, owner_id, reference)
    references_match = not attached_id or not saved_id or attached_id == saved_id
    return record, references_match and (not reference or record is not None)


async def checked_resume_metadata(
    redis: Redis, owner_id: str | None, metadata: dict[str, Any], *,
    previous_attachment: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Clear stale resume data before publishing a session or committing client metadata."""
    attached_id = metadata.get("resume_id")
    record, reusable = await load_resume_handoff_context(redis, owner_id, metadata)
    if attached_id is not None and record is None:
        metadata = {**metadata, "resume_id": None}
    if previous_attachment is not None:
        old_id = previous_attachment.get("resume_id") or _saved_resume_id(previous_attachment)
        if metadata.get("resume_id") != old_id:
            reusable = False
    return metadata if reusable else _without_resume_handoff(metadata)


async def session_with_checked_resume(
    redis: Redis, session: dict[str, Any], owner_id: str | None,
) -> dict[str, Any]:
    metadata = session.get("metadata") or {}
    checked = await checked_resume_metadata(redis, owner_id, metadata)
    return session if checked is metadata else {**session, "metadata": checked}
