import unittest

from app.services.followup_engine import effective_max_layers
from app.services.interview_rounds import _difficulty_label
from app.services.question_text_parse import parse_questions_from_text


class TestQuestionDifficulty(unittest.TestCase):
    def test_session_labels_and_import_defaults(self):
        for code, label in (("easy", "简单"), ("medium", "中等"), ("hard", "困难")):
            self.assertEqual(_difficulty_label(code), label)
            self.assertEqual(_difficulty_label(label), label)
            rows = parse_questions_from_text(f"1. 请介绍最近的项目。\n难度：{label}题")
            self.assertEqual(rows[0]["difficulty"], label)
        self.assertEqual(_difficulty_label("自定义难度"), "自定义难度")
        self.assertIsNone(_difficulty_label(None))
        for raw in ("hard", "未知"):
            rows = parse_questions_from_text(f"1. 请介绍最近的项目。\n难度：{raw}")
            self.assertEqual(rows[0]["difficulty"], "中等")

    def test_high_pressure_aliases_keep_their_followup_limit(self):
        for raw, limit in (("HARD", 3), ("困难", 3), ("高压", 3), ("中等", 1), ("未知", 1)):
            self.assertEqual(effective_max_layers(followup_intensity=None, difficulty=raw,
                                                  experiment_max=None, enabled=True), limit)
