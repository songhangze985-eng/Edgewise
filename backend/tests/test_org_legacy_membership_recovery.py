import unittest
from types import SimpleNamespace
from unittest.mock import patch

from fastapi import HTTPException
from test_mongo_cache_ratelimit_memory import FakeRedis

from app.core.mongo_client import LocalMongoCollection, mongo_store
from app.core.redis_client import set_json
from app.research import events
from app.services import org_directory, org_memberships, org_service, org_workshops
from app.services.research_survey_service import run_daily_derive


class TestOrgLegacyMembershipRecovery(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        collections = {name: LocalMongoCollection(name) for name in mongo_store._collections}
        self.enterContext(patch.object(mongo_store, "_collections", collections))
        self.redis = FakeRedis()
        self.user = SimpleNamespace(id="legacy-user")
        self.joined_at = "2026-01-01T00:00:00+00:00"
        self.org = await org_directory.create_org(
            self.redis, name="Legacy membership", pilot_period="", service_description="",
        )

    async def add_join_event(self, user_id, *, receipt=None):
        await events.persist_stream_event(
            user_id, events.ORG_JOINED_EVENT, {"org_id": self.org["id"]}, "1767225600000-1",
            self.joined_at, None, append_receipt=receipt,
        )

    async def join(self):
        return await org_service.join_org(
            self.redis, self.user, self.org["invite_code"], cohort="", org_consent_accepted=True,
            share_with_mentor=False, share_scope="session",
        )

    async def test_recovery_restores_historical_members_in_role_roster_and_workshop(self):
        self.assertNotIn(events.ORG_JOINED_EVENT, events.ALLOWED_CLIENT_EVENTS)
        org_id = self.org["id"]
        await set_json(self.redis, f"user:{self.user.id}", {"id": self.user.id})
        await self.add_join_event(self.user.id)
        await set_json(self.redis, "user:legacy-profile", {
            "id": "legacy-profile", "org_id": org_id, "org_role": "member", "org_joined_at": self.joined_at,
        })
        await self.redis.sadd(f"org:{org_id}:members", self.user.id, "legacy-profile")
        await self.redis.delete(f"org:{org_id}:members")

        await run_daily_derive(self.redis)
        await run_daily_derive(self.redis)
        self.assertEqual(await org_memberships.user_org_role(self.redis, self.user.id, org_id), "member")
        self.assertEqual(await org_memberships.get_org_member_ids(self.redis, org_id), {self.user.id, "legacy-profile"})
        self.assertEqual((await org_service.list_orgs_admin(self.redis))[0]["member_count"], 2)
        workshop = await org_workshops.add_workshop(self.redis, org_id, title="Review", description="", mode="pair")
        self.assertTrue((await org_workshops.complete_workshop(self.redis, self.user.id, workshop["id"]))["completed"])

        with self.assertRaises(HTTPException) as duplicate:
            await self.join()
        self.assertEqual(duplicate.exception.detail, "您已加入该机构")
        self.assertEqual(await mongo_store.collection("research_events").count_documents({
            "user_id": self.user.id, "event": events.ORG_JOINED_EVENT,
        }), 1)

    async def test_historical_proof_with_matching_consent_preserves_later_mentor_role(self):
        org_id = self.org["id"]
        account = {
            "id": self.user.id, "org_id": "other-org", "org_role": "mentor",
            "org_joined_at": self.joined_at, "org_role_assigned_at": "2026-01-02T00:00:00+00:00",
        }
        consent = {"org_id": org_id, "accepted_at": self.joined_at, "share_with_mentor": False}
        await set_json(self.redis, f"user:{self.user.id}", account)
        await set_json(self.redis, f"user:{self.user.id}:org_consent", consent)
        await self.add_join_event("another-member")

        await run_daily_derive(self.redis, self.user.id)
        self.assertTrue(await org_memberships.is_org_member(self.redis, org_id, self.user.id))
        self.assertFalse(await org_memberships.is_org_member(self.redis, "other-org", self.user.id))
        self.assertFalse(await org_memberships.is_org_member(self.redis, org_id, "another-member"))
        self.assertEqual(await mongo_store.find_by_cache_key(f"user:{self.user.id}"), account)
        self.assertEqual(await mongo_store.find_by_cache_key(f"user:{self.user.id}:org_consent"), consent)

    async def test_join_endpoint_uses_historical_proof_before_scheduled_recovery(self):
        await set_json(self.redis, f"user:{self.user.id}", {"id": self.user.id})
        await self.add_join_event(self.user.id)

        with self.assertRaises(HTTPException) as duplicate:
            await self.join()
        self.assertEqual(duplicate.exception.detail, "您已加入该机构")
        self.assertEqual(await org_memberships.get_org_member_ids(self.redis, self.org["id"]), {self.user.id})
        self.assertEqual(await self.redis.xrange(f"research:event:{self.user.id}"), [])

    async def test_partial_legacy_and_current_projections_do_not_prove_membership(self):
        org_id = self.org["id"]
        await set_json(self.redis, "user:consent-only", {"id": "consent-only"})
        await set_json(self.redis, "user:consent-only:org_consent", {
            "org_id": org_id, "accepted_at": self.joined_at,
        })
        await set_json(self.redis, "user:modern-projection", {
            "id": "modern-projection", "org_id": org_id, "org_role": "member",
            "org_joined_at": self.joined_at, "org_role_assigned_at": self.joined_at,
        })
        await self.add_join_event("modern-projection", receipt="research:org:membership:modern:stream")

        await run_daily_derive(self.redis)
        self.assertEqual(await org_memberships.get_org_member_ids(self.redis, org_id), set())
        for user_id in ("consent-only", "modern-projection"):
            self.assertFalse(await org_memberships.is_org_member(self.redis, org_id, user_id))

    async def test_historical_recovery_preserves_an_existing_pending_record(self):
        org_id = self.org["id"]
        await set_json(self.redis, f"user:{self.user.id}", {"id": self.user.id})
        with patch.object(org_memberships, "update_document", side_effect=OSError("account storage unavailable")):
            with self.assertRaisesRegex(OSError, "account storage unavailable"):
                await self.join()

        await self.add_join_event(self.user.id)
        await org_memberships.restore_legacy_org_memberships(self.user.id)

        self.assertTrue(await org_memberships.org_join_is_pending(org_id, self.user.id))
        self.assertFalse(await org_memberships.is_org_member(self.redis, org_id, self.user.id))
        self.assertEqual(await org_memberships.get_org_member_ids(self.redis, org_id), set())
