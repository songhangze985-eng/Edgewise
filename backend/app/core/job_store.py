"""Job record storage and decoding of historical Redis keywords."""

import json
from typing import Any

from app.core.account_records import AccountHashRecords
from app.core.storage_keys import JOB_DOC_TYPE, JOB_KEY_PREFIX, USER_JOBS_SUFFIX


def _normalize_legacy_job(row: dict[str, Any]) -> None:
    try:
        keywords = json.loads(row.get("keywords") or "[]")
    except (json.JSONDecodeError, TypeError):
        keywords = []
    row["keywords"] = [keyword for keyword in keywords if isinstance(keyword, str)] if isinstance(keywords, list) else []


job_records = AccountHashRecords(JOB_KEY_PREFIX, JOB_DOC_TYPE, USER_JOBS_SUFFIX, normalize_legacy=_normalize_legacy_job)
