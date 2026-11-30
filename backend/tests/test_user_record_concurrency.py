import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from document_update_fixture import overlap_document_writes
from fastapi import HTTPException
from test_mongo_cache_ratelimit_memory import FakeRedis

from app.core import document_updates
from app.core.index_store import index_user_registration, lookup_user_id_by_invite_code, release_user_invite_code
from app.core.mongo_client import LocalMongoCollection, mongo_store
from app.core.redis_client import set_json
from app.core.security import hash_password
from app.models.schemas import ResearchConsentUpdate, UserLogin
from app.services import auth_service, org_service, referral_service, research_service, seed_service
from app.services.org_consent import update_org_consent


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

    async def withdraw(self):
        await research_service.set_research_consent(
            self.redis, SimpleNamespace(id=self.user["id"]), ResearchConsentUpdate(accepted=False),
        )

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

    async def test_concurrent_initial_assignments_share_one_saved_group_and_event(self):
        await set_json(self.redis, self.key, self.user)
        assignments = []

        async def assign():
            assignments.append(await research_service.assign_experiment_arm(self.redis, self.user["id"]))

        with (
            patch.object(research_service, "_pick_balanced_arm", AsyncMock(return_value=("11", "random_balanced"))),
            patch.object(research_service, "emit_server_event", new_callable=AsyncMock) as emit,
        ):
            self.assertIsNone(await overlap_document_writes(self.users, assign, assign))
        record = await mongo_store.find_by_cache_key(self.key)
        self.assertEqual(assignments, [record["experiment_assignment"]] * 2)
        emit.assert_awaited_once_with(
            self.redis, self.user["id"], "research.arm.assigned",
            {"arm": "11", "factors": {"continuity": 1, "participation": 1}},
        )
        self.assertEqual(record["referral_incentive"], record["referral_incentive_assignment"]["type"])
        self.assertEqual(json.loads(await self.redis.get(self.key)), record)

    async def test_research_date_acceleration_preserves_concurrent_withdrawal(self):
        await set_json(self.redis, self.key, self.user)

        def accelerate():
            return research_service.accelerate_research_dates(self.redis, self.user["id"])

        async def withdraw():
            await set_json(self.redis, self.key, {**self.user, "research_consent": {
                "accepted": False, "version": "test",
            }})

        accelerated = await overlap_document_writes(self.users, accelerate, withdraw)
        self.assertFalse(accelerated["research_consent"]["accepted"])
        self.assertEqual(accelerated["posttest_due_at"], accelerated["followup_task_due_at"])
        self.assertEqual(await mongo_store.find_by_cache_key(self.key), accelerated)

    async def test_referral_retry_restores_the_original_binding_evidence(self):
        await set_json(self.redis, self.key, self.user)
        await set_json(self.redis, "user:inviter", {"id": "inviter", "invite_code": "INVITE"})
        with patch.object(referral_service, "set_json", side_effect=OSError("binding evidence unavailable")) as save:
            with self.assertRaisesRegex(OSError, "binding evidence unavailable"):
                await referral_service.bind_referral(self.redis, self.user["id"], "INVITE")
        self.assertEqual((await mongo_store.find_by_cache_key(self.key))["referred_by"], "inviter")
        evidence_key = f"research:invite_event:inviter:{self.user['id']}"
        self.assertIsNone(await mongo_store.find_by_cache_key(evidence_key))
        await set_json(self.redis, "user:inviter", {"id": "inviter", "invite_code": "CHANGED"})

        bound = await referral_service.bind_referral(self.redis, self.user["id"], "INVALID")

        self.assertEqual(bound["referred_by"], "inviter")
        self.assertEqual(await mongo_store.find_by_cache_key(evidence_key), save.await_args.args[2])
        self.assertEqual(await self.redis.xrange("research:event:inviter"), [])

    async def test_competing_referral_claims_publish_only_the_committed_binding(self):
        await set_json(self.redis, self.key, self.user)
        for code in ("EARLY", "LATE"):
            await set_json(self.redis, f"user:{code.lower()}", {
                "id": code.lower(), "invite_code": code, "research_consent": {"accepted": True},
            })

        def claim(code):
            return referral_service.bind_referral(self.redis, self.user["id"], code)

        delayed = await overlap_document_writes(self.users, lambda: claim("EARLY"), lambda: claim("LATE"))
        record = await mongo_store.find_by_cache_key(self.key)
        self.assertEqual(record["referred_by"], "late")
        repeated = await claim("INVALID")
        self.assertEqual(delayed, record)
        self.assertEqual(repeated, record)
        invite_event = await mongo_store.find_by_cache_key(f"research:invite_event:late:{self.user['id']}")
        self.assertEqual(invite_event["invite_code"], "LATE")
        self.assertIsNone(await mongo_store.find_by_cache_key(f"research:invite_event:early:{self.user['id']}"))
        self.assertEqual([row["event"] for _, row in await self.redis.xrange("research:event:late")], ["referral.bound"])
        self.assertEqual(await self.redis.xrange("research:event:early"), [])

    async def test_org_membership_writes_preserve_concurrent_research_withdrawal(self):
        org = await org_service.create_org(
            self.redis, name="Sample org", pilot_period="", service_description="",
        )
        user = SimpleNamespace(id=self.user["id"])

        async def join():
            await org_service.join_org(
                self.redis, user, org["invite_code"], cohort="cohort", org_consent_accepted=True,
                share_with_mentor=False, share_scope="session",
            )

        async def add_mentor():
            await org_service.add_org_mentor(self.redis, org["id"], user.id)

        for role, write in (("member", join), ("mentor", add_mentor)):
            with self.subTest(role=role):
                await set_json(self.redis, self.key, self.user)
                self.assertIsNone(await overlap_document_writes(self.users, write, self.withdraw, document_id=self.key))
                saved = await mongo_store.find_by_cache_key(self.key)
                self.assertFalse(saved["research_consent"]["accepted"])
                self.assertEqual(saved["org_role"], role)
                self.assertEqual(saved["org_id"], org["id"])
                self.assertEqual(json.loads(await self.redis.get(self.key)), saved)

    async def test_org_cohort_update_preserves_concurrent_sharing_revocation(self):
        user = SimpleNamespace(id=self.user["id"])
        key = f"{self.key}:org_consent"
        await set_json(self.redis, key, {
            "org_id": "org", "cohort": "original", "share_with_mentor": True, "share_scope": "session",
        })

        def rename_cohort():
            return update_org_consent(self.redis, user.id, cohort="new cohort")

        def revoke_sharing():
            return update_org_consent(self.redis, user.id, share_with_mentor=False)

        saved = await overlap_document_writes(self.users, rename_cohort, revoke_sharing, document_id=key)

        self.assertFalse(saved["share_with_mentor"])
        self.assertEqual(saved["cohort"], "new cohort")
        self.assertEqual(await mongo_store.find_by_cache_key(key), saved)
        self.assertEqual(json.loads(await self.redis.get(key)), saved)

    async def test_mentor_sharing_uses_the_committed_revocation_when_cache_publication_fails(self):
        user = SimpleNamespace(id=self.user["id"])
        mentor = SimpleNamespace(id="mentor", org_id="org")
        key = f"{self.key}:org_consent"
        await set_json(self.redis, self.key, self.user)
        await set_json(self.redis, key, {"org_id": "org", "share_with_mentor": True, "share_scope": "session"})
        await set_json(self.redis, "session:shared", {"id": "shared", "user_id": user.id, "status": "completed"})
        await self.redis.sadd("org:org:members", user.id)
        await self.redis.sadd("org:org:mentors", mentor.id)
        await self.redis.sadd(f"{self.key}:org_mentor_sessions", "shared")
        self.assertEqual([row["session_id"] for row in await org_service.list_mentor_shared_sessions(self.redis, mentor)],
                         ["shared"])

        with patch.object(document_updates, "refresh_json_cache", side_effect=OSError("cache unavailable")):
            with self.assertRaisesRegex(OSError, "cache unavailable"):
                await update_org_consent(self.redis, user.id, share_with_mentor=False)

        self.assertFalse((await mongo_store.find_by_cache_key(key))["share_with_mentor"])
        self.assertTrue(json.loads(await self.redis.get(key))["share_with_mentor"])
        self.assertEqual(await org_service.list_mentor_shared_sessions(self.redis, mentor), [])
        with self.assertRaises(HTTPException) as rejected:
            await org_service.share_session_with_mentor(self.redis, user, "shared")
        self.assertEqual(rejected.exception.status_code, 400)

    async def test_org_join_claims_membership_once(self):
        await set_json(self.redis, self.key, self.user)
        org = await org_service.create_org(
            self.redis, name="Sample org", pilot_period="", service_description="",
        )
        user = SimpleNamespace(id=self.user["id"])
        member_key = f"org:{org['id']}:members"
        sadd = self.redis.sadd
        started = False

        async def join():
            return await org_service.join_org(
                self.redis, user, org["invite_code"], cohort="cohort", org_consent_accepted=True,
                share_with_mentor=False, share_scope="session",
            )

        async def interleave_join(key, *members):
            nonlocal started
            if key == member_key and not started:
                started = True
                await join()
            return await sadd(key, *members)

        with (
            patch.object(self.redis, "sadd", side_effect=interleave_join),
            patch.object(org_service, "emit_server_event", new_callable=AsyncMock) as emit,
        ):
            with self.assertRaises(HTTPException) as duplicate:
                await join()
        self.assertEqual(duplicate.exception.detail, "您已加入该机构")
        emit.assert_awaited_once()

    async def test_demo_consent_backfill_preserves_concurrent_withdrawal(self):
        legacy = {key: value for key, value in self.user.items() if key != "research_consent"}
        legacy.update({"email": seed_service.DEMO_EMAIL, "invite_code": "DEMOCODE"})
        await set_json(self.redis, self.key, legacy)
        await index_user_registration(self.redis, user_id=legacy["id"], email=legacy["email"])

        with patch.object(seed_service, "assign_experiment_arm", new_callable=AsyncMock) as assign:
            seeded = await overlap_document_writes(
                self.users, lambda: seed_service.seed_demo_user_if_needed(self.redis), self.withdraw,
            )
        self.assertFalse(seeded["research_consent"]["accepted"])
        self.assertEqual(seeded, await mongo_store.find_by_cache_key(self.key))
        assign.assert_not_awaited()
