import unittest
from unittest.mock import patch

from fastapi import HTTPException
from redis.exceptions import ConnectionError

from document_update_fixture import overlap_document_writes
from test_mongo_cache_ratelimit_memory import FakeRedis

from app.core.migration import migrate_redis_to_mongo
from app.core.mongo_client import LocalMongoCollection, mongo_store
from app.services import schedule_service


class TestScheduleService(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        collections = {name: LocalMongoCollection(name) for name in mongo_store._collections}
        self.enterContext(patch.object(mongo_store, "_collections", collections))
        self.redis = FakeRedis()

    def legacy(self, schedule_id, user_id="owner", *, at="2026-12-01T10:00:00+08:00"):
        row = {
            "id": schedule_id, "user_id": user_id, "company": "示例公司", "stage": "一面", "at": at,
            "job_id": "", "result": "待定", "note": "私有备注", "created_at": "2026-01-01T00:00:00Z",
            "updated_at": "2026-01-01T00:00:00Z",
        }
        self.redis.hashes[f"schedule:{schedule_id}"] = row
        return dict(row)

    async def test_migrate_unindexed_legacy_hashes_and_preserve_utc_order(self):
        self.legacy("later", at="2026-12-01T04:00:00Z")
        self.legacy("early-b", at="2026-12-01T02:00:00Z")
        self.legacy("early-a", at="2026-12-01T10:00:00+08:00")
        self.legacy("private", user_id="other")
        self.redis.hashes["schedule:partial"] = {"result": "通过"}

        first = await migrate_redis_to_mongo(self.redis, mongo_store)
        second = await migrate_redis_to_mongo(self.redis, mongo_store)
        self.assertEqual((first["errors"], first["migrated_docs"], second["migrated_docs"]), (0, 4, 0))
        self.assertEqual([row["id"] for row in await schedule_service.list_schedules("owner")],
                         ["early-a", "early-b", "later"])

    async def test_create_and_patch_keep_the_original_view_and_reject_partial_updates(self):
        created = await schedule_service.create_schedule(
            self.redis, "owner", company=" 示例公司 ", stage="一面", at="2026-12-01T12:00:00Z", note="备注",
        )
        schedule_id = created["id"]
        self.assertEqual((created["company"], created["job_id"], created["result"]), ("示例公司", None, "待定"))
        self.assertFalse(await self.redis.exists(f"schedule:{schedule_id}"))
        self.assertEqual(await schedule_service.list_schedules("other"), [])
        with self.assertRaises(HTTPException) as forbidden:
            await schedule_service.update_schedule(self.redis, "other", schedule_id, note="覆盖")
        self.assertEqual(forbidden.exception.status_code, 403)
        with self.assertRaises(HTTPException) as invalid:
            await schedule_service.update_schedule(
                self.redis, "owner", schedule_id, at="2026-11-01T12:00:00Z", result="未知",
            )
        self.assertEqual((invalid.exception.status_code, invalid.exception.detail), (400, "Invalid result"))
        self.assertEqual(await schedule_service.list_schedules("owner"), [created])
        self.assertEqual(await schedule_service.update_schedule(self.redis, "owner", schedule_id), created)

    async def test_concurrent_edits_merge_and_stale_legacy_hash_cannot_replace_them(self):
        self.legacy("merge")
        await migrate_redis_to_mongo(self.redis, mongo_store)
        merged = await overlap_document_writes(
            mongo_store.collection("resumes_jobs"),
            lambda: schedule_service.update_schedule(self.redis, "owner", "merge", note="更新后备注"),
            lambda: schedule_service.update_schedule(self.redis, "owner", "merge", at="2026-12-01T04:00:00Z"),
            document_id="schedule:merge",
        )
        self.assertEqual((merged["note"], merged["at"]), ("更新后备注", "2026-12-01T04:00:00Z"))
        self.redis.hashes["schedule:merge"]["updated_at"] = "2099-01-01T00:00:00Z"
        self.assertEqual((await migrate_redis_to_mongo(self.redis, mongo_store))["migrated_docs"], 0)
        self.assertEqual(await schedule_service.list_schedules("owner"), [merged])

    async def test_delete_erases_schedule_and_wins_over_a_stale_update(self):
        self.legacy("erase")
        await self.redis.zadd("user:owner:schedule", {"erase": 1})
        await migrate_redis_to_mongo(self.redis, mongo_store)
        result = await overlap_document_writes(
            mongo_store.collection("resumes_jobs"),
            lambda: schedule_service.update_schedule(self.redis, "owner", "erase", note="不能复活"),
            lambda: schedule_service.delete_schedule(self.redis, "owner", "erase"),
            document_id="schedule:erase",
        )
        self.assertIsInstance(result, HTTPException)
        self.assertEqual(result.status_code, 404)
        self.assertEqual(await mongo_store.find_by_cache_key("schedule:erase"), {"deleted": True})
        self.assertFalse(await self.redis.exists("schedule:erase"))
        self.assertEqual(await self.redis.zrange("user:owner:schedule", 0, -1), [])
        self.assertEqual(await schedule_service.list_schedules("owner"), [])

    async def test_deleted_schedule_can_clear_legacy_copy_after_redis_failure(self):
        self.legacy("retire")
        await self.redis.zadd("user:owner:schedule", {"retire": 1})
        with patch.object(self.redis, "delete", side_effect=ConnectionError("legacy Redis unavailable")):
            await schedule_service.delete_schedule(self.redis, "owner", "retire")
        self.assertTrue(await self.redis.exists("schedule:retire"))
        with self.assertRaises(HTTPException) as missing:
            await schedule_service.update_schedule(self.redis, "owner", "retire", result="通过")
        self.assertEqual(missing.exception.status_code, 404)
        result = await migrate_redis_to_mongo(self.redis, mongo_store)
        self.assertEqual((result["errors"], result["migrated_docs"]), (0, 0))
        self.assertEqual(await mongo_store.find_by_cache_key("schedule:retire"), {"deleted": True})
        self.assertFalse(await self.redis.exists("schedule:retire"))
        self.assertEqual(await self.redis.zrange("user:owner:schedule", 0, -1), [])
