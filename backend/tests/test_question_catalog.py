import asyncio
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from redis.asyncio import Redis
from redis.exceptions import ConnectionError as RedisConnectionError

from app.core.index_store import index_add_question_id, index_remove_question_id
from app.core.redis_client import QUESTIONS_LIST_CACHE_KEY, get_cache_telemetry, get_json, load_question_catalog, set_json


@unittest.skipUnless(shutil.which("redis-server"), "requires redis-server")
class TestQuestionCatalog(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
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
