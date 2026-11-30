import asyncio
import json
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from fastapi import HTTPException
from test_mongo_cache_ratelimit_memory import FakeRedis

from app.core.mongo_client import LocalMongoCollection, mongo_store
from app.core.redis_client import set_json
from app.services import org_directory, org_memberships, org_service


class TestOrgDirectory(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        collections = {name: LocalMongoCollection(name) for name in mongo_store._collections}
        self.enterContext(patch.object(mongo_store, "_collections", collections))
        self.redis = FakeRedis()

        async def publish(redis, key):
            await redis.set(key, json.dumps(await mongo_store.find_by_cache_key(key)))

        self.enterContext(patch.object(org_memberships, "refresh_json_cache", side_effect=publish))

    async def create(self, name="Sample"):
        return await org_directory.create_org(
            self.redis, name=name, pilot_period="Spring", service_description="Workshop",
        )

    async def test_org_directory_and_join_are_available_after_redis_index_loss(self):
        org = await self.create()
        code = org["invite_code"]
        await self.redis.delete(f"org:{org['id']}", f"org:invite_code:{code}", "orgs:all")
        self.assertEqual([row["id"] for row in await org_service.list_orgs_admin(self.redis)], [org["id"]])
        self.assertEqual((await org_service.preview_join(self.redis, f" {code.lower()} "))["org_id"], org["id"])
        user = SimpleNamespace(id="learner")
        await set_json(self.redis, f"user:{user.id}", {"id": user.id})
        joined = await org_service.join_org(
            self.redis, user, code, cohort="", org_consent_accepted=True,
            share_with_mentor=False, share_scope="session",
        )
        self.assertEqual(joined["org_id"], org["id"])
        stream = await self.redis.xrange(f"research:event:{user.id}")
        self.assertEqual([fields["event"] for _, fields in stream], ["org.joined"])

    async def test_concurrent_organizations_cannot_claim_the_same_invite_code(self):
        exists = self.redis.exists
        checked = 0
        both_checked = asyncio.Event()

        async def check_at_the_same_time(key):
            nonlocal checked
            result = await exists(key)
            if key == "org:invite_code:COLLIDE":
                checked += 1
                if checked == 2:
                    both_checked.set()
                await asyncio.wait_for(both_checked.wait(), timeout=2)
            return result

        with (
            patch.object(org_directory, "_invite_code", side_effect=["COLLIDE", "COLLIDE", "SECOND"]),
            patch.object(self.redis, "exists", side_effect=check_at_the_same_time),
        ):
            first, second = await asyncio.gather(self.create("First"), self.create("Second"))

        self.assertEqual({first["invite_code"], second["invite_code"]}, {"COLLIDE", "SECOND"})
        for org in (first, second):
            self.assertEqual((await org_service.preview_join(self.redis, org["invite_code"]))["org_id"], org["id"])

    async def test_historical_organization_reserves_its_code_without_a_redis_key(self):
        await set_json(self.redis, "org:legacy", {"id": "legacy", "name": "Legacy", "invite_code": "OLD"})
        await self.redis.delete("org:legacy")
        with patch.object(org_directory, "_invite_code", side_effect=["OLD", "NEW"]):
            created = await self.create()
        self.assertEqual(created["invite_code"], "NEW")
        self.assertEqual({row["id"] for row in await org_service.list_orgs_admin(self.redis)}, {"legacy", created["id"]})
        self.assertEqual((await org_service.preview_join(self.redis, "OLD"))["org_id"], "legacy")

    async def test_ambiguous_historical_code_uses_the_existing_assignment_when_available(self):
        for org_id in ("legacy-one", "legacy-two"):
            await set_json(self.redis, f"org:{org_id}", {"id": org_id, "invite_code": "DUPLICATE"})
        await self.redis.set("org:invite_code:DUPLICATE", "legacy-two")
        self.assertEqual((await org_service.preview_join(self.redis, "DUPLICATE"))["org_id"], "legacy-two")
        await self.redis.delete("org:invite_code:DUPLICATE")
        with self.assertRaises(HTTPException) as invalid:
            await org_service.preview_join(self.redis, "DUPLICATE")
        self.assertEqual(invalid.exception.detail, "邀请码无效")

    async def test_stale_index_cannot_send_a_valid_code_to_another_institution(self):
        await set_json(self.redis, "org:first", {"id": "first", "invite_code": "FIRST"})
        await set_json(self.redis, "org:second", {"id": "second", "invite_code": "SECOND"})
        await self.redis.set("org:invite_code:FIRST", "second")
        self.assertEqual((await org_service.preview_join(self.redis, "FIRST"))["org_id"], "first")

    async def test_redis_only_organization_remains_available_through_historical_indexes(self):
        await self.redis.set("org:legacy", json.dumps({"id": "legacy", "name": "Legacy"}), ex=60)
        await self.redis.set("org:invite_code:OLD", "legacy")
        await self.redis.sadd("orgs:all", "legacy")
        self.assertEqual((await org_service.preview_join(self.redis, "OLD"))["org_id"], "legacy")
        self.assertEqual([row["id"] for row in await org_service.list_orgs_admin(self.redis)], ["legacy"])
