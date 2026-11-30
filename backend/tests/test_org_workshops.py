import json
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from test_mongo_cache_ratelimit_memory import FakeRedis

from app.core.mongo_client import LocalMongoCollection, mongo_store
from app.core.redis_client import set_json
from app.research import events
from app.services import org_directory, org_service, org_workshops
from app.services.org_aggregate import build_org_aggregate
from app.services.research_survey_service import run_daily_derive


class TestOrgWorkshops(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        collections = {name: LocalMongoCollection(name) for name in mongo_store._collections}
        self.enterContext(patch.object(mongo_store, "_collections", collections))
        self.redis = FakeRedis()
        self.user = SimpleNamespace(id="learner")
        self.org = await org_directory.create_org(self.redis, name="Sample org", pilot_period="", service_description="")
        await set_json(self.redis, "user:learner", {
            "id": self.user.id, "org_id": self.org["id"], "org_role": "member",
            "research_consent": {"accepted": False},
        })
        await self.redis.sadd(f"org:{self.org['id']}:members", self.user.id)

    async def test_workshop_and_completion_are_visible_after_redis_index_loss(self):
        workshop = await org_workshops.add_workshop(
            self.redis, self.org["id"], title="Review", description="", mode="revision",
        )
        await org_workshops.complete_workshop(self.redis, self.user.id, workshop["id"])
        await self.redis.sadd(f"org:{self.org['id']}:members", "b", "c", "d", "e")
        await self.redis.delete(
            f"org:{self.org['id']}:workshops", f"org:workshop:{workshop['id']}",
            f"org:workshop:{workshop['id']}:completed",
        )

        member = await org_service.get_membership(self.redis, self.user.id)
        self.assertEqual([(row["id"], row["completed"]) for row in member["workshops"]], [(workshop["id"], True)])
        aggregate = await build_org_aggregate(self.redis, self.org["id"])
        self.assertEqual([row["id"] for row in aggregate["workshops"]], [workshop["id"]])
        self.assertEqual(aggregate["totals"]["workshop_completed_count"], 1)

    async def test_workshop_completion_retry_recovers_the_original_event_once(self):
        workshop = await org_workshops.add_workshop(
            self.redis, self.org["id"], title="Review", description="", mode="revision",
        )
        with patch.object(events, "persist_stream_event", side_effect=OSError("workshop event storage unavailable")):
            completed = await org_workshops.complete_workshop(self.redis, self.user.id, workshop["id"])
        self.assertTrue(completed["completed"])

        await run_daily_derive(self.redis, self.user.id)
        self.assertEqual(await org_workshops.complete_workshop(self.redis, self.user.id, workshop["id"]), completed)
        stream = await self.redis.xrange("research:event:learner")
        stored = await mongo_store.collection("research_events").find_many({"event": "workshop.completed"})
        self.assertEqual([row["event"] for _, row in stream], ["workshop.completed"])
        self.assertEqual([row["stream_entry_id"] for row in stored], [stream[0][0]])

    async def test_legacy_workshop_completion_remains_visible_and_retries_without_a_new_event(self):
        workshop_id = "legacy-workshop"
        key = f"org:workshop:{workshop_id}"
        await self.redis.set(key, json.dumps({
            "id": workshop_id, "org_id": self.org["id"], "title": "Legacy", "mode": "pair",
        }), ex=60)
        await self.redis.rpush(f"org:{self.org['id']}:workshops", workshop_id)
        await self.redis.sadd(f"{key}:completed", self.user.id)

        member = await org_service.get_membership(self.redis, self.user.id)
        self.assertTrue(member["workshops"][0]["completed"])
        self.assertTrue((await org_workshops.complete_workshop(self.redis, self.user.id, workshop_id))["completed"])
        await self.redis.delete(f"{key}:completed")
        self.assertTrue((await org_service.get_membership(self.redis, self.user.id))["workshops"][0]["completed"])
        self.assertEqual(await self.redis.xrange("research:event:learner"), [])
