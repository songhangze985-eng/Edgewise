import json
import unittest
from unittest.mock import patch

from document_update_fixture import overlap_document_writes
from test_mongo_cache_ratelimit_memory import FakeRedis

from app.core.migration import migrate_redis_to_mongo
from app.core.mongo_client import LocalMongoCollection, mongo_store
from app.services import experience_service


class TestExperienceService(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        collections = {name: LocalMongoCollection(name) for name in mongo_store._collections}
        self.enterContext(patch.object(mongo_store, "_collections", collections))
        self.redis = FakeRedis()

        async def publish(redis, key):
            await redis.set(key, json.dumps(await mongo_store.find_by_cache_key(key)))

        self.enterContext(patch("app.core.document_updates.refresh_json_cache", side_effect=publish))
        self.enterContext(patch("app.services.experience_service.refresh_json_cache", side_effect=publish))

    async def submit(self):
        return await experience_service.create_experience(
            self.redis, "author", company="示例公司", role="产品经理", stage="一面",
            date_month="2026-01", questions=["团队如何衡量产品目标？"],
        )

    async def test_review_queue_and_public_listing_survive_cache_loss(self):
        submitted = await self.submit()
        redis_after_loss = FakeRedis()
        pending = await experience_service.list_pending_experiences()
        self.assertEqual([(row["id"], row["author_id"]) for row in pending], [(submitted["id"], "author")])
        self.assertIsNone(await experience_service.get_experience_for_viewer(
            redis_after_loss, submitted["id"], viewer_id=None, is_admin=False,
        ))
        await experience_service.review_experience(redis_after_loss, "admin", submitted["id"], decision="approved")
        self.assertEqual(await experience_service.list_pending_experiences(), [])
        public = await experience_service.list_approved_experiences(company="示例")
        self.assertEqual([row["id"] for row in public], [submitted["id"]])
        self.assertNotIn("author_id", public[0])

    async def test_only_one_concurrent_review_can_change_pending_status(self):
        submitted = await self.submit()
        experience_id = submitted["id"]

        async def review(decision):
            return await experience_service.review_experience(self.redis, decision, experience_id, decision=decision)

        rejected = await overlap_document_writes(
            mongo_store.collection("resumes_jobs"), lambda: review("rejected"), lambda: review("approved"),
            document_id=f"experience:{experience_id}",
        )
        self.assertIsInstance(rejected, ValueError)
        self.assertEqual(str(rejected), "not_pending")
        record = await experience_service.get_experience_record(self.redis, experience_id)
        self.assertEqual((record["status"], record["reviewed_by"]), ("approved", "approved"))
        self.assertEqual([row["id"] for row in await experience_service.list_approved_experiences()],
                         [experience_id])

    async def test_legacy_records_keep_order_limit_and_filter_after_startup_import(self):
        for experience_id, day, company in (("older", 1, "目标"), ("recent", 2, "其他"), ("recent-b", 2, "其它")):
            ts = f"2026-01-0{day}T00:00:00+00:00"
            await self.redis.set(f"experience:{experience_id}", json.dumps({
                "id": experience_id, "status": "approved", "company": company, "created_at": ts, "approved_at": ts,
            }))
        await self.redis.set("org:other", json.dumps({"id": "other", "status": "approved", "approved_at": "2027-01-01"}))
        self.assertEqual((await migrate_redis_to_mongo(self.redis, mongo_store))["errors"], 0)
        public = await experience_service.list_approved_experiences(limit=2)
        self.assertEqual([row["id"] for row in public], ["recent-b", "recent"])
        self.assertEqual(await experience_service.list_approved_experiences(limit=2, company="目标"), [])

    async def test_redis_pending_projection_keeps_standalone_autoloop_compatible(self):
        submitted = await self.submit()
        experience_id = submitted["id"]
        rows = await experience_service.list_redis_pending_experiences(self.redis)
        self.assertEqual([(row["id"], row["author_id"]) for row in rows], [(experience_id, "author")])
        await experience_service.review_experience(self.redis, "admin", experience_id, decision="rejected")
        self.assertEqual(await experience_service.list_redis_pending_experiences(self.redis), [])
        self.assertEqual(await experience_service.list_approved_experiences(), [])
