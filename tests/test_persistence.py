"""Test Pyscript's persistent state lifecycle with HA's storage and event loop."""

from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from pytest_homeassistant.common import (
    async_fire_time_changed,
    async_test_home_assistant,
    mock_restore_cache,
)

from custom_components.pyscript import async_setup
from custom_components.pyscript.const import CONFIG_ENTRY, DOMAIN, PERSISTENCE
from custom_components.pyscript.state import State
from homeassistant.core import State as HassState
from homeassistant.helpers.restore_state import DATA_RESTORE_STATE
from homeassistant.util import dt as dt_util
from homeassistant.util.file import WriteError

KEY = "pyscript.states"


def record(value, attrs=None):
    """Build a record as saved by a previous run."""
    return {"state": value, "attributes": attrs or {}}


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


async def test_upgrade_keeps_existing_store(hass, hass_storage):
    """A later run of an old version cannot replace values already migrated."""
    seed(hass_storage, {"pyscript.x": record("30")})
    mock_restore_cache(hass, [HassState("pyscript.x", "50")])
    await async_setup(hass, {})
    assert hass.states.get("pyscript.x").state == "30"


@pytest.mark.parametrize("contents", ['{"version":1,"data":null}', '{"version":'])
async def test_damaged_store_does_not_restart_migration(tmp_path, contents, caplog):
    """A failed store load must not restore old HA values or allow new saves."""
    path = tmp_path / ".storage" / KEY
    path.parent.mkdir()
    path.write_text(contents, encoding="utf-8")
    # The second start sees only HA's recovery copy if it moved the damaged file.
    for _ in range(2):
        caplog.clear()
        async with async_test_home_assistant(config_dir=str(tmp_path)) as hass:
            try:
                mock_restore_cache(hass, [HassState("pyscript.x", "old")])
                await async_setup(hass, {})
                assert hass.states.get("pyscript.x") is None
                assert "saving disabled" in caplog.text
                hass.states.async_set("pyscript.x", "new")
                hass.data[DOMAIN][PERSISTENCE].persist("pyscript.x")
                await save_batch(hass)
            finally:
                await hass.async_stop(force=True)

    files = list(path.parent.glob(f"{KEY}*"))
    assert len(files) == 1
    assert files[0].read_text(encoding="utf-8") == contents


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


async def test_default_attribute_named_like_set_parameter(hass, hass_storage, pyscript):
    """Add a missing default attribute named like a parameter of State.set()."""
    seed(hass_storage, {"pyscript.counter": record("42", {"units": "events", "icon": "mdi:counter"})})
    await pyscript.start('state.persist("pyscript.counter", 0, {"value": 7, "units": "other"})')
    state = hass.states.get("pyscript.counter")
    assert state.state == "42"
    assert state.attributes == {"units": "events", "icon": "mdi:counter", "value": 7}
    # the current attributes keep their order, and the missing defaults follow them
    assert list(state.attributes) == ["units", "icon", "value"]


async def test_changes_and_deletion(hass, hass_storage, pyscript, caplog):
    """Keep the first deadline and read the latest state, including external changes."""
    seed(hass_storage, {"pyscript.retired": record("remove me")})
    await pyscript.start('state.persist("pyscript.counter", 0)')
    for value in range(5):
        State.set("pyscript.counter", value)
        await hass.async_block_till_done()
    assert "pyscript.counter" not in hass_storage[KEY]["data"]
    hass.states.async_remove("pyscript.retired")
    await save_batch(hass)
    assert hass_storage[KEY]["data"] == {"pyscript.counter": record("4")}
    assert "Dropping saved pyscript state" not in caplog.text

    hass.states.async_set("pyscript.counter", "external", {"a": 1, "b": 2})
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


async def test_no_drop_before_scripts(hass, hass_storage, caplog):
    """A setup failure must not drop unregistered saved records, even if another save runs."""
    seed(hass_storage, {"pyscript.old": record("1"), "pyscript.quiet": record("2")})
    await async_setup(hass, {})
    hass.data[DOMAIN][PERSISTENCE].persist("pyscript.other")
    await save_batch(hass)
    assert hass_storage[KEY]["data"] == {
        "pyscript.old": record("1"),
        "pyscript.quiet": record("2"),
    }
    assert "Dropping saved pyscript state" not in caplog.text


async def test_unregistered_values_are_not_saved(hass, hass_storage, pyscript, caplog):
    """Drop all unregistered saved records on first post-start save while leaving live states intact."""
    seed(hass_storage, {"pyscript.quiet": record("15"), "pyscript.x": record("15")})
    await pyscript.start("""
pyscript.seen = pyscript.x
pyscript.x = 30
""")
    await save_batch(hass)

    assert hass_storage[KEY]["data"] == {}
    assert hass.states.get("pyscript.seen").state == "15"
    assert hass.states.get("pyscript.x").state == "30"
    assert hass.states.get("pyscript.quiet").state == "15"
    assert "pyscript.quiet, pyscript.x" in caplog.text

    # Later saves in the same run must not repeat the drop warning.
    await State.persist("pyscript.new", "ok")
    await save_batch(hass)
    assert hass_storage[KEY]["data"] == {"pyscript.new": record("ok")}
    assert caplog.text.count("Dropping saved pyscript state") == 1


async def test_late_persist_saves_current_live_state(hass, hass_storage, pyscript, caplog):
    """Late state.persist() saves the current live value, whether before or after the first save."""
    seed(
        hass_storage,
        {
            "pyscript.before_flush": record("15"),
            "pyscript.after_flush": record("15", {"kept": 1}),
        },
    )
    await pyscript.start("")
    State.set("pyscript.before_flush", 30)
    State.set("pyscript.after_flush", 30, {"kept": 1})

    await State.persist("pyscript.before_flush", 0)
    await save_batch(hass)
    assert hass_storage[KEY]["data"] == {"pyscript.before_flush": record("30")}
    warnings = [msg for msg in caplog.messages if "Dropping saved pyscript state" in msg]
    assert len(warnings) == 1
    assert "pyscript.after_flush" in warnings[0]
    assert "pyscript.before_flush" not in warnings[0]

    await State.persist("pyscript.after_flush", 0, {"kept": 2, "added": "yes"})
    await save_batch(hass)
    assert hass_storage[KEY]["data"] == {
        "pyscript.before_flush": record("30"),
        "pyscript.after_flush": record("30", {"kept": 1, "added": "yes"}),
    }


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


@pytest.mark.parametrize("fail_write", [False, True])
async def test_quiet_shutdown_after_delayed_save(hass, hass_storage, pyscript, caplog, fail_write):
    """A failed batch gets another chance at shutdown without further state changes."""
    seed(hass_storage, {"pyscript.counter": record("15")})
    await pyscript.start('state.persist("pyscript.counter")\npyscript.counter = 30')
    if fail_write:
        with patch(
            "homeassistant.helpers.storage._FileStoreIO.async_write", side_effect=WriteError("disk full")
        ):
            await save_batch(hass)
        assert "Error writing config for pyscript.states" in caplog.text
        assert hass_storage[KEY]["data"] == {"pyscript.counter": record("15")}
    else:
        await save_batch(hass)
        assert hass_storage[KEY]["data"] == {"pyscript.counter": record("30")}

    await hass.async_stop(force=True)
    assert hass_storage[KEY]["data"] == {"pyscript.counter": record("30")}
