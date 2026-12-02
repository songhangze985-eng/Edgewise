import json
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from fastapi import HTTPException

from test_mongo_cache_ratelimit_memory import FakeRedis

from app.api.v1.interview import PostDeepDiveProbesRequest, create_session_post_deep_dive_probes, get_session
from app.core.mongo_client import LocalMongoCollection, mongo_store
from app.core.redis_client import set_json
from app.models.schemas import InterviewSessionComplete
from app.services.dashboard_service import get_recent_sessions
from app.services.interview_completion import complete_interview_session
from app.services.session_service import patch_interview_session_metadata
from app.services.followup_service import _resume_snippet
from app.services.job_service import match_job_to_resume


class TestResumeAccess(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.enterContext(patch.object(mongo_store, "_collections", {
            name: LocalMongoCollection(name) for name in mongo_store._collections
        }))
        self.redis = FakeRedis()
        await set_json(self.redis, "resume:sample", {
            "id": "sample", "user_id": "owner", "preview_text": "归属校验样例",
            "parsed_data": {"skills": ["SQL"]},
        })

    async def save_session(self, owner, metadata):
        await set_json(self.redis, f"session:{owner}", {
            "id": owner, "user_id": owner, "type": "interview", "status": "in_progress",
            "date": "2026-01-01", "time": "12:00", "created_at": "2026-01-01T12:00:00Z",
            "updated_at": "2026-01-01T12:00:00Z", "metadata": metadata,
        })

    async def test_followup_uses_only_resumes_owned_by_the_session_account(self):
        self.assertEqual(await _resume_snippet(self.redis, {"user_id": "owner", "metadata": {"resume_id": "sample"}}),
                         "归属校验样例")
        self.assertIsNone(await _resume_snippet(self.redis, {"user_id": "other", "metadata": {"resume_id": "sample"}}))

    async def test_required_matching_preserves_missing_and_forbidden_responses(self):
        job = {"id": "job", "user_id": "other", "keywords": ["SQL"]}
        for resume_id, expected in (("gone", (404, "Resume not found")), ("sample", (403, "Access denied"))):
            with self.subTest(resume_id=resume_id), self.assertRaises(HTTPException) as error:
                await match_job_to_resume(self.redis, "other", job, resume_id)
            self.assertEqual((error.exception.status_code, error.exception.detail), expected)

    async def test_diagnostic_uses_session_owner_and_discards_unverified_legacy_handoff(self):
        for owner in ("owner", "other"):
            await self.save_session(owner, {
                "resume_id": "sample", "context_handoff": {
                    "resume_json": {"saved_marker": True}, "lgd_report_json": {"topic": "LGD"},
                },
            })
        admin = SimpleNamespace(id="admin", is_admin=True)
        self.assertEqual((await get_session("owner", admin, self.redis)).metadata["context_handoff"]["resume_json"],
                         {"saved_marker": True})
        self.assertEqual((await get_session("other", admin, self.redis)).metadata["context_handoff"],
                         {"lgd_report_json": {"topic": "LGD"}})

        await self.redis.zadd("user:other:sessions", {"owner": 2, "other": 1})
        recent = await get_recent_sessions(self.redis, "other")
        self.assertEqual([session.id for session in recent], ["other"])
        self.assertIsNone(recent[0].metadata["resume_id"])
        self.assertEqual(recent[0].metadata["context_handoff"], {"lgd_report_json": {"topic": "LGD"}})

        async def publish(redis, key):
            await redis.set(key, json.dumps(await mongo_store.find_by_cache_key(key)))

        with patch("app.core.document_updates.refresh_json_cache", side_effect=publish):
            own = await create_session_post_deep_dive_probes("owner", PostDeepDiveProbesRequest(), admin, self.redis)
            other = await create_session_post_deep_dive_probes("other", PostDeepDiveProbesRequest(), admin, self.redis)
        self.assertEqual(own["resume_json"], {"saved_marker": True})
        self.assertNotIn("saved_marker", other["resume_json"])

    async def test_attachment_changes_clear_saved_probes_before_storage_and_event_delivery(self):
        admin = SimpleNamespace(id="admin", is_admin=True)
        previous = {"context_handoff": {
            "resume_json": {"resume_id": "sample"}, "lgd_report_json": {"topic": "LGD"},
        }, "handoff_probes_triggered": True}
        await self.save_session("owner", previous)
        await self.save_session("other", previous)
        with patch("app.core.document_updates.refresh_json_cache"), \
             patch("app.services.interview_completion.record_session_completion"), \
             patch("app.services.interview_completion.emit_server_event") as emit:
            await patch_interview_session_metadata(self.redis, "owner", admin, {"resume_id": None})
            await complete_interview_session(
                self.redis, "other", admin, InterviewSessionComplete(metadata={"resume_id": "sample"}),
            )
        for owner in ("owner", "other"):
            stored = await mongo_store.find_by_cache_key(f"session:{owner}")
            self.assertIsNone(stored["metadata"]["resume_id"])
            self.assertNotIn("handoff_probes_triggered", stored["metadata"])
            self.assertEqual(stored["metadata"]["context_handoff"], {"lgd_report_json": {"topic": "LGD"}})
        completion = next(call.args[3] for call in emit.await_args_list if call.args[2] == "interview.complete")
        self.assertEqual(completion["metadata"], stored["metadata"])
