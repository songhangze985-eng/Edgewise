import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fastapi import HTTPException

from app.api.v1.coding import complete_coding_session
from app.api.v1.interview import HrPressureProbeRequest, create_session_hr_pressure_probe, get_session
from app.core.mongo_client import LocalMongoCollection, mongo_store
from app.core.redis_client import NULL_SENTINEL
from app.services.case_service import handle_case_clarify


class TestPracticeSessionAccess(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.owner = SimpleNamespace(id="owner", is_admin=False)
        self.other = SimpleNamespace(id="other", is_admin=False)
        self.admin = SimpleNamespace(id="admin", is_admin=True)
        self.redis = AsyncMock()
        storage = patch.object(mongo_store, "collection", return_value=LocalMongoCollection("sessions"))
        storage.start()
        self.addCleanup(storage.stop)
        self.redis.get.return_value = json.dumps({
            "id": "practice",
            "user_id": self.owner.id,
            "type": "coding",
            "status": "in_progress",
            "date": "2026-01-01",
            "time": "12:00",
            "created_at": "2026-01-01T12:00:00Z",
            "updated_at": "2026-01-01T12:00:00Z",
        })

    async def test_required_lookup_preserves_missing_and_forbidden_responses(self):
        paths = [
            (lambda user: get_session("practice", user, self.redis), "You do not have access to this session"),
            (lambda user: complete_coding_session("practice", user, self.redis), "Forbidden"),
            (lambda user: handle_case_clarify(self.redis, "practice", user, round_index=0, text=""),
             "You do not have access to this session"),
        ]
        for handler, detail in paths:
            with self.assertRaises(HTTPException) as denied:
                await handler(self.other)
            self.assertEqual((denied.exception.status_code, denied.exception.detail), (403, detail))
        self.redis.get.return_value = NULL_SENTINEL
        for handler, _ in paths:
            with self.assertRaises(HTTPException) as missing:
                await handler(self.owner)
            self.assertEqual((missing.exception.status_code, missing.exception.detail), (404, "Session not found"))

    async def test_owner_and_admin_can_read_and_complete(self):
        for user in (self.owner, self.admin):
            with self.subTest(user=user.id):
                row = await get_session("practice", user, self.redis)
                self.assertEqual(row.user_id, self.owner.id)
                with patch("app.services.session_access.refresh_json_cache", new_callable=AsyncMock) as save:
                    row = await complete_coding_session("practice", user, self.redis)
                self.assertEqual(row.status, "completed")
                self.assertEqual(row.user_id, self.owner.id)
                save.assert_awaited_once()

    async def test_optional_lookup_allows_missing_but_denies_another_users_session(self):
        payload = HrPressureProbeRequest(candidate_answer="")
        with patch("app.api.v1.interview.generate_hr_pressure_followup_probe") as generate:
            with self.assertRaises(HTTPException) as denied:
                await create_session_hr_pressure_probe("practice", payload, self.other, self.redis)
            self.assertEqual((denied.exception.status_code, denied.exception.detail), (403, "Forbidden"))
            generate.assert_not_called()

            self.redis.get.return_value = NULL_SENTINEL
            result = await create_session_hr_pressure_probe("practice", payload, self.owner, self.redis)
            self.assertIs(result, generate.return_value)
            self.assertIsNone(generate.call_args.kwargs["dossier"])
