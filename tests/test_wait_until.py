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
    trig = task.wait_until(state_trigger("pyscript.var1 == '1'"), event_trigger("test_event"))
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
    task.wait_until(state_trigger("pyscript.var1 == '1'"), event_trigger("test_event"))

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
        time_trigger("shutdown", "once(2030/07/01 12:00:00)"),
        event_trigger("test_event"),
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
        ("""state_trigger("pyscript.var1 == '1'"), timeout=0""", "state"),
        ("""state_trigger("pyscript.var1 == '1'"), timeout=-5""", "state"),
        ("""state_trigger("pyscript.var1 == '2'"), timeout=0""", "timeout"),
        ("""event_trigger("test_event"), timeout='1e-6'""", "timeout"),
        ("timeout=0", "timeout"),
        ("timeout=None", "none"),
        # its stop() dispatches "shutdown"
        ("""time_trigger("shutdown", "once(2030/07/01 12:00:00)"), timeout=1e-6""", "timeout"),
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
    await pyscript.start("""task.wait_until(event_trigger("test_event"), timeout="abc")""")
    await pyscript.wait_exception(ValueError, match="could not convert string to float: 'abc'")


@pytest.mark.asyncio
async def test_wait_until_same_type_triggers(pyscript):
    """The kwargs tell which of two state triggers fired."""
    pyscript.hass.states.async_set("pyscript.var1", "1")
    await pyscript.start("""
res = task.wait_until(
    state_trigger("pyscript.var1 == '1'", kwargs={"which": "first"}),
    state_trigger("pyscript.var1 == '2'", kwargs={"which": "second"}),
    timeout=10,
)
pyscript.done = res["which"]
""")
    await pyscript.wait_done("first")


@pytest.mark.asyncio
async def test_wait_until_shared_trigger(pyscript):
    """Two tasks can wait on the same trigger and both receive each matching event."""
    await pyscript.start("""
trigger = event_trigger("test_event", "arg1 == 1")

def wait(name):
    for i in range(2):
        res = task.wait_until(trigger, __test_handshake__=["pyscript.done2", f"{name}{i}"])
        pyscript.done = f"{name}{i} {res['trigger_type']} {res['arg2']}"

@time_trigger("startup")
def func1():
    wait("a")

@time_trigger("startup")
def func2():
    wait("b")
""")
    for i in range(2):
        assert sorted([await pyscript.wait_done2(), await pyscript.wait_done2()]) == [f"a{i}", f"b{i}"]
        pyscript.hass.bus.async_fire("test_event", {"arg1": 2, "arg2": i})
        pyscript.hass.bus.async_fire("test_event", {"arg1": 1, "arg2": i})
        assert sorted([await pyscript.wait_done(), await pyscript.wait_done()]) == [
            f"a{i} event {i}",
            f"b{i} event {i}",
        ]


@pytest.mark.asyncio
async def test_trigger_wait_until(pyscript):
    """A single trigger waits with its own wait_until(), with or without a timeout."""
    pyscript.hass.states.async_set("pyscript.var1", "1")
    await pyscript.start("""
first = state_trigger("pyscript.var1 == '1'", kwargs={"extra": 5}).wait_until()
timed_out = state_trigger("pyscript.var1 == '2'").wait_until(0)
res = state_trigger("pyscript.var1 == '1'").wait_until(timeout=10)
pyscript.done = [first, timed_out, res]
""")
    await pyscript.wait_done(
        [{"trigger_type": "state", "extra": 5}, {"trigger_type": "timeout"}, {"trigger_type": "state"}]
    )


@pytest.mark.asyncio
async def test_wait_until_trigger_names(pyscript):
    """A trigger's expression looks up names in the file that makes the trigger, wherever it's waited on."""
    pyscript.hass.states.async_set("pyscript.var1", "5")
    pyscript.add_file(
        "modules/helper.py",
        """
LIMIT = 3
trigger = state_trigger("int(pyscript.var1) > LIMIT")

def wait(trig):
    return trig.wait_until(1e-6)
""",
    )
    await pyscript.start("""
import helper

LIMIT = 100
trigger = state_trigger("int(pyscript.var1) > LIMIT")

pyscript.done = [helper.trigger.wait_until()["trigger_type"], helper.wait(trigger)["trigger_type"]]
""")
    await pyscript.wait_done(["state", "timeout"])


@pytest.mark.asyncio
async def test_wait_until_trigger_repr(pyscript):
    """A trigger shows the call that made it."""
    await pyscript.start("""
pyscript.done = str(event_trigger('test_event', 'arg1 == 1', kwargs={'extra': 5}))
""")
    await pyscript.wait_done("event_trigger('test_event', 'arg1 == 1', kwargs={'extra': 5})")


@pytest.mark.asyncio
async def test_wait_until_indirect_call(pyscript):
    """task.wait_until() works in a new task, with the names of the file that makes the task, and in a partial."""
    pyscript.hass.states.async_set("pyscript.var1", "5")
    pyscript.add_file("modules/helper.py", "LIMIT = 3\nwait = task.wait_until\n")
    await pyscript.start("""
import functools
from helper import wait

LIMIT = 100
waiting = task.create(wait, state_trigger="int(pyscript.var1) < LIMIT", timeout=1)
task.wait({waiting})
partial = functools.partial(task.wait_until, state_trigger("pyscript.var1 == '5'"))
pyscript.done = [waiting.result()["trigger_type"], partial(timeout=1)["trigger_type"]]
""")
    await pyscript.wait_done(["state", "state"])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "code",
    [
        "task.wait_until(trigger, timeout=5)",
        "trigger.wait_until(5)",
    ],
    ids=["task", "trigger"],
)
async def test_wait_until_trigger_owner(pyscript, code):
    """What a trigger's expression creates belongs to the script that waits, even if a module has the trigger."""
    pyscript.hass.states.async_set("pyscript.var1", "1")
    pyscript.add_file(
        "modules/helper.py",
        """
handlers = []

def add_handler():
    @event_trigger("nested_event")
    def handler():
        pass
    handlers.append(handler)
    return True

trigger = state_trigger("pyscript.var1 == '1' and add_handler()")
""",
    )
    await pyscript.start(f"""
from helper import trigger

{code}
pyscript.done = 1
""")
    await pyscript.wait_done(1)
    assert "nested_event" in pyscript.hass.bus.async_listeners()

    pyscript.add_file("hello.py", "")
    await pyscript.reload()
    assert "nested_event" not in pyscript.hass.bus.async_listeners()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("call", "exc_type", "match"),
    [
        (
            "task.wait_until(state_trigger('pyscript.var1'), time_trigger='once(12:00)')",
            ValueError,
            "Unknown arguments: {'time_trigger'}",
        ),
        (
            "task.wait_until(state_trigger('pyscript.var1'), 5)",
            TypeError,
            "positional arguments must be triggers, not 'int'",
        ),
        (
            "tt = time_trigger\n@tt\ndef func():\n    pass",
            TypeError,
            "can't be used as a decorator under another name",
        ),
        (
            "task.wait_until(event_trigger=[event_trigger('test_event')])",
            TypeError,
            "takes triggers as positional arguments",
        ),
        (
            "state_trigger('pyscript.var1').wait_until(time_trigger('once(12:00)'))",
            TypeError,
            "takes a timeout, not a trigger",
        ),
        (
            "task.wait_until(sentence_trigger('hello'))",
            NameError,
            "name 'sentence_trigger' is not defined",
        ),
    ],
)
async def test_wait_until_trigger_errors(pyscript, caplog, call, exc_type, match):
    """Bad arguments to task.wait_until() with triggers raise clear errors, without pyscript's internals."""
    await pyscript.start(call)
    await pyscript.wait_exception(exc_type, match=match)
    assert not any("decorator.py" in msg for msg in caplog.messages)


@pytest.mark.asyncio
async def test_wait_until_legacy_positional_arguments(pyscript, caplog):
    """The old positional arguments still work, with a warning."""
    pyscript.hass.states.async_set("pyscript.var1", "1")
    await pyscript.start("""
pyscript.done = task.wait_until("pyscript.var1 == '1'", True, timeout=10)
""")
    await pyscript.wait_done({"trigger_type": "state"})
    assert (
        "Ambiguous positional arguments in task.wait_until(\"pyscript.var1 == '1'\", True); pass triggers instead"
        in caplog.text
    )


@pytest.mark.asyncio
async def test_wait_until_keyword_form(pyscript):
    """The earlier form, with the triggers as keyword arguments, still works."""
    pyscript.hass.states.async_set("pyscript.var1", "1")
    await pyscript.start("""
# a list is the decorator args; state_hold and kwargs go to every trigger that takes them
res1 = task.wait_until(state_trigger=["False", "pyscript.var1 == '1'"], state_hold=1e-6, kwargs={"extra": 5}, timeout=10)
# now() is 1usec before noon, so the time trigger fires at noon
res2 = task.wait_until(time_trigger="once(2020/07/01 12:00:00)", state_trigger="pyscript.var1 == '2'", kwargs={"extra": 6})
res3 = task.wait_until(state_trigger="pyscript.var1 == '2'", timeout=1e-6)
pyscript.done = [res1, [res2["trigger_type"], res2["extra"]], res3]
""")
    await pyscript.wait_done(
        [
            {"trigger_type": "state", "extra": 5},
            ["time", 6],
            {"trigger_type": "timeout"},
        ]
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "call",
    [
        "make('int(pyscript.var1) < LIMIT').wait_until(5)",
        "wait(state_trigger='int(pyscript.var1) < LIMIT', timeout=5)",
    ],
    ids=["trigger", "keyword"],
)
async def test_wait_until_names_from_module(pyscript, call):
    """An expression uses the names of the file where the call is written, not where its function's name is kept."""
    pyscript.hass.states.async_set("pyscript.var1", "5")
    pyscript.add_file(
        "modules/helper.py",
        """
LIMIT = 3
make = state_trigger
wait = task.wait_until""",
    )
    await pyscript.start(f"""
from helper import make, wait

LIMIT = 100
pyscript.done = {call}["trigger_type"]
""")
    await pyscript.wait_done("state")
