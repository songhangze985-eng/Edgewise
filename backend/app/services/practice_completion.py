from typing import Any


def mark_practice_completed(record: dict[str, Any], *, now: str) -> None:
    """Preserve the first completion time when refreshing a completed practice."""
    record["status"] = "completed"
    record["completed_at"] = record.get("completed_at") or now
    record["updated_at"] = now
