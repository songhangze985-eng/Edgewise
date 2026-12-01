import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fastapi import HTTPException

from app.api.v1 import questions
from app.services import resume_questions
from app.services.question_record import build_question_record


class TestQuestionVisibility(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.owner = SimpleNamespace(id="owner")
        self.other = SimpleNamespace(id="other")

        def record(qid, **fields):
            return build_question_record({
                "id": qid, "category": "通用题", "difficulty": "中等", "title": qid, **fields,
            })

        self.private = record("private", type="resume_specific", user_id="owner")
        self.public = record("public", related=[
            {"id": "private", "title": "saved private title"},
            {"id": "removed", "title": "unverified title"},
            {"id": "general", "title": "obsolete title"},
        ])
        self.general = record("general")
        self.enterContext(patch.object(resume_questions, "active_resume_questions", AsyncMock(return_value=None)))
        rows = [self.private, self.public, self.general]
        self.enterContext(patch.object(resume_questions, "load_question_catalog", AsyncMock(return_value=rows)))
        self.enterContext(patch.object(resume_questions, "get_json", AsyncMock(
            side_effect=lambda redis, key: next((row for row in rows if key == "question:" + row["id"]), None),
        )))

    async def test_detail_requires_the_owner_only_for_resume_specific_questions(self):
        for viewer in (None, self.other):
            with self.subTest(viewer=viewer), self.assertRaises(HTTPException) as error:
                await questions.get_question("private", None, viewer)
            self.assertEqual((error.exception.status_code, error.exception.detail), (404, "Question not found"))
        self.assertEqual((await questions.get_question("private", None, self.owner)).id, "private")
        self.assertEqual((await questions.get_question("public", None, None)).id, "public")

    async def test_saved_links_resolve_visible_titles_in_both_list_and_detail(self):
        for viewer, scope, expected in (
            (self.other, "mine", ["general"]), (self.owner, None, ["general"]),
            (self.owner, "mine", ["private", "general"]),
        ):
            listing = await questions.list_questions(None, None, None, scope, None, viewer)
            public = next(q for q in listing if q.id == "public")
            self.assertEqual([item.title for item in public.related], expected)
        detail = await questions.get_question("public", None, None)
        self.assertEqual([item.title for item in detail.related], ["general"])
        self.assertEqual(len(self.public["related"]), 3)

    async def test_generated_related_questions_match_the_source_audience(self):
        record = build_question_record(self.general, [self.private, self.public])
        self.assertEqual([item["id"] for item in record["related"]], ["public"])
        detail = await questions.get_question("general", None, self.other)
        self.assertEqual([item.id for item in detail.related], ["public"])
