import json
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from test_mongo_cache_ratelimit_memory import FakeRedis

from app.core.mongo_client import LocalMongoCollection, mongo_store
from app.core.redis_client import set_json
from app.models.session_records import SESSION_FIRST_VALID_ANSWER
from app.research import event_delivery, events
from app.services import research_service, interview_answers
from app.services.research_survey_service import run_daily_derive


class TestScoringResearchDelivery(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        collections = {name: LocalMongoCollection(name) for name in mongo_store._collections}
        self.enterContext(patch.object(mongo_store, "_collections", collections))
        self.redis = FakeRedis()
        self.user = SimpleNamespace(id="u1", is_admin=False)
        self.created_at = "2026-01-02T00:00:00+00:00"
        self.key = "session:scoring"
        await set_json(self.redis, "user:u1", {
            "id": "u1", "research_consent": {"accepted": True, "accepted_at": "2026-01-01T00:00:00+00:00"},
        })
        await set_json(self.redis, self.key, {
            "id": "scoring", "user_id": "u1", "status": "in_progress", "created_at": self.created_at,
            "metadata": {"research_eligible": True},
            "rounds": [{"type": "structured", "questions": [
                {"id": "q1", "type": "structured", "title": "请说明如何安排冲突的任务。"},
                {"id": "q2", "type": "structured", "title": "请说明如何解决协作障碍。"},
            ]}],
        })

        async def publish(redis, key):
            await redis.set(key, json.dumps(await mongo_store.find_by_cache_key(key)))

        self.enterContext(patch("app.core.document_updates.refresh_json_cache", side_effect=publish))

    async def score(self, index=0, *, text="我先和团队确认截止时间及影响，再重新排定每项任务的负责人和执行顺序。", user=None):
        return await interview_answers.score_interview_answer(
            self.redis, "scoring", user or self.user, round_index=0, question_index=index, answer_text=text,
        )

    async def exported_first(self):
        session = await mongo_store.find_by_cache_key(self.key)
        return await research_service._read_first_valid_answer(session, self.user.id)

    async def test_scoring_persists_first_valid_evidence_before_event_publication(self):
        with patch.object(events, "persist_stream_event", side_effect=OSError("event storage unavailable")):
            result = await self.score()
        self.assertTrue(result["structured_score"]["panel"])
        first = await self.exported_first()
        self.assertEqual(first["question_index"], 0)
        self.assertEqual(first["source"], "score_answer_validity_check")
        self.assertEqual(await mongo_store.collection("research_events").count_documents(), 0)

        await run_daily_derive(self.redis, self.user.id)
        await self.score(1)
        self.assertEqual(await self.exported_first(), first)
        saved = await mongo_store.find_by_cache_key(self.key)
        self.assertEqual(saved[SESSION_FIRST_VALID_ANSWER], first)
        self.assertEqual(await mongo_store.collection("system_indexes").count_documents({
            "_id": "research:first_valid_answer:scoring",
        }), 0)
        stream = await self.redis.xrange("research:event:u1")
        stored = await mongo_store.collection("research_events").find_many({"user_id": self.user.id})
        self.assertEqual([row["event"] for row in stored], ["structured.category_score"] * 2)
        self.assertCountEqual([row["stream_entry_id"] for row in stored], [event_id for event_id, _ in stream])

    async def test_short_structured_answer_keeps_both_events_without_first_valid_evidence(self):
        with (
            patch.object(events, "persist_stream_event", side_effect=OSError("event storage unavailable")),
            patch.object(event_delivery, "persist_stream_event", side_effect=OSError("event storage unavailable")),
        ):
            result = await self.score(text="简短回答")
        self.assertTrue(result["structured_score"]["panel"])
        self.assertIsNone(await self.exported_first())

        await run_daily_derive(self.redis, self.user.id)
        stream = await self.redis.xrange("research:event:u1")
        self.assertEqual([fields["event"] for _, fields in stream], ["question.invalid", "structured.category_score"])

    async def test_later_scoring_keeps_the_legacy_first_valid_record(self):
        await mongo_store.collection("system_indexes").insert_one({
            "_id": "research:first_valid_answer:scoring", "user_id": self.user.id,
            "session_created_at": self.created_at, "answer_received_at": "2026-01-02T00:05:00+00:00",
            "round_index": 0, "question_index": 0, "source": "score_answer_validity_check",
        })
        first = await self.exported_first()
        self.assertIsNotNone(first)
        await self.score(1)
        self.assertEqual(await self.exported_first(), first)

    async def test_admin_scoring_cannot_establish_the_learners_first_valid_answer(self):
        await self.score(user=SimpleNamespace(id="admin", is_admin=True))
        self.assertIsNone(await self.exported_first())
        self.assertEqual([fields["event"] for _, fields in await self.redis.xrange("research:event:u1")],
                         ["structured.category_score"])

    async def test_declined_personal_question_does_not_establish_first_valid_evidence(self):
        session = await mongo_store.find_by_cache_key(self.key)
        session["rounds"][0]["questions"][0].update(type="hr", declinable=True)
        await set_json(self.redis, self.key, session)
        response = await interview_answers.score_interview_answer(
            self.redis, "scoring", self.user, round_index=0, question_index=0,
            answer_text="", declined_personal=True,
        )
        self.assertTrue(response["declined"])
        self.assertIsNone(await self.exported_first())
        self.assertEqual(await self.redis.xrange("research:event:u1"), [])
