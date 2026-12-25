"""Test task.wait_until()."""

import asyncio

import pytest

from custom_components.pyscript.decorators.event import EventTriggerDecorator
from custom_components.pyscript.state import State


@pytest.mark.asyncio
async def test_wait_until_fires_while_starting(pyscript, monkeypatch):
    """A trigger that is still starting when another one fires is stopped too."""
    event_start = EventTriggerDecorator.start

    async def start_after_state_trigger(self):
        pyscript.hass.states.async_set("pyscript.var1", "1")
        await asyncio.sleep(0.01)
        await event_start(self)

    monkeypatch.setattr(EventTriggerDecorator, "start", start_after_state_trigger)
    await pyscript.start("""
@time_trigger("startup")
def func():
    trig = task.wait_until(state_trigger="pyscript.var1 == '1'", event_trigger="test_event")
    pyscript.done = trig["trigger_type"]
""")
    await pyscript.wait_done("state")
    assert "test_event" not in pyscript.hass.bus.async_listeners()


@pytest.mark.asyncio
async def test_wait_until_cancelled_while_starting(pyscript, monkeypatch):
    """Cancelling task.wait_until() while a trigger is starting stops the ones that have started."""

    async def slow_start(self):
        await asyncio.sleep(10)

    monkeypatch.setattr(EventTriggerDecorator, "start", slow_start)
    await pyscript.start("""
def wait():
    task.wait_until(state_trigger="pyscript.var1 == '1'", event_trigger="test_event")

@time_trigger("startup")
def func():
    waiting = task.create(wait)
    task.sleep(0)
    pyscript.done = "waiting"
    task.cancel(waiting)
    task.wait({waiting})
    pyscript.done = "cancelled"
""")
    await pyscript.wait_done("waiting")
    await pyscript.wait_done("cancelled")
    assert not State.notify.get("pyscript.var1")


@pytest.mark.asyncio
async def test_wait_until_shutdown_trigger_cancelled(pyscript):
    """Cancelling task.wait_until() with time_trigger="shutdown" stops the other triggers."""
    await pyscript.start("""
def wait():
    task.wait_until(
        time_trigger=["shutdown", "once(2030/07/01 12:00:00)"], event_trigger="test_event"
    )

@time_trigger("startup")
def func():
    waiting = task.create(wait)
    task.sleep(0.01)
    pyscript.done = "waiting"
    task.cancel(waiting)
    task.wait({waiting})
    pyscript.done = "cancelled"
""")
    await pyscript.wait_done("waiting")
    await pyscript.wait_done("cancelled")
    assert "test_event" not in pyscript.hass.bus.async_listeners()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("args", "trigger_type"),
    [
        ("""state_trigger="pyscript.var1 == '1'", timeout=0""", "state"),
        ("""state_trigger="pyscript.var1 == '1'", timeout=-5""", "state"),
        ("""state_trigger="pyscript.var1 == '2'", timeout=0""", "timeout"),
        ("""event_trigger="test_event", timeout='1e-6'""", "timeout"),
        ("timeout=0", "timeout"),
        ("timeout=None", "none"),
        # its stop() dispatches "shutdown"
        ("""time_trigger=["shutdown", "once(2030/07/01 12:00:00)"], timeout=1e-6""", "timeout"),
    ],
)
async def test_wait_until_timeout(pyscript, args, trigger_type):
    """timeout=0 and a negative timeout only check the state trigger."""
    pyscript.hass.states.async_set("pyscript.var1", "1")
    await pyscript.start(f"""
@time_trigger("startup")
def func():
    pyscript.done = task.wait_until({args})["trigger_type"]
""")
    await pyscript.wait_done(trigger_type)


@pytest.mark.asyncio
async def test_wait_until_bad_timeout(pyscript):
    """A timeout that isn't a number is an error."""
    await pyscript.start("""task.wait_until(event_trigger="test_event", timeout="abc")""")
    await pyscript.wait_exception(ValueError, match="could not convert string to float: 'abc'")
