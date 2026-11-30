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
from app.research import events
from app.services import auth_service, org_directory, org_memberships, org_service, org_workshops, referral_service, research_service, seed_service
from app.services.org_aggregate import build_org_aggregate
from app.services.org_memberships import update_org_consent
from app.services.org_mentor_shares import share_session_with_mentor
from app.services.research_survey_service import run_daily_derive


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
        self.enterContext(patch.object(org_memberships, "refresh_json_cache", side_effect=publish))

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
        org = await org_directory.create_org(
            self.redis, name="Sample org", pilot_period="", service_description="",
        )
        user = SimpleNamespace(id=self.user["id"])

        async def join():
            await org_service.join_org(
                self.redis, user, org["invite_code"], cohort="cohort", org_consent_accepted=True,
                share_with_mentor=False, share_scope="session",
            )

        async def add_mentor():
            await org_memberships.add_org_mentor(self.redis, org["id"], user.id)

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

    async def test_org_mentor_failed_account_write_grants_no_role(self):
        await set_json(self.redis, self.key, self.user)
        org = await org_directory.create_org(self.redis, name="Sample org", pilot_period="", service_description="")
        user_id = self.user["id"]
        with patch.object(self.users, "update_one", side_effect=OSError("profile unavailable")):
            with self.assertRaisesRegex(OSError, "profile unavailable"):
                await org_memberships.add_org_mentor(self.redis, org["id"], user_id)

        self.assertIsNone(await org_memberships.user_org_role(self.redis, user_id, org["id"]))
        self.assertIsNone(await org_service.get_membership(self.redis, user_id))

        await org_memberships.add_org_mentor(self.redis, org["id"], user_id)
        await self.redis.delete(f"org:{org['id']}:mentors")
        self.assertEqual(await org_memberships.user_org_role(self.redis, user_id, org["id"]), "mentor")
        self.assertEqual(await org_service.list_mentor_shared_sessions(self.redis, SimpleNamespace(id=user_id)), [])

    async def test_org_mentor_grants_survive_concurrent_assignments_and_cache_loss(self):
        await set_json(self.redis, self.key, self.user)
        first = await org_directory.create_org(self.redis, name="First", pilot_period="", service_description="")
        second = await org_directory.create_org(self.redis, name="Second", pilot_period="", service_description="")
        user_id = self.user["id"]

        def assign(org):
            return org_memberships.add_org_mentor(self.redis, org["id"], user_id)

        self.assertIsNone(await overlap_document_writes(
            self.users, lambda: assign(first), lambda: assign(second), document_id=self.key,
        ))
        await self.redis.delete(self.key, f"org:{first['id']}:mentors", f"org:{second['id']}:mentors")

        self.assertEqual(await org_memberships.user_org_role(self.redis, user_id, first["id"]), "mentor")
        self.assertEqual(await org_memberships.user_org_role(self.redis, user_id, second["id"]), "mentor")
        self.assertEqual((await org_service.get_membership(self.redis, user_id))["org_id"], first["id"])

    async def test_org_mentor_uses_durable_affiliation_when_cache_publication_fails(self):
        await set_json(self.redis, self.key, self.user)
        org = await org_directory.create_org(self.redis, name="Sample org", pilot_period="", service_description="")
        user_id = self.user["id"]

        with patch.object(document_updates, "refresh_json_cache", side_effect=OSError("cache unavailable")):
            with self.assertRaisesRegex(OSError, "cache unavailable"):
                await org_memberships.add_org_mentor(self.redis, org["id"], user_id)

        self.assertNotIn("org_id", json.loads(await self.redis.get(self.key)))
        self.assertEqual(await org_service.list_mentor_shared_sessions(self.redis, SimpleNamespace(id=user_id)), [])

    async def test_org_mentor_request_without_a_registered_account_leaves_no_grant(self):
        org = await org_directory.create_org(self.redis, name="Sample org", pilot_period="", service_description="")
        user_id = "unregistered"

        self.assertIsNone(await org_memberships.add_org_mentor(self.redis, org["id"], user_id))
        self.assertIsNone(await org_memberships.user_org_role(self.redis, user_id, org["id"]))
        self.assertIsNone(await mongo_store.find_by_cache_key(f"user:{user_id}"))

    async def test_org_join_preserves_a_legacy_mentor_role_without_the_redis_roster(self):
        prior = await org_directory.create_org(self.redis, name="Prior", pilot_period="", service_description="")
        current = await org_directory.create_org(self.redis, name="Current", pilot_period="", service_description="")
        user_id = self.user["id"]
        await set_json(self.redis, self.key, {**self.user, "org_id": prior["id"], "org_role": "mentor"})

        self.assertEqual(await org_memberships.user_org_role(self.redis, user_id, prior["id"]), "mentor")
        await org_service.join_org(
            self.redis, SimpleNamespace(id=user_id), current["invite_code"], cohort="", org_consent_accepted=True,
            share_with_mentor=False, share_scope="session",
        )
        self.assertEqual(await org_memberships.user_org_role(self.redis, user_id, prior["id"]), "mentor")
        self.assertEqual((await org_service.get_membership(self.redis, user_id))["org_id"], current["id"])

    async def test_mentor_sharing_uses_the_committed_revocation_when_cache_publication_fails(self):
        user = SimpleNamespace(id=self.user["id"])
        mentor = SimpleNamespace(id="mentor", org_id="org")
        key = f"{self.key}:org_consent"
        await set_json(self.redis, self.key, self.user)
        await set_json(self.redis, key, {"org_id": "org", "share_with_mentor": True, "share_scope": "session"})
        await set_json(self.redis, "session:shared", {"id": "shared", "user_id": user.id, "status": "completed"})
        await self.redis.sadd("org:org:members", user.id)
        await self.redis.sadd("org:org:mentors", mentor.id)
        await share_session_with_mentor(self.redis, user.id, "shared")
        self.assertEqual([row["session_id"] for row in await org_service.list_mentor_shared_sessions(self.redis, mentor)],
                         ["shared"])

        with patch.object(document_updates, "refresh_json_cache", side_effect=OSError("cache unavailable")):
            with self.assertRaisesRegex(OSError, "cache unavailable"):
                await update_org_consent(self.redis, user.id, share_with_mentor=False)

        self.assertFalse((await mongo_store.find_by_cache_key(key))["share_with_mentor"])
        self.assertTrue(json.loads(await self.redis.get(key))["share_with_mentor"])
        self.assertEqual(await org_service.list_mentor_shared_sessions(self.redis, mentor), [])
        with self.assertRaises(HTTPException) as rejected:
            await share_session_with_mentor(self.redis, user.id, "shared")
        self.assertEqual(rejected.exception.status_code, 400)

    async def test_org_member_consent_is_visible_only_to_the_named_institution(self):
        prior = await org_directory.create_org(self.redis, name="Prior", pilot_period="", service_description="")
        current = await org_directory.create_org(self.redis, name="Current", pilot_period="", service_description="")
        user_id = self.user["id"]
        await set_json(self.redis, f"{self.key}:org_consent", {
            "org_id": current["id"], "cohort": "Current cohort", "share_with_mentor": True, "share_scope": "session",
        })
        await set_json(self.redis, "session:shared", {"id": "shared", "user_id": user_id, "status": "completed"})
        await share_session_with_mentor(self.redis, user_id, "shared")
        for org in (prior, current):
            await self.redis.sadd(f"org:{org['id']}:members", user_id)
            await self.redis.sadd(f"org:{org['id']}:mentors", org["name"])

        current_mentor = SimpleNamespace(id=current["name"], org_id=current["id"])
        prior_mentor = SimpleNamespace(id=prior["name"], org_id=prior["id"])
        with self.subTest(surface="mentor"):
            self.assertEqual(
                [row["session_id"] for row in await org_service.list_mentor_shared_sessions(self.redis, current_mentor)],
                ["shared"],
            )
            self.assertEqual(await org_service.list_mentor_shared_sessions(self.redis, prior_mentor), [])
        with self.subTest(surface="aggregate"):
            current_aggregate = await build_org_aggregate(self.redis, current["id"])
            prior_aggregate = await build_org_aggregate(self.redis, prior["id"])
            self.assertEqual([row["label"] for row in current_aggregate["groups"]], ["Current cohort"])
            self.assertEqual([row["label"] for row in prior_aggregate["groups"]], ["未分班"])
            self.assertEqual(prior_aggregate["totals"]["member_count"], 1)

    async def test_org_retry_repairs_an_interrupted_join_instead_of_reporting_duplicate(self):
        await set_json(self.redis, self.key, self.user)
        org = await org_directory.create_org(self.redis, name="Sample org", pilot_period="", service_description="")
        user = SimpleNamespace(id=self.user["id"])

        async def join(cohort="original"):
            return await org_service.join_org(
                self.redis, user, org["invite_code"], cohort=cohort, org_consent_accepted=True,
                share_with_mentor=False, share_scope="session",
            )

        with patch.object(org_memberships, "update_document", side_effect=OSError("consent unavailable")):
            with self.assertRaisesRegex(OSError, "consent unavailable"):
                await join()

        self.assertIsNone(await org_memberships.user_org_role(self.redis, user.id, org["id"]))
        self.assertIsNone(await org_service.get_membership(self.redis, user.id))
        resumed = await join("different retry data")
        self.assertEqual(resumed["consent"]["cohort"], "original")
        self.assertEqual((await mongo_store.find_by_cache_key(self.key))["org_id"], org["id"])
        self.assertEqual(await org_memberships.user_org_role(self.redis, user.id, org["id"]), "member")
        self.assertEqual(await self.redis.smembers(f"org:{org['id']}:members"), set())

    async def test_daily_derive_completes_a_join_interrupted_after_consent(self):
        await set_json(self.redis, self.key, self.user)
        org = await org_directory.create_org(self.redis, name="Sample org", pilot_period="", service_description="")
        workshop = await org_workshops.add_workshop(self.redis, org["id"], title="Review", description="", mode="revision")
        user = SimpleNamespace(id=self.user["id"])
        update = self.users.update_one

        async def interrupt_profile(query, *args, **kwargs):
            if query.get("_id") == self.key:
                raise OSError("profile unavailable")
            return await update(query, *args, **kwargs)

        with patch.object(self.users, "update_one", side_effect=interrupt_profile):
            with self.assertRaisesRegex(OSError, "profile unavailable"):
                await org_service.join_org(
                    self.redis, user, org["invite_code"], cohort="original", org_consent_accepted=True,
                    share_with_mentor=True, share_scope="all",
                )

        self.assertTrue((await mongo_store.find_by_cache_key(f"{self.key}:org_consent"))["share_with_mentor"])
        self.assertIsNone(await org_service.get_membership(self.redis, user.id))
        with self.assertRaises(HTTPException) as denied:
            await org_workshops.complete_workshop(self.redis, user.id, workshop["id"])
        self.assertEqual(denied.exception.status_code, 403)
        with self.assertRaises(HTTPException) as denied:
            await update_org_consent(self.redis, user.id, share_with_mentor=False)
        self.assertEqual(denied.exception.status_code, 400)
        self.assertEqual((await build_org_aggregate(self.redis, org["id"]))["totals"]["member_count"], 0)

        await run_daily_derive(self.redis, user.id)
        self.assertEqual((await org_service.get_membership(self.redis, user.id))["role"], "member")
        self.assertEqual((await org_service.list_orgs_admin(self.redis))[0]["member_count"], 1)
        self.assertEqual((await build_org_aggregate(self.redis, org["id"]))["totals"]["member_count"], 1)
        self.assertTrue((await org_workshops.complete_workshop(self.redis, user.id, workshop["id"]))["completed"])

    async def test_daily_derive_recovers_join_event_without_reapplying_initial_consent(self):
        await set_json(self.redis, self.key, {**self.user, "research_consent": {"accepted": False}})
        org = await org_directory.create_org(self.redis, name="Sample org", pilot_period="", service_description="")
        user = SimpleNamespace(id=self.user["id"])
        with patch.object(events, "persist_stream_event", side_effect=OSError("event storage unavailable")):
            joined = await org_service.join_org(
                self.redis, user, org["invite_code"], cohort="original", org_consent_accepted=True,
                share_with_mentor=True, share_scope="all",
            )

        await update_org_consent(self.redis, user.id, share_with_mentor=False, cohort="updated")
        await org_memberships.add_org_mentor(self.redis, org["id"], user.id)
        await run_daily_derive(self.redis, user.id)
        await run_daily_derive(self.redis, user.id)
        stored = await mongo_store.collection("research_events").find_many({"event": events.ORG_JOINED_EVENT})
        self.assertEqual([event["props"]["cohort"] for event in stored], ["original"])
        self.assertEqual(stored[0]["ts"], joined["consent"]["accepted_at"])
        stream = await self.redis.xrange(f"research:event:{user.id}")
        self.assertEqual([event_id for event_id, _ in stream], [stored[0]["stream_entry_id"]])
        current = await org_service.get_membership(self.redis, user.id)
        self.assertEqual(current["role"], "mentor")
        self.assertEqual(current["consent"]["cohort"], "updated")
        self.assertFalse(current["consent"]["share_with_mentor"])

    async def test_org_join_replay_preserves_the_newer_current_org(self):
        await set_json(self.redis, self.key, self.user)
        first = await org_directory.create_org(self.redis, name="First", pilot_period="", service_description="")
        second = await org_directory.create_org(self.redis, name="Second", pilot_period="", service_description="")
        user = SimpleNamespace(id=self.user["id"])

        async def join(org):
            return await org_service.join_org(
                self.redis, user, org["invite_code"], cohort=org["name"], org_consent_accepted=True,
                share_with_mentor=True, share_scope="all",
            )

        with patch.object(org_memberships, "update_document", side_effect=OSError("consent unavailable")):
            with self.assertRaises(OSError):
                await join(first)
        await join(second)
        await update_org_consent(self.redis, user.id, share_with_mentor=False)
        await run_daily_derive(self.redis, user.id)

        current = await org_service.get_membership(self.redis, user.id)
        self.assertEqual(current["org_id"], second["id"])
        self.assertEqual(current["consent"]["cohort"], "Second")
        self.assertFalse(current["consent"]["share_with_mentor"])
        self.assertEqual(await org_memberships.user_org_role(self.redis, user.id, first["id"]), "member")

    async def test_org_join_replay_records_only_the_original_research_cycle(self):
        original_cycle = "2026-01-01T10:00:00+00:00"
        await set_json(self.redis, self.key, {
            **self.user, "research_consent": {"accepted": True, "accepted_at": original_cycle},
        })
        org = await org_directory.create_org(self.redis, name="Sample org", pilot_period="", service_description="")
        user = SimpleNamespace(id=self.user["id"])
        with patch.object(org_memberships, "deliver_research_event", return_value={"status": "retry"}):
            await org_service.join_org(
                self.redis, user, org["invite_code"], cohort="cohort", org_consent_accepted=True,
                share_with_mentor=False, share_scope="session",
            )
        await self.withdraw()

        await run_daily_derive(self.redis, user.id)
        stored = await mongo_store.collection("research_events").find_many({"event": events.ORG_JOINED_EVENT})
        self.assertEqual([event["consent_cycle"] for event in stored], [original_cycle])
        self.assertNotIn("_consent_accepted_at", stored[0]["props"])

    async def test_org_legacy_membership_is_read_without_a_second_join_event(self):
        await set_json(self.redis, self.key, self.user)
        org = await org_directory.create_org(self.redis, name="Sample org", pilot_period="", service_description="")
        user = SimpleNamespace(id=self.user["id"])
        await self.redis.sadd(f"org:{org['id']}:members", user.id)

        self.assertEqual(await org_memberships.user_org_role(self.redis, user.id, org["id"]), "member")
        self.assertEqual((await org_service.list_orgs_admin(self.redis))[0]["member_count"], 1)
        with self.assertRaises(HTTPException) as duplicate:
            await org_service.join_org(
                self.redis, user, org["invite_code"], cohort="cohort", org_consent_accepted=True,
                share_with_mentor=False, share_scope="session",
            )
        self.assertEqual(duplicate.exception.detail, "您已加入该机构")
        self.assertEqual(await self.redis.xrange(f"research:event:{user.id}"), [])

    async def test_org_join_replay_preserves_a_later_mentor_assignment(self):
        await set_json(self.redis, self.key, self.user)
        org = await org_directory.create_org(self.redis, name="Sample org", pilot_period="", service_description="")
        user = SimpleNamespace(id=self.user["id"])

        with patch.object(org_memberships, "update_document", side_effect=OSError("consent unavailable")):
            with self.assertRaisesRegex(OSError, "consent unavailable"):
                await org_service.join_org(
                    self.redis, user, org["invite_code"], cohort="cohort", org_consent_accepted=True,
                    share_with_mentor=False, share_scope="session",
                )
        await org_memberships.add_org_mentor(self.redis, org["id"], user.id)
        await run_daily_derive(self.redis, user.id)

        self.assertTrue(await org_memberships.is_org_member(self.redis, org["id"], user.id))
        current = await org_service.get_membership(self.redis, user.id)
        self.assertEqual(current["role"], "mentor")
        self.assertEqual(current["consent"]["cohort"], "cohort")

    async def test_org_join_claims_membership_once(self):
        await set_json(self.redis, self.key, self.user)
        org = await org_directory.create_org(
            self.redis, name="Sample org", pilot_period="", service_description="",
        )
        user = SimpleNamespace(id=self.user["id"])
        async def join():
            return await org_service.join_org(
                self.redis, user, org["invite_code"], cohort="cohort", org_consent_accepted=True,
                share_with_mentor=False, share_scope="session",
            )

        duplicate = await overlap_document_writes(
            mongo_store.collection("system_indexes"), join, join, document_id=f"org:membership:{org['id']}:{user.id}",
        )
        self.assertIsInstance(duplicate, HTTPException)
        self.assertEqual(duplicate.detail, "您已加入该机构")
        stream = await self.redis.xrange(f"research:event:{user.id}")
        self.assertEqual([row["event"] for _, row in stream], [events.ORG_JOINED_EVENT])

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
