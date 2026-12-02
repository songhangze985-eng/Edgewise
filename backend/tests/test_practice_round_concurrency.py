import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from document_update_fixture import overlap_document_writes

from app.core.mongo_client import LocalMongoCollection, mongo_store
from app.models.schemas import InterviewSessionComplete
from app.models.session_records import SESSION_FIRST_VALID_ANSWER
from app.services import case_service, interview_answers, interview_completion, revision_service, session_research_delivery, session_service


class TestPracticeRoundConcurrency(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.collection = LocalMongoCollection("sessions")
        collection = patch.object(mongo_store, "collection", return_value=self.collection)
        collection.start()
        self.addCleanup(collection.stop)
        publish = patch("app.core.document_updates.refresh_json_cache", new_callable=AsyncMock)
        publish.start()
        self.addCleanup(publish.stop)
        self.redis = AsyncMock()
        self.user = SimpleNamespace(id="learner", is_admin=False)
        self.key = "session:rounds"
        self.record = {
            "id": "rounds", "user_id": self.user.id,
            "rounds": [
                {"type": "case", "questions": [{"case_id": "case_market_size"}]},
                {"type": "negotiation", "reverse_qa": True,
                 "negotiation": {"initial_offer": 20000, "state": "presented"}},
            ],
        }
        self.redis.get.return_value = json.dumps(self.record)
        await mongo_store.upsert_by_cache_key(self.key, self.record)
        await mongo_store.upsert_by_cache_key("user:learner", {
            "id": "learner", "research_consent": {"accepted": True},
        })

    async def test_case_clarification_and_step_both_survive(self):
        def clarify():
            return case_service.handle_case_clarify(
                self.redis, "rounds", self.user, round_index=0, text="目标市场是哪座城市？",
            )

        def complete_step():
            return case_service.handle_case_step_complete(
                self.redis, "rounds", self.user, round_index=0, step_id="data",
                answer="我按人群规模、渗透率和购买频次计算市场容量。",
            )

        async def check_published(_redis, _user_id, item, *, receipt_id, dispatch):
            self.assertEqual(item["event"], "case.step_completed")
            record = await mongo_store.find_by_cache_key(self.key)
            self.assertEqual(record["rounds"][0]["questions"][0]["case_steps"][-1]["score"], item["props"]["score"])
            return {"status": "accepted"}

        with patch.object(session_research_delivery, "deliver_research_event", side_effect=check_published) as emit:
            clarification = await overlap_document_writes(self.collection, clarify, complete_step)
        self.assertTrue(clarification["matched"])
        record = await mongo_store.find_by_cache_key(self.key)
        question = record["rounds"][0]["questions"][0]
        self.assertEqual(len(question["clarifications_log"]), 1)
        self.assertEqual([row["step"] for row in question["case_steps"]], ["data"])
        emit.assert_awaited_once()

    async def test_negotiation_turn_uses_the_committed_state_after_conflict(self):
        def turn(message):
            return interview_answers.post_negotiation_turn(
                self.redis, "rounds", self.user, round_index=1, message=message,
            )

        delayed = "我想请教一下职级和薪酬构成。"
        saved_first = "我希望税前月薪 22000 至 25000 元，参考市场水平。"
        with patch.object(session_research_delivery, "deliver_research_event", return_value={"status": "accepted"}) as emit:
            result = await overlap_document_writes(
                self.collection, lambda: turn(delayed), lambda: turn(saved_first),
            )
        turns = result["negotiation"]["turns"]
        self.assertEqual([row["user_message"] for row in turns], [saved_first, delayed])
        self.assertEqual(turns[0]["state_after"], turns[1]["state_before"])
        self.assertEqual([call.args[2]["props"]["turn_index"] for call in emit.await_args_list], [0, 1])

    async def test_reverse_qa_and_negotiation_both_survive(self):
        def reverse():
            return interview_answers.submit_reverse_qa(
                self.redis, "rounds", self.user, round_index=1, questions=[],
            )

        def negotiate():
            return interview_answers.post_negotiation_turn(
                self.redis, "rounds", self.user, round_index=1, message="我想了解总包结构。",
            )

        with patch.object(session_research_delivery, "deliver_research_event", return_value={"status": "accepted"}) as emit:
            result = await overlap_document_writes(self.collection, reverse, negotiate)
        self.assertTrue(result["sample_only"])
        record = await mongo_store.find_by_cache_key(self.key)
        self.assertEqual(record["rounds"][1]["reverse_qa_items"], result["items"])
        self.assertEqual(len(record["rounds"][1]["negotiation"]["turns"]), 1)
        self.assertEqual([call.args[2]["event"] for call in emit.await_args_list], ["negotiation.turn", "reverse_qa.count"])

    async def test_completion_preserves_recently_committed_rounds_and_metadata(self):
        async def complete():
            return await interview_completion.complete_interview_session(
                self.redis, "rounds", self.user, InterviewSessionComplete(
                    score=85, metadata={"score_status": "ok"},
                ),
            )

        async def write_evidence():
            await interview_answers.post_negotiation_turn(
                self.redis, "rounds", self.user, round_index=1, message="我想了解总包结构。",
            )
            await session_service.patch_interview_session_metadata(
                self.redis, "rounds", self.user, {"saved_during_completion": True},
            )

        self.record.update({
            "type": "interview", "status": "in_progress", "date": "2026-01-01", "time": "10:00",
            "created_at": "2026-01-01T10:00:00Z", "updated_at": "2026-01-01T10:00:00Z",
        })
        self.redis.get.return_value = json.dumps(self.record)
        await mongo_store.upsert_by_cache_key(self.key, self.record)
        published = []

        async def publish_practice(_redis, _user_id, item, *, receipt_id, dispatch):
            published.append(item["event"])
            return {"status": "accepted"}

        async def publish_other(_redis, _user_id, event, _props):
            published.append(event)

        with (
            patch.object(interview_completion, "record_session_completion", new_callable=AsyncMock),
            patch.object(interview_completion, "emit_server_event", side_effect=publish_other),
            patch.object(session_research_delivery, "deliver_research_event", side_effect=publish_practice),
        ):
            saved = await overlap_document_writes(self.collection, complete, write_evidence)
        self.assertEqual(saved.status, "completed")
        self.assertEqual(len(saved.rounds[1]["negotiation"]["turns"]), 1)
        self.assertTrue(saved.metadata["saved_during_completion"])
        self.assertEqual(published, ["negotiation.turn", "interview.complete"])

    async def test_failed_lgd_completion_does_not_publish_handoff_or_metrics(self):
        self.record.update({
            "type": "lgd", "status": "in_progress", "rounds": [],
        })
        self.redis.get.return_value = json.dumps(self.record)
        await mongo_store.upsert_by_cache_key(self.key, self.record)
        with (
            patch.object(self.collection, "update_one", side_effect=OSError("write interrupted")),
            patch.object(interview_completion, "set_json", wraps=interview_completion.set_json) as handoff,
            patch.object(interview_completion, "emit_server_event", new_callable=AsyncMock) as emit,
            patch.object(interview_completion, "score_lgd_discussion", return_value={
                "spoke": True, "lgd_report": {"summary": "handoff"},
            }),
        ):
            with self.assertRaisesRegex(OSError, "write interrupted"):
                await interview_completion.complete_interview_session(
                    self.redis, "rounds", self.user, InterviewSessionComplete(
                        transcript=[{"role": "user", "text": "我建议先根据用户反馈验证需求，再比较成本。"}],
                    ),
                )
        handoff.assert_not_awaited()
        emit.assert_not_awaited()

    async def test_concurrent_answers_preserve_both_questions_and_recompute_round(self):
        self.record["rounds"] = [{"type": "standard", "questions": [
            {"id": "q1", "type": "general", "title": "如何验证用户需求？"},
            {"id": "q2", "type": "professional", "title": "如何控制项目风险？"},
        ]}]
        self.record["metadata"] = {"research_eligible": True}
        self.record["created_at"] = "2026-01-02T00:00:00+00:00"
        self.redis.get.return_value = json.dumps(self.record)
        await mongo_store.upsert_by_cache_key(self.key, self.record)
        await mongo_store.upsert_by_cache_key("user:learner", {
            "id": self.user.id, "research_consent": {"accepted": True, "accepted_at": "2026-01-01T00:00:00+00:00"},
        })
        answers = (
            "我先访谈用户汇总问题，再安排团队验证需求，最后比较各方案的效果。",
            "我先按影响和概率排序风险，然后为每项风险设定负责人、观察指标和应急方案。",
        )

        def score(index):
            return interview_answers.score_interview_answer(
                self.redis, "rounds", self.user, round_index=0, question_index=index,
                answer_text=answers[index],
            )

        with patch.object(session_research_delivery, "deliver_research_event", new_callable=AsyncMock) as emit:
            result = await overlap_document_writes(self.collection, lambda: score(0), lambda: score(1))
        self.assertEqual(result["question_index"], 0)
        session = await mongo_store.find_by_cache_key(self.key)
        stored = session["rounds"][0]
        self.assertEqual(tuple(item["answer"] for item in stored["questions"]), answers)
        self.assertEqual(stored["completed_count"], 2)
        self.assertEqual(session[SESSION_FIRST_VALID_ANSWER]["question_index"], 1)
        emit.assert_not_awaited()

    async def test_answer_and_revision_keep_declined_private_question_in_round_progress(self):
        self.record["rounds"] = [{"questions": [
            {"id": "private", "type": "hr", "declinable": True},
            {"id": "project", "type": "general", "title": "你如何验证用户需求？"},
        ]}]
        await mongo_store.upsert_by_cache_key(self.key, self.record)

        with patch.object(session_research_delivery, "deliver_research_event", return_value={"status": "accepted"}):
            await interview_answers.score_interview_answer(
                self.redis, "rounds", self.user, round_index=0, question_index=0,
                answer_text="", declined_personal=True,
            )
            await revision_service.record_question_attempt(
                self.redis, "rounds", "project", self.user, round_index=0, question_index=1,
                answer_text="我先访谈用户，再用小规模测试比较两个方案，结果提升了转化率。",
            )
            first = await mongo_store.find_by_cache_key(self.key)
            await revision_service.apply_revision_decision(
                self.redis, "rounds", "project", self.user, round_index=0, question_index=1,
                decision="revise", revised_text="我访谈了十名用户，据此改版，实验组的报名率提高了百分之十。",
            )
        revised = await mongo_store.find_by_cache_key(self.key)
        for session in (first, revised):
            stored = session["rounds"][0]
            self.assertTrue(stored["questions"][0]["declined"])
            self.assertIsNone(stored["questions"][0]["score"])
            self.assertEqual(stored["completed_count"], 2)
            self.assertIsNotNone(stored["questions"][1]["score"])
            self.assertEqual(stored["score"], stored["questions"][1]["score"])

    async def test_failed_answer_write_does_not_emit_invalid_event(self):
        self.record["rounds"] = [{"type": "standard", "questions": [{"id": "q1", "type": "general"}]}]
        self.redis.get.return_value = json.dumps(self.record)
        await mongo_store.upsert_by_cache_key(self.key, self.record)

        with (
            patch.object(self.collection, "update_one", side_effect=OSError("write interrupted")),
            patch.object(session_research_delivery, "deliver_research_event", new_callable=AsyncMock) as emit,
        ):
            with self.assertRaisesRegex(OSError, "write interrupted"):
                await interview_answers.score_interview_answer(
                    self.redis, "rounds", self.user, round_index=0, question_index=0,
                    answer_text="短", stt_failed=True,
                )
        emit.assert_not_awaited()

    async def test_concurrent_attempts_generate_one_initial_feedback(self):
        self.record["rounds"] = [{"type": "standard", "questions": [{"id": "q1", "type": "general"}]}]
        self.redis.get.return_value = json.dumps(self.record)
        await mongo_store.upsert_by_cache_key(self.key, self.record)

        def attempt(text):
            return revision_service.record_question_attempt(
                self.redis, "rounds", "q1", self.user, round_index=0, question_index=0, answer_text=text,
            )

        with patch.object(revision_service.default_feedback_provider, "build", return_value={"gap_key": "impact"}):
            result = await overlap_document_writes(
                self.collection, lambda: attempt("第二个提交版本。"), lambda: attempt("第一个提交版本。"),
            )
        question = (await mongo_store.find_by_cache_key(self.key))["rounds"][0]["questions"][0]
        self.assertEqual([item["kind"] for item in question["attempts"]], ["initial", "resubmit"])
        self.assertEqual(question["revision"]["initial_answer"], "第一个提交版本。")
        self.assertIsNone(result["feedback"])
        self.assertEqual([call.args[1] for call in self.redis.hincrby.await_args_list],
                         ["attempts_total", "feedback_generated", "attempts_total"])

    async def test_failed_revision_write_does_not_publish_events_or_increment_counters(self):
        self.record["rounds"] = [{"type": "standard", "questions": [{
            "id": "q1", "type": "general", "revision": {"status": "feedback_ready"},
        }]}]
        self.redis.get.return_value = json.dumps(self.record)
        await mongo_store.upsert_by_cache_key(self.key, self.record)

        with (
            patch.object(self.collection, "update_one", side_effect=OSError("write interrupted")),
            patch.object(session_research_delivery, "deliver_research_event", new_callable=AsyncMock) as emit,
        ):
            with self.assertRaisesRegex(OSError, "write interrupted"):
                await revision_service.apply_revision_decision(
                    self.redis, "rounds", "q1", self.user, round_index=0, question_index=0,
                    decision="decline", decline_reason="当前信息不足", feedback_viewed=True,
                )
        emit.assert_not_awaited()
        self.redis.hincrby.assert_not_awaited()

    async def test_revision_events_use_the_persisted_answer_in_original_order(self):
        self.record["rounds"] = [{"type": "standard", "questions": [{
            "id": "q1", "type": "general", "revision": {
                "status": "feedback_ready", "feedback": {"gap_key": "impact"},
            },
        }]}]
        self.redis.get.return_value = json.dumps(self.record)
        await mongo_store.upsert_by_cache_key(self.key, self.record)

        async def check_published(_redis, _owner, item, *, receipt_id, dispatch):
            row = await mongo_store.find_by_cache_key(self.key)
            self.assertEqual(row["rounds"][0]["questions"][0]["revision"]["status"], "revised")
            self.assertTrue(dispatch)
            self.assertTrue(receipt_id.endswith(f":{item['event']}"))
            return {"status": "accepted"}

        with patch.object(session_research_delivery, "deliver_research_event", side_effect=check_published) as emit:
            response = await revision_service.apply_revision_decision(
                self.redis, "rounds", "q1", self.user, round_index=0, question_index=0,
                decision="revise", revised_text="我会根据数据和用户访谈验证改进。", probe_answer="用转化率验证。",
                feedback_viewed=True,
            )
        self.assertEqual(response["revision"]["status"], "revised")
        self.assertEqual([call.args[2]["event"] for call in emit.await_args_list], [
            "revision.decision", "revision.submitted", "answer.revise", "revision.probe_answered",
            "interview.followup.answer", "revision.feedback_shown", "feedback.view",
        ])
        self.assertEqual([call.args[1] for call in self.redis.hincrby.await_args_list], ["revised_total"])
