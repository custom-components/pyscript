"""Test Pyscript's explicit storage.* durable key-value API."""

import asyncio
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest
from pytest_homeassistant.common import async_test_home_assistant

from custom_components.pyscript.const import CONFIG_ENTRY, DOMAIN, STORAGE
from custom_components.pyscript.function import Function
from custom_components.pyscript.storage import Storage
from custom_components.pyscript.stubs import pyscript_builtins
from homeassistant.core import SupportsResponse
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

KEY = "pyscript.storage"


async def test_crud_json_detachment_and_null(hass, hass_storage):
    """Store detached JSON values including None without touching live HA states."""
    storage = await Storage.async_load(hass)

    with pytest.raises(KeyError):
        storage.get("missing")
    sentinel = object()
    assert storage.get("missing", sentinel) is sentinel
    assert storage.get("missing", default=None) is None
    assert storage.keys() == []
    assert await storage.delete("missing") is False

    payload = {"items": [1, 2.5, True, False, None, "ok"], "nested": {"a": 1}}
    await storage.set("config", payload)
    await storage.set("nullable", None)

    # Mutating caller's input after set() must not alter stored data.
    payload["items"].append("mutated_in")
    payload["nested"]["a"] = 999

    got = storage.get("config")
    assert got == {"items": [1, 2.5, True, False, None, "ok"], "nested": {"a": 1}}

    # Mutating returned value must not alter stored data either.
    got["items"].append("mutated_out")
    got["nested"]["a"] = -1
    assert storage.get("config") == {
        "items": [1, 2.5, True, False, None, "ok"],
        "nested": {"a": 1},
    }

    # Explicit null value is present, distinct from a missing key.
    assert storage.get("nullable") is None
    assert storage.get("nullable", "fallback") is None
    assert storage.keys() == ["config", "nullable"]
    assert hass.states.async_all() == []

    assert await storage.delete("nullable") is True
    assert await storage.delete("nullable") is False
    with pytest.raises(KeyError):
        storage.get("nullable")
    assert storage.keys() == ["config"]
    assert set(hass_storage[KEY]["data"].keys()) == {"config"}


async def test_validation_and_write_failure_atomicity(hass, hass_storage):
    """Reject invalid keys, non-JSON values, invalid TTLs, and unacknowledged disk writes."""
    storage = await Storage.async_load(hass)

    for bad_key in (123, None, ("a",)):
        with pytest.raises(TypeError):
            await storage.set(bad_key, "x")  # type: ignore[arg-type]
        with pytest.raises(TypeError):
            storage.get(bad_key)  # type: ignore[arg-type]
        with pytest.raises(TypeError):
            await storage.delete(bad_key)  # type: ignore[arg-type]
        with pytest.raises(TypeError):
            storage.ttl(bad_key)  # type: ignore[arg-type]
        with pytest.raises(TypeError):
            await storage.expire(bad_key, 10)  # type: ignore[arg-type]

    for bad_val, exc_type in (
        (object(), TypeError),
        ({"nested": {1: "a", "1": "b"}}, TypeError),
        ((1, 2), TypeError),
        ({1, 2}, TypeError),
        (b"bytes", TypeError),
        (float("nan"), ValueError),
        (float("inf"), ValueError),
        (float("-inf"), ValueError),
    ):
        with pytest.raises(exc_type):
            await storage.set("bad", bad_val)

    for bad_ttl, exc_type in (
        (True, TypeError),
        (False, TypeError),
        ("10", TypeError),
        (0, ValueError),
        (-5, ValueError),
        (float("nan"), ValueError),
        (float("inf"), ValueError),
    ):
        with pytest.raises(exc_type):
            await storage.set("k", "v", ttl=bad_ttl)

    await storage.set("good", True)
    for bad_ttl, exc_type in ((True, TypeError), ("5", TypeError), (0, ValueError), (-1, ValueError)):
        with pytest.raises(exc_type):
            await storage.expire("good", bad_ttl)  # type: ignore[arg-type]

    # Simulate HA Store swallowing a write failure: set() must raise and preserve prior memory state.
    with patch.object(Store, "async_save", return_value=None):
        with pytest.raises(HomeAssistantError):
            await storage.set("good", 1)
    assert storage.get("good") is True
    assert hass_storage[KEY]["data"]["good"]["value"] is True


async def test_ttl_preservation_clearing_and_offline_expiry(hass, hass_storage, monkeypatch):
    """Preserve deadlines on ordinary updates, clear with None, and expire across offline time."""
    t0 = datetime(2026, 12, 16, 12, 0, 0, tzinfo=UTC)
    now = t0
    monkeypatch.setattr(dt_util, "utcnow", lambda: now)

    storage = await Storage.async_load(hass)
    await storage.set("permanent", "forever")
    assert storage.ttl("permanent") is None
    await storage.set("session", {"step": 1}, ttl=100)
    now = t0 + timedelta(seconds=40)
    await storage.set("session", {"step": 2})
    assert storage.ttl("session") == 60
    await storage.set("session", {"step": 3}, ttl=None)
    assert storage.ttl("session") is None
    await storage.expire("session", 50)
    await storage.set("short_lived", "bye", ttl=20)
    assert (
        hass_storage[KEY]["data"]["short_lived"]["expires_at"] == (now + timedelta(seconds=20)).timestamp()
    )

    # Reopen the same saved data at the exact deadline, without a running timer.
    now = t0 + timedelta(seconds=60)
    storage = await Storage.async_load(hass)
    assert set(storage.keys()) == {"permanent", "session"}
    assert storage.ttl("session") == 30
    with pytest.raises(KeyError):
        storage.get("short_lived")
    assert storage.get("short_lived", False) is False
    with pytest.raises(KeyError):
        storage.ttl("short_lived")
    with pytest.raises(KeyError):
        await storage.expire("short_lived", 10)
    assert await storage.delete("short_lived") is False

    await storage.set("short_lived", "reborn")
    await storage.expire("session", None)
    now = t0 + timedelta(days=3650)
    assert storage.get("permanent") == "forever"
    assert storage.get("session") == {"step": 3}
    assert storage.get("short_lived") == "reborn"


@pytest.mark.parametrize(
    "bad_envelope",
    [
        {"version": 2, "data": {"future": {"value": 1, "expires_at": None}}},
        {"version": 1, "data": ["not_a_dict"]},
        {"version": 1, "data": {"bad_entry": {"only_value": 1}}},
        {"version": 1, "data": {"bad_expiry": {"value": 1, "expires_at": "tomorrow"}}},
    ],
)
async def test_unreadable_storage_is_never_overwritten(hass, hass_storage, bad_envelope):
    """Refuse reads and writes when existing storage is unreadable or from a newer version."""
    original = {**bad_envelope}
    hass_storage[KEY] = bad_envelope
    storage = await Storage.async_load(hass)

    with pytest.raises(HomeAssistantError):
        await storage.set("new", 1)
    with pytest.raises(HomeAssistantError):
        storage.get("new", "fallback")
    with pytest.raises(HomeAssistantError):
        storage.keys()
    with pytest.raises(HomeAssistantError):
        await storage.delete("new")
    with pytest.raises(HomeAssistantError):
        storage.ttl("new")
    with pytest.raises(HomeAssistantError):
        await storage.expire("new", 10)

    assert hass_storage[KEY] == original


@pytest.mark.parametrize("contents", ['{"version":1,"data":null}', '{"version":'])
async def test_invalid_file_does_not_become_an_empty_store(tmp_path, contents):
    """Exercise the real loader, including HA moving invalid JSON to a recovery file."""
    path = tmp_path / ".storage" / KEY
    path.parent.mkdir()
    path.write_text(contents, encoding="utf-8")
    # HA can move a damaged file on the first start. It is still unsafe to use defaults.
    for _ in range(2):
        async with async_test_home_assistant(config_dir=str(tmp_path)) as hass:
            try:
                storage = await Storage.async_load(hass)
                with pytest.raises(HomeAssistantError):
                    storage.get("settings", default={})
                with pytest.raises(HomeAssistantError):
                    await storage.set("settings", "replacement")
                with pytest.raises(HomeAssistantError):
                    storage.keys()
            finally:
                await hass.async_stop(force=True)

    files = list(path.parent.glob(f"{KEY}*"))
    assert len(files) == 1
    assert files[0].read_text(encoding="utf-8") == contents


async def test_concurrent_updates_preserve_all_writes(hass, hass_storage):
    """Concurrent storage mutations serialize cleanly without losing updates."""
    storage = await Storage.async_load(hass)

    await asyncio.gather(*(storage.set(f"k{i}", i) for i in range(10)))
    await asyncio.gather(storage.delete("k0"), storage.expire("k1", 300), storage.set("k2", 20))
    assert set(storage.keys()) == {f"k{i}" for i in range(1, 10)}
    assert storage.ttl("k1") is not None
    assert storage.get("k2") == 20
    assert set(hass_storage[KEY]["data"]) == {f"k{i}" for i in range(1, 10)}


@contextmanager
def paused_save():
    """Hold writes until the test leaves this context."""
    started, release = asyncio.Event(), asyncio.Event()
    save = Store.async_save

    async def pause_write(store, data):
        started.set()
        await release.wait()
        await save(store, data)

    with patch.object(Store, "async_save", pause_write):
        try:
            yield started
        finally:
            release.set()


@pytest.mark.parametrize("cancel_count", [1, 2])
async def test_cancellation_finishes_in_flight_write(hass, hass_storage, cancel_count):
    """Repeated cancellation must not let a second writer pass the first one."""
    storage = await Storage.async_load(hass)
    with paused_save() as started:
        first = asyncio.create_task(storage.set("first", 1))
        await asyncio.wait_for(started.wait(), timeout=3)
        for _ in range(cancel_count):
            first.cancel()
            # Deliver each cancellation while the write is still blocked.
            await asyncio.sleep(0)
        second = asyncio.create_task(storage.set("second", 2))
        await asyncio.sleep(0)
        assert not second.done()
    with pytest.raises(asyncio.CancelledError):
        await first
    await second
    assert set(hass_storage[KEY]["data"]) == {"first", "second"}


@pytest.mark.parametrize("stop_hass", [False, True])
async def test_script_calls_collisions_and_shutdown(hass, hass_storage, pyscript, stop_hass):
    """Exercise storage.* from pyscript code, including state/service collisions and shutdown."""
    # Register a colliding HA state and HA service under domain "storage", plus non-colliding ones.
    hass.states.async_set("storage.get", "entity_get")
    hass.states.async_set("storage.sensor_val", "42")

    service_calls = []

    async def get_svc(call):
        service_calls.append(("get", dict(call.data)))
        return {"svc": "get"}

    async def custom_svc(call):
        service_calls.append(("custom", dict(call.data)))

    hass.services.async_register("storage", "get", get_svc, supports_response=SupportsResponse.OPTIONAL)
    hass.services.async_register("storage", "custom", custom_svc)

    await pyscript.start("""
@time_trigger("startup")
def run_checks():
    try:
        storage.get("absent")
    except KeyError:
        pass
    else:
        raise AssertionError("expected KeyError")
    storage.set("alpha", {"list": [1, 2]}, ttl=120)
    assert 0 < storage.ttl("alpha") <= 120
    storage.expire("alpha", None)
    assert storage.ttl("alpha") is None
    assert storage.get("alpha") == {"list": [1, 2]}
    assert storage.keys() == ["alpha"]
    assert storage.delete("alpha")
    assert storage.get("alpha", default=0) == 0
    assert storage.sensor_val == "42"
    assert state.get("storage.get") == "entity_get"
    storage.custom(flag=1)
    assert service.call("storage", "get", item="x", return_response=True) == {"svc": "get"}
    pyscript.done = "ok"

@time_trigger("shutdown")
def on_shutdown():
    storage.set("shutdown_marker", "saved")
""")
    await pyscript.wait_done("ok")
    assert service_calls == [("custom", {"flag": 1}), ("get", {"item": "x"})]

    # Completions and IDE stubs expose all six storage.* functions.
    assert await Function.func_completions("storage.") == {
        "storage.delete",
        "storage.expire",
        "storage.get",
        "storage.keys",
        "storage.set",
        "storage.ttl",
    }
    for attr in ("delete", "expire", "get", "keys", "set", "ttl"):
        assert callable(getattr(pyscript_builtins.storage, attr))

    if stop_hass:
        await hass.async_stop(force=True)
    else:
        entry = hass.data[DOMAIN][CONFIG_ENTRY]
        assert await hass.config_entries.async_unload(entry.entry_id)
    assert hass_storage[KEY]["data"]["shutdown_marker"] == {
        "value": "saved",
        "expires_at": None,
    }


async def test_generator_reads_while_writing(hass, pyscript):
    """A generator can read the last committed value while a write is in progress."""
    await pyscript.start("""
storage.set("flag", True)

@service
def read_flags():
    pyscript.result = any(storage.get(key, default=False) for key in ["unknown", "flag"])
""")
    storage = hass.data[DOMAIN][STORAGE]
    with paused_save() as started:
        writer = asyncio.create_task(storage.set("flag", False))
        await asyncio.wait_for(started.wait(), timeout=3)
        await hass.services.async_call("pyscript", "read_flags", {}, blocking=True)
        assert hass.states.get("pyscript.result").state == "True"
    await writer
    assert storage.get("flag") is False
