import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from document_update_fixture import overlap_document_writes
from fastapi import HTTPException

from app.core.mongo_client import LocalMongoCollection, mongo_store
from app.services import conversation_memory_service, followup_service


class TestFollowupConcurrency(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.collection = LocalMongoCollection("sessions")
        self.redis = AsyncMock()
        self.user = SimpleNamespace(id="learner", is_admin=False)
        self.key = "session:practice"
        self.record = {
            "id": "practice", "user_id": self.user.id,
            "metadata": {"followup_intensity": 3},
            "rounds": [{"questions": [{
                "id": "question", "type": "general", "title": "如何验证需求？",
                "answer": "我先访谈用户并按重要程度排序需求。", "answer_valid": True,
            }]}],
        }
        replacements = (
            patch.object(mongo_store, "collection", return_value=self.collection),
            patch("app.services.session_access.refresh_json_cache", new_callable=AsyncMock),
            patch.object(followup_service, "pick_followup_gap", return_value="evidence"),
            patch.object(followup_service, "gap_is_filled", return_value=True),
            patch.object(followup_service.default_followup_provider, "build", return_value="依据是什么？"),
            patch.object(conversation_memory_service, "append_conversation_turn", new_callable=AsyncMock),
            patch.object(followup_service, "emit_server_event", new_callable=AsyncMock),
        )
        for replacement in replacements:
            replacement.start()
            self.addCleanup(replacement.stop)

    async def seed(self, followups=None):
        if followups:
            self.record["rounds"][0]["questions"][0]["followups"] = followups
        values = {self.key: json.dumps(self.record), "user:learner": "{}"}
        self.redis.get.side_effect = values.get
        await mongo_store.upsert_by_cache_key(self.key, self.record)

    def request(self, answer=None):
        return followup_service.handle_question_followup(
            self.redis, "practice", "question", self.user, round_index=0, question_index=0,
            answer_text=answer,
        )

    async def test_concurrent_generation_publishes_one_prompt(self):
        await self.seed()
        result = await overlap_document_writes(self.collection, self.request, self.request)
        self.assertEqual(result["followup"]["layer"], 1)
        self.assertEqual(conversation_memory_service.append_conversation_turn.await_count, 2)
        self.assertEqual([call.args[2] for call in followup_service.emit_server_event.await_args_list], ["followup.shown"])

    async def test_concurrent_answers_cannot_answer_the_next_layer(self):
        await self.seed([{"layer": 1, "text": "为什么这样做？", "answer": None, "ts": "before"}])
        first = "我会用访谈记录和转化率数据比较这两个方案。"
        competing = "我会先看用户是否真正使用，再整理反馈。"
        result = await overlap_document_writes(
            self.collection, lambda: self.request(competing), lambda: self.request(first),
        )
        self.assertIsInstance(result, HTTPException)
        self.assertEqual(result.status_code, 409)
        record = await mongo_store.find_by_cache_key(self.key)
        saved = record["rounds"][0]["questions"][0]["followups"]
        self.assertEqual([(row["layer"], row["answer"]) for row in saved], [(1, first), (2, None)])
        self.assertEqual([call.args[2] for call in followup_service.emit_server_event.await_args_list],
                         ["followup.answered", "followup.shown"])

    async def test_answer_survives_failure_to_generate_the_next_layer(self):
        await self.seed([{"layer": 1, "text": "为什么这样做？", "answer": None}])
        answer = "我会用访谈记录和转化率数据比较这两个方案。"
        followup_service.default_followup_provider.build.side_effect = RuntimeError("generation unavailable")
        with self.assertRaisesRegex(RuntimeError, "generation unavailable"):
            await self.request(answer)
        record = await mongo_store.find_by_cache_key(self.key)
        self.assertEqual(record["rounds"][0]["questions"][0]["followups"][0]["answer"], answer)
        self.assertEqual([call.args[2] for call in followup_service.emit_server_event.await_args_list], ["followup.answered"])

    async def test_explicit_layer_rejects_a_late_answer_without_touching_the_pending_question(self):
        await self.seed([
            {"layer": 1, "text": "第一层？", "answer": "已完成。"},
            {"layer": 2, "text": "第二层？", "answer": None},
        ])
        with self.assertRaises(HTTPException) as conflict:
            await followup_service.handle_question_followup(
                self.redis, "practice", "question", self.user, round_index=0, question_index=0,
                layer=1, answer_text="这是发给第一层的迟到作答。",
            )
        self.assertEqual(conflict.exception.status_code, 409)
        followup_service.emit_server_event.assert_not_awaited()
        record = await mongo_store.find_by_cache_key(self.key)
        self.assertIsNone(record["rounds"][0]["questions"][0]["followups"][1]["answer"])
