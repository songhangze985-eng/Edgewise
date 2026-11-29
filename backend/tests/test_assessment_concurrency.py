import asyncio
import json
import unittest
from datetime import datetime
from unittest.mock import AsyncMock, patch

from app.core.mongo_client import LocalMongoCollection, mongo_store
from app.services import assessment_service
from app.services.assessment_service import complete_assessment_session, record_assessment_answer


class TestAssessmentConcurrency(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.collection = LocalMongoCollection("resumes_jobs")
        self.original = {
            "id": "practice",
            "user_id": "learner",
            "status": "in_progress",
            "created_at": "2026-01-01",
            "updated_at": "2026-01-01",
            "aptitude_items": [
                {"id": item_id, "category": "verbal", "options": ["yes", "no"], "correct_index": 0}
                for item_id in ("A1", "A2")
            ],
        }
        self.redis = AsyncMock()
        self.redis.get.return_value = None
        mock = patch.object(mongo_store, "collection", return_value=self.collection)
        mock.start()
        self.addCleanup(mock.stop)
        await mongo_store.upsert_by_cache_key("assessment:practice", self.original)

    async def answer(self, item_id):
        return await record_assessment_answer(
            self.redis, "learner", "practice", section="aptitude", item_id=item_id, choice_index=0,
        )

    async def overlap_write(self, delayed, meanwhile):
        reached, release = asyncio.Event(), asyncio.Event()
        write = self.collection.update_one
        hold_first = True

        async def paused_write(*args, **kwargs):
            nonlocal hold_first
            if hold_first:
                hold_first = False
                reached.set()
                await release.wait()
            return await write(*args, **kwargs)

        with patch.object(self.collection, "update_one", side_effect=paused_write):
            task = asyncio.create_task(delayed())
            try:
                await asyncio.wait_for(reached.wait(), timeout=2)
                await meanwhile()
            finally:
                release.set()
                result = await asyncio.gather(task, return_exceptions=True)
        return result[0]

    async def test_concurrent_answers_merge_and_legacy_records_gain_a_revision(self):
        response = await self.overlap_write(lambda: self.answer("A1"), lambda: self.answer("A2"))
        self.assertIsInstance(response, dict)
        final = await mongo_store.find_by_cache_key("assessment:practice")
        self.assertEqual([item.get("choice_index") for item in final["aptitude_items"]], [0, 0])
        stored = await self.collection.find_one({"_id": "assessment:practice"})
        self.assertEqual(stored["_assessment_version"], 2)
        self.assertNotIn("_assessment_version", response)

    async def test_late_answer_cannot_reopen_completed_assessment(self):
        response = await self.overlap_write(
            lambda: self.answer("A1"),
            lambda: complete_assessment_session(self.redis, "learner", "practice"),
        )
        self.assertIsInstance(response, ValueError)
        self.assertEqual(str(response), "already_completed")
        final = await mongo_store.find_by_cache_key("assessment:practice")
        self.assertEqual(final["status"], "completed")
        self.assertEqual(final["report"]["aptitude"]["by_category"]["verbal"]["answered"], 0)

    async def test_report_uses_answer_committed_while_completion_was_in_flight(self):
        report = await self.overlap_write(
            lambda: complete_assessment_session(self.redis, "learner", "practice"),
            lambda: self.answer("A2"),
        )
        self.assertEqual(report["report"]["aptitude"]["by_category"]["verbal"]["answered"], 1)

    async def test_redis_only_assessment_is_imported_without_using_stale_cache_for_updates(self):
        await mongo_store.delete_by_cache_key("assessment:practice")
        self.redis.get.return_value = json.dumps(self.original)
        await self.answer("A1")
        await self.answer("A2")
        record = await mongo_store.find_by_cache_key("assessment:practice")
        self.assertEqual([item.get("choice_index") for item in record["aptitude_items"]], [0, 0])


    async def test_retry_keeps_first_timestamp_and_report(self):
        first_ts = "2026-01-01T23:59:00+00:00"
        retry_ts = "2026-01-02T00:01:00+00:00"
        with patch.object(assessment_service, "datetime") as clock:
            clock.now.side_effect = [datetime.fromisoformat(first_ts), datetime.fromisoformat(retry_ts)]
            first = await complete_assessment_session(self.redis, "learner", "practice")
            retry = await complete_assessment_session(self.redis, "learner", "practice")
        self.assertEqual((first["completed_at"], retry["completed_at"], retry["updated_at"]),
                         (first_ts, first_ts, retry_ts))
        self.assertEqual(first["report"], retry["report"])

    async def test_storage_failure_does_not_publish_an_answer(self):
        with patch.object(self.collection, "update_one", side_effect=OSError("store unavailable")):
            with self.assertRaisesRegex(OSError, "store unavailable"):
                await self.answer("A1")
        stored = await mongo_store.find_by_cache_key("assessment:practice")
        self.assertNotIn("choice_index", stored["aptitude_items"][0])
        self.redis.set.assert_not_awaited()
        self.assertTrue((await self.answer("A1"))["aptitude_items"][0]["answered"])

    async def test_foreign_legacy_record_is_not_imported(self):
        await mongo_store.delete_by_cache_key("assessment:practice")
        self.redis.get.return_value = json.dumps({**self.original, "user_id": "another"})
        with self.assertRaises(PermissionError):
            await self.answer("A1")
        self.assertIsNone(await mongo_store.find_by_cache_key("assessment:practice"))
