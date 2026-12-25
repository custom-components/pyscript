"""Test triggers that a module creates for a script."""

import asyncio
import re
from unittest.mock import patch

from mock_open import MockOpen
import pytest

from custom_components.pyscript.const import DOMAIN, FOLDER
from homeassistant.setup import async_setup_component

MODULE = """
# keeps the nested trigger functions alive, so only stopping the script that owns them stops them
KEEP = []

def make_trigger(note):
    @state_trigger("pyscript.go")
    def be_noisy():
        log.info(f"noisy {note}")
    return be_noisy

class NoisyThing:
    def __init__(self, name):
        self.name = name
        self.trigger_func = None
        self.startup()

    def startup(self):
        @state_trigger("pyscript.go")
        def be_noisy():
            log.info(f"thing {self.name}")
        self.trigger_func = be_noisy

def make_outer(note):
    @time_trigger("startup")
    def outer():
        # created while a trigger made by this module for a script runs
        @state_trigger("pyscript.go")
        def be_noisy():
            log.info(f"inner {note}")
        KEEP.append(be_noisy)
    return outer

def spawn(note):
    def body():
        # created in a task this module started for a script
        @state_trigger("pyscript.go")
        def be_noisy():
            log.info(f"task {note}")
        KEEP.append(be_noisy)
    task.create(body)
"""

SCRIPT = """
import trig_mod

rt = []
thing = trig_mod.NoisyThing("ITER")
outer = trig_mod.make_outer("ITER")

@time_trigger("startup")
def startup():
    rt.append(trig_mod.make_trigger("ITER"))
    trig_mod.spawn("ITER")
"""


@pytest.mark.asyncio
async def test_module_triggers_stop_on_reload(hass, caplog):
    """
    Test #281 and #277: a module's trigger functions belong to the script that created them.

    So do the ones created while a module's trigger function for the script runs, or in a task
    the module started for the script.
    """
    conf_dir = hass.config.path(FOLDER)
    file_contents = {
        f"{conf_dir}/modules/trig_mod.py": MODULE,
        f"{conf_dir}/hello.py": SCRIPT.replace("ITER", "a"),
    }
    mock_open = MockOpen()
    for key, value in file_contents.items():
        mock_open[key].read_data = value

    def glob_side_effect(path, recursive=None, root_dir=None, dir_fd=None, include_hidden=False):
        path_re = path.replace("*", "[^/]*").replace(".", "\\.").replace("[^/]*[^/]*/", ".*")
        return [this_path for this_path in file_contents if re.match(path_re, this_path)]

    async def wait_for_counts(counts):
        """Wait until the log has the expected counts, then check no more arrive."""
        for _ in range(100):
            if all(caplog.text.count(msg) >= count for msg, count in counts.items()):
                break
            await asyncio.sleep(0.01)
        await asyncio.sleep(0.1)
        assert {msg: caplog.text.count(msg) for msg in counts} == counts

    with (
        patch("custom_components.pyscript.os.path.isdir", return_value=True),
        patch("custom_components.pyscript.glob.iglob") as mock_glob,
        patch("custom_components.pyscript.source.open", mock_open),
        patch("homeassistant.config.load_yaml_config_file", return_value={"pyscript": {}}),
        patch("custom_components.pyscript.watchdog_start", return_value=None),
        patch("custom_components.pyscript.source.os.path.getmtime", return_value=1000),
        patch("custom_components.pyscript.global_ctx.os_path_isfile") as mock_isfile,
    ):
        mock_isfile.side_effect = lambda arg: arg in file_contents
        mock_glob.side_effect = glob_side_effect
        assert await async_setup_component(hass, "pyscript", {DOMAIN: {}})
        await hass.async_start()
        await hass.async_block_till_done()
        await asyncio.sleep(0.1)

        hass.states.async_set("pyscript.go", "1")
        await wait_for_counts({"noisy a": 1, "thing a": 1, "inner a": 1, "task a": 1})

        file_contents[f"{conf_dir}/hello.py"] = SCRIPT.replace("ITER", "b")
        mock_open[f"{conf_dir}/hello.py"].read_data = file_contents[f"{conf_dir}/hello.py"]
        await hass.services.async_call("pyscript", "reload", {"global_ctx": "file.hello"}, blocking=True)
        await asyncio.sleep(0.1)

        hass.states.async_set("pyscript.go", "2")
        await wait_for_counts(
            {
                "noisy a": 1,
                "thing a": 1,
                "inner a": 1,
                "task a": 1,
                "noisy b": 1,
                "thing b": 1,
                "inner b": 1,
                "task b": 1,
            }
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "decorators",
    [
        '@state_trigger("int(pyscript.var1) > LIMIT", state_check_now=True)',
        '@event_trigger("test_event", "int(pyscript.var1) > LIMIT")',
        '@event_trigger("test_event")\n    @state_active("int(pyscript.var1) > LIMIT")',
    ],
    ids=["state_trigger", "event_trigger", "state_active"],
)
async def test_module_decorator_expression_names(pyscript, decorators):
    """An expression in a module's decorator looks up names in the module, not in the script that applies it."""
    pyscript.hass.states.async_set("pyscript.var1", "5")
    pyscript.add_file(
        "modules/wrappers.py",
        f"""
LIMIT = 3

def wrap(func):
    {decorators}
    def wrapper():
        func()
    return wrapper
""",
    )
    await pyscript.start("""
import wrappers

LIMIT = 100

@wrappers.wrap
def func1():
    pyscript.done = "called"
""")
    pyscript.hass.bus.async_fire("test_event")
    await pyscript.wait_done("called")


@pytest.mark.asyncio
async def test_module_decorator_expression_passed_by_script(pyscript):
    """An expression that a script passes to a module's decorator looks up names in the module too."""
    pyscript.add_file(
        "modules/wrappers.py",
        """
LIMIT = 3

def when(expr):
    def deco(func):
        @event_trigger("test_event", expr)
        def wrapper():
            func()
        return wrapper
    return deco
""",
    )
    await pyscript.start("""
import wrappers

LIMIT = 100

@wrappers.when("int(value) > LIMIT")
def func1():
    pyscript.done = "called"
""")
    pyscript.hass.bus.async_fire("test_event", {"value": "5"})
    await pyscript.wait_done("called")


@pytest.mark.asyncio
async def test_stacked_decorator_expression_names(pyscript):
    """The script's own decorator above a module's one looks up names in the script."""
    pyscript.add_file(
        "modules/wrappers.py",
        """
LIMIT = 3

def wrap(func):
    @event_trigger("module_event", "LIMIT == 3")
    def wrapper(event_type=None):
        func(event_type)
    return wrapper
""",
    )
    await pyscript.start("""
import wrappers

LIMIT = 100

@event_trigger("script_event", "LIMIT == 100")
@wrappers.wrap
def func1(event_type):
    pyscript.done = event_type
""")
    pyscript.hass.bus.async_fire("module_event")
    await pyscript.wait_done("module_event")
    pyscript.hass.bus.async_fire("script_event")
    await pyscript.wait_done("script_event")
