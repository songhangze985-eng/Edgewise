import unittest
from unittest.mock import patch

from fastapi import HTTPException
from redis.exceptions import ConnectionError

from test_mongo_cache_ratelimit_memory import FakeRedis

from app.core.migration import migrate_redis_to_mongo
from app.core.mongo_client import LocalMongoCollection, mongo_store
from app.core.redis_client import set_json
from app.services import job_service, schedule_service


class TestJobService(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        collections = {name: LocalMongoCollection(name) for name in mongo_store._collections}
        self.enterContext(patch.object(mongo_store, "_collections", collections))
        self.redis = FakeRedis()

    def legacy(self, job_id, user_id="owner", *, keywords='["Python", "SQL"]', created_at="2026-01-01T00:00:00Z"):
        job = {
            "id": job_id, "user_id": user_id, "title": "数据分析师", "raw_text": "职位资料",
            "keywords": keywords, "created_at": created_at, "updated_at": created_at,
        }
        self.redis.hashes[f"job:{job_id}"] = job
        return job

    async def test_legacy_job_hashes_import_without_author_index(self):
        self.legacy("older")
        self.legacy("latest", keywords="[broken", created_at="2026-03-01T00:00:00Z")
        self.legacy("other-private", user_id="other")
        self.redis.hashes["job:incomplete"] = {"title": "无归属"}
        report = await migrate_redis_to_mongo(self.redis, mongo_store)
        self.assertEqual((report["errors"], report["migrated_docs"]), (0, 3))
        self.assertEqual((await migrate_redis_to_mongo(self.redis, mongo_store))["migrated_docs"], 0)
        self.assertEqual((await mongo_store.find_by_cache_key("job:older"))["keywords"], ["Python", "SQL"])
        rows = await job_service.list_jobs("owner")
        self.assertEqual([row["id"] for row in rows], ["latest", "older"])
        self.assertTrue(rows[0]["needs_manual_keywords"])

    async def test_saved_job_survives_redis_loss_for_resume_match_and_schedule(self):
        created = await job_service.create_job("owner", raw_text="数据分析师", keywords=[" Python ", "SQL", ""])
        self.assertEqual((created["title"], created["keywords"], created["short_text_warning"]),
                         ("数据分析师", ["Python", "SQL"], True))
        job_id = created["id"]
        self.assertFalse(await self.redis.exists(f"job:{job_id}"))
        await set_json(self.redis, "resume:owner-resume", {"user_id": "owner", "parsed_data": {"skills": ["python"]}})
        fresh_redis = FakeRedis()
        self.assertEqual(await job_service.list_jobs("owner"), [created])
        self.assertEqual(await job_service.list_jobs("other"), [])
        job = await job_service.get_job_for_user(fresh_redis, "owner", job_id)
        match = await job_service.match_job_to_resume(fresh_redis, "owner", job, "owner-resume")
        self.assertEqual((match["overlap"], match["jd_only"], match["coverage"]), (["Python"], ["SQL"], 50.0))
        with self.assertRaises(HTTPException) as forbidden:
            await job_service.match_job_to_resume(fresh_redis, "other", job, "owner-resume")
        self.assertEqual(forbidden.exception.status_code, 403)
        schedule = await schedule_service.create_schedule(
            fresh_redis, "owner", company="示例公司", stage="一面", at="2026-12-02T09:00:00Z", job_id=job_id,
        )
        self.assertEqual(schedule["job_id"], job_id)

    async def test_deleted_job_erases_text_and_retires_restored_backup(self):
        original = dict(self.legacy("erase"))
        await self.redis.sadd("user:owner:jobs", "erase")
        with self.assertRaises(HTTPException) as forbidden:
            await job_service.delete_job(self.redis, "other", "erase")
        self.assertEqual(forbidden.exception.status_code, 403)
        with patch.object(self.redis, "delete", side_effect=ConnectionError("legacy Redis unavailable")):
            await job_service.delete_job(self.redis, "owner", "erase")
        self.assertEqual(await mongo_store.find_by_cache_key("job:erase"), {"deleted": True})
        self.redis.hashes["job:erase"] = {**original, "updated_at": "2099-01-01T00:00:00Z"}
        report = await migrate_redis_to_mongo(self.redis, mongo_store)
        self.assertEqual((report["errors"], report["migrated_docs"]), (0, 0))
        self.assertFalse(await self.redis.exists("job:erase"))
        self.assertEqual(await self.redis.smembers("user:owner:jobs"), set())
        with self.assertRaises(HTTPException) as missing:
            await job_service.get_job_for_user(self.redis, "owner", "erase")
        self.assertEqual(missing.exception.status_code, 404)
