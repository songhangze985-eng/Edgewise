import unittest
from unittest.mock import AsyncMock, patch

from app.services import interview_rounds


def question(qid, category="行为题", difficulty="中等", **fields):
    return {"id": qid, "title": qid, "type": "general", "category": category, "difficulty": difficulty, **fields}


class TestInterviewQuestionSelection(unittest.IsolatedAsyncioTestCase):
    async def build(self, catalog, counts, *, kind="behavioral", position="销售"):
        records = {row["id"]: row for row in catalog}
        self.enterContext(patch.object(interview_rounds, "visible_question_catalog", AsyncMock(return_value=records)))
        self.enterContext(patch.object(interview_rounds.random, "shuffle", lambda rows: None))
        configs = interview_rounds.normalize_round_configs([
            {"question_count": n, "mix": {"general": 1, "resume_specific": 0, "professional": 0}} for n in counts
        ])
        rounds, notice = await interview_rounds.build_session_rounds(
            None, "owner", configs, resume_id="resume", difficulty="medium", position=position, interview_type=kind,
        )
        return [[q["id"] for q in r["questions"]] for r in rounds], notice

    async def test_shortage_relaxes_job_then_category_then_difficulty_before_the_last_resort(self):
        catalog = [
            question("不限条件", "专业知识", "难"),
            question("不同难度", difficulty="简单"),
            question("其他类型", "逻辑题"),
            question("其他岗位"),
            question("销售"),
        ]
        rounds, notice = await self.build(catalog, [4, 1])
        self.assertEqual(rounds, [["销售", "其他岗位", "其他类型", "不同难度"], ["不限条件"]])
        self.assertEqual(notice, "当前岗位匹配题目较少，已放宽岗位条件选题。 当前难度下匹配题目较少，已放宽题型条件选题。 已放宽难度条件以凑齐题量。")

    async def test_difficulty_notice_applies_to_each_affected_round(self):
        rounds, notice = await self.build([question("甲", difficulty="简单"), question("乙", difficulty="简单")], [1, 1])
        self.assertEqual(rounds, [["甲"], ["乙"]])
        self.assertEqual(notice, "已放宽难度条件以凑齐题量。 已放宽难度条件以凑齐题量。")

    async def test_general_structured_positions_prefer_non_technical_questions(self):
        catalog = [question("技术", tags=["ReAcT"]), question("协作")]
        rounds, notice = await self.build(catalog, [1], kind="structured", position="通用")
        self.assertEqual(rounds, [["协作"]])
        self.assertIsNone(notice)
