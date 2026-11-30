import json
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from test_mongo_cache_ratelimit_memory import FakeRedis

from app.core.mongo_client import LocalMongoCollection, mongo_store
from app.core.redis_client import set_json
from app.models.schemas import CodingAttemptRecord, CodingExplainUpdate
from app.research import event_delivery, events
from app.research.client_events import ingest_client_events
from app.services import coding_session
from app.services.research_survey_service import run_daily_derive


class TestCodingResearchDelivery(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        collections = {name: LocalMongoCollection(name) for name in mongo_store._collections}
        self.enterContext(patch.object(mongo_store, "_collections", collections))
        self.redis = FakeRedis()
        self.owner = SimpleNamespace(id="coder", is_admin=False)
        self.admin = SimpleNamespace(id="admin", is_admin=True)
        self.key = "session:practice"
        self.cycle = "2026-01-01T00:00:00+00:00"
        for user in (self.owner, self.admin):
            await self.save_consent(user, accepted_at=self.cycle)
        await set_json(self.redis, self.key, {
            "id": "practice", "user_id": self.owner.id, "type": "coding", "status": "in_progress",
            "date": "2026-01-01", "time": "10:00", "created_at": "2026-01-01T10:00:00Z",
            "updated_at": "2026-01-01T10:00:00Z", "rounds": [{"questions": [{"id": "question"}]}],
        })

        async def publish(redis, key):
            await redis.set(key, json.dumps(await mongo_store.find_by_cache_key(key)))

        self.enterContext(patch("app.core.document_updates.refresh_json_cache", side_effect=publish))

    async def save_consent(self, user, **fields):
        await set_json(self.redis, f"user:{user.id}", {
            "id": user.id, "research_consent": {"accepted": True, **fields},
        })

    async def attempt(self, user, kind):
        return await coding_session.record_coding_attempt("practice", CodingAttemptRecord(
            question_id="question", language="javascript", source="function solve() { return 2; }",
            kind=kind, tests_passed=2, tests_total=2,
        ), user, self.redis)

    async def test_storage_failure_preserves_coding_writes_and_replays_for_the_original_actor(self):
        with (
            patch.object(events, "persist_stream_event", side_effect=OSError("event storage unavailable")),
            patch.object(event_delivery, "persist_stream_event", side_effect=OSError("event storage unavailable")),
        ):
            self.assertTrue((await self.attempt(self.owner, "run"))["ok"])
            self.assertTrue((await self.attempt(self.admin, "submit"))["ok"])
            explained = await coding_session.patch_explain_transcript(
                "practice", CodingExplainUpdate(transcript="linear complexity", speech_metrics={"approach_hits": 2}),
                self.admin, self.redis,
            )
        self.assertEqual(explained.explain_transcript, "linear complexity")
        self.assertEqual(explained.metadata["coding"]["explain_speech_metrics"], {"approach_hits": 2})
        self.assertNotIn("research_followup_deliveries", explained.model_dump())
        self.assertNotIn("research_delivery_actor_ids", explained.model_dump())
        self.assertEqual(await mongo_store.collection("research_events").count_documents(), 0)

        await run_daily_derive(self.redis, self.admin.id)
        stored = await mongo_store.collection("research_events").find_many({})
        self.assertCountEqual([(row["user_id"], row["event"]) for row in stored], [
            (self.admin.id, "coding.submit"), (self.admin.id, "coding.explain_words"),
        ])
        explanation = next(row for row in stored if row["event"] == "coding.explain_words")
        self.assertEqual(explanation["props"], {"word_count": 2, "char_count": 17, "session_id": "practice"})
        await run_daily_derive(self.redis, self.owner.id)
        await run_daily_derive(self.redis)
        stored = await mongo_store.collection("research_events").find_many({})
        self.assertCountEqual([(row["user_id"], row["event"]) for row in stored], [
            (self.owner.id, "coding.run"), (self.admin.id, "coding.submit"), (self.admin.id, "coding.explain_words"),
        ])
        for user in (self.owner, self.admin):
            stream = await self.redis.xrange(f"research:event:{user.id}")
            self.assertCountEqual(
                [event_id for event_id, _ in stream],
                [row["stream_entry_id"] for row in stored if row["user_id"] == user.id],
            )
        saved = await mongo_store.find_by_cache_key(self.key)
        self.assertEqual([attempt["kind"] for attempt in saved["code_attempts"]], ["run", "submit"])

    async def test_delegated_coding_uses_the_actors_consent(self):
        await self.save_consent(self.admin, accepted=False)
        self.assertTrue((await self.attempt(self.admin, "run"))["ok"])
        await run_daily_derive(self.redis)
        self.assertEqual(await self.redis.xrange(f"research:event:{self.admin.id}"), [])
        self.assertEqual(await self.redis.xrange(f"research:event:{self.owner.id}"), [])

    async def test_coding_events_from_legacy_browsers_remain_admissible(self):
        ids = await ingest_client_events(self.redis, self.owner.id, [
            {"event": "coding.run", "props": {"session_id": "practice"}},
            {"event": "coding.submit", "props": {"session_id": "practice"}},
        ])
        self.assertEqual(len(ids), 2)
