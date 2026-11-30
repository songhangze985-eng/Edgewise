"""Storage roles for keys sharing the Redis account namespace."""

USER_ASSESSMENTS_SUFFIX = ":assessments"
USER_EXPERIENCES_SUFFIX = ":experiences"
USER_REVISION_STATS_SUFFIX = ":revision_stats"
USER_SCHEDULE_SUFFIX = ":schedule"

_REDIS_ONLY_USER_SUFFIXES = (
    USER_ASSESSMENTS_SUFFIX,
    USER_EXPERIENCES_SUFFIX,
    USER_REVISION_STATS_SUFFIX,
    USER_SCHEDULE_SUFFIX,
)

_MONGO_USER_INDEX_MARKERS = (
    ":sessions",
    ":resumes",
    ":jobs",
    ":stories",
    ":shares",
    ":schedules",
    ":question_uploads",
    ":resume_questions",
    ":org_mentor_sessions",
)


def is_redis_only_user_key(key: str) -> bool:
    return key.startswith("user:") and key.removeprefix("user:").endswith(_REDIS_ONLY_USER_SUFFIXES)


def is_user_mongo_index_key(key: str) -> bool:
    # Preserve the legacy markers that already determine durable document addresses.
    return key.startswith("user:") and any(marker in key for marker in _MONGO_USER_INDEX_MARKERS)
