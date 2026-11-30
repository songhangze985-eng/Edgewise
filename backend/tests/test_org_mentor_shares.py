import json
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from fastapi import HTTPException
from test_mongo_cache_ratelimit_memory import FakeRedis

from app.core.migration import migrate_redis_to_mongo
from app.core.mongo_client import LocalMongoCollection, mongo_store
from app.core.redis_client import set_json
from app.research import events
from app.services import org_mentor_shares, org_service
from app.services.research_survey_service import run_daily_derive


class TestOrgMentorShares(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        collections = {name: LocalMongoCollection(name) for name in mongo_store._collections}
        self.enterContext(patch.object(mongo_store, "_collections", collections))
        self.redis = FakeRedis()
        self.user = SimpleNamespace(id="learner")
        self.original = SimpleNamespace(id="mentor-original", org_id="original")
        self.current = SimpleNamespace(id="mentor-current", org_id="current")
        for mentor in (self.original, self.current):
            await self.redis.sadd(f"org:{mentor.org_id}:members", self.user.id)
            await self.redis.sadd(f"org:{mentor.org_id}:mentors", mentor.id)
        await set_json(self.redis, "session:practice", {
            "id": "practice", "user_id": self.user.id, "status": "completed",
        })
        await self.set_affiliation(self.original)

    async def set_affiliation(self, mentor, scope="session"):
        await set_json(self.redis, f"user:{self.user.id}", {
            "id": self.user.id, "org_id": mentor.org_id, "org_role": "member",
        })
        await set_json(self.redis, f"user:{self.user.id}:org_consent", {
            "org_id": mentor.org_id, "share_with_mentor": True, "share_scope": scope,
        })

    async def visible_to(self, mentor):
        return [row["session_id"] for row in await org_service.list_mentor_shared_sessions(self.redis, mentor)]

    async def share(self):
        return await org_mentor_shares.share_session_with_mentor(self.redis, self.user.id, "practice")

    async def test_manual_share_does_not_follow_the_member_to_the_next_institution(self):
        await self.share()
        self.assertEqual(await self.visible_to(self.original), ["practice"])

        await self.set_affiliation(self.current)
        self.assertEqual(await self.visible_to(self.current), [])
        self.assertEqual((await org_service.get_membership(self.redis, self.user.id))["shared_session_ids"], [])
        await self.share()
        self.assertEqual(await self.visible_to(self.current), ["practice"])

    async def test_scoped_share_survives_redis_loss_and_replays_the_same_event(self):
        with patch.object(events, "persist_stream_event", side_effect=OSError("event storage unavailable")):
            result = await self.share()
        self.assertEqual(result, {"session_id": "practice", "shared": True})
        await self.redis.delete(f"user:{self.user.id}:org_mentor_sessions")
        self.assertEqual(await self.visible_to(self.original), ["practice"])

        await run_daily_derive(self.redis, self.user.id)
        self.assertEqual(await self.share(), result)
        stream = await self.redis.xrange(f"research:event:{self.user.id}")
        stored = await mongo_store.collection("research_events").find_many({"event": events.ORG_MENTOR_SHARE_EVENT})
        self.assertEqual([fields["event"] for _, fields in stream], [events.ORG_MENTOR_SHARE_EVENT])
        self.assertEqual([row["stream_entry_id"] for row in stored], [stream[0][0]])

    async def test_legacy_server_event_preserves_scoped_share_after_migration(self):
        self.assertNotIn(events.ORG_MENTOR_SHARE_EVENT, events.ALLOWED_CLIENT_EVENTS)
        stream_key = f"research:event:{self.user.id}"
        await self.redis.xadd(stream_key, {
            "event": events.ORG_MENTOR_SHARE_EVENT, "ts": "2026-01-01T00:00:00+00:00",
            "props": json.dumps({"org_id": self.original.org_id, "session_id": "practice", "share_scope": "session"}),
        })
        await migrate_redis_to_mongo(self.redis, mongo_store)
        self.redis.streams.pop(stream_key)
        self.assertEqual(await self.visible_to(self.original), ["practice"])
        self.assertEqual((await org_service.get_membership(self.redis, self.user.id))["shared_session_ids"], ["practice"])

        self.assertTrue((await self.share())["shared"])
        self.assertEqual(await self.redis.xrange(stream_key), [])
        await self.set_affiliation(self.current)
        self.assertEqual(await self.visible_to(self.current), [])

    async def test_unscoped_historical_marker_requires_a_new_share(self):
        legacy_key = f"user:{self.user.id}:org_mentor_sessions"
        await self.redis.sadd(legacy_key, "practice")
        await migrate_redis_to_mongo(self.redis, mongo_store)
        self.assertEqual(await self.visible_to(self.original), [])
        self.assertTrue(await self.redis.sismember(legacy_key, "practice"))
        self.assertEqual((await mongo_store.find_by_cache_key(legacy_key))["members"], {"practice": True})

        await self.share()
        self.assertEqual(await self.visible_to(self.original), ["practice"])

    async def test_all_completed_scope_still_includes_a_session_without_a_manual_grant(self):
        await self.set_affiliation(self.original, scope="all")
        await self.redis.zadd(f"user:{self.user.id}:sessions", {"practice": 1})
        self.assertEqual(await self.visible_to(self.original), ["practice"])

    async def test_mismatched_ownership_blocks_display_and_a_new_share(self):
        await events.append_research_event(self.redis, self.user.id, events.ORG_MENTOR_SHARE_EVENT, props={
            "org_id": self.original.org_id, "session_id": "practice", "share_scope": "session",
        })
        await set_json(self.redis, "session:practice", {"id": "practice", "user_id": "another"})

        self.assertEqual(await self.visible_to(self.original), [])
        with self.assertRaises(HTTPException) as missing:
            await self.share()
        self.assertEqual(missing.exception.status_code, 404)
