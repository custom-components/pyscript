"""Test pyscript user-defined decorators."""

from ast import literal_eval
import asyncio
from datetime import datetime as dt
import logging
from unittest.mock import mock_open, patch

import pytest

from custom_components.pyscript import decorator_abc
from custom_components.pyscript.const import DOMAIN
from custom_components.pyscript.function import Function
from custom_components.pyscript.global_ctx import GlobalContextMgr
from homeassistant.const import EVENT_HOMEASSISTANT_STARTED, EVENT_STATE_CHANGED
from homeassistant.setup import async_setup_component


async def setup_script(hass, notify_q, now, source):
    """Initialize and load the given pyscript."""
    scripts = [
        f"{hass.config.path('pyscript')}/hello.py",
    ]

    Function.hass = None

    with (
        patch("custom_components.pyscript.os.path.isdir", return_value=True),
        patch("custom_components.pyscript.glob.iglob", return_value=scripts),
        patch("custom_components.pyscript.source.open", mock_open(read_data=source)),
        patch("custom_components.pyscript.decorator_abc.dt_now", return_value=now),
        patch("homeassistant.config.load_yaml_config_file", return_value={}),
        patch("custom_components.pyscript.watchdog_start", return_value=None),
        patch("custom_components.pyscript.source.os.path.getmtime", return_value=1000),
        patch(
            "custom_components.pyscript.install_requirements",
            return_value=None,
        ),
    ):
        assert await async_setup_component(hass, "pyscript", {DOMAIN: {}})

    #
    # I'm not sure how to run the mock all the time, so just force the dt_now()
    # trigger function to return the given list of times in now.
    #
    def return_next_time():
        if isinstance(now, list):
            if len(now) > 1:
                return now.pop(0)
            return now[0]
        return now

    decorator_abc.__dict__["dt_now"] = return_next_time

    if notify_q:

        async def state_changed(event):
            var_name = event.data["entity_id"]
            if var_name != "pyscript.done":
                return
            value = event.data["new_state"].state
            await notify_q.put(value)

        hass.bus.async_listen(EVENT_STATE_CHANGED, state_changed)


async def wait_until_done(notify_q):
    """Wait for the done handshake."""
    return await asyncio.wait_for(notify_q.get(), timeout=4)


@pytest.mark.asyncio
async def test_decorator_errors(hass, caplog):
    """Test decorator syntax and run-time errors."""
    notify_q = asyncio.Queue(0)
    await setup_script(
        hass,
        notify_q,
        [dt(2020, 7, 1, 11, 59, 59, 999999)],
        """
seq_num = 0

def add_startup_trig(func):
    @time_trigger("startup")
    def dec_add_startup_wrapper(*args, **kwargs):
        return func(*args, **kwargs)
    return dec_add_startup_wrapper

def once(func):
    def once_func(*args, **kwargs):
        return func(*args, **kwargs)
    return once_func

def twice(func):
    def twice_func(*args, **kwargs):
        func(*args, **kwargs)
        return func(*args, **kwargs)
    return twice_func

@twice
@add_startup_trig
@twice
def func_startup_sync(trigger_type=None, trigger_time=None):
    global seq_num

    seq_num += 1
    log.info(f"func_startup_sync setting pyscript.done = {seq_num}, trigger_type = {trigger_type}, trigger_time = {trigger_time}")
    pyscript.done = seq_num

trig_list = ["pyscript.var1 == '100'", "pyscript.var1 == '1'"]
@state_trigger(*trig_list)
@once
def func1(**kwargs):
    global seq_num

    seq_num += 1
    pyscript.done = seq_num

@state_trigger("pyscript.var1 == '2'")
@twice
def func2(**kwargs):
    global seq_num

    seq_num += 1
    pyscript.done = seq_num

@state_trigger("pyscript.var1 == '3'")
@twice
@twice
@once
@once
@once
def func3(**kwargs):
    global seq_num

    seq_num += 1
    pyscript.done = seq_num

def repeat(num_times):
    num_times += 0
    def decorator_repeat(func):
        @state_trigger("pyscript.var1 == '4'")
        def wrapper_repeat(*args, **kwargs):
            for _ in range(num_times):
                value = func(*args, **kwargs)
            return value
        return wrapper_repeat
    return decorator_repeat

@repeat(3)
def func4(**kwargs):
    global seq_num

    seq_num += 1
    pyscript.done = seq_num

@state_trigger("pyscript.var1 == '5'")
def func5(value=None):
    global seq_num, startup_test

    seq_num += 1
    pyscript.done = [seq_num, int(value)]

    @add_startup_trig
    def startup_test(**kwargs):
        global seq_num

        seq_num += 1
        pyscript.done = [seq_num, int(value)]

def add_state_trig(value):
    def dec_add_state_trig(func):
        @state_trigger(f"pyscript.var1 == '{value}'")
        def dec_add_state_wrapper(*args, **kwargs):
            return func(*args, **kwargs)
        return dec_add_state_wrapper
    return dec_add_state_trig

@add_state_trig(6)              # same as @state_trigger("pyscript.var1 == '6'")
@add_state_trig(8)              # same as @state_trigger("pyscript.var1 == '8'")
@state_trigger("pyscript.var1 == '10'")
def func6(value, **kwargs):
    global seq_num

    seq_num += 1
    pyscript.done = [seq_num, int(value)]

""",
    )
    seq_num = 0

    # fire event to start triggers, and handshake when they are running
    hass.bus.async_fire(EVENT_HOMEASSISTANT_STARTED)
    for _ in range(4):
        seq_num += 1
        assert literal_eval(await wait_until_done(notify_q)) == seq_num

    hass.states.async_set("pyscript.var1", 0)
    hass.states.async_set("pyscript.var1", 1)
    seq_num += 1
    assert literal_eval(await wait_until_done(notify_q)) == seq_num

    hass.states.async_set("pyscript.var1", 2)
    for _ in range(2):
        seq_num += 1
        assert literal_eval(await wait_until_done(notify_q)) == seq_num

    hass.states.async_set("pyscript.var1", 3)
    for _ in range(4):
        seq_num += 1
        assert literal_eval(await wait_until_done(notify_q)) == seq_num

    hass.states.async_set("pyscript.var1", 4)
    for _ in range(3):
        seq_num += 1
        assert literal_eval(await wait_until_done(notify_q)) == seq_num

    hass.states.async_set("pyscript.var1", 5)
    for _ in range(2):
        seq_num += 1
        assert literal_eval(await wait_until_done(notify_q)) == [seq_num, 5]

    for i in range(3):
        hass.states.async_set("pyscript.var1", 6 + 2 * i)
        seq_num += 1
        assert literal_eval(await wait_until_done(notify_q)) == [seq_num, 6 + 2 * i]


@pytest.mark.asyncio
async def test_unexpected_trigger_kwargs_raise_typeerror(hass, pyscript, caplog):
    """Unexpected kwargs named in the former TRIGGER_KWARGS raise TypeError."""
    await pyscript.start("""
def once(func):
    def wrapper(*args, **kwargs):
        return func(*args, **kwargs)
    return wrapper

@state_trigger("pyscript.door")
@once
def door_changed():
    pyscript.done = f"door {pyscript.door}"

@state_trigger("pyscript.door")
@once
def door_changed_kwargs(**kwargs):
    pyscript.done = f"door_kwargs {pyscript.door}"

def notify(message, title="pyscript"):
    return f"{title}: {message}"

try:
    notify("door open", topic="alerts")
    assert False, "expected TypeError"
except TypeError as exc:
    assert "got an unexpected keyword argument 'topic'" in str(exc)
""")
    hass.states.async_set("pyscript.door", "open")
    await pyscript.wait_done("door_kwargs open")
    await pyscript.wait_exception(TypeError, match="door_changed() got an unexpected keyword argument")


@pytest.mark.asyncio
async def test_trigger_redefined_or_deleted_before_start(pyscript, hass, caplog):
    """Unstarted triggers whose function is gone should be dropped with a warning."""
    with caplog.at_level(logging.WARNING):
        await pyscript.start("""
@state_trigger("pyscript.flag == '1'")
def dup_func():
    pyscript.done = "old"


@state_trigger("pyscript.flag == '1'")
def dup_func():
    pyscript.done = "new"


@state_trigger("pyscript.flag == '1'")
def deleted_func():
    pyscript.done = "deleted"


del deleted_func


@state_trigger("pyscript.flag == '1'")
def reassigned_func():
    pyscript.done = "reassigned"


reassigned_func = 1
""")

    ctx = GlobalContextMgr.get("file.hello")
    assert len(ctx.dms) == 1
    assert ctx.dms_delay_start == set()
    assert "function 'dup_func'" in caplog.text
    assert "function 'deleted_func'" in caplog.text
    assert "function 'reassigned_func'" in caplog.text
    assert caplog.text.count("is no longer referenced") == 3

    hass.states.async_set("pyscript.flag", "1")
    await hass.async_block_till_done()
    assert await pyscript.wait_done() == "new"


@pytest.mark.asyncio
async def test_unstarted_trigger_keeps_reference_semantics(pyscript, hass, caplog):
    """A trigger starts as long as its function is still referenced somewhere."""
    with caplog.at_level(logging.WARNING):
        await pyscript.start("""
@state_trigger("pyscript.flag == '1'")
def kept_in_list():
    pyscript.done = "kept"


kept_refs = [kept_in_list]


@state_trigger("pyscript.flag == '2'")
def aliased_func():
    pyscript.done = "aliased"


alias = aliased_func
del aliased_func


@state_trigger("pyscript.flag == '3'")
def self_assigned():
    pyscript.done = "self"


self_assigned = self_assigned


@state_trigger("pyscript.flag == '4'")
def comprehension_func():
    pyscript.done = "comprehension"


[comprehension_func for comprehension_func in range(2)]


def identity(func):
    return func


@state_trigger("pyscript.flag == '5'")
@identity
def decorated_func():
    pyscript.done = "decorated"
""")

    ctx = GlobalContextMgr.get("file.hello")
    assert len(ctx.dms) == 5
    assert ctx.dms_delay_start == set()
    assert "is no longer referenced" not in caplog.text

    for flag, expected in (
        ("1", "kept"),
        ("2", "aliased"),
        ("3", "self"),
        ("4", "comprehension"),
        ("5", "decorated"),
    ):
        hass.states.async_set("pyscript.flag", flag)
        await hass.async_block_till_done()
        assert await pyscript.wait_done() == expected


@pytest.mark.asyncio
async def test_service_redefined_before_start(pyscript, hass, caplog):
    """Only the last of the services with the same name starts."""
    await pyscript.start("""
@service
def dup():
    pyscript.done = "old"

@service
def dup():
    pyscript.done = "new"
""")
    assert len(GlobalContextMgr.get("file.hello").dms) == 1
    assert "hello.py line 3) is no longer referenced" in caplog.text
    await hass.services.async_call(DOMAIN, "dup", {}, blocking=True)
    assert await pyscript.wait_done() == "new"
