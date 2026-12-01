"""Durable account records with compatibility for historical Redis storage."""

import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from redis.asyncio import Redis
from redis.exceptions import RedisError

from app.core.document_updates import Unchanged, update_document
from app.core.mongo_client import MongoDocumentStore, key_to_collection_and_id, mongo_store

logger = logging.getLogger(__name__)


def _decode(value: str | bytes) -> str:
    return value.decode() if isinstance(value, bytes) else value


@dataclass(frozen=True)
class AccountRecords:
    prefix: str
    doc_type: str
    legacy_index_suffix: str
    sorted_legacy_index: bool = False

    def key(self, record_id: str) -> str:
        return self.prefix + record_id

    async def create(self, record: dict[str, Any]) -> None:
        await mongo_store.upsert_by_cache_key(self.key(record["id"]), {**record, "doc_type": self.doc_type})

    async def list_owned(self, user_id: str) -> list[dict[str, Any]]:
        collection, _ = key_to_collection_and_id(self.prefix)
        return [row async for row in mongo_store.collection(collection).iter_documents({
            "doc_type": self.doc_type, "user_id": user_id,
        })]

    def legacy_index_key(self, user_id: str) -> str:
        return f"user:{user_id}{self.legacy_index_suffix}"

    async def remove_legacy(self, redis: Redis, user_id: str, record_id: str) -> None:
        await redis.delete(self.key(record_id))
        index_key = self.legacy_index_key(user_id)
        if self.sorted_legacy_index:
            await redis.zrem(index_key, record_id)
        else:
            await redis.srem(index_key, record_id)

    async def insert_legacy(self, store: MongoDocumentStore, key: str, row: dict[str, Any]) -> bool:
        collection, document_id = key_to_collection_and_id(key)
        return await store.collection(collection).insert_if_absent(document_id, {
            **row, "doc_type": self.doc_type, "_cache_key": key, "_collection": collection,
        })

    async def erase(
        self, redis: Redis, user_id: str, record_id: str, *,
        after_erase: Callable[[dict[str, Any], dict[str, Any]], Awaitable[None]] | None = None,
    ) -> bool:
        """Erase a loaded record if it still belongs to the owner, preserving an import guard."""
        async def apply(row):
            if row.get("user_id") != user_id or row.get("doc_type") != self.doc_type or row.get("deleted") is True:
                return Unchanged(False)
            previous = dict(row) if after_erase is not None else {}
            row.clear()
            row["deleted"] = True
            if after_erase is not None:
                await after_erase(row, previous)
            return True

        updated = await update_document(redis, self.key(record_id), apply)
        if updated is None or not updated[1]:
            return False
        try:
            await self.remove_legacy(redis, user_id, record_id)
        except RedisError:
            logger.warning("Legacy record %s will be removed during migration", self.key(record_id), exc_info=True)
        return True


@dataclass(frozen=True, kw_only=True)
class AccountHashRecords(AccountRecords):
    normalize_legacy: Callable[[dict[str, Any]], None]

    async def load(self, redis: Redis, record_id: str) -> dict[str, Any] | None:
        key = self.key(record_id)
        stored = await mongo_store.find_by_cache_key(key)
        if stored is not None:
            return stored
        await self.import_legacy(redis, mongo_store, key)
        return await mongo_store.find_by_cache_key(key)

    async def import_legacy(self, redis: Redis, store: MongoDocumentStore, key: str) -> bool:
        decoded = {_decode(name): _decode(value) for name, value in (await redis.hgetall(key)).items()}
        row = {name: value for name, value in decoded.items() if not name.startswith("_")}
        record_id = key.removeprefix(self.prefix)
        user_id = row.get("user_id")
        if not record_id or row.get("id") != record_id or not user_id:
            return False

        existing = await store.find_by_cache_key(key)
        if existing is not None:
            if existing.get("deleted") is True:
                await self.remove_legacy(redis, user_id, record_id)
            return False

        self.normalize_legacy(row)
        return await self.insert_legacy(store, key, row)
