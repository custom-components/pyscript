"""Test pyscript @service decorator."""

import asyncio
import pathlib
from unittest.mock import patch

import pytest
import voluptuous as vol

from custom_components.pyscript.const import DOMAIN
from custom_components.pyscript.decorator import FunctionDecoratorManager
from custom_components.pyscript.decorators.task import TaskUniqueDecorator
from homeassistant import loader
from homeassistant.core import Context
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.service import async_get_all_descriptions


@pytest.mark.asyncio
async def test_service_exists(pyscript, hass):
    """Test discover, compile script and install a service."""
    await pyscript.start("""
@service
def func1():
    pass

# make sure a double definition still keeps the service registered
@service
@service("other.func1_renamed")
def func1():
    pass

def func2():
    pass
""")

    assert hass.services.has_service("pyscript", "func1")
    assert hass.services.has_service("other", "func1_renamed")
    assert hass.services.has_service("pyscript", "reload")
    assert not hass.services.has_service("pyscript", "func2")


@pytest.mark.asyncio
async def test_service_description(pyscript, hass):
    """Test default, docstring, and explicit service descriptions."""
    await pyscript.start("""
@service
def func_no_doc_string(param1=None):
    pass

@service
def func_simple_doc_string(param2=None, param3=None):
    \"\"\"This is func2_simple_doc_string.\"\"\"
    pass

@service
def func_param_kinds(param1, /, param2, trigger_type, *, param3=None, param4, context=None):
    pass

@service
def func_typed(flag: bool = True, count: int = 3, ratio: float | None = None, name: Optional[str] = "x",
               items: list[int] = None, data: dict = None, other: set = None, *, req: int):
    pass

SECRET = "s3cr3t"

@service
def func_defaults(token=SECRET, name="x", scale=1.5, offset=-5, items=[1]):
    pass

@service
def func_yaml_doc_string(param2=None, param3=None):
    \"\"\"yaml
description: This is func_yaml_doc_string.
fields:
  param1:
    description: first argument
    example: 12
  param2:
    description: second argument
    example: 34
\"\"\"
    pass

def register_color(color):
    @service(f"pyscript.text_{color}", description=f"yaml is plain text for {color}")
    def text_color(level: int = 3):
        \"\"\"Not the description.\"\"\"
        pass

    @service(
        f"pyscript.schema_{color}",
        description={"name": f"Set {color}", "description": f"Set the {color} level",
                     "fields": {"level": {"example": 12}}},
    )
    def schema_color(level: int = 3):
        \"\"\"yaml
        description: Not the description.
        \"\"\"
        pass

register_color("red")
register_color("blue")
""")

    integration = loader.Integration(
        hass,
        "custom_components.pyscript",
        pathlib.Path("custom_components/pyscript"),
        {"name": "pyscript", "dependencies": [], "requirements": [], "domain": "automation"},
    )

    with patch(
        "homeassistant.loader.async_get_custom_components",
        return_value={"pyscript": integration},
    ):
        descriptions = (await async_get_all_descriptions(hass))[DOMAIN]

    assert descriptions["func_no_doc_string"]["description"] == "pyscript function func_no_doc_string()"
    assert descriptions["func_no_doc_string"]["fields"] == {"param1": {}}

    assert descriptions["func_simple_doc_string"]["description"] == "This is func2_simple_doc_string."
    assert descriptions["func_simple_doc_string"]["fields"] == {
        "param2": {},
        "param3": {},
    }

    # positional-only parameters can't be passed in service data, keyword-only ones can;
    # the arguments a service call adds itself aren't fields
    assert descriptions["func_param_kinds"]["fields"] == {
        "param2": {"required": True},
        "param3": {},
        "param4": {"required": True},
    }

    # a simple type annotation gives the field a fitting UI input; a simple default value is shown too
    assert descriptions["func_typed"]["fields"] == {
        "flag": {"default": True, "selector": {"boolean": {}}},
        "count": {"default": 3, "selector": {"number": {}}},
        "ratio": {"selector": {"number": {"mode": "box", "step": "any"}}},
        "name": {"default": "x", "selector": {"text": {}}},
        "items": {"selector": {"object": {}}},
        "data": {"selector": {"object": {}}},
        "other": {},
        "req": {"required": True, "selector": {"number": {}}},
    }

    # only a constant default is published, never a computed one (eg: a secret from the config)
    assert descriptions["func_defaults"]["fields"] == {
        "token": {},
        "name": {"default": "x"},
        "scale": {"default": 1.5},
        "offset": {"default": -5},
        "items": {},
    }

    assert descriptions["func_yaml_doc_string"]["description"] == "This is func_yaml_doc_string."
    assert descriptions["func_yaml_doc_string"]["fields"] == {
        "param1": {"description": "first argument", "example": 12},
        "param2": {"description": "second argument", "example": 34},
    }

    for color in ("red", "blue"):
        assert descriptions[f"text_{color}"]["description"] == f"yaml is plain text for {color}"
        assert descriptions[f"text_{color}"]["fields"] == {
            "level": {"default": 3, "selector": {"number": {}}}
        }
        assert descriptions[f"schema_{color}"]["name"] == f"Set {color}"
        assert descriptions[f"schema_{color}"]["description"] == f"Set the {color} level"
        assert descriptions[f"schema_{color}"]["fields"] == {"level": {"example": 12}}


@pytest.mark.asyncio
async def test_service_invalid_description(pyscript):
    """Reject descriptions that aren't strings or dictionaries."""
    await pyscript.start("""
@service(description=123)
def invalid_description():
    pass
""")

    await pyscript.wait_exception(TypeError, match="@service: expected str or dict or None")


@pytest.mark.asyncio
async def test_service_run(pyscript, hass, caplog):
    """Test running a service with keyword arguments."""
    await pyscript.start("""

@service
def func1(arg1=1, arg2=2, context=None):
    x = 1
    x = 2 * x + 3
    log.info(f"this is func1 x = {x}, arg1 = {arg1}, arg2 = {arg2}")
    pyscript.done = [x, arg1, arg2, str(context)]

# registering twice will cause it to be called twice
@service("other.func2")
@service("other.func2")
@service
def func2(**kwargs):
    x = 1
    x = 2 * x + 3
    log.info(f"this is func1 x = {x}, kwargs = {kwargs}")
    has2 = service.has_service("pyscript", "func2")
    has3 = service.has_service("pyscript", "func3")
    del kwargs["context"]
    pyscript.done = [x, kwargs, has2, has3]

@service
def call_service(domain=None, name=None, **kwargs):
    # trigger_type isn't service data; the called service sets its own
    del kwargs["trigger_type"]
    if domain == "pyscript" and name == "func1":
        task.sleep(0)
        pyscript.func1(**kwargs)
    else:
        service.call(domain, name, **kwargs)

""")

    context = Context(user_id="1234", parent_id="5678", id="8901")
    await hass.services.async_call("pyscript", "func1", {}, context=context)
    await pyscript.wait_done([5, 1, 2, str(context)])
    assert "this is func1 x = 5" in caplog.text

    await hass.services.async_call("pyscript", "func1", {"arg1": 10}, context=context)
    await pyscript.wait_done([5, 10, 2, str(context)])

    await hass.services.async_call(
        "pyscript",
        "call_service",
        {"domain": "pyscript", "name": "func1", "arg1": "string1"},
        context=context,
    )
    await pyscript.wait_done([5, "string1", 2, str(context)])

    await hass.services.async_call("pyscript", "func1", {"arg1": "string1", "arg2": 123}, context=context)
    await pyscript.wait_done([5, "string1", 123, str(context)])

    await hass.services.async_call("pyscript", "call_service", {"domain": "pyscript", "name": "func2"})
    await pyscript.wait_done([5, {"trigger_type": "service"}, 1, 0])

    await hass.services.async_call(
        "pyscript",
        "call_service",
        {"domain": "pyscript", "name": "func2", "arg1": "string1"},
    )
    await pyscript.wait_done([5, {"trigger_type": "service", "arg1": "string1"}, 1, 0])

    await hass.services.async_call("pyscript", "func2", {"arg1": "string1", "arg2": 456})
    await pyscript.wait_done([5, {"trigger_type": "service", "arg1": "string1", "arg2": 456}, 1, 0])

    await hass.services.async_call("other", "func2", {"arg1": "string1", "arg2": 123})
    await pyscript.wait_done([5, {"trigger_type": "service", "arg1": "string1", "arg2": 123}, 1, 0])


@pytest.mark.asyncio
async def test_service_reload_error(hass, pyscript, caplog):
    """A builtin service name is refused, pointing at the decorator; the same name in another domain isn't."""
    await pyscript.start("""
@service
def reload():
    pass

@service("pyscript.jupyter_kernel_start")
def func():
    pass

@service("Pyscript.Generate_Stubs")
def func2():
    pass

@service("other.reload")
def func3():
    pass
""")

    for _ in range(3):
        await pyscript.wait_exception(ValueError, match="@service: conflicts with builtin service pyscript.")
    assert "@service: conflicts with builtin service pyscript.generate_stubs" in caplog.text
    assert hass.services.has_service("other", "reload")
    assert (
        """\
    @service
     ^^^^^^^
ValueError: @service: conflicts with builtin service pyscript.reload
"""
    ) in caplog.text
    assert (
        """\
    @service("pyscript.jupyter_kernel_start")
     ~~~~~~~^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^
ValueError: @service: conflicts with builtin service pyscript.jupyter_kernel_start
"""
    ) in caplog.text


@pytest.mark.asyncio
async def test_service_yaml_doc_string_error(pyscript, caplog):
    """Bad yaml in a docstring points at the decorator."""
    await pyscript.start('''
@service
def func():
    """yaml
fields: [
"""
    pass
''')

    await pyscript.wait_exception(ValueError, match="@service: invalid yaml in docstring: ")
    assert (
        """\
    @service
     ^^^^^^^
ValueError: @service: invalid yaml in docstring: """
        in caplog.text
    )


@pytest.mark.asyncio
async def test_service_wrong_arg_type(pyscript, caplog):
    """A non-string service name is an error at the argument, not converted to a string."""
    await pyscript.start("""
@service(1.5)
def func5():
    pass
""")

    await pyscript.wait_exception(TypeError, match="@service: expected str")
    assert (
        """\
    @service(1.5)
             ^^^
TypeError: @service: expected str
"""
    ) in caplog.text


@pytest.mark.asyncio
async def test_service_name_without_domain(pyscript):
    """A service name needs a domain."""
    await pyscript.start("""
@service("func5")
def func5():
    pass
""")

    await pyscript.wait_exception(TypeError, match="@service: argument 1 should be a string with one period")


@pytest.mark.asyncio
async def test_service_undeclared_data_fails_call(pyscript, hass):
    """Undeclared or missing data fails the call before the function runs, as with other HA services."""
    await pyscript.start("""
@service
def set_level(level=None):
    pyscript.done = level

@service
def any_data(**kwargs):
    pyscript.done = kwargs["lvl"]

@service
def needs_level(level, *, unit, trigger_type, context, **kwargs):
    pyscript.done = [level, unit, trigger_type, type(context).__name__]
""")

    # the fixture fails on an unconsumed pyscript.done if a function ran
    with pytest.raises(vol.Invalid, match="not a valid option"):
        await hass.services.async_call("pyscript", "set_level", {"lvl": 5}, blocking=True)
    await hass.services.async_call("pyscript", "any_data", {"lvl": 5}, blocking=True)
    await pyscript.wait_done(5)

    # parameters without a default are required, except the ones the call adds itself; with **kwargs too
    with pytest.raises(vol.Invalid, match="required key not provided at 'level'"):
        await hass.services.async_call("pyscript", "needs_level", {"unit": "%"}, blocking=True)
    with pytest.raises(vol.Invalid, match="required key not provided at 'unit'"):
        await hass.services.async_call("pyscript", "needs_level", {"level": 5}, blocking=True)
    await hass.services.async_call("pyscript", "needs_level", {"level": 5, "unit": "%"}, blocking=True)
    await pyscript.wait_done([5, "%", "service", "Context"])

    # the arguments the call adds itself aren't service data
    for name in ("trigger_type", "context"):
        with pytest.raises(vol.Invalid, match="not a valid option"):
            await hass.services.async_call("pyscript", "set_level", {name: "x"}, blocking=True)


@pytest.mark.asyncio
async def test_service_call_cannot_override_trigger_type_or_context(pyscript, hass):
    """Service data cannot replace the trigger_type and context added by the service call."""
    await pyscript.start("""
@service
def svc(trigger_type=None, context=None, **kwargs):
    pyscript.done = [trigger_type, type(context).__name__, kwargs.get("extra")]
""")
    await hass.services.async_call(
        "pyscript",
        "svc",
        {"trigger_type": "state", "context": "fake", "extra": "ok"},
        blocking=True,
    )
    await pyscript.wait_done(["service", "Context", "ok"])


@pytest.mark.asyncio
async def test_service_ignores_active_decorators(pyscript, hass):
    """@state_active and @time_active skip the function's triggers, but not its service calls."""
    hass.states.async_set("pyscript.enabled", "off")
    await pyscript.start("""
@state_trigger("pyscript.trig")
@state_active("pyscript.enabled == 'on'")
@time_active("range(13:00, 14:00)")
@service(supports_response="optional")
def guarded(x=None, trigger_type=None):
    pyscript.done = [trigger_type, x]
    return {"x": x}
""")

    # the trigger is skipped; the fixture fails on an unconsumed ["state", None]
    hass.states.async_set("pyscript.trig", "1")
    response = await hass.services.async_call(
        "pyscript", "guarded", {"x": 1}, blocking=True, return_response=True
    )
    assert response == {"x": 1}
    await pyscript.wait_done(["service", 1])
    await hass.async_block_till_done()


@pytest.mark.asyncio
async def test_service_with_active_decorator_needs_a_trigger(pyscript, hass):
    """@state_active needs a trigger to apply to, and @service isn't one."""
    await pyscript.start("""
@service
@state_active("pyscript.enabled == 'on'")
def guarded_service():
    pass
""")

    await pyscript.wait_exception(ValueError, match="needs at least one trigger decorator")
    assert not hass.services.has_service("pyscript", "guarded_service")


@pytest.mark.asyncio
async def test_service_task_unique_kill_me(pyscript, hass):
    """@task_unique(kill_me=True) skips a service call while the previous one is running."""
    hass.states.async_set("pyscript.release", "wait")
    await pyscript.start("""
@service
@task_unique("svc_kill_me", kill_me=True)
def slow(n=None):
    pyscript.done = ["started", n]
    task.wait_until(state_trigger="pyscript.release == 'go'")
    pyscript.done = ["finished", n]
""")

    await hass.services.async_call("pyscript", "slow", {"n": 1})
    await pyscript.wait_done(["started", 1])
    # the second call is skipped and returns right away; the fixture fails on an extra ["started", 2]
    await asyncio.wait_for(hass.services.async_call("pyscript", "slow", {"n": 2}, blocking=True), timeout=1)
    hass.states.async_set("pyscript.release", "go")
    await pyscript.wait_done(["finished", 1])


@pytest.mark.asyncio
async def test_service_task_unique_cancelled_call_returns(pyscript, hass):
    """A service call cancelled by a newer @task_unique call returns instead of hanging."""
    await pyscript.start("""
@service
@task_unique("svc_restart")
def restart(n=None):
    pyscript.done = ["started", n]
    if n == 1:
        task.sleep(10)  # still running when the second call cancels it
    pyscript.done = ["finished", n]
""")

    first = hass.async_create_task(hass.services.async_call("pyscript", "restart", {"n": 1}, blocking=True))
    await pyscript.wait_done(["started", 1])
    await hass.services.async_call("pyscript", "restart", {"n": 2}, blocking=True)
    await pyscript.wait_done(["started", 2])
    await pyscript.wait_done(["finished", 2])
    assert await asyncio.wait_for(first, timeout=1) is None


@pytest.mark.asyncio
async def test_service_call_cancelled_before_start_returns(pyscript, hass, monkeypatch):
    """A blocking caller gets an answer when the call task is cancelled before it starts."""
    start_call = FunctionDecoratorManager.start_call

    async def start_and_cancel(self, data):
        await start_call(self, data)
        data.call_task.cancel()

    monkeypatch.setattr(FunctionDecoratorManager, "start_call", start_and_cancel)
    await pyscript.start("""
@service(supports_response="optional")
def never_runs():
    pyscript.done = "ran"
""")

    response = await asyncio.wait_for(
        hass.services.async_call("pyscript", "never_runs", {}, blocking=True, return_response=True),
        timeout=1,
    )
    assert response == {}


@pytest.mark.asyncio
async def test_service_call_handler_error_fails_call(pyscript, hass, monkeypatch):
    """A blocking caller gets an error, instead of hanging, when a call handler raises."""

    async def failing_handle_call(self, data):
        raise RuntimeError("handler failed")

    monkeypatch.setattr(TaskUniqueDecorator, "handle_call", failing_handle_call)
    await pyscript.start("""
@service
@task_unique("svc_handler_error")
def never_runs():
    pyscript.done = "ran"
""")

    with pytest.raises(
        HomeAssistantError, match=r"never_runs\(\) raised RuntimeError: call failed before the function ran"
    ):
        await asyncio.wait_for(
            hass.services.async_call("pyscript", "never_runs", {}, blocking=True), timeout=1
        )


@pytest.mark.asyncio
async def test_service_call_cancelled_by_caller_cancels_function(pyscript, hass):
    """Cancelling a blocking service call (e.g. a restarted script) cancels the function and waits for it."""
    await pyscript.start("""
@service
def slow():
    pyscript.done = "started"
    try:
        task.sleep(10)
    finally:
        task.sleep(0.1)
        pyscript.done = "stopped"
""")

    call = hass.async_create_task(hass.services.async_call("pyscript", "slow", {}, blocking=True))
    await pyscript.wait_done("started")
    call.cancel()
    with pytest.raises(asyncio.CancelledError):
        await call

    # the function is cancelled inside task.sleep(), and the caller is cancelled only once the
    # function's finally block, which awaits too, has finished
    assert not pyscript.done.empty()
    await pyscript.wait_done("stopped")


@pytest.mark.asyncio
async def test_service_no_result_gives_empty_response(pyscript, hass):
    """A function returning nothing gives an empty response when one is requested, like HA scripts."""
    await pyscript.start("""
@service(supports_response="optional")
def no_result():
    pass
""")

    assert await hass.services.async_call("pyscript", "no_result", {}, blocking=True) is None
    response = await hass.services.async_call(
        "pyscript", "no_result", {}, blocking=True, return_response=True
    )
    assert response == {}


@pytest.mark.asyncio
async def test_service_exception_fails_call(pyscript, hass):
    """An exception in the function fails the service call and is still logged by pyscript."""
    await pyscript.start("""
@service
def broken():
    return 1 / 0
""")

    with pytest.raises(HomeAssistantError, match=r"broken\(\) raised ZeroDivisionError") as excinfo:
        await hass.services.async_call("pyscript", "broken", {}, blocking=True)
    assert isinstance(excinfo.value.__cause__, ZeroDivisionError)
    await pyscript.wait_exception(ZeroDivisionError)
