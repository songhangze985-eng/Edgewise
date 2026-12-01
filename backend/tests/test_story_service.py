import json
import unittest
from unittest.mock import patch

from document_update_fixture import overlap_document_writes
from test_mongo_cache_ratelimit_memory import FakeRedis

from app.core.migration import migrate_redis_to_mongo
from app.core.mongo_client import LocalMongoCollection, mongo_store
from app.services import story_service


class TestStoryService(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.enterContext(patch.object(mongo_store, "_collections", {
            name: LocalMongoCollection(name) for name in mongo_store._collections
        }))
        self.redis = FakeRedis()

    async def create(self, user_id="owner"):
        return await story_service.create_story(
            self.redis, user_id, title=" 示例故事 ", situation="情境", task="任务", action="行动", result="结果",
            themes=["leadership", "leadership", "unknown"],
        )

    async def test_legacy_evidence_distinguishes_live_stories_from_ambiguous_documents(self):
        for story_id in ("indexed", "cached", "unknown"):
            row = {"id": story_id, "user_id": "owner", "title": story_id, "updated_at": "2026-01-01"}
            await mongo_store.upsert_by_cache_key(f"story:{story_id}", row)
            if story_id == "cached":
                await self.redis.set(f"story:{story_id}", json.dumps(row))
        await self.redis.sadd("user:owner:stories", "indexed")
        await self.redis.sadd("user:other:stories", "unknown")

        first = await migrate_redis_to_mongo(self.redis, mongo_store)
        second = await migrate_redis_to_mongo(self.redis, mongo_store)
        self.assertEqual((first["errors"], first["migrated_docs"], second["migrated_docs"]), (0, 2, 0))
        self.assertEqual({row["id"] for row in await story_service.list_user_stories("owner")}, {"indexed", "cached"})
        self.assertEqual(await story_service.list_user_stories("other"), [])
        self.assertEqual((await mongo_store.find_by_cache_key("story:unknown"))["title"], "unknown")
        with self.assertRaisesRegex(ValueError, "not_found"):
            await story_service.update_story(self.redis, "owner", "unknown", result="不应恢复")

    async def test_concurrent_story_updates_keep_both_fields(self):
        story = await self.create()
        story_id = story["id"]
        merged = await overlap_document_writes(
            mongo_store.collection("resumes_jobs"),
            lambda: story_service.update_story(self.redis, "owner", story_id, title="新标题"),
            lambda: story_service.update_story(self.redis, "owner", story_id, result="新结果"),
            document_id=f"story:{story_id}",
        )
        self.assertEqual((merged["title"], merged["R"]), ("新标题", "新结果"))

    async def test_story_delete_erases_content_and_blocks_stale_updates_and_import(self):
        story = await self.create()
        story_id = story["id"]
        key = f"story:{story_id}"
        old = await mongo_store.find_by_cache_key(key)
        error = await overlap_document_writes(
            mongo_store.collection("resumes_jobs"),
            lambda: story_service.update_story(self.redis, "owner", story_id, title="迟到更新"),
            lambda: story_service.delete_story(self.redis, "owner", story_id), document_id=key,
        )
        self.assertIsInstance(error, ValueError)
        self.assertEqual(str(error), "not_found")
        self.assertEqual(await mongo_store.find_by_cache_key(key), {"deleted": True})
        await self.redis.set(key, json.dumps(old))
        await self.redis.sadd("user:owner:stories", story_id)
        self.assertEqual((await migrate_redis_to_mongo(self.redis, mongo_store))["migrated_docs"], 0)
        self.assertEqual(await mongo_store.find_by_cache_key(key), {"deleted": True})
        self.assertFalse(await self.redis.exists(key))
        self.assertEqual(await story_service.list_user_stories("owner"), [])
        events = await self.redis.xrange("research:event:owner")
        self.assertEqual([fields["event"] for _, fields in events],
                         ["story.created", "story.theme_coverage", "story.theme_coverage"])
        self.assertEqual(json.loads(events[-1][1]["props"])["story_count"], 0)
