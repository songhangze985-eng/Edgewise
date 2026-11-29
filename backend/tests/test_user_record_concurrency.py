import json
import unittest
from unittest.mock import patch

from document_update_fixture import overlap_document_writes
from test_mongo_cache_ratelimit_memory import FakeRedis

from app.core import document_updates
from app.core.index_store import index_user_registration, lookup_user_id_by_invite_code, release_user_invite_code
from app.core.mongo_client import LocalMongoCollection, mongo_store
from app.core.redis_client import set_json
from app.core.security import hash_password
from app.models.schemas import UserLogin
from app.services import auth_service, referral_service


class TestUserRecordConcurrency(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        collections = {name: LocalMongoCollection(name) for name in mongo_store._collections}
        self.enterContext(patch.object(mongo_store, "_collections", collections))
        self.users = mongo_store.collection("users")
        self.redis = FakeRedis()
        self.key = "user:learner"
        self.user = {
            "id": "learner", "email": "learner@example.test", "name": "Learner", "initials": "LE",
            "tier": "Free", "tier_label": "Free", "credits": 500, "join_date": "2026-01-01",
            "created_at": "2026-01-01T10:00:00+00:00", "updated_at": "2026-01-01T10:00:00+00:00",
            "research_consent": {"accepted": True, "version": "test"},
        }

        async def publish(redis, key):
            record = await mongo_store.find_by_cache_key(key)
            await redis.set(key, json.dumps(record))

        self.enterContext(patch.object(document_updates, "refresh_json_cache", side_effect=publish))

    async def test_login_never_replaces_a_committed_consent_change(self):
        password = "local-test-password"
        self.user.update({"invite_code": "EXISTING", "password_hash": hash_password(password)})
        await set_json(self.redis, self.key, self.user)
        await index_user_registration(self.redis, user_id=self.user["id"], email=self.user["email"])

        def login():
            return auth_service.authenticate_user(
                self.redis, UserLogin(email=self.user["email"], password=password),
            )

        async def withdraw():
            await set_json(self.redis, self.key, {**self.user, "research_consent": {
                "accepted": False, "version": "test",
            }})

        result = await overlap_document_writes(self.users, login, withdraw)
        self.assertFalse(result.user.research_consent.accepted)
        self.assertEqual(result.user.invite_code, self.user["invite_code"])
        saved = await mongo_store.find_by_cache_key(self.key)
        self.assertFalse(saved["research_consent"]["accepted"])
        self.assertNotEqual(saved["updated_at"], self.user["updated_at"])
        self.assertEqual(json.loads(await self.redis.get(self.key)), saved)

    async def test_concurrent_legacy_invite_allocation_publishes_only_the_committed_code(self):
        await set_json(self.redis, self.key, self.user)
        requests = []

        async def ensure():
            requests.append(await referral_service.ensure_user_invite_code(self.redis, dict(self.user)))

        with patch.object(referral_service, "generate_invite_code", side_effect=("SLOWCODE", "FASTCODE")):
            delayed = await overlap_document_writes(self.users, ensure, ensure)
        self.assertIsNone(delayed)
        record = await mongo_store.find_by_cache_key(self.key)
        self.assertEqual(record["invite_code"], "FASTCODE")
        self.assertEqual([entry["invite_code"] for entry in requests], ["FASTCODE", "FASTCODE"])
        self.assertEqual(await lookup_user_id_by_invite_code(self.redis, "FASTCODE"), self.user["id"])
        self.assertIsNone(await lookup_user_id_by_invite_code(self.redis, "SLOWCODE"))

    async def test_invite_code_cannot_be_allocated_to_two_users(self):
        another = {**self.user, "id": "another"}
        await set_json(self.redis, self.key, self.user)
        await set_json(self.redis, "user:another", another)

        async def allocate_for_other():
            self.assertIsNone(await lookup_user_id_by_invite_code(self.redis, "SAMECODE"))
            record = await referral_service.ensure_user_invite_code(self.redis, another)
            self.assertEqual(record["invite_code"], "NEXTCODE")

        with patch.object(referral_service, "generate_invite_code", side_effect=("SAMECODE", "SAMECODE", "NEXTCODE")):
            result = await overlap_document_writes(
                self.users,
                lambda: referral_service.ensure_user_invite_code(self.redis, self.user),
                allocate_for_other,
            )
        self.assertEqual(result["invite_code"], "SAMECODE")
        self.assertEqual(await lookup_user_id_by_invite_code(self.redis, "SAMECODE"), self.user["id"])
        self.assertEqual(await lookup_user_id_by_invite_code(self.redis, "NEXTCODE"), another["id"])
        await release_user_invite_code("SAMECODE")
        index = await mongo_store.find_by_cache_key("user:invite_code:SAMECODE")
        self.assertEqual(index["user_id"], self.user["id"])

    async def test_committed_invite_is_resolvable_after_index_publication_fails(self):
        await set_json(self.redis, self.key, self.user)

        with (
            patch.object(referral_service, "generate_invite_code", return_value="SAVEDCODE"),
            patch.object(referral_service, "publish_user_invite_code", side_effect=OSError("index interrupted")),
        ):
            with self.assertRaisesRegex(OSError, "index interrupted"):
                await referral_service.ensure_user_invite_code(self.redis, self.user)

        self.assertEqual(await lookup_user_id_by_invite_code(self.redis, "SAVEDCODE"), self.user["id"])
        with patch.object(referral_service, "generate_invite_code", return_value="UNUSEDCODE"):
            recovered = await referral_service.ensure_user_invite_code(self.redis, self.user)
        self.assertEqual(recovered["invite_code"], "SAVEDCODE")
        self.assertIsNone(await lookup_user_id_by_invite_code(self.redis, "UNUSEDCODE"))
