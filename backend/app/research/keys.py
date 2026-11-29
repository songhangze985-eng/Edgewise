from __future__ import annotations

import hashlib

RULE_VERSION = "2026-11-03-v1"
SURVEY_ITEMS_VERSION = "2026-11-03-v1"
SURVEY_STATE_CYCLE_FIELD = "survey_state_cycle"
SURVEY_TRANSIENT_KINDS = ("state", "queue", "shown")

POSTTEST_PROBE_TEXT = (
    "请回忆你练习过的那段经历，回答下面这个问题："
    "「如果当时只有一半的时间，你会先砍掉哪部分工作？为什么？」"
)


def event_stream_key(user_id: str) -> str:
    return f"research:event:{user_id}"


def consent_cycle_storage_id(user_id: str, cycle: str) -> str:
    digest = hashlib.sha256(cycle.encode()).hexdigest()
    return f"{user_id}:cycle:{digest}"


def consent_cycle_user_id(storage_id: str) -> str:
    return storage_id.partition(":cycle:")[0]


def survey_storage_id(user_id: str, user: dict) -> str:
    cycle = user.get(SURVEY_STATE_CYCLE_FIELD)
    return consent_cycle_storage_id(user_id, cycle) if cycle else user_id


def auto_hash_key(user_id: str) -> str:
    return f"research:auto:{user_id}"


def auto_meta_key(user_id: str) -> str:
    return f"research:auto:{user_id}:meta"


def survey_hash_key(storage_id: str) -> str:
    return f"research:survey:{storage_id}"


def survey_answers_key(storage_id: str) -> str:
    return f"survey:answers:{storage_id}"


def survey_transient_doc_key(storage_id: str, kind: str) -> str:
    return f"survey:{kind}:{storage_id}"


def survey_transient_redis_key(storage_id: str, kind: str) -> str:
    return f"research:survey:{storage_id}:{kind}"


def survey_transient_redis_parts(key: str) -> tuple[str, str] | None:
    prefix = "research:survey:"
    if key.startswith(prefix):
        storage_id, _, kind = key[len(prefix):].rpartition(":")
        if storage_id and kind in SURVEY_TRANSIENT_KINDS:
            return storage_id, kind
    return None


def survey_queue_key(user_id: str) -> str:
    return survey_transient_redis_key(user_id, "queue")


def survey_shown_key(user_id: str) -> str:
    return survey_transient_redis_key(user_id, "shown")


def survey_state_key(user_id: str) -> str:
    return survey_transient_redis_key(user_id, "state")


def blind_pool_key() -> str:
    return "research:blind_review:pool"
