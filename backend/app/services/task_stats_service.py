from __future__ import annotations

from redis.asyncio import Redis

_ACTIVITY_FIELDS = frozenset({"visits", "started"})
TASK_STAT_FIELDS = _ACTIVITY_FIELDS | {"qualified_activation"}

_COUNT_QUALIFIED_ACTIVATION = """
if redis.call('SISMEMBER', KEYS[2], ARGV[1]) == 0 then
    redis.call('HINCRBY', KEYS[1], 'qualified_activation', 1)
    redis.call('SADD', KEYS[2], ARGV[1])
end
"""


def task_stats_key(slug: str) -> str:
    return f"task:{slug}:stats"


async def increment_task_stat(redis: Redis, slug: str, field: str, amount: int = 1) -> None:
    if not slug or field not in _ACTIVITY_FIELDS:
        return
    await redis.hincrby(task_stats_key(slug), field, amount)


async def record_qualified_task_activation(redis: Redis, slug: str, activation_key: str) -> None:
    stats_key = task_stats_key(slug)
    await redis.eval(_COUNT_QUALIFIED_ACTIVATION, 2, stats_key, f"{stats_key}:activation_receipts", activation_key)


async def get_task_stats(redis: Redis, slug: str) -> dict[str, int]:
    raw = await redis.hgetall(task_stats_key(slug))
    out: dict[str, int] = {}
    for key in TASK_STAT_FIELDS:
        val = raw.get(key) or raw.get(key.encode())  # type: ignore[arg-type]
        if val is None:
            out[key] = 0
        else:
            out[key] = int(val)
    return out
