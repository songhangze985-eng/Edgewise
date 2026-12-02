import unittest

from app.services.answer_scoring import apply_standard_answer_score
from app.services.answer_validity import assess_answer


class TestStandardAnswerScore(unittest.TestCase):
    def test_short_answers_and_failed_recognition_replace_all_previous_score_fields(self):
        text = "pass"
        for question_type in ("general", "resume_specific", "professional", None):
            with self.subTest(question_type=question_type):
                question = {"type": question_type, "score": 99, "logic_score": {"total": 99}, "logic_rule_version": "old"}
                validity = assess_answer(text)
                apply_standard_answer_score(question, text, validity, lang="en-US")
                if question_type in ("general", "resume_specific"):
                    self.assertEqual(question["score"], question["logic_score"]["total"])
                    self.assertIn("too short", question["logic_score"]["low_effort_reason"])
                    self.assertEqual(question["logic_rule_version"], question["logic_score"]["logic_rule_version"])
                else:
                    self.assertEqual(question["score"], validity["score"])
                    self.assertIsNone(question["logic_score"])
                    self.assertIsNone(question["logic_rule_version"])

                apply_standard_answer_score(question, text, assess_answer(text, stt_failed=True), lang="en-US")
                for field in ("score", "logic_score", "logic_rule_version"):
                    self.assertIsNone(question[field])
