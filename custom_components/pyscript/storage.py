"""Explicit durable key-value storage for pyscript backed by Home Assistant's Store."""

import asyncio
from copy import deepcopy
import json
import logging
import math
import os
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import DOMAIN, LOGGER_PATH
from .function import Function

_LOGGER = logging.getLogger(LOGGER_PATH + ".storage")
_UNSET: Any = object()
Records = dict[str, dict[str, Any]]


def _validate_key(key: Any) -> None:
    """Require string storage keys."""
    if not isinstance(key, str):
        raise TypeError(f"storage key must be a str, got {type(key).__name__}")


def _detach_json(value: Any) -> Any:
    """Validate finite JSON data (including None) and return a detached copy."""
    result = json.loads(json.dumps(value, allow_nan=False))
    # JSON silently stringifies mapping keys, potentially merging two distinct entries.
    if result != value:
        raise TypeError("storage values must be JSON data with string dictionary keys")
    return result


def _parse_seconds(seconds: Any) -> float | None:
    """Validate an optional positive TTL in seconds, or None to clear expiry."""
    if seconds is None:
        return None
    if isinstance(seconds, bool) or not isinstance(seconds, (int, float)):
        raise TypeError(f"ttl must be a positive number or None, got {type(seconds).__name__}")
    if not math.isfinite(seconds) or seconds <= 0:
        raise ValueError("ttl must be a finite number greater than 0, or None")
    return float(seconds)


def _is_expired(record: dict[str, Any], now: float) -> bool:
    """Return True when a record has an absolute deadline at or before now."""
    expires_at = record["expires_at"]
    return expires_at is not None and expires_at <= now


def _validate_records(raw: Any) -> Records:
    """Validate stored records before making storage available."""
    if not isinstance(raw, dict):
        raise ValueError("expected a mapping of storage keys")
    records: Records = {}
    for key, record in raw.items():
        if not isinstance(key, str) or not isinstance(record, dict):
            raise ValueError("invalid storage entry")
        if record.keys() != {"value", "expires_at"}:
            raise ValueError(f"invalid fields for storage key {key!r}")
        expires_at = record["expires_at"]
        if expires_at is not None:
            if isinstance(expires_at, bool) or not isinstance(expires_at, (int, float)):
                raise ValueError(f"invalid expires_at for storage key {key!r}")
            if not math.isfinite(expires_at):
                raise ValueError(f"non-finite expires_at for storage key {key!r}")
            expires_at = float(expires_at)
        records[key] = {
            "value": _detach_json(record["value"]),
            "expires_at": expires_at,
        }
    return records


class Storage:
    """Per-Home Assistant durable key-value store separate from live HA states."""

    def __init__(self, hass: HomeAssistant) -> None:
        """Initialize the backing Store and concurrency lock."""
        self._hass = hass
        self._store = Store[Records](hass, 1, f"{DOMAIN}.storage", atomic_writes=True)
        self._lock = asyncio.Lock()
        self._committed: Records | None = None

    @classmethod
    async def async_load(cls, hass: HomeAssistant) -> "Storage":
        """Load before scripts run. Keep storage unavailable for this run if loading fails."""
        storage = cls(hass)
        try:
            # HA moves malformed files aside and returns None, just as for a first install.
            existed = await hass.async_add_executor_job(os.path.exists, storage._store.path)
            raw = await storage._store.async_load()
            storage._committed = {} if raw is None and not existed else _validate_records(raw)
        except Exception as exc:
            _LOGGER.error("Cannot load pyscript storage, storage disabled for this run: %s", exc)
        return storage

    @property
    def _records(self) -> Records:
        """Return the last verified snapshot, even while another task is writing."""
        if self._committed is None:
            raise HomeAssistantError("Pyscript storage is unavailable")
        return self._committed

    def register_functions(self) -> None:
        """Register storage.* built-in functions."""
        Function.register(
            {
                "storage.get": self.get,
                "storage.set": self.set,
                "storage.keys": self.keys,
                "storage.delete": self.delete,
                "storage.ttl": self.ttl,
                "storage.expire": self.expire,
            }
        )

    def _active_records(self, now: float) -> Records:
        """Return a shallow dict of non-expired records."""
        return {key: rec for key, rec in self._records.items() if not _is_expired(rec, now)}

    async def _commit_locked(self, next_records: Records) -> None:
        """Persist next_records atomically and verify before updating in-memory state."""
        # A script can be cancelled during disk I/O. Finish the write under the lock
        # so a later mutation cannot race the executor or use a stale snapshot.
        write = self._hass.async_create_task(self._save(next_records))
        cancelled = None
        while not write.done():
            try:
                await asyncio.shield(write)
            except asyncio.CancelledError as exc:
                cancelled = exc
        write.result()
        if cancelled is not None:
            raise cancelled

    async def _save(self, records: Records) -> None:
        """Check for write failures that HA's Store logs without raising."""
        await self._store.async_save(records)
        saved = await self._store.async_load()
        # Compare JSON types too, since Python treats True, 1 and 1.0 as equal.
        if json.dumps(saved, sort_keys=True) != json.dumps(records, sort_keys=True):
            raise HomeAssistantError("Failed to persist pyscript storage update")
        self._committed = records

    def get(self, key: str, default: Any = _UNSET) -> Any:
        """Return a detached copy of key's value, or default, or raise KeyError."""
        _validate_key(key)
        now = dt_util.utcnow().timestamp()
        record = self._records.get(key)
        if record is None or _is_expired(record, now):
            if default is _UNSET:
                raise KeyError(key)
            return default
        return deepcopy(record["value"])

    async def set(self, key: str, value: Any, ttl: Any = _UNSET) -> None:
        """Store detached JSON data under key, preserving deadline unless ttl is given."""
        _validate_key(key)
        detached = _detach_json(value)
        parsed_ttl = None if ttl is _UNSET else _parse_seconds(ttl)

        async with self._lock:
            now = dt_util.utcnow().timestamp()
            next_records = self._active_records(now)
            if ttl is _UNSET:
                existing = next_records.get(key)
                expires_at = existing["expires_at"] if existing is not None else None
            elif parsed_ttl is None:
                expires_at = None
            else:
                expires_at = now + parsed_ttl
            next_records[key] = {"value": detached, "expires_at": expires_at}
            await self._commit_locked(next_records)

    def keys(self) -> list[str]:
        """Return a list of all non-expired keys."""
        now = dt_util.utcnow().timestamp()
        return [key for key, rec in self._records.items() if not _is_expired(rec, now)]

    async def delete(self, key: str) -> bool:
        """Delete key if present, returning whether a live entry was removed."""
        _validate_key(key)
        async with self._lock:
            now = dt_util.utcnow().timestamp()
            next_records = self._active_records(now)
            existed = next_records.pop(key, None) is not None
            if len(next_records) != len(self._records):
                await self._commit_locked(next_records)
            return existed

    def ttl(self, key: str) -> float | None:
        """Return remaining seconds before key expires, None if permanent, or raise KeyError."""
        _validate_key(key)
        now = dt_util.utcnow().timestamp()
        record = self._records.get(key)
        if record is None or _is_expired(record, now):
            raise KeyError(key)
        expires_at = record["expires_at"]
        return None if expires_at is None else expires_at - now

    async def expire(self, key: str, seconds: int | float | None) -> None:
        """Set or clear an expiration timeout on an existing live key."""
        _validate_key(key)
        parsed = _parse_seconds(seconds)
        async with self._lock:
            now = dt_util.utcnow().timestamp()
            record = self._records.get(key)
            if record is None or _is_expired(record, now):
                raise KeyError(key)
            next_records = self._active_records(now)
            expires_at = None if parsed is None else now + parsed
            next_records[key] = {"value": record["value"], "expires_at": expires_at}
            await self._commit_locked(next_records)
