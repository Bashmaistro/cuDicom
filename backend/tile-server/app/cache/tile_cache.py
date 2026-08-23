"""
Two-tier tile cache:
  L1: In-process LRU cache (Python dict + OrderedDict, byte-limited)
  L2: Redis cache (serialized JPEG bytes, TTL-based)

Cache key format: {instance_uid}:{level}:{x}:{y}:{transfer_syntax_short}
Output stored: JPEG-encoded bytes (ready to serve directly as HTTP response)

Thread safety: L1 uses asyncio.Lock; Redis is inherently safe.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import time
from collections import OrderedDict
from typing import Optional

import redis.asyncio as aioredis

logger = logging.getLogger(__name__)


def _make_cache_key(
    instance_uid: str,
    level: int,
    x: int,
    y: int,
    transfer_syntax_uid: str,
    output_format: str = "JPEG",
) -> str:
    """
    Build a deterministic cache key for a tile.
    Uses a short hash of the transfer syntax to keep keys compact.
    """
    ts_short = hashlib.md5(transfer_syntax_uid.encode()).hexdigest()[:8]
    return f"tile:{instance_uid}:{level}:{x}:{y}:{ts_short}:{output_format}"


class LRUMemoryCache:
    """
    In-process LRU cache with byte-size limit.
    Stores encoded tile bytes (JPEG/PNG) keyed by cache key string.
    """

    def __init__(self, max_bytes: int):
        self._max_bytes = max_bytes
        self._current_bytes = 0
        self._cache: OrderedDict[str, bytes] = OrderedDict()
        self._lock = asyncio.Lock()
        self._hits = 0
        self._misses = 0

    async def get(self, key: str) -> Optional[bytes]:
        async with self._lock:
            if key in self._cache:
                # Move to end (most recently used)
                self._cache.move_to_end(key)
                self._hits += 1
                return self._cache[key]
            self._misses += 1
            return None

    async def set(self, key: str, value: bytes) -> None:
        size = len(value)
        if size > self._max_bytes:
            # Single tile too large for cache — skip
            return

        async with self._lock:
            if key in self._cache:
                # Update existing entry
                self._current_bytes -= len(self._cache[key])
                self._cache.move_to_end(key)
            else:
                self._cache[key] = b""  # placeholder

            # Evict LRU entries until we have space
            while self._current_bytes + size > self._max_bytes and self._cache:
                oldest_key, oldest_val = self._cache.popitem(last=False)
                self._current_bytes -= len(oldest_val)

            self._cache[key] = value
            self._current_bytes += size

    async def delete(self, key: str) -> None:
        async with self._lock:
            if key in self._cache:
                self._current_bytes -= len(self._cache[key])
                del self._cache[key]

    async def clear(self) -> None:
        async with self._lock:
            self._cache.clear()
            self._current_bytes = 0

    @property
    def stats(self) -> dict:
        return {
            "size_bytes": self._current_bytes,
            "size_mb": round(self._current_bytes / 1024 / 1024, 2),
            "max_mb": round(self._max_bytes / 1024 / 1024, 2),
            "entries": len(self._cache),
            "hits": self._hits,
            "misses": self._misses,
            "hit_rate": round(self._hits / max(1, self._hits + self._misses), 3),
        }


class TileCache:
    """
    Two-tier tile cache: L1 (in-memory LRU) + L2 (Redis).

    Read path:  L1 → L2 → (miss, caller must decode)
    Write path: decoded tile → L1 + L2 simultaneously
    """

    def __init__(
        self,
        redis_url: str,
        max_memory_mb: int = 512,
        redis_ttl: int = 3600,
        redis_max_tile_bytes: int = 512 * 1024,  # 512 KB max per tile in Redis
    ):
        self._l1 = LRUMemoryCache(max_bytes=max_memory_mb * 1024 * 1024)
        self._redis_url = redis_url
        self._redis_ttl = redis_ttl
        self._redis_max_tile_bytes = redis_max_tile_bytes
        self._redis: Optional[aioredis.Redis] = None
        self._redis_available = False

    async def connect(self) -> None:
        """Initialize Redis connection pool."""
        try:
            self._redis = aioredis.from_url(
                self._redis_url,
                encoding="utf-8",
                decode_responses=False,  # we store raw bytes
                socket_connect_timeout=3,
                socket_timeout=2,
                retry_on_timeout=True,
                max_connections=20,
            )
            await self._redis.ping()
            self._redis_available = True
            logger.info(f"Redis tile cache connected: {self._redis_url}")
        except Exception as e:
            logger.warning(f"Redis unavailable, using L1 cache only: {e}")
            self._redis_available = False

    async def disconnect(self) -> None:
        if self._redis:
            await self._redis.aclose()

    async def get(
        self,
        instance_uid: str,
        level: int,
        x: int,
        y: int,
        transfer_syntax_uid: str,
        output_format: str = "JPEG",
    ) -> Optional[bytes]:
        """
        Retrieve a cached tile. Returns encoded bytes or None on miss.
        """
        key = _make_cache_key(instance_uid, level, x, y, transfer_syntax_uid, output_format)

        # L1 check
        data = await self._l1.get(key)
        if data is not None:
            return data

        # L2 (Redis) check
        if self._redis_available and self._redis:
            try:
                data = await self._redis.get(key)
                if data is not None:
                    # Promote to L1
                    await self._l1.set(key, data)
                    return data
            except Exception as e:
                logger.debug(f"Redis get failed: {e}")

        return None

    async def set(
        self,
        instance_uid: str,
        level: int,
        x: int,
        y: int,
        transfer_syntax_uid: str,
        tile_bytes: bytes,
        output_format: str = "JPEG",
    ) -> None:
        """
        Store encoded tile bytes in both cache tiers.
        """
        key = _make_cache_key(instance_uid, level, x, y, transfer_syntax_uid, output_format)

        # Always store in L1
        await self._l1.set(key, tile_bytes)

        # Store in Redis if tile is not too large
        if self._redis_available and self._redis and len(tile_bytes) <= self._redis_max_tile_bytes:
            try:
                await self._redis.setex(key, self._redis_ttl, tile_bytes)
            except Exception as e:
                logger.debug(f"Redis set failed: {e}")

    async def invalidate_instance(self, instance_uid: str) -> None:
        """Remove all cached tiles for a specific DICOM instance."""
        pattern = f"tile:{instance_uid}:*"
        if self._redis_available and self._redis:
            try:
                keys = await self._redis.keys(pattern)
                if keys:
                    await self._redis.delete(*keys)
            except Exception as e:
                logger.debug(f"Redis invalidate failed: {e}")
        # L1 doesn't support pattern deletion — clear all (acceptable for now)
        # In production, use a more granular approach
        await self._l1.clear()

    async def stats(self) -> dict:
        """Return cache statistics."""
        result = {
            "l1": self._l1.stats,
            "l2_available": self._redis_available,
        }
        if self._redis_available and self._redis:
            try:
                info = await self._redis.info("memory")
                result["l2"] = {
                    "used_memory_mb": round(info.get("used_memory", 0) / 1024 / 1024, 2),
                    "maxmemory_mb": round(info.get("maxmemory", 0) / 1024 / 1024, 2),
                }
            except Exception:
                pass
        return result


# ------------------------------------------------------------------ #
# Offset table cache (in-memory, per-instance)
# Stores the parsed frame offset tables so we only read them once
# ------------------------------------------------------------------ #

class OffsetTableCache:
    """
    In-memory cache for DICOM frame offset tables.
    Keyed by SOP Instance UID.
    """

    def __init__(self):
        self._cache: dict[str, dict] = {}
        self._lock = asyncio.Lock()

    async def get(self, instance_uid: str) -> Optional[dict]:
        async with self._lock:
            return self._cache.get(instance_uid)

    async def set(self, instance_uid: str, data: dict) -> None:
        async with self._lock:
            self._cache[instance_uid] = {
                **data,
                "cached_at": time.time(),
            }

    async def has(self, instance_uid: str) -> bool:
        async with self._lock:
            return instance_uid in self._cache

    async def clear(self) -> None:
        async with self._lock:
            self._cache.clear()


# Module-level singletons (initialized in app lifespan)
_tile_cache: Optional[TileCache] = None
_offset_cache: Optional[OffsetTableCache] = None


def get_tile_cache() -> TileCache:
    if _tile_cache is None:
        raise RuntimeError("TileCache not initialized. Call init_caches() first.")
    return _tile_cache


def get_offset_cache() -> OffsetTableCache:
    if _offset_cache is None:
        raise RuntimeError("OffsetTableCache not initialized. Call init_caches() first.")
    return _offset_cache


async def init_caches(redis_url: str, max_memory_mb: int = 512, redis_ttl: int = 3600) -> None:
    """Initialize both cache instances. Called during app startup."""
    global _tile_cache, _offset_cache

    _tile_cache = TileCache(
        redis_url=redis_url,
        max_memory_mb=max_memory_mb,
        redis_ttl=redis_ttl,
    )
    await _tile_cache.connect()

    _offset_cache = OffsetTableCache()
    logger.info(f"Caches initialized: L1={max_memory_mb}MB, Redis TTL={redis_ttl}s")


async def shutdown_caches() -> None:
    """Gracefully disconnect caches. Called during app shutdown."""
    global _tile_cache
    if _tile_cache:
        await _tile_cache.disconnect()