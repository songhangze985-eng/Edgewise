"""Schedule storage and time normalization."""

from datetime import datetime, timezone
from typing import Any

from app.core.account_records import AccountHashRecords
from app.core.storage_keys import SCHEDULE_DOC_TYPE, SCHEDULE_KEY_PREFIX, USER_SCHEDULE_SUFFIX


def schedule_time_score(value: str) -> float:
    if value.endswith("Z"):
        value = value[:-1] + "+00:00"
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.timestamp()


def _normalize_legacy_schedule(row: dict[str, Any]) -> None:
    row["at_score"] = schedule_time_score(row["at"].strip())


schedule_records = AccountHashRecords(
    SCHEDULE_KEY_PREFIX, SCHEDULE_DOC_TYPE, USER_SCHEDULE_SUFFIX,
    sorted_legacy_index=True, normalize_legacy=_normalize_legacy_schedule,
)


async def list_schedule_records(user_id: str) -> list[dict[str, Any]]:
    rows = await schedule_records.list_owned(user_id)
    return sorted(rows, key=lambda row: (row["at_score"], row["id"]))
