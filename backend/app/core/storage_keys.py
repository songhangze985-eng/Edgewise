"""Key layout shared by service storage and migration."""

EXPERIENCE_KEY_PREFIX = "experience:"
JOB_KEY_PREFIX = "job:"
JOB_DOC_TYPE = "job"
RESUME_KEY_PREFIX = "resume:"
SCHEDULE_KEY_PREFIX = "schedule:"
SCHEDULE_DOC_TYPE = "schedule"
STORY_KEY_PREFIX = "story:"
STORY_DOC_TYPE = "story"
STORY_EVENT_QUEUE = "story_research_deliveries"
STORY_EVENT_OWNER = "story_research_owner"
USER_ASSESSMENTS_SUFFIX = ":assessments"
USER_JOBS_SUFFIX = ":jobs"
USER_RESUME_QUESTIONS_SUFFIX = ":resume_questions"
USER_REVISION_STATS_SUFFIX = ":revision_stats"
USER_SCHEDULE_SUFFIX = ":schedule"
USER_STORIES_SUFFIX = ":stories"

_REDIS_ONLY_USER_SUFFIXES = (
    USER_ASSESSMENTS_SUFFIX,
    ":experiences",  # Historical author membership set.
    USER_REVISION_STATS_SUFFIX,
    USER_SCHEDULE_SUFFIX,
)

_MONGO_USER_INDEX_MARKERS = (
    ":sessions",
    ":resumes",
    USER_JOBS_SUFFIX,
    USER_STORIES_SUFFIX,
    ":shares",
    ":schedules",
    ":question_uploads",
    USER_RESUME_QUESTIONS_SUFFIX,
    ":org_mentor_sessions",
)


def is_redis_only_user_key(key: str) -> bool:
    return key.startswith("user:") and key.removeprefix("user:").endswith(_REDIS_ONLY_USER_SUFFIXES)


def is_user_mongo_index_key(key: str) -> bool:
    # Preserve the legacy markers that already determine durable document addresses.
    return key.startswith("user:") and any(marker in key for marker in _MONGO_USER_INDEX_MARKERS)
