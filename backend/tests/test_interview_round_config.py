import unittest

from pydantic import ValidationError

from app.models.schemas import InterviewAnswerScoreRequest, InterviewRoundConfig, InterviewSessionCreate
from app.services.interview_rounds import _allocate_slots, normalize_round_configs


class TestInterviewRoundConfig(unittest.TestCase):
    def test_default_plan_matches_the_request_model_and_special_round_counts(self):
        defaults = normalize_round_configs(None)
        self.assertEqual([r["name"] for r in defaults], ["初面 · 综合", "二面 · 专业", "终面 · 综合"])
        for r in defaults:
            self.assertEqual(r, InterviewRoundConfig(name=r["name"]).model_dump(exclude_none=True))
        rounds = normalize_round_configs([{"type": kind, "question_count": 8} for kind in
                                         ("hr", "negotiation", "case", "system_design", "standard")])
        self.assertEqual([r["question_count"] for r in rounds], [8, 0, 1, 1, 8])
        self.assertEqual(_allocate_slots(5, dict.fromkeys(defaults[0]["mix"], 0)),
                         {"general": 2, "resume_specific": 2, "professional": 1})

    def test_api_bounds_match_the_last_allowed_round_and_question(self):
        row = {"name": "末轮", "question_count": 8}
        InterviewSessionCreate(rounds=[row] * 5)
        InterviewAnswerScoreRequest(round_index=4, question_index=7, answer_text="")
        for r, q in ((5, 7), (4, 8)):
            with self.assertRaises(ValidationError):
                InterviewAnswerScoreRequest(round_index=r, question_index=q, answer_text="")
        with self.assertRaises(ValidationError):
            InterviewSessionCreate(rounds=[row] * 6)
        with self.assertRaises(ValidationError):
            InterviewRoundConfig(name="超限", question_count=9)
