import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from app.api.v1.coding import create_coding_session
from app.models.schemas import CodingSessionCreate


class TestCodingSession(unittest.IsolatedAsyncioTestCase):
    async def test_creation_stores_complete_session_before_indexing_and_emitting(self):
        user = SimpleNamespace(id="coder")
        redis = AsyncMock()
        values = {"user:coder": '{"id": "coder"}'}
        order = []

        async def set_redis(key, value, ex=None):
            values[key] = value

        async def persist_document(key, document):
            order.append(("persist", document["rounds"]))

        async def index_session(*args):
            order.append(("index",))

        async def emit_event(_redis, _user, event, _props):
            order.append(("event", event))

        redis.get.side_effect = values.get
        redis.set.side_effect = set_redis
        with (
            patch("app.core.redis_client.mongo_store.upsert_by_cache_key", side_effect=persist_document),
            patch("app.services.coding_session.load_question_catalog", new_callable=AsyncMock, return_value=[]),
            patch("app.services.session_service.index_add_user_session", side_effect=index_session),
            patch("app.services.session_service.emit_server_event", side_effect=emit_event),
        ):
            session = await create_coding_session(CodingSessionCreate(mode="interview"), user, redis)

        self.assertTrue(session.rounds[0]["questions"])
        self.assertEqual(session.code_attempts, [])
        self.assertEqual(session.explain_transcript, "")
        self.assertEqual(session.metadata["coding"]["duration_minutes"], 40)
        self.assertEqual(order, [
            ("persist", session.rounds),
            ("index",),
            ("event", "interview.session.created"),
        ])
