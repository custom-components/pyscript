"""Test Pyscript's persistent state lifecycle with HA's storage and event loop."""

from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from pytest_homeassistant.common import async_fire_time_changed, mock_restore_cache

from custom_components.pyscript import async_setup
from custom_components.pyscript.const import CONFIG_ENTRY, DOMAIN, PERSISTENCE
from custom_components.pyscript.state import State
from homeassistant.core import State as HassState
from homeassistant.helpers.restore_state import DATA_RESTORE_STATE
from homeassistant.util import dt as dt_util

KEY = "pyscript.states"


def record(value, attrs=None, since=None):
    """Build a record as saved by a previous run."""
    return {"state": value, "attributes": attrs or {}, "unclaimed_since": since}


def seed(storage, entries):
    """Seed the HA Store envelope."""
    storage[KEY] = {"version": 1, "data": entries}


async def save_batch(hass):
    """Run the first scheduled save without waiting a minute."""
    await hass.async_block_till_done()
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=61))
    await hass.async_block_till_done()


async def test_legacy_layout(hass, hass_storage, monkeypatch):
    """Import the pre-2026.11 cache, including a value older than HA's dump cutoff."""
    old = SimpleNamespace(
        state=HassState("pyscript.old", "12"), last_seen=dt_util.utcnow() - timedelta(days=30)
    )
    monkeypatch.setitem(hass.data, DATA_RESTORE_STATE, SimpleNamespace(last_states={"pyscript.old": old}))
    await async_setup(hass, {})
    assert hass.states.get("pyscript.old").state == "12"
    assert hass_storage[KEY]["data"] == {"pyscript.old": record("12")}


async def test_empty_store_skips_import(hass, hass_storage):
    """An empty store must not resurrect deleted values from a stale cache."""
    seed(hass_storage, {})
    mock_restore_cache(hass, [HassState("pyscript.deleted", "old")])
    await async_setup(hass, {})
    assert hass.states.get("pyscript.deleted") is None


async def test_empty_import_marks_migration_complete(hass, hass_storage):
    """Write an empty store after successfully reading an empty legacy cache."""
    mock_restore_cache(hass, [])
    await async_setup(hass, {})
    assert hass_storage[KEY]["data"] == {}


async def test_pre_script_restore_and_defaults(hass, hass_storage, pyscript):
    """Read a saved state before registration and fill only missing defaults."""
    seed(hass_storage, {"pyscript.counter": record("42", {"units": "events"})})
    await pyscript.start("""
pyscript.observed = pyscript.counter
state.persist("pyscript.counter", 0, {"units": "other", "icon": "a"})
state.persist("pyscript.new", 0, {"flag": True})
state.persist("pyscript.Later")
""")
    assert hass.states.get("pyscript.observed").state == "42"
    assert hass.states.get("pyscript.later") is None
    with pytest.raises(NameError):
        await State.persist("sensor.other")
    State.set("pyscript.later", "value")
    await save_batch(hass)
    assert hass_storage[KEY]["data"] == {
        "pyscript.counter": record("42", {"units": "events", "icon": "a"}),
        "pyscript.new": record("0", {"flag": True}),
        "pyscript.later": record("value"),
    }


async def test_changes_and_deletion(hass, hass_storage, pyscript):
    """Keep the first deadline and read the latest state, including external changes."""
    seed(hass_storage, {"pyscript.retired": record("remove me")})
    await pyscript.start('state.persist("pyscript.counter", 0)')
    for value in range(5):
        State.set("pyscript.counter", value)
        await hass.async_block_till_done()
    assert "pyscript.counter" not in hass_storage[KEY]["data"]
    await save_batch(hass)
    assert hass_storage[KEY]["data"]["pyscript.counter"] == record("4")

    hass.states.async_set("pyscript.counter", "external", {"a": 1, "b": 2})
    hass.states.async_remove("pyscript.retired")
    await save_batch(hass)
    assert hass_storage[KEY]["data"] == {"pyscript.counter": record("external", {"a": 1, "b": 2})}

    State.delete("pyscript.counter.b")
    State.setattr("pyscript.counter.a", 3)
    await save_batch(hass)
    assert hass_storage[KEY]["data"] == {"pyscript.counter": record("external", {"a": 3})}

    State.delete("pyscript.counter")
    await save_batch(hass)
    assert hass_storage[KEY]["data"] == {}
    State.set("pyscript.counter", "back")
    await save_batch(hass)
    assert hass_storage[KEY]["data"] == {"pyscript.counter": record("back")}


async def test_no_expiry_before_scripts(hass, hass_storage):
    """A setup failure must not age or prune records, even if another save runs."""
    old = (dt_util.utcnow() - timedelta(days=8)).timestamp()
    seed(hass_storage, {"pyscript.old": record("1", since=old), "pyscript.quiet": record("2")})
    await async_setup(hass, {})
    hass.data[DOMAIN][PERSISTENCE].persist("pyscript.other")
    await save_batch(hass)
    assert hass_storage[KEY]["data"] == {
        "pyscript.old": record("1", since=old),
        "pyscript.quiet": record("2"),
    }


async def test_unclaimed_grace_period(hass, hass_storage, pyscript):
    """A quiet startup ages unclaimed records without touching live states or refreshing old stamps."""
    now = dt_util.utcnow()
    recent = (now - timedelta(days=6)).timestamp()
    old = (now - timedelta(days=8)).timestamp()
    seed(
        hass_storage,
        {
            "pyscript.quiet": record("1"),
            "pyscript.recent": record("2", since=recent),
            "pyscript.expired": record("3", since=old),
        },
    )
    await pyscript.start("")
    hass.states.async_set("pyscript.recent", "unregistered change")
    await save_batch(hass)
    saved = hass_storage[KEY]["data"]
    assert saved.keys() == {"pyscript.quiet", "pyscript.recent"}
    assert now.timestamp() <= saved["pyscript.quiet"]["unclaimed_since"] <= dt_util.utcnow().timestamp()
    assert saved["pyscript.recent"] == record("2", since=recent)
    assert hass.states.get("pyscript.expired").state == "3"


async def test_reclaim_after_downtime(hass, hass_storage, pyscript):
    """A script fixed after eight days offline can reclaim the restored value."""
    old = (dt_util.utcnow() - timedelta(days=8)).timestamp()
    seed(hass_storage, {"pyscript.repaired": record("old", since=old)})
    await pyscript.start('state.persist("pyscript.repaired", "default")')
    await save_batch(hass)
    assert hass_storage[KEY]["data"] == {"pyscript.repaired": record("old")}


async def test_bad_record_and_unserializable_update(hass, hass_storage, pyscript, caplog):
    """Isolate a bad record and preserve the last serializable snapshot."""
    seed(
        hass_storage,
        {
            "sensor.other": record("foreign"),
            "pyscript.bad": {"state": "incomplete"},
            "pyscript.keep": record("original", {"nested": [1]}),
        },
    )
    await pyscript.start('state.persist("pyscript.keep")\nstate.persist("pyscript.good", 1)')
    assert hass.states.get("sensor.other") is None
    assert hass.states.get("pyscript.bad") is None
    hass.states.async_set("pyscript.keep", "invalid", {"bad": object()})
    await save_batch(hass)
    State.set("pyscript.good", 2)
    await save_batch(hass)
    assert hass_storage[KEY]["data"] == {
        "pyscript.keep": record("original", {"nested": [1]}),
        "pyscript.good": record("2"),
    }
    assert caplog.text.count("Cannot save pyscript.keep") == 1


async def test_newer_store_is_preserved(hass, hass_storage, pyscript, caplog):
    """A newer version is neither an empty store nor permission to replace it."""
    hass_storage[KEY] = {"version": 2, "data": {"future": True}}
    await pyscript.start('state.persist("pyscript.new", 1)')
    await save_batch(hass)
    assert "saving disabled" in caplog.text
    assert hass.states.get("pyscript.new").state == "1"
    assert hass_storage[KEY] == {"version": 2, "data": {"future": True}}


async def test_entry_reload(hass, hass_storage, pyscript):
    """Keep registrations and the live state when an entry is reloaded without its script."""
    seed(hass_storage, {})
    await pyscript.start('state.persist("pyscript.keep", 1)')
    entry = hass.data[DOMAIN][CONFIG_ENTRY]
    with (
        patch("homeassistant.config.load_yaml_config_file", return_value={}),
        patch("custom_components.pyscript.watchdog_start", return_value=None),
        patch("custom_components.pyscript.glob.iglob", return_value=[]),
    ):
        assert await hass.config_entries.async_reload(entry.entry_id)
    assert hass_storage[KEY]["data"] == {"pyscript.keep": record("1")}
    hass.states.async_set("pyscript.keep", "2")
    await save_batch(hass)
    assert hass_storage[KEY]["data"] == {"pyscript.keep": record("2")}


@pytest.mark.parametrize("shutdown", [False, True])
async def test_final_changes(hass, hass_storage, pyscript, shutdown):
    """Capture a shutdown trigger on either a running entry unload or HA stop."""
    seed(hass_storage, {})
    await pyscript.start("""
state.persist("pyscript.last", "start")

@time_trigger("shutdown")
def save_last():
    pyscript.last = "final"
""")
    await save_batch(hass)
    assert hass_storage[KEY]["data"] == {"pyscript.last": record("start")}
    if shutdown:
        await hass.async_stop(force=True)
    else:
        assert await hass.config_entries.async_unload(hass.data[DOMAIN][CONFIG_ENTRY].entry_id)
    assert hass_storage[KEY]["data"] == {"pyscript.last": record("final")}
