import json
import unittest
from unittest.mock import patch

from app.core.index_store import get_user_session_ids, index_add_user_session
from app.core.mongo_client import LocalMongoCollection, mongo_store
from app.core.redis_client import set_json
from app.services.dashboard_service import get_recent_sessions
from app.services.org_mentor_shares import get_mentor_visible_sessions
from app.services.research_service import export_research_jsonl
from test_mongo_cache_ratelimit_memory import FakeRedis


class TestSessionHistory(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.enterContext(patch.object(mongo_store, "_collections", {
            name: LocalMongoCollection(name) for name in mongo_store._collections
        }))
        self.redis = FakeRedis()
        self.date = "2026-01-02T12:00:00+00:00"

    def session(self, sid, owner="owner"):
        return {
            "id": sid, "user_id": owner, "status": "completed", "type": "interview", "created_at": self.date,
            "updated_at": self.date, "date": "2026-01-02", "time": "12:00", "metadata": {"research_eligible": True},
        }

    async def test_missing_index_recovers_all_canonical_sessions_including_room_sessions(self):
        for i in range(1001):
            sid = f"s{i:04d}"
            await mongo_store.upsert_by_cache_key(f"session:{sid}", self.session(sid))
        await mongo_store.upsert_by_cache_key("lgd_report:owner", self.session("report"))
        await mongo_store.upsert_by_cache_key("session:group", {**self.session("group"), "room_id": "room"})
        ids = await get_user_session_ids(self.redis, "owner")
        self.assertEqual(ids, [f"s{i:04d}" for i in reversed(range(1001))] + ["group"])

    async def test_partial_indexes_merge_saved_records_and_preserve_explicit_scores(self):
        for sid in ("cached", "indexed", "unindexed"):
            await set_json(self.redis, f"session:{sid}", self.session(sid))
        await index_add_user_session(self.redis, "owner", "indexed", 1.0)
        await self.redis.zadd("user:owner:sessions", {"indexed": 50, "cached": 10})
        self.assertEqual(await get_user_session_ids(self.redis, "owner"), ["unindexed", "cached", "indexed"])
        self.assertEqual(await get_user_session_ids(self.redis, "owner", start=1, stop=1), ["cached"])

    async def test_history_validates_ownership_before_paging_and_research_export(self):
        await set_json(self.redis, "user:owner", {
            "id": "owner", "research_consent": {"accepted": True, "accepted_at": "2026-01-01T00:00:00Z"},
        })
        await set_json(self.redis, "session:mine", self.session("mine"))
        await set_json(self.redis, "session:other", self.session("other", "other-owner"))
        await index_add_user_session(self.redis, "owner", "mine", 1)
        await self.redis.zadd("user:owner:sessions", {"other": 50, "missing": 60})
        self.assertEqual([s.id for s in await get_recent_sessions(self.redis, "owner", limit=1)], ["mine"])
        mentor = await get_mentor_visible_sessions(self.redis, "owner", {"share_with_mentor": True, "share_scope": "all"})
        self.assertEqual([s["id"] for s in mentor], ["mine"])
        exported = await export_research_jsonl(self.redis, anonymize=False)
        self.assertEqual([json.loads(line)["session"]["id"] for line in exported.splitlines()], ["mine"])

    async def test_legacy_export_requires_one_durable_claim_and_current_consent(self):
        owner = {"id": "owner", "research_consent": {"accepted": True, "accepted_at": "2026-01-01T00:00:00Z"}}
        await set_json(self.redis, "user:owner", owner)
        legacy = self.session("legacy")
        del legacy["user_id"]
        await set_json(self.redis, "session:legacy", legacy)
        await self.redis.zadd("user:owner:sessions", {"legacy": 1})
        self.assertEqual(await export_research_jsonl(self.redis, anonymize=False), "")
        await index_add_user_session(self.redis, "owner", "legacy", 1)
        self.assertEqual(json.loads(await export_research_jsonl(self.redis, anonymize=False))["session"]["id"], "legacy")
        self.assertEqual(await get_recent_sessions(self.redis, "owner"), [])
        await index_add_user_session(self.redis, "conflicting", "legacy", 1)
        self.assertEqual(await export_research_jsonl(self.redis, anonymize=False), "")

        await set_json(self.redis, "session:mine", self.session("mine"))
        await mongo_store.upsert_by_cache_key("user:owner", {**owner, "research_consent": {"accepted": False}})
        self.assertEqual(await export_research_jsonl(self.redis, anonymize=False), "")

    async def test_raw_export_checks_saved_resume_against_the_proven_session_owner(self):
        await set_json(self.redis, "user:owner", {
            "id": "owner", "research_consent": {"accepted": True, "accepted_at": "2026-01-01T00:00:00Z"},
        })
        for sid, resume_owner in (("mine", "owner"), ("retired", "other"), ("legacy", "owner")):
            await set_json(self.redis, f"resume:{sid}", {"id": sid, "user_id": resume_owner})
            session = {**self.session(sid), "legacy_extension": 1}
            if sid == "legacy":
                del session["user_id"]
            session["metadata"].update({
                "resume_id": sid,
                "context_handoff": {"resume_json": {"resume_id": sid}, "lgd_report_json": {"topic": "复盘"}},
            })
            await set_json(self.redis, f"session:{sid}", session)
            await index_add_user_session(self.redis, "owner", sid, 1)
        lines = (await export_research_jsonl(self.redis, anonymize=False)).splitlines()
        rows = {r["id"]: r for r in (json.loads(line)["session"] for line in lines)}
        for sid in ("mine", "legacy"):
            self.assertEqual(rows[sid]["metadata"]["context_handoff"]["resume_json"]["resume_id"], sid)
        self.assertIsNone(rows["retired"]["metadata"]["resume_id"])
        self.assertEqual(rows["retired"]["metadata"]["context_handoff"], {"lgd_report_json": {"topic": "复盘"}})
        self.assertEqual(rows["retired"]["legacy_extension"], 1)
        saved = await mongo_store.find_by_cache_key("session:retired")
        self.assertEqual(saved["metadata"]["resume_id"], "retired")
