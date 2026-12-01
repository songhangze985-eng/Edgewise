import asyncio
import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from redis.asyncio import Redis
from redis.exceptions import ConnectionError as RedisConnectionError

from app.core.index_store import get_all_question_ids, index_add_question_id, index_remove_question_id
from app.core.mongo_client import LocalMongoCollection, mongo_store
from app.core.redis_client import QUESTIONS_LIST_CACHE_KEY, get_cache_telemetry, get_json, load_question_catalog, set_json


@unittest.skipUnless(shutil.which("redis-server"), "requires redis-server")
class TestQuestionCatalog(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.enterContext(patch.object(mongo_store, "_collections", {
            name: LocalMongoCollection(name) for name in mongo_store._collections
        }))
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        socket = str(Path(directory.name) / "redis.sock")
        process = subprocess.Popen(
            ["redis-server", "--port", "0", "--unixsocket", socket, "--dir", directory.name, "--save", ""],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        self.addCleanup(process.wait, 5)
        self.addCleanup(process.terminate)
        self.redis = Redis(unix_socket_path=socket, decode_responses=True)
        self.addAsyncCleanup(self.redis.aclose)
        for _ in range(100):
            try:
                await self.redis.ping()
                break
            except RedisConnectionError:
                await asyncio.sleep(0.02)
        else:
            self.fail("Isolated Redis did not start")

    async def test_partial_question_index_merges_redis_and_durable_members(self):
        await index_add_question_id(self.redis, "durable-only")
        await self.redis.delete("questions:all")
        await self.redis.sadd("questions:all", "redis-only")
        recovered = await get_all_question_ids(self.redis)
        self.assertTrue({"durable-only", "redis-only"}.issubset(recovered))
        self.assertTrue(await self.redis.sismember("questions:all", "durable-only"))

    async def test_removal_does_not_replace_concurrent_question_members(self):
        await index_add_question_id(self.redis, "retired")
        collection = mongo_store.collection("system_indexes")
        write = collection.update_one

        async def concurrent_insert(filters, changes, *, upsert):
            await write({"_id": "questions:all"}, {"$set": {"members.concurrent": True}}, upsert=False)
            return await write(filters, changes, upsert=upsert)

        with patch.object(collection, "update_one", side_effect=concurrent_insert):
            await index_remove_question_id(self.redis, "retired")
        members = (await mongo_store.find_by_cache_key("questions:all"))["members"]
        self.assertNotIn("retired", members)
        self.assertIn("concurrent", members)

    async def test_catalog_cache_tracks_documents_and_membership(self):
        await set_json(self.redis, "question:catalog-a", {"id": "catalog-a"})
        await index_add_question_id(self.redis, "catalog-a")
        initial = await load_question_catalog(self.redis)
        self.assertEqual(initial, [{"id": "catalog-a"}])
        hits = get_cache_telemetry()["hits"]
        self.assertEqual(await load_question_catalog(self.redis), initial)
        self.assertEqual(get_cache_telemetry()["hits"], hits + 1)

        await set_json(self.redis, "question:catalog-b", {"id": "catalog-b"})
        self.assertEqual(await load_question_catalog(self.redis), initial)
        await index_add_question_id(self.redis, "catalog-b")
        self.assertEqual(len(await load_question_catalog(self.redis)), 2)
        await index_remove_question_id(self.redis, "catalog-a")
        self.assertEqual(await load_question_catalog(self.redis), [{"id": "catalog-b"}])

    async def test_overlapping_edit_prevents_stale_snapshot_publication(self):
        key = "question:catalog-race"
        await set_json(self.redis, key, {"id": "catalog-race", "title": "old"})
        await index_add_question_id(self.redis, "catalog-race")

        async def edit_after_read(redis, key):
            record = await get_json(redis, key)
            await set_json(redis, key, {**record, "title": "new"})
            return record

        with patch("app.core.redis_client.get_json", side_effect=edit_after_read):
            self.assertEqual((await load_question_catalog(self.redis))[0]["title"], "old")
        self.assertIsNone(await self.redis.get(QUESTIONS_LIST_CACHE_KEY))
        self.assertEqual((await load_question_catalog(self.redis))[0]["title"], "new")

    async def test_session_builders_use_catalog_and_keep_their_question_filters(self):
        from app.services.coding_session import build_coding_session
        from app.services.interview_rounds import _load_question_pools
        from app.services.structured_session import build_structured_session_rounds

        fixtures = [
            {"id": "builder-code", "title": "Coding item", "type": "coding"},
            {"id": "builder-general", "type": "general"},
            {"id": "builder-structured", "title": "Structured item", "type": "structured"},
            {"id": "builder-own", "type": "resume_specific", "user_id": "caller"},
            {"id": "builder-other", "type": "resume_specific", "user_id": "another"},
        ]
        for row in fixtures:
            await set_json(self.redis, f"question:{row['id']}", row)
            await index_add_question_id(self.redis, row["id"])
        await load_question_catalog(self.redis)
        hits = get_cache_telemetry()["hits"]

        general, resumes, _ = await _load_question_pools(self.redis, "caller", has_resume=True)
        self.assertEqual([row["id"] for row in general], ["builder-general"])
        self.assertEqual([row["id"] for row in resumes], ["builder-own"])
        coding, _ = await build_coding_session(self.redis, mode="interview", question_id="builder-code")
        self.assertEqual(coding[0]["questions"][0]["id"], "builder-code")
        structured, note = await build_structured_session_rounds(self.redis, {"kind": "civil"})
        self.assertIsNone(note)
        self.assertEqual([row["id"] for row in structured[0]["questions"]], ["builder-structured"])
        self.assertEqual(get_cache_telemetry()["hits"] - hits, 3)

        await set_json(self.redis, "question:builder-code", {**fixtures[0], "title": "Edited coding item"})
        coding, _ = await build_coding_session(self.redis, mode="interview", question_id="builder-code")
        self.assertEqual(coding[0]["questions"][0]["title"], "Edited coding item")

    async def test_slow_cache_miss_cannot_replace_a_concurrent_write(self):
        from app.core.mongo_client import mongo_store

        for key, original in (
            ("session:late-backfill", {"id": "late-backfill", "score": 20}),
            ("session:late-sentinel", None),
        ):
            with self.subTest(key=key):
                newer = {"id": key.split(":")[1], "score": 90}

                async def read_older_snapshot(lookup_key):
                    self.assertEqual(lookup_key, key)
                    await set_json(self.redis, key, newer)
                    return original

                await self.redis.delete(key)
                with patch.object(mongo_store, "find_by_cache_key", side_effect=read_older_snapshot):
                    self.assertEqual(await get_json(self.redis, key), original)
                self.assertEqual(await get_json(self.redis, key), newer)

    async def test_delayed_projection_cannot_replace_a_newer_projection(self):
        from app.core.mongo_client import mongo_store
        from app.core.redis_client import refresh_json_cache

        key = "session:projection-race"
        await set_json(self.redis, key, {"id": "projection-race", "score": 20})
        reached, release = asyncio.Event(), asyncio.Event()
        read = mongo_store.find_by_cache_key

        async def pause_old_read(lookup_key):
            document = await read(lookup_key)
            if document["score"] == 20:
                reached.set()
                await release.wait()
            return document

        with patch.object(mongo_store, "find_by_cache_key", side_effect=pause_old_read):
            early = asyncio.create_task(refresh_json_cache(self.redis, key))
            try:
                await asyncio.wait_for(reached.wait(), timeout=2)
                await mongo_store.upsert_by_cache_key(key, {"id": "projection-race", "score": 90})
                await refresh_json_cache(self.redis, key)
            finally:
                release.set()
                await early
        self.assertEqual((await get_json(self.redis, key))["score"], 90)

    async def test_transient_cache_publication_failure_retries_only_the_cache(self):
        from app.core.mongo_client import mongo_store
        from app.services.session_access import update_accessible_session

        key = "session:projection-unavailable"
        await set_json(self.redis, key, {"id": "projection-unavailable", "user_id": "owner", "score": 20})
        author = SimpleNamespace(id="owner", is_admin=False)
        failures = get_cache_telemetry()["refresh_failures"]
        publish = self.redis.pipeline()
        after_error = self.redis.pipeline()

        def change(row):
            row["score"] += 70

        with (
            patch.object(self.redis, "pipeline", side_effect=[publish, after_error]),
            patch.object(publish, "execute", side_effect=RedisConnectionError("publication interrupted")),
        ):
            committed, _ = await update_accessible_session(self.redis, "projection-unavailable", author, change)

        self.assertEqual(get_cache_telemetry()["refresh_failures"], failures + 1)
        self.assertEqual(committed["score"], 90)
        self.assertEqual((await mongo_store.find_by_cache_key(key))["score"], 90)
        self.assertEqual(json.loads(await self.redis.get(key))["score"], 90)

    async def test_unavailable_cache_reports_failure_with_the_durable_change_intact(self):
        from app.core.mongo_client import mongo_store
        from app.services.session_access import update_accessible_session

        key = "session:projection-offline"
        await set_json(self.redis, key, {"id": "projection-offline", "user_id": "owner", "score": 20})
        author = SimpleNamespace(id="owner", is_admin=False)

        with patch.object(self.redis, "pipeline", side_effect=RedisConnectionError("cache offline")) as publish:
            with self.assertRaisesRegex(RedisConnectionError, "cache offline"):
                await update_accessible_session(
                    self.redis, "projection-offline", author, lambda row: row.update(score=90),
                )
        self.assertEqual(publish.call_count, 2)
        self.assertEqual((await mongo_store.find_by_cache_key(key))["score"], 90)
