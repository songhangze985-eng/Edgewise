import asyncio
import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from app.api.v1.coding import create_coding_session
from app.core.mongo_client import LocalMongoCollection, mongo_store
from app.models.schemas import CodingAttemptRecord, CodingExplainUpdate, CodingSessionCreate
from app.services import coding_session, session_service


class TestCodingSession(unittest.IsolatedAsyncioTestCase):
    async def test_creation_stores_complete_session_before_indexing_and_emitting(self):
        user = SimpleNamespace(id="coder")
        redis = AsyncMock()
        values = {"user:coder": '{"id": "coder"}'}
        order = []

        async def set_redis(key, value, ex=None):
            values[key] = value

        async def persist_document(key, document):
            order.append(("persist", document["rounds"]))

        async def index_session(*args):
            order.append(("index",))

        async def emit_event(_redis, _user, event, _props):
            order.append(("event", event))

        redis.get.side_effect = values.get
        redis.set.side_effect = set_redis
        with (
            patch("app.core.redis_client.mongo_store.upsert_by_cache_key", side_effect=persist_document),
            patch("app.services.coding_session.load_question_catalog", new_callable=AsyncMock, return_value=[]),
            patch("app.services.session_service.index_add_user_session", side_effect=index_session),
            patch("app.services.session_service.emit_server_event", side_effect=emit_event),
        ):
            session = await create_coding_session(CodingSessionCreate(mode="interview"), user, redis)

        self.assertTrue(session.rounds[0]["questions"])
        self.assertEqual(session.code_attempts, [])
        self.assertEqual(session.explain_transcript, "")
        self.assertEqual(session.metadata["coding"]["duration_minutes"], 40)
        self.assertEqual(order, [
            ("persist", session.rounds),
            ("index",),
            ("event", "interview.session.created"),
        ])


class TestCodingConcurrency(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.collection = LocalMongoCollection("sessions")
        mock = patch.object(mongo_store, "collection", return_value=self.collection)
        mock.start()
        self.addCleanup(mock.stop)
        self.user = SimpleNamespace(id="coder", is_admin=False)
        self.redis = AsyncMock()
        self.record = {
            "id": "practice", "user_id": "coder", "type": "coding", "status": "in_progress",
            "date": "2026-01-01", "time": "10:00", "created_at": "2026-01-01T10:00:00Z",
            "updated_at": "2026-01-01T10:00:00Z",
            "rounds": [{"questions": [{"id": "question"}]}],
            "code_attempts": [],
        }
        self.redis.get.return_value = json.dumps(self.record)
        publish = patch("app.services.session_access.refresh_json_cache", new_callable=AsyncMock)
        publish.start()
        self.addCleanup(publish.stop)
        await mongo_store.upsert_by_cache_key("session:practice", self.record)

    async def overlap(self, delayed, meanwhile):
        reached, release = asyncio.Event(), asyncio.Event()
        write = self.collection.update_one
        hold = True

        async def pause_first(*args, **kwargs):
            nonlocal hold
            if hold:
                hold = False
                reached.set()
                await release.wait()
            return await write(*args, **kwargs)

        with patch.object(self.collection, "update_one", side_effect=pause_first):
            task = asyncio.create_task(delayed())
            try:
                await asyncio.wait_for(reached.wait(), timeout=2)
                await meanwhile()
            finally:
                release.set()
                result = await task
        return result

    def attempt(self, source):
        return coding_session.record_coding_attempt("practice", CodingAttemptRecord(
            question_id="question", language="javascript", source=source,
            kind="submit", tests_passed=2, tests_total=2,
        ), self.user, self.redis)

    async def test_two_attempts_keep_one_copy_each(self):
        with patch.object(coding_session, "emit_server_event", new_callable=AsyncMock) as emit:
            await self.overlap(lambda: self.attempt("first"), lambda: self.attempt("second"))
        row = await mongo_store.find_by_cache_key("session:practice")
        self.assertEqual([item["source"] for item in row["code_attempts"]], ["second", "first"])
        self.assertEqual(emit.await_count, 2)

    async def test_completion_rebases_on_committed_attempt_and_preserves_explanation(self):
        async def write_evidence():
            await self.attempt("finished")
            await coding_session.patch_explain_transcript(
                "practice", CodingExplainUpdate(transcript="complexity is linear"), self.user, self.redis,
            )

        with patch.object(coding_session, "emit_server_event", new_callable=AsyncMock):
            completed = await self.overlap(
                lambda: coding_session.complete_coding_session("practice", self.user, self.redis),
                write_evidence,
            )
        self.assertEqual((completed.score, completed.explain_transcript), (100, "complexity is linear"))


    async def test_metadata_patch_preserves_attempt_saved_during_the_patch(self):
        with patch.object(coding_session, "emit_server_event", new_callable=AsyncMock):
            await self.overlap(
                lambda: session_service.patch_interview_session_metadata(
                    self.redis, "practice", self.user, {"tag": "saved"},
                ),
                lambda: self.attempt("during metadata update"),
            )
        row = await mongo_store.find_by_cache_key("session:practice")
        self.assertEqual(row["metadata"]["tag"], "saved")
        self.assertEqual([item["source"] for item in row["code_attempts"]], ["during metadata update"])
