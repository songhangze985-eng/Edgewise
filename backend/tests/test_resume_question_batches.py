import asyncio
import json
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from fastapi import HTTPException

from app.api.v1.questions import get_question, list_questions
from app.core.migration import migrate_redis_to_mongo
from app.core.mongo_client import LocalMongoCollection, mongo_store
from app.core.redis_client import QUESTIONS_LIST_CACHE_KEY, set_json
from app.core.resume_question_store import remove_legacy_resume_questions
from app.core.index_store import index_add_question_id
from app.services.interview_rounds import _load_question_pools
from app.services.question_record import build_question_record
from app.services.resume_questions import regenerate_user_resume_questions
from test_mongo_cache_ratelimit_memory import FakeRedis


class TestResumeQuestionBatches(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.enterContext(patch.object(mongo_store, "_collections", {
            name: LocalMongoCollection(name) for name in mongo_store._collections
        }))
        self.redis = FakeRedis()
        self.owner = SimpleNamespace(id="owner")
        self.public = build_question_record({
            "id": "general", "type": "general", "category": "通用题", "difficulty": "中等", "title": "通用",
        })
        self.legacy = {**self.public, "id": "legacy", "type": "resume_specific", "user_id": "owner"}
        for row in (self.public, self.legacy):
            await set_json(self.redis, f"question:{row['id']}", row)
            await index_add_question_id(self.redis, row["id"])
        await self.redis.sadd("user:owner:resume_questions", "legacy")
        for rank, rid in enumerate(("first", "second", "empty")):
            await set_json(self.redis, f"resume:{rid}", {
                "id": rid, "user_id": "owner", "uploaded_at": f"2026-01-0{rank+1}T00:00:00+00:00",
                "parsed_data": {"projects": [] if rid == "empty" else [{"name": rid, "desc": "Python"}]},
            })
        # This fixture represents an old catalog cache still containing the retired row.
        self.catalog = json.dumps([self.public, self.legacy])
        await self.redis.set(QUESTIONS_LIST_CACHE_KEY, self.catalog)

    async def mine(self):
        await self.redis.set(QUESTIONS_LIST_CACHE_KEY, self.catalog)
        return await list_questions(None, None, "resume_specific", "mine", self.redis, self.owner)

    async def test_generation_failure_preserves_active_legacy_questions(self):
        with patch("app.services.resume_questions.build_questions_from_resume", side_effect=ValueError("parse failure")):
            with self.assertRaises(ValueError):
                await regenerate_user_resume_questions(self.redis, "owner", "first")
        self.assertIsNotNone(await mongo_store.find_by_cache_key("question:legacy"))
        self.assertEqual([q.id for q in await self.mine()], ["legacy"])

    async def test_newer_complete_batch_survives_late_upload_retry_and_stale_catalog(self):
        await asyncio.gather(*(regenerate_user_resume_questions(self.redis, "owner", rid)
                               for rid in ("second", "first")))
        active = await self.mine()
        self.assertEqual([q.source_project for q in active], ["second", "second"])
        active_ids = {q.id for q in active}
        await regenerate_user_resume_questions(self.redis, "owner", "second")
        self.assertEqual({q.id for q in await self.mine()}, active_ids)
        for qid in active_ids:
            self.assertEqual((await get_question(qid, self.redis, self.owner)).id, qid)
        _, pool, _ = await _load_question_pools(self.redis, "owner", has_resume=True)
        self.assertEqual({q["id"] for q in pool}, active_ids)
        await regenerate_user_resume_questions(self.redis, "owner", "empty")
        self.assertEqual(await self.mine(), [])
        for qid in active_ids | {"legacy"}:
            with self.assertRaises(HTTPException) as error:
                await get_question(qid, self.redis, self.owner)
            self.assertEqual(error.exception.status_code, 404)

    async def test_commit_acknowledgement_loss_and_cleanup_interruption_recover_on_migration(self):
        collection = mongo_store.collection("resumes_jobs")
        insert = collection.insert_if_absent

        async def lose_reply(key, payload):
            await insert(key, payload)
            raise OSError("commit reply lost")

        with patch.object(collection, "insert_if_absent", side_effect=lose_reply), self.assertRaises(OSError):
            await regenerate_user_resume_questions(self.redis, "owner", "first")
        ids = {q.id for q in await self.mine()}
        self.assertEqual(len(ids), 2)
        self.assertEqual(set(await regenerate_user_resume_questions(self.redis, "owner", "first")), ids)
        await self.redis.delete("user:owner:resume_questions", "question:legacy")
        with patch("app.core.resume_question_store.index_remove_question_id", side_effect=OSError("cleanup interrupted")):
            self.assertEqual((await migrate_redis_to_mongo(self.redis))["errors"], 1)
        self.assertEqual({q.id for q in await self.mine()}, ids)
        self.assertEqual((await migrate_redis_to_mongo(self.redis))["errors"], 0)
        self.assertIsNone(await mongo_store.find_by_cache_key("question:legacy"))
        self.assertFalse(await self.redis.sismember("questions:all", "legacy"))
        # Restoring the old Redis document cannot reintroduce its title in a new account batch.
        await self.redis.set("question:legacy", json.dumps(self.legacy))
        await self.redis.sadd("user:owner:resume_questions", "legacy", "general")
        self.assertEqual((await migrate_redis_to_mongo(self.redis))["errors"], 0)
        self.assertIsNone(await self.redis.get("question:legacy"))
        self.assertIsNotNone(await mongo_store.find_by_cache_key("question:general"))
        self.assertEqual({q.id for q in await self.mine()}, ids)

    async def test_failed_redis_only_cleanup_keeps_the_record_until_index_removal(self):
        await mongo_store.delete_by_cache_key("question:legacy")
        with patch("app.core.resume_question_store.index_remove_question_id", side_effect=OSError("index offline")):
            await regenerate_user_resume_questions(self.redis, "owner", "first")
        self.assertIsNotNone(await self.redis.get("question:legacy"))
        await remove_legacy_resume_questions(self.redis, "owner")
        self.assertIsNone(await self.redis.get("question:legacy"))
        self.assertNotIn("legacy", (await mongo_store.find_by_cache_key("questions:all"))["members"])
        self.assertFalse(await self.redis.sismember("questions:all", "legacy"))
