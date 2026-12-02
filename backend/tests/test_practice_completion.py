import unittest
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from app.core.mongo_client import LocalMongoCollection, mongo_store
from app.models.schemas import InterviewSessionComplete
from app.services import coding_session, interview_completion

FIRST = datetime(2026, 1, 1, 23, 59, tzinfo=timezone.utc).isoformat()
RETRY = datetime(2026, 1, 2, 0, 1, tzinfo=timezone.utc).isoformat()


class TestPracticeCompletion(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.record = {
            "id": "practice",
            "user_id": "learner",
            "type": "interview",
            "status": "in_progress",
            "date": "2026-01-01",
            "time": "23:00",
            "created_at": "2026-01-01T23:00:00+00:00",
            "updated_at": "2026-01-01T23:00:00+00:00",
        }
        self.user = SimpleNamespace(id="learner", is_admin=False)
        self.redis = AsyncMock()

    async def test_coding_completion_keeps_first_timestamp_and_recalculates_score(self):
        self.record["type"] = "coding"
        self.record["rounds"] = [{"questions": [{"tests_passed": 1, "tests_total": 2}]}]
        with (
            patch.object(mongo_store, "collection", return_value=LocalMongoCollection("sessions")),
            patch("app.core.document_updates.refresh_json_cache", new_callable=AsyncMock),
            patch.object(coding_session, "datetime") as clock,
        ):
            clock.now.side_effect = [datetime.fromisoformat(FIRST), datetime.fromisoformat(RETRY)]
            await mongo_store.upsert_by_cache_key("session:practice", self.record)
            first = await coding_session.complete_coding_session("practice", self.user, self.redis)
            current = await mongo_store.find_by_cache_key("session:practice")
            current["rounds"][0]["questions"][0]["tests_passed"] = 2
            await mongo_store.upsert_by_cache_key("session:practice", current)
            retry = await coding_session.complete_coding_session("practice", self.user, self.redis)

        self.assertEqual((first.completed_at, retry.completed_at, retry.updated_at), (FIRST, FIRST, RETRY))
        self.assertEqual((first.score, retry.score), (50, 100))

    async def test_interview_retry_runs_publication_after_an_interrupted_write(self):
        payload = InterviewSessionComplete(score=85, metadata={"score_status": "ok"})
        with (
            patch.object(mongo_store, "collection", return_value=LocalMongoCollection("sessions")),
            patch("app.core.document_updates.refresh_json_cache", new_callable=AsyncMock),
            patch.object(interview_completion, "record_session_completion", new_callable=AsyncMock) as record_completion,
            patch.object(interview_completion, "emit_server_event", new_callable=AsyncMock) as emit,
            patch.object(interview_completion, "datetime") as clock,
        ):
            clock.now.side_effect = [datetime.fromisoformat(FIRST), datetime.fromisoformat(RETRY)]
            await mongo_store.upsert_by_cache_key("session:practice", self.record)
            emit.side_effect = [RuntimeError("event store unavailable"), None]
            with self.assertRaisesRegex(RuntimeError, "event store unavailable"):
                await interview_completion.complete_interview_session(self.redis, "practice", self.user, payload)
            saved = await mongo_store.find_by_cache_key("session:practice")
            self.assertEqual(saved["completed_at"], FIRST)
            retry = await interview_completion.complete_interview_session(self.redis, "practice", self.user, payload)

        self.assertEqual((retry.completed_at, retry.updated_at, retry.score), (FIRST, RETRY, 85))
        self.assertEqual(record_completion.await_count, 2)
        self.assertEqual([call.args[2] for call in emit.await_args_list], ["interview.complete"] * 2)
