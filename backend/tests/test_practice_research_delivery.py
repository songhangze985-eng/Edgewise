import json
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from test_mongo_cache_ratelimit_memory import FakeRedis

from app.core.mongo_client import LocalMongoCollection, mongo_store
from app.core.redis_client import set_json
from app.models.session_records import SESSION_RESEARCH_DELIVERIES
from app.research import events
from app.services import case_service, session_service
from app.services.research_survey_service import run_daily_derive


class TestPracticeResearchDelivery(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        collections = {name: LocalMongoCollection(name) for name in mongo_store._collections}
        self.enterContext(patch.object(mongo_store, "_collections", collections))
        self.redis = FakeRedis()
        self.user = SimpleNamespace(id="learner", is_admin=False)
        self.key = "session:practice"
        self.stream = "research:event:learner"
        self.cycle = "2026-01-01T00:00:00+00:00"
        await set_json(self.redis, "user:learner", {
            "id": "learner", "research_consent": {"accepted": True, "accepted_at": self.cycle},
        })
        await set_json(self.redis, self.key, {
            "id": "practice", "user_id": self.user.id, "status": "in_progress",
            "rounds": [
                {"type": "case", "questions": [{"case_id": "case_market_size"}]},
                {"type": "negotiation", "reverse_qa": True,
                 "negotiation": {"initial_offer": 20000, "state": "presented"}},
            ],
        })

        async def publish(redis, key):
            await redis.set(key, json.dumps(await mongo_store.find_by_cache_key(key)))

        self.enterContext(patch("app.core.document_updates.refresh_json_cache", side_effect=publish))

    async def complete_step(self):
        return await case_service.handle_case_step_complete(
            self.redis, "practice", self.user, round_index=0, step_id="data", answer="根据市场规模测算。",
        )

    async def test_in_progress_practice_preserves_all_committed_events_after_storage_failure(self):
        with patch.object(events, "persist_stream_event", side_effect=OSError("event storage unavailable")):
            self.assertEqual((await self.complete_step())["step_id"], "data")
            result = await session_service.post_negotiation_turn(
                self.redis, "practice", self.user, round_index=1, message="我可以接受",
            )
            self.assertTrue(result["done"])
            result = await session_service.submit_reverse_qa(
                self.redis, "practice", self.user, round_index=1, questions=["团队如何衡量成功？"],
            )
            self.assertFalse(result["skipped"])

        await run_daily_derive(self.redis, self.user.id)
        await run_daily_derive(self.redis, self.user.id)
        stream = await self.redis.xrange(self.stream)
        names = [fields["event"] for _, fields in stream]
        self.assertCountEqual(names, ["case.step_completed", "negotiation.turn", "negotiation.turns", "reverse_qa.count"])
        self.assertLess(names.index("negotiation.turn"), names.index("negotiation.turns"))
        stored = await mongo_store.collection("research_events").find_many({"user_id": self.user.id})
        self.assertCountEqual([row["stream_entry_id"] for row in stored], [event_id for event_id, _ in stream])
        self.assertEqual([row["consent_cycle"] for row in stored], [self.cycle] * 4)
        saved = await mongo_store.find_by_cache_key(self.key)
        self.assertEqual(saved["status"], "in_progress")
        self.assertEqual(len(saved["rounds"][0]["questions"][0]["case_steps"]), 1)
        self.assertEqual(saved[SESSION_RESEARCH_DELIVERIES], {})

    async def test_stream_entry_is_recovered_after_consent_withdrawal(self):
        with patch.object(events, "persist_stream_event", side_effect=OSError("event storage unavailable")):
            await self.complete_step()
        await set_json(self.redis, "user:learner", {"id": "learner", "research_consent": {"accepted": False}})

        await run_daily_derive(self.redis, self.user.id)
        stream = await self.redis.xrange(self.stream)
        stored = await mongo_store.collection("research_events").find_many({"user_id": self.user.id})
        self.assertEqual([row["stream_entry_id"] for row in stored], [stream[0][0]])
        self.assertEqual(stored[0]["consent_cycle"], self.cycle)

    async def test_unpublished_event_is_not_rebound_to_a_new_cycle(self):
        await set_json(self.redis, "user:learner", {"id": "learner", "research_consent": {"accepted": True}})
        with patch.object(self.redis, "eval", side_effect=OSError("stream unavailable")):
            await self.complete_step()
        await set_json(self.redis, "user:learner", {
            "id": "learner", "research_consent": {"accepted": True, "accepted_at": self.cycle},
        })

        await run_daily_derive(self.redis, self.user.id)
        self.assertEqual(await self.redis.xrange(self.stream), [])
        saved = await mongo_store.find_by_cache_key(self.key)
        self.assertEqual(saved[SESSION_RESEARCH_DELIVERIES], {})

    async def test_cache_publication_failure_leaves_the_practice_event_recoverable(self):
        with patch("app.core.document_updates.refresh_json_cache", side_effect=OSError("cache unavailable")):
            with self.assertRaisesRegex(OSError, "cache unavailable"):
                await self.complete_step()
        self.assertEqual(await self.redis.xrange(self.stream), [])

        await run_daily_derive(self.redis, self.user.id)
        stored = await mongo_store.collection("research_events").find_many({"user_id": self.user.id})
        self.assertEqual([row["event"] for row in stored], ["case.step_completed"])
        saved = await mongo_store.find_by_cache_key(self.key)
        self.assertEqual(len(saved["rounds"][0]["questions"][0]["case_steps"]), 1)
