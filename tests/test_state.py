"""Test pyscripts test module."""

import asyncio
from datetime import UTC, datetime
from unittest.mock import patch

import pytest

from custom_components.pyscript.function import Function
from custom_components.pyscript.state import State, StateVal
from homeassistant.const import STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import Context, ServiceRegistry, StateMachine
from homeassistant.helpers.state import State as HassState


@pytest.mark.asyncio
async def test_service_call(hass):
    """Test calling a service using the entity_id as a property."""
    with (
        patch(
            "custom_components.pyscript.state.async_get_all_descriptions",
            return_value={
                "test": {
                    "test": {
                        "description": None,
                        "fields": {"entity_id": "blah", "other_service_data": "blah"},
                    }
                }
            },
        ),
        patch.object(StateMachine, "get", return_value=HassState("test.entity", "True")),
        patch.object(ServiceRegistry, "async_call") as call,
    ):
        State.init(hass)
        Function.init(hass)
        await State.get_service_params()

        func = State.get("test.entity.test")
        await func(context=Context(id="test"), blocking=True, other_service_data="test")
        assert call.called
        assert call.call_args[0] == (
            "test",
            "test",
            {"other_service_data": "test", "entity_id": "test.entity"},
        )
        assert call.call_args[1] == {"context": Context(id="test"), "blocking": True}
        call.reset_mock()

        # HASS 2023.7 removed the limit parameter, so it's passed as service data
        func = State.get("test.entity.test")
        await func(blocking=True, limit=1, other_service_data="test")
        assert call.called
        assert call.call_args[0] == (
            "test",
            "test",
            {"limit": 1, "other_service_data": "test", "entity_id": "test.entity"},
        )
        assert call.call_args[1] == {"blocking": True}
        call.reset_mock()

        func = State.get("test.entity.test")
        await func(context=Context(id="test"), blocking=False, other_service_data="test")
        assert call.called
        assert call.call_args[0] == (
            "test",
            "test",
            {"other_service_data": "test", "entity_id": "test.entity"},
        )
        assert call.call_args[1] == {"context": Context(id="test"), "blocking": False}

        # Stop all tasks to avoid conflicts with other tests
        await Function.waiter_stop()
        await Function.reaper_stop()


@pytest.mark.asyncio
async def test_service_call_limit_is_service_data(hass):
    """Test that limit reaches the service as data, since HASS no longer accepts it as a call parameter."""
    calls = []

    async def handler(call):
        calls.append(dict(call.data))

    hass.services.async_register("test", "test", handler)
    hass.states.async_set("test.entity", "on")
    with patch(
        "custom_components.pyscript.state.async_get_all_descriptions",
        return_value={"test": {"test": {"description": None, "fields": {"entity_id": {}, "limit": {}}}}},
    ):
        State.init(hass)
        Function.init(hass)
        await State.get_service_params()

        await State.get("test.entity.test")(blocking=True, limit=5)
        assert calls == [{"entity_id": "test.entity", "limit": 5}]

        # Stop all tasks to avoid conflicts with other tests
        await Function.waiter_stop()
        await Function.reaper_stop()


class SortedSet(set):
    """Set that iterates in sorted order, so the test does not depend on string hashing."""

    def __iter__(self):
        """Iterate over the items in sorted order."""
        return iter(sorted(set.__iter__(self)))


@pytest.mark.asyncio
async def test_notify_del_removes_every_watch():
    """Test notify_del removes the queue even after a watch it already removed."""
    queue = asyncio.Queue()
    var_names = SortedSet(["sensor.example", "sensor.example.flag", "sensor.other"])

    await State.notify_add(var_names, queue)
    State.notify_del(var_names, queue)

    assert queue not in State.notify.get("sensor.example", {})
    assert queue not in State.notify.get("sensor.other", {})


@pytest.mark.asyncio
async def test_notify_del_removes_unwatched_entities():
    """Test notify_del drops an entity from notify once its last queue is removed."""
    queue1 = asyncio.Queue()
    queue2 = asyncio.Queue()
    var_names1 = {"sensor.unwatch_shared", "sensor.unwatch_only1.attr"}
    var_names2 = {"sensor.unwatch_shared.attr"}

    await State.notify_add(var_names1, queue1)
    await State.notify_add(var_names2, queue2)

    State.notify_del(var_names1, queue1)
    assert "sensor.unwatch_only1" not in State.notify
    assert State.notify["sensor.unwatch_shared"] == {queue2: var_names2}

    State.notify_del(var_names2, queue2)
    assert "sensor.unwatch_shared" not in State.notify


@pytest.mark.asyncio
async def test_notify_del_forgets_last_value(hass):
    """Test an entity's cached value is dropped once unwatched, so it can't go stale."""
    State.init(hass)
    queue = asyncio.Queue()
    var_names = {"sensor.unwatch_last"}

    await State.notify_add(var_names, queue)
    await State.update({"sensor.unwatch_last": "15"}, {})
    assert State.notify_var_get(var_names, {}) == {"sensor.unwatch_last": "15"}

    # once unwatched, later changes aren't cached, so the old value must not be returned
    State.notify_del(var_names, queue)
    await State.update({"sensor.unwatch_last": "6"}, {})
    assert "sensor.unwatch_last" not in State.notify_var_last


@pytest.mark.asyncio
@pytest.mark.parametrize("attr", ["value", "new_attributes", "var_name", "context"])
async def test_setattr_named_like_set_parameter(hass, attr):
    """Test setattr() sets an attribute named like a parameter of State.set()."""
    State.init(hass)
    hass.states.async_set("pyscript.setattr_names", "on", {"other": 1})

    State.setattr(f"pyscript.setattr_names.{attr}", 5)

    state = hass.states.get("pyscript.setattr_names")
    assert state.state == "on"
    assert state.attributes == {"other": 1, attr: 5}


@pytest.mark.asyncio
async def test_assign_attribute_named_like_set_parameter(pyscript):
    """Assigning an attribute named like a parameter of State.set() in a script sets the attribute."""
    pyscript.hass.states.async_set("pyscript.assign_names", "on", {"other": 1})
    await pyscript.start("""
pyscript.assign_names.value = 5
pyscript.assign_names.new_attributes = 6
""")
    state = pyscript.hass.states.get("pyscript.assign_names")
    assert state.state == "on"
    assert state.attributes == {"other": 1, "value": 5, "new_attributes": 6}


def test_state_val_conversions():
    """Test helper conversion methods exposed on StateVal."""
    float_state = StateVal(HassState("test.float", "123.45"))
    assert float_state.as_float() == pytest.approx(123.45)

    int_state = StateVal(HassState("test.int", "42"))
    assert int_state.as_int() == 42

    hex_state = StateVal(HassState("test.hex", "FF"))
    assert hex_state.as_int(base=16) == 255

    bool_state = StateVal(HassState("test.bool", "on"))
    assert bool_state.as_bool() is True

    round_state = StateVal(HassState("test.round", "3.1415"))
    assert round_state.as_round(precision=2) == pytest.approx(3.14)

    datetime_state = StateVal(HassState("test.datetime", "2024-03-05T06:07:08+00:00"))
    assert datetime_state.as_datetime() == datetime(2024, 3, 5, 6, 7, 8, tzinfo=UTC)

    invalid_state = StateVal(HassState("test.invalid", "invalid"))
    with pytest.raises(ValueError):
        invalid_state.as_float()
    with pytest.raises(ValueError):
        invalid_state.as_int()
    with pytest.raises(ValueError):
        invalid_state.as_bool()
    with pytest.raises(ValueError):
        invalid_state.as_round()
    with pytest.raises(ValueError):
        invalid_state.as_datetime()

    assert invalid_state.as_bool(default=False) is False

    assert invalid_state.as_float(default=1.23) == pytest.approx(1.23)

    assert invalid_state.as_round(default=0) == 0

    fallback_datetime = datetime(1999, 1, 2, 3, 4, 5, tzinfo=UTC)
    assert invalid_state.as_datetime(default=fallback_datetime) == fallback_datetime

    unknown_state = StateVal(HassState("test.unknown", STATE_UNKNOWN))
    assert unknown_state.is_unknown() is True
    assert unknown_state.is_unavailable() is False
    assert unknown_state.has_value() is False

    unavailable_state = StateVal(HassState("test.unavailable", STATE_UNAVAILABLE))
    assert unavailable_state.is_unavailable() is True
    assert unavailable_state.is_unknown() is False
    assert unavailable_state.has_value() is False

    standard_state = StateVal(HassState("test.standard", "ready"))
    assert standard_state.has_value() is True
