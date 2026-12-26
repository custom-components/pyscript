"""Test the pyscript apps, modules and import features."""

import asyncio
import re
from unittest.mock import patch

from mock_open import MockOpen
import pytest

from custom_components.pyscript.const import DOMAIN, FOLDER
from custom_components.pyscript.global_ctx import GlobalContextMgr
from homeassistant.const import EVENT_STATE_CHANGED
from homeassistant.setup import async_setup_component


@pytest.mark.asyncio
async def test_reload(hass, caplog):
    """Test reload a pyscript module."""

    conf_dir = hass.config.path(FOLDER)

    file_contents = {
        f"{conf_dir}/hello.py": """
import xyz2
from xyz2 import xyz

#
# ensure a regular script doesn't have pyscript.app_config set
#
try:
    x = pyscript.app_config
    assert False
except NameError:
    pass

log.info(f"{__name__} global_ctx={pyscript.get_global_ctx()} xyz={xyz} xyz2.xyz={xyz2.xyz}")

@service
def func1():
    pass
""",
        #
        # This will load, since there is an apps/world config entry
        #
        f"{conf_dir}/apps/world.py": """
from xyz2 import *

log.info(f"{__name__} global_ctx={pyscript.get_global_ctx()} xyz={xyz}")

@service
def func2():
    pass

@time_trigger
def startup():
    log.info(f"{__name__} is starting up")
""",
        #
        # This will load, since there is an apps/world2 config entry
        #
        f"{conf_dir}/apps/world2/__init__.py": """
from .other import *

assert pyscript.config['apps']['world2'] == pyscript.app_config

log.info(f"{__name__} global_ctx={pyscript.get_global_ctx()} var1={pyscript.config['apps']['world2']['var1']}, other_abc={other_abc}")

@service
def func3():
    pass
""",
        f"{conf_dir}/apps/world2/other.py": """
other_abc = 987

log.info(f"{__name__} global_ctx={pyscript.get_global_ctx()}")

#
# ensure a sub file in the app doesn't have pyscript.app_config set
#
try:
    x = pyscript.app_config
    assert False
except NameError:
    pass

@time_trigger("shutdown")
def shutdown(trigger_time=None):
    log.info(f"{__name__} global_ctx={pyscript.get_global_ctx()} shutdown trigger_time={trigger_time}")
""",
        f"{conf_dir}/modules/xyz2/__init__.py": """
from .other import xyz

#
# ensure a module doesn't have pyscript.app_config set
#
try:
    x = pyscript.app_config
    assert False
except NameError:
    pass

log.info(f"modules/xyz2 global_ctx={pyscript.get_global_ctx()};")
""",
        f"{conf_dir}/modules/xyz2/other.py": """
log.info(f"modules/xyz2/other global_ctx={pyscript.get_global_ctx()};")

xyz = 123
""",
        #
        # these shouldn't load since the package takes precedence
        #
        f"{conf_dir}/modules/xyz2.py": """
log.info(f"BOTCH shouldn't load {__name__}")
""",
        f"{conf_dir}/apps/world2.py": """
log.info(f"BOTCH shouldn't load {__name__}")
""",
    }

    mock_open = MockOpen()
    for key, value in file_contents.items():
        mock_open[key].read_data = value

    def isfile_side_effect(arg):
        return arg in file_contents

    def glob_side_effect(path, recursive=None, root_dir=None, dir_fd=None, include_hidden=False):
        result = []
        path_re = path.replace("*", "[^/]*").replace(".", "\\.")
        path_re = path_re.replace("[^/]*[^/]*/", ".*")
        for this_path in file_contents:
            if re.match(path_re, this_path):
                result.append(this_path)
        return result

    conf = {"apps": {"world": {}, "world2": {"var1": 100}}}
    with (
        patch("custom_components.pyscript.os.path.isdir", return_value=True),
        patch("custom_components.pyscript.glob.iglob") as mock_glob,
        patch("custom_components.pyscript.source.open", mock_open),
        patch("homeassistant.util.yaml.loader.open", mock_open),
        patch("homeassistant.config.load_yaml_config_file", return_value={"pyscript": conf}),
        patch("custom_components.pyscript.watchdog_start", return_value=None),
        patch("custom_components.pyscript.source.os.path.getmtime", return_value=1000),
        patch("custom_components.pyscript.global_ctx.os_path_isfile") as mock_isfile,
    ):
        mock_isfile.side_effect = isfile_side_effect
        mock_glob.side_effect = glob_side_effect
        assert await async_setup_component(hass, "pyscript", {DOMAIN: conf})
        await hass.async_start()
        await hass.async_block_till_done()

        notify_q = asyncio.Queue(0)

        async def state_changed(event):
            var_name = event.data["entity_id"]
            if var_name != "pyscript.done":
                return
            value = event.data["new_state"].state
            await notify_q.put(value)

        hass.bus.async_listen(EVENT_STATE_CHANGED, state_changed)

        assert hass.services.has_service("pyscript", "func1")
        assert hass.services.has_service("pyscript", "func2")
        assert hass.services.has_service("pyscript", "func3")

        assert "modules/xyz2 global_ctx=modules.xyz2;" in caplog.text
        assert "modules/xyz2/other global_ctx=modules.xyz2.other;" in caplog.text
        assert "hello global_ctx=file.hello xyz=123 xyz2.xyz=123" in caplog.text
        assert "world2.other global_ctx=apps.world2.other" in caplog.text
        assert "world2 global_ctx=apps.world2 var1=100, other_abc=987" in caplog.text

        #
        # add a new script file
        #
        file_contents[f"{conf_dir}/hello2.py"] = """
log.info(f"{__name__} global_ctx={pyscript.get_global_ctx()};")

@service
def func20():
    pass
"""
        mock_open[f"{conf_dir}/hello2.py"].read_data = file_contents[f"{conf_dir}/hello2.py"]

        #
        # should not load the new script if we reload something else
        #
        await hass.services.async_call("pyscript", "reload", {"global_ctx": "file.hello"}, blocking=True)
        assert not hass.services.has_service("pyscript", "func20")
        assert "hello2 global_ctx=file.hello2;" not in caplog.text

        #
        # should load new file
        #
        await hass.services.async_call("pyscript", "reload", {}, blocking=True)
        assert hass.services.has_service("pyscript", "func20")
        assert "hello2 global_ctx=file.hello2;" in caplog.text

        #
        # delete the script file
        #
        del file_contents[f"{conf_dir}/hello2.py"]

        #
        # should not delete the script file if we reload something else
        #
        await hass.services.async_call("pyscript", "reload", {"global_ctx": "file.hello"}, blocking=True)
        assert hass.services.has_service("pyscript", "func20")

        #
        # should delete the script file
        #
        await hass.services.async_call("pyscript", "reload", {}, blocking=True)
        assert not hass.services.has_service("pyscript", "func20")

        #
        # change a module file and confirm the parent script is reloaded too
        #
        file_contents[f"{conf_dir}/modules/xyz2/other.py"] = """
log.info(f"modules/xyz2/other global_ctx={pyscript.get_global_ctx()};")

xyz = 456
"""
        mock_open[f"{conf_dir}/modules/xyz2/other.py"].read_data = file_contents[
            f"{conf_dir}/modules/xyz2/other.py"
        ]

        await hass.services.async_call("pyscript", "reload", {}, blocking=True)
        assert "hello global_ctx=file.hello xyz=456 xyz2.xyz=456" in caplog.text

        #
        # change the app config
        #
        conf["apps"]["world2"]["var1"] = 200
        await hass.services.async_call("pyscript", "reload", {}, blocking=True)
        assert "world2 global_ctx=apps.world2 var1=200, other_abc=987" in caplog.text
        assert "world2.other global_ctx=apps.world2.other shutdown trigger_time=shutdown" in caplog.text

        #
        # change a module inside an app
        #
        file_contents[f"{conf_dir}/apps/world2/other.py"] = """
other_abc = 654

log.info(f"{__name__} global_ctx={pyscript.get_global_ctx()}")

@time_trigger("shutdown")
def shutdown(trigger_time=None):
    log.info(f"{__name__} global_ctx={pyscript.get_global_ctx()} shutdown_new trigger_time={trigger_time}")
"""
        mock_open[f"{conf_dir}/apps/world2/other.py"].read_data = file_contents[
            f"{conf_dir}/apps/world2/other.py"
        ]
        await hass.services.async_call("pyscript", "reload", {}, blocking=True)
        assert "world2 global_ctx=apps.world2 var1=200, other_abc=654" in caplog.text
        assert "world2.other global_ctx=apps.world2.other shutdown trigger_time=shutdown" in caplog.text

        #
        # now confirm certain files reloaded the correct number of times,
        # and reload everything a few times
        #
        for i in range(3):
            assert caplog.text.count("world global_ctx=apps.world xyz=") == 2 + i
            assert caplog.text.count("world is starting up") == 2 + i
            assert caplog.text.count("world2 global_ctx=apps.world2 var1=") == 3 + i
            assert caplog.text.count("hello global_ctx=file.hello xyz=") == 4 + i
            assert caplog.text.count("modules/xyz2/other global_ctx=modules.xyz2.other") == 2 + i
            assert caplog.text.count("modules/xyz2 global_ctx=modules.xyz2") == 2 + i
            assert (
                caplog.text.count("world2.other global_ctx=apps.world2.other shutdown trigger_time=shutdown")
                == 2
            )
            assert (
                caplog.text.count(
                    "world2.other global_ctx=apps.world2.other shutdown_new trigger_time=shutdown"
                )
                == i
            )
            if i < 2:
                await hass.services.async_call("pyscript", "reload", {"global_ctx": "*"}, blocking=True)
                while caplog.text.count("world is starting up") < 3 + i:
                    await asyncio.sleep(0.001)

        #
        # make sure files that shouldn't load were not loaded
        #
        assert "BOTCH shouldn't load" not in caplog.text

        # Moving an app to a package reloads it, even with the same text and mtime.
        package = f"{conf_dir}/apps/world/__init__.py"
        file_contents[package] = file_contents.pop(f"{conf_dir}/apps/world.py")
        mock_open[package].read_data = file_contents[package]
        caplog.clear()
        await hass.services.async_call("pyscript", "reload", {}, blocking=True)
        assert "world global_ctx=apps.world xyz=" in caplog.text
        assert GlobalContextMgr.get("apps.world").file.name == package


@pytest.mark.asyncio
async def test_reload_modules_that_import_each_other(hass, tmp_path):
    """A changed module reloads everything that imports it, also through a circle of imports."""
    hass.config.config_dir = str(tmp_path)
    (tmp_path / "configuration.yaml").write_text("pyscript:\n")
    modules = tmp_path / FOLDER / "modules"
    modules.mkdir(parents=True)
    (modules / "first.py").write_text("import second, low\n\ndef values():\n    return [low.VALUE]\n")
    (modules / "second.py").write_text(
        "import first, high\n\ndef values():\n    return first.values() + [high.VALUE]\n"
    )
    (modules / "low.py").write_text("VALUE = 1")
    (modules / "high.py").write_text("VALUE = 10")
    (tmp_path / FOLDER / "hello.py").write_text("""
import first, second

@service(supports_response="only")
def get_values():
    return {"first": first.values(), "second": second.values()}
""")

    async def get_values():
        return await hass.services.async_call("pyscript", "get_values", blocking=True, return_response=True)

    with (
        patch("custom_components.pyscript.watchdog_start", return_value=None),
        patch("custom_components.pyscript.install_requirements", return_value=None),
    ):
        assert await async_setup_component(hass, "pyscript", {DOMAIN: {}})
        await hass.async_start()
        await hass.async_block_till_done()
        assert await get_values() == {"first": [1], "second": [1, 10]}

        for name, value in {"low": 2, "high": 20}.items():
            (modules / f"{name}.py").write_text(f"VALUE = {value}")
            await hass.services.async_call("pyscript", "reload", {}, blocking=True)
            low, high = (2, 10) if name == "low" else (2, 20)
            assert await get_values() == {"first": [low], "second": [low, high]}


@pytest.mark.asyncio
async def test_reload_one_context_starts_all_it_loads(hass, tmp_path):
    """Everything that is loaded because one context is reloaded starts running too."""
    service = '@service(supports_response="only")\ndef {}():\n    return {{"value": {}}}\n'
    hass.config.config_dir = str(tmp_path)
    (tmp_path / "configuration.yaml").write_text("pyscript:\n  apps:\n    my_app:\n")
    folder = tmp_path / FOLDER
    (folder / "modules").mkdir(parents=True)
    (folder / "apps" / "my_app").mkdir(parents=True)
    (folder / "modules" / "low.py").write_text("VALUE = 1")
    (folder / "modules" / "high.py").write_text("import low\n\n" + service.format("high", "low.VALUE"))
    (folder / "hello.py").write_text("import high\n\n" + service.format("hello", "high.low.VALUE"))
    (folder / "apps" / "my_app" / "part.py").write_text("VALUE = 1")
    (folder / "apps" / "my_app" / "__init__.py").write_text(
        "from .part import VALUE\n\n" + service.format("my_app", "VALUE")
    )

    async def reload_and_call(global_ctx, *names):
        await hass.services.async_call("pyscript", "reload", {"global_ctx": global_ctx}, blocking=True)
        return [
            (await hass.services.async_call("pyscript", name, blocking=True, return_response=True))["value"]
            for name in names
        ]

    with (
        patch("custom_components.pyscript.watchdog_start", return_value=None),
        patch("custom_components.pyscript.install_requirements", return_value=None),
    ):
        assert await async_setup_component(hass, "pyscript", {DOMAIN: {"apps": {"my_app": None}}})
        await hass.async_start()
        await hass.async_block_till_done()

        # a module, which reloads the module and the script that import it
        (folder / "modules" / "low.py").write_text("VALUE = 2")
        assert await reload_and_call("modules.low", "high", "hello") == [2, 2]

        # a file inside an app, which reloads the app
        (folder / "apps" / "my_app" / "part.py").write_text("VALUE = 3")
        assert await reload_and_call("apps.my_app.part", "my_app") == [3]

        # a script that now imports a module that was not loaded before
        (folder / "modules" / "extra.py").write_text(service.format("extra", "4"))
        (folder / "hello.py").write_text("import extra")
        assert await reload_and_call("file.hello", "extra") == [4]


@pytest.mark.asyncio
async def test_reload_changed_module(pyscript):
    """Reload runs a script again only when it, or a module that it imports, has changed."""
    pyscript.add_file("modules/config.py", "VALUE = 1")
    await pyscript.start("""
import config

pyscript.done = config.VALUE

@event_trigger("test_event")
def on_event(num):
    pyscript.done = f"event {num}, value {config.VALUE}"
""")
    await pyscript.wait_done(1)

    pyscript.add_file("modules/config.py", "VALUE = 2")
    await pyscript.reload()
    await pyscript.wait_done(2)

    pyscript.hass.bus.async_fire("test_event", {"num": 1})
    await pyscript.wait_done("event 1, value 2")

    # nothing has changed: the script doesn't run again, and its trigger keeps running
    await pyscript.reload()
    assert pyscript.done.empty()
    pyscript.hass.bus.async_fire("test_event", {"num": 2})
    await pyscript.wait_done("event 2, value 2")

    await pyscript.reload("file.hello")
    await pyscript.wait_done(2)
