"""Component to allow running Python scripts."""

import asyncio
from collections.abc import Awaitable, Callable, Mapping
import glob
import ipaddress
import json
import logging
import os
from os import makedirs as os_makedirs
from os.path import isdir as os_path_isdir
import shutil
import time
import traceback
from types import ModuleType
from typing import Any

from watchdog.events import DirModifiedEvent, FileSystemEvent, FileSystemEventHandler
import watchdog.observers
from watchdog.observers.api import BaseObserver

from homeassistant.config import async_hass_config_yaml
from homeassistant.config_entries import SOURCE_IMPORT, ConfigEntry
from homeassistant.const import (
    EVENT_HOMEASSISTANT_STARTED,
    EVENT_HOMEASSISTANT_STOP,
    EVENT_STATE_CHANGED,
    SERVICE_RELOAD,
)
from homeassistant.core import Event as HAEvent, HomeAssistant, ServiceCall, SupportsResponse
from homeassistant.exceptions import HomeAssistantError
import homeassistant.helpers.config_validation as cv
from homeassistant.helpers.event import EventStateChangedData
from homeassistant.helpers.restore_state import DATA_RESTORE_STATE
from homeassistant.helpers.service import async_register_admin_service
from homeassistant.helpers.typing import ConfigType, NoEventData
from homeassistant.loader import bind_hass

from .const import (
    CONF_ALLOW_ALL_IMPORTS,
    CONF_HASS_IS_GLOBAL,
    CONF_JUPYTER_BIND_ADDRESS,
    CONF_LEGACY_DECORATORS,
    CONFIG_ENTRY,
    CONFIG_ENTRY_OLD,
    DOMAIN,
    FOLDER,
    LOGGER_PATH,
    REQUIREMENTS_FILE,
    SERVICE_GENERATE_STUBS,
    SERVICE_JUPYTER_KERNEL_START,
    STORAGE,
    UNSUB_LISTENERS,
    WATCHDOG_TASK,
)
from .decorator import DecoratorRegistry
from .eval import AstEval
from .function import Function
from .global_ctx import GlobalContext, GlobalContextMgr
from .jupyter_kernel import Kernel
from .requirements import install_requirements
from .state import State, StateVal
from .storage import Storage
from .stubs.generator import StubsGenerator
from .task_functions import TaskFunctions

try:
    import probatio as vol
except ImportError:  # HA < 2026.9
    import voluptuous as vol  # type: ignore[no-redef]

_LOGGER = logging.getLogger(LOGGER_PATH)

# pyscript's own services run code or change files, so only admin users can call them; their
# fields aren't checked here, as before
ADMIN_SERVICE_SCHEMA = vol.Schema({}, extra=vol.ALLOW_EXTRA)

# the key protects the kernel's ports, so it can't be empty
JUPYTER_KERNEL_START_SCHEMA = vol.Schema(
    {vol.Required("key"): vol.All(cv.string, vol.Length(min=1))}, extra=vol.ALLOW_EXTRA
)

PYSCRIPT_SCHEMA = vol.All(
    cv.removed(CONF_LEGACY_DECORATORS, raise_if_present=False),
    vol.Schema(
        {
            vol.Optional(CONF_ALLOW_ALL_IMPORTS, default=False): cv.boolean,
            vol.Optional(CONF_HASS_IS_GLOBAL, default=False): cv.boolean,
            vol.Optional(CONF_JUPYTER_BIND_ADDRESS): vol.All(
                cv.string, vol.Coerce(ipaddress.ip_address, msg="expected an IP address"), vol.Coerce(str)
            ),
        },
        extra=vol.ALLOW_EXTRA,
    ),
)

CONFIG_SCHEMA = vol.Schema({DOMAIN: PYSCRIPT_SCHEMA}, extra=vol.ALLOW_EXTRA)


def _relative_script_path(path: str, root: str, path_module: ModuleType = os.path) -> str:
    """Return a slash-separated path relative to the pyscript root."""
    return path_module.relpath(path, root).replace(path_module.sep, "/")


def _is_requirements_file(path: str, path_module: ModuleType = os.path) -> bool:
    """Match a requirements file using the host path rules."""
    return path_module.basename(path) == REQUIREMENTS_FILE


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Component setup, run import config flow for each entry in config."""
    await restore_state(hass)
    if DOMAIN in config:
        hass.async_create_task(
            hass.config_entries.flow.async_init(
                DOMAIN, context={"source": SOURCE_IMPORT}, data=config[DOMAIN]
            )
        )

    return True


async def restore_state(hass: HomeAssistant) -> None:
    """Restores the persisted pyscript state."""
    # this is a hack accessing hass internals; should re-implement using RestoreEntity
    # if hass internals change, log the error rather than failing pyscript setup
    try:
        restore_data = hass.data[DATA_RESTORE_STATE]
        # Home Assistant 2026.11 split last_states by entity id and by registry id;
        # pyscript states have no registry entry
        last_states = getattr(restore_data, "last_states_by_entity_id", None)
        if last_states is None:
            last_states = restore_data.last_states  # type: ignore[attr-defined]  # HA < 2026.11
        for entity_id, value in last_states.items():
            if entity_id.startswith("pyscript."):
                last_state = value.state
                hass.states.async_set(entity_id, last_state.state, last_state.attributes)
    except Exception as exc:
        _LOGGER.error("Unable to restore persisted pyscript state variables: %s", exc)


async def update_yaml_config(hass: HomeAssistant, config_entry: ConfigEntry) -> bool:
    """Update the yaml config."""
    try:
        conf = await async_hass_config_yaml(hass)
    except HomeAssistantError as err:
        _LOGGER.error(err)
        return False

    config = PYSCRIPT_SCHEMA(conf.get(DOMAIN, {}))

    #
    # If data in config doesn't match config entry, trigger a config import
    # so that the config entry can get updated
    #
    if config != config_entry.data:
        await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_IMPORT}, data=config)

    #
    # if hass_is_global or allow_all_imports have changed, we need to reload all scripts
    # since they affect all scripts
    #
    config_save = {
        param: config_entry.data.get(param, False) for param in [CONF_HASS_IS_GLOBAL, CONF_ALLOW_ALL_IMPORTS]
    }
    if DOMAIN not in hass.data:
        hass.data.setdefault(DOMAIN, {})
    if CONFIG_ENTRY_OLD in hass.data[DOMAIN]:
        old_entry = hass.data[DOMAIN][CONFIG_ENTRY_OLD]
        hass.data[DOMAIN][CONFIG_ENTRY_OLD] = config_save
        for param in [CONF_HASS_IS_GLOBAL, CONF_ALLOW_ALL_IMPORTS]:
            if old_entry.get(param, False) != config_entry.data.get(param, False):
                return True
    hass.data[DOMAIN][CONFIG_ENTRY_OLD] = config_save
    return False


def start_global_contexts(global_ctx_only: str | None = None) -> None:
    """Start all the file and apps global contexts."""
    start_list = []
    for global_ctx_name, global_ctx in GlobalContextMgr.items():
        idx = global_ctx_name.find(".")
        if idx < 0 or global_ctx_name[0:idx] not in {"file", "apps", "modules", "scripts"}:
            continue
        if global_ctx_only is not None and global_ctx_only != "*":
            if global_ctx_name != global_ctx_only and not global_ctx_name.startswith(global_ctx_only + "."):
                continue
        global_ctx.set_auto_start(True)
        start_list.append(global_ctx)
    for global_ctx in start_list:
        global_ctx.start()


async def watchdog_start(
    hass: HomeAssistant,
    pyscript_folder: str,
    reload_scripts_handler: Callable[[ServiceCall | None], Awaitable[None]],
) -> None:
    """Start watchdog thread to look for changed files in pyscript_folder."""
    if WATCHDOG_TASK in hass.data[DOMAIN]:
        return

    class WatchDogHandler(FileSystemEventHandler):
        """Class for handling watchdog events."""

        def __init__(
            self, watchdog_q: asyncio.Queue[FileSystemEvent], observer: BaseObserver, path: str
        ) -> None:
            self.watchdog_q = watchdog_q
            self._observer = observer
            self._observer.schedule(self, path, recursive=True)
            if not hass.is_running:
                hass.bus.listen_once(EVENT_HOMEASSISTANT_STARTED, self.startup)
            else:
                self.startup(None)

            hass.bus.listen_once(EVENT_HOMEASSISTANT_STOP, self.shutdown)
            _LOGGER.debug("watchdog init path=%s", path)

        def startup(self, event: HAEvent[NoEventData] | None) -> None:
            """Start the observer."""
            _LOGGER.debug("watchdog startup")
            self._observer.start()

        def shutdown(self, event: HAEvent[NoEventData] | None) -> None:
            """Stop the observer."""
            self._observer.stop()
            self._observer.join()
            _LOGGER.debug("watchdog shutdown")

        def process(self, event: FileSystemEvent) -> None:
            """Send watchdog events to main loop task."""
            _LOGGER.debug("watchdog process(%s)", event)
            hass.loop.call_soon_threadsafe(self.watchdog_q.put_nowait, event)

        def on_modified(self, event: FileSystemEvent) -> None:
            """File modified."""
            self.process(event)

        def on_moved(self, event: FileSystemEvent) -> None:
            """File moved."""
            self.process(event)

        def on_created(self, event: FileSystemEvent) -> None:
            """File created."""
            self.process(event)

        def on_deleted(self, event: FileSystemEvent) -> None:
            """File deleted."""
            self.process(event)

    async def task_watchdog(watchdog_q: asyncio.Queue[FileSystemEvent]) -> None:
        def check_event(event: FileSystemEvent, do_reload: bool) -> bool:
            """Check if event should trigger a reload."""
            if event.is_directory:
                # don't reload if it's just a directory modified
                if isinstance(event, DirModifiedEvent):
                    return do_reload
                return True
            # only reload if it's a script, yaml, or requirements.txt file
            # also check dest_path: atomic saves (tempfile + os.replace) surface
            # as a moved event whose src_path is an unrelated temp name
            paths = (os.fsdecode(event.src_path), os.fsdecode(event.dest_path))
            for valid_suffix in [".py", ".yaml"]:
                if any(path.endswith(valid_suffix) for path in paths):
                    return True
            if any(_is_requirements_file(path) for path in paths):
                return True
            return do_reload

        while True:
            try:
                #
                # since some file/dir changes create multiple events, we consume all
                # events in a small window; first wait indefinitely for next event
                #
                do_reload = check_event(await watchdog_q.get(), False)
                #
                # now consume all additional events with 50ms timeout or 500ms elapsed
                #
                t_start = time.monotonic()
                while time.monotonic() - t_start < 0.5:
                    try:
                        do_reload = check_event(
                            await asyncio.wait_for(watchdog_q.get(), timeout=0.05), do_reload
                        )
                    except TimeoutError:
                        break
                if do_reload:
                    await reload_scripts_handler(None)

            except asyncio.CancelledError:
                raise
            except Exception:
                _LOGGER.error("task_watchdog: got exception %s", traceback.format_exc(-1))

    watchdog_q: asyncio.Queue[FileSystemEvent] = asyncio.Queue(0)
    observer = watchdog.observers.Observer()
    if observer is not None:
        # don't run watchdog when we are testing (Observer() patches to None)
        #
        # not a Function task: scripts reloaded by this task run their preamble in it,
        # and task.unique() there must not let a user function cancel this task
        #
        hass.data[DOMAIN][WATCHDOG_TASK] = hass.async_create_background_task(
            task_watchdog(watchdog_q), "pyscript watchdog"
        )

        await hass.async_add_executor_job(WatchDogHandler, watchdog_q, observer, pyscript_folder)
        _LOGGER.debug("watchdog started job and task folder=%s", pyscript_folder)


async def async_migrate_entry(hass: HomeAssistant, config_entry: ConfigEntry) -> bool:
    """Migrate an old config entry."""
    if config_entry.version > 1:
        # downgrade from a newer major version
        return False
    if config_entry.minor_version < 2:
        # 1.2: the legacy_decorators option was removed
        data = {key: val for key, val in config_entry.data.items() if key != CONF_LEGACY_DECORATORS}
        hass.config_entries.async_update_entry(config_entry, data=data, minor_version=2)
    return True


async def async_setup_entry(hass: HomeAssistant, config_entry: ConfigEntry) -> bool:
    """Initialize the pyscript config entry."""
    global_ctx_only = None
    doing_reload = False
    if Function.hass:
        #
        # reload yaml if this isn't the first time (ie, on reload)
        #
        doing_reload = True
        if await update_yaml_config(hass, config_entry):
            global_ctx_only = "*"

    Function.init(hass)
    State.init(hass)
    State.register_functions()
    TaskFunctions.register_functions()
    GlobalContextMgr.init()
    DecoratorRegistry.init(hass)

    pyscript_folder = hass.config.path(FOLDER)
    if not await hass.async_add_executor_job(os_path_isdir, pyscript_folder):
        _LOGGER.debug("Folder %s not found in configuration folder, creating it", FOLDER)
        await hass.async_add_executor_job(os_makedirs, pyscript_folder)

    hass.data.setdefault(DOMAIN, {})
    if STORAGE not in hass.data[DOMAIN]:
        hass.data[DOMAIN][STORAGE] = await Storage.async_load(hass)
    hass.data[DOMAIN][STORAGE].register_functions()
    hass.data[DOMAIN][CONFIG_ENTRY] = config_entry
    hass.data[DOMAIN][UNSUB_LISTENERS] = []

    State.set_pyscript_config(config_entry.data)

    await install_requirements(hass, config_entry, pyscript_folder)
    await load_scripts(hass, config_entry.data, global_ctx_only=global_ctx_only)

    async def reload_scripts_handler(call: ServiceCall | None) -> None:
        """Handle reload service calls."""
        _LOGGER.debug("reload: yaml, reloading scripts, and restarting")

        global_ctx_only = call.data.get("global_ctx", None) if call else None

        if await update_yaml_config(hass, config_entry):
            global_ctx_only = "*"
        State.set_pyscript_config(config_entry.data)

        await State.get_service_params()

        await install_requirements(hass, config_entry, pyscript_folder)
        await load_scripts(hass, config_entry.data, global_ctx_only=global_ctx_only)

        start_global_contexts(global_ctx_only=global_ctx_only)

    async_register_admin_service(hass, DOMAIN, SERVICE_RELOAD, reload_scripts_handler, ADMIN_SERVICE_SCHEMA)

    async def generate_stubs_service(call: ServiceCall) -> dict[str, Any]:
        """Generate pyscript IDE stub files."""

        generator = StubsGenerator(hass)
        generated_body = await generator.build()
        stubs_path = os.path.join(hass.config.path(FOLDER), "modules", "stubs")

        def write_stubs(path: str) -> dict[str, Any]:
            res: dict[str, Any] = {}
            try:
                os.makedirs(path, exist_ok=True)

                builtins_path = os.path.join(os.path.dirname(__file__), "stubs", "pyscript_builtins.py")
                shutil.copy2(builtins_path, path)

                gen_path = os.path.join(path, "pyscript_generated.py")
                with open(gen_path, "w", encoding="utf-8") as f:
                    f.write(generated_body)
                res["status"] = "OK"
                return res
            except Exception as e:
                _LOGGER.exception("Stubs generation failed: %s", e)
                res["status"] = "Error"
                res["exception"] = str(e)
                res["message"] = "Check pyscript logs"
                return res

        result = await hass.async_add_executor_job(write_stubs, stubs_path)

        if generator.ignored_identifiers:
            result["ignored_identifiers"] = sorted(generator.ignored_identifiers)

        if result["status"] == "OK":
            _LOGGER.info("Pyscript stubs generated to %s", stubs_path)

        return result

    async_register_admin_service(
        hass,
        DOMAIN,
        SERVICE_GENERATE_STUBS,
        generate_stubs_service,
        ADMIN_SERVICE_SCHEMA,
        supports_response=SupportsResponse.ONLY,
    )

    async def jupyter_kernel_start(call: ServiceCall) -> dict:
        """Handle Jupyter kernel start call."""
        _LOGGER.debug(
            "service call to jupyter_kernel_start: %s", {k: v for k, v in call.data.items() if k != "key"}
        )

        global_ctx_name = GlobalContextMgr.new_name("jupyter_")
        global_ctx = GlobalContext(
            global_ctx_name, global_sym_table={"__name__": global_ctx_name}, manager=GlobalContextMgr
        )
        global_ctx.set_auto_start(True)
        GlobalContextMgr.set(global_ctx_name, global_ctx)

        ast_ctx = AstEval(global_ctx_name, global_ctx)
        Function.install_ast_funcs(ast_ctx)
        bind_address = hass.data[DOMAIN][CONFIG_ENTRY].data.get(CONF_JUPYTER_BIND_ADDRESS)
        kernel = Kernel(call.data, ast_ctx, global_ctx, global_ctx_name, bind_address=bind_address)
        await kernel.session_start()

        # older kernels look for this state var
        if "state_var" in call.data:
            hass.states.async_set(call.data["state_var"], json.dumps(kernel.get_ports()))

            def state_var_remove():
                hass.states.async_remove(call.data["state_var"])

            kernel.set_session_cleanup_callback(state_var_remove)

        # newer kernels use the service response
        return {"ports": kernel.get_ports()}

    async_register_admin_service(
        hass,
        DOMAIN,
        SERVICE_JUPYTER_KERNEL_START,
        jupyter_kernel_start,
        JUPYTER_KERNEL_START_SCHEMA,
        supports_response=SupportsResponse.OPTIONAL,
    )

    async def state_changed(event: HAEvent[EventStateChangedData]) -> None:
        var_name = event.data["entity_id"]
        if new_state := event.data.get("new_state"):
            new_val = StateVal(new_state)
        else:
            # state variable has been deleted
            new_val = None

        if old_state := event.data.get("old_state"):
            old_val = StateVal(old_state)
        else:
            # no previous state
            old_val = None

        new_vars = {var_name: new_val, f"{var_name}.old": old_val}
        func_args = {
            "trigger_type": "state",
            "var_name": var_name,
            "value": new_val,
            "old_value": old_val,
            "context": event.context,
        }
        await State.update(new_vars, func_args)

    async def hass_started(event: HAEvent) -> None:
        _LOGGER.debug("starting global contexts")
        await State.get_service_params()
        start_global_contexts()

    async def hass_stop(event: HAEvent) -> None:
        if WATCHDOG_TASK in hass.data[DOMAIN]:
            Function.reaper_cancel(hass.data[DOMAIN][WATCHDOG_TASK])
            del hass.data[DOMAIN][WATCHDOG_TASK]

        _LOGGER.debug("stopping global contexts")
        await unload_scripts(unload_all=True)
        # sync with waiter, and then tell waiter and reaper tasks to exit
        await Function.waiter_sync()
        await Function.waiter_stop()
        await Function.reaper_stop()

    # Store callbacks to event listeners so we can unsubscribe on unload
    _LOGGER.debug("adding state_changed listener")
    hass.data[DOMAIN][UNSUB_LISTENERS].append(hass.bus.async_listen(EVENT_STATE_CHANGED, state_changed))
    hass.data[DOMAIN][UNSUB_LISTENERS].append(
        hass.bus.async_listen(EVENT_HOMEASSISTANT_STARTED, hass_started)
    )
    hass.data[DOMAIN][UNSUB_LISTENERS].append(hass.bus.async_listen(EVENT_HOMEASSISTANT_STOP, hass_stop))

    await watchdog_start(hass, pyscript_folder, reload_scripts_handler)

    if doing_reload:
        start_global_contexts(global_ctx_only="*")

    return True


async def async_unload_entry(hass: HomeAssistant, config_entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    _LOGGER.info("Unloading all scripts")
    await unload_scripts(unload_all=True)

    for unsub_listener in hass.data[DOMAIN][UNSUB_LISTENERS]:
        unsub_listener()
    hass.data[DOMAIN][UNSUB_LISTENERS] = []

    # sync with waiter, and then tell waiter and reaper tasks to exit
    await Function.waiter_sync()
    await Function.waiter_stop()
    await Function.reaper_stop()

    return True


async def unload_scripts(global_ctx_only: str | None = None, unload_all: bool = False) -> None:
    """Unload all scripts from GlobalContextMgr with given name prefixes."""
    ctx_delete = {}
    for global_ctx_name, global_ctx in GlobalContextMgr.items():
        if not unload_all:
            idx = global_ctx_name.find(".")
            if idx < 0 or global_ctx_name[0:idx] not in {"file", "apps", "modules", "scripts"}:
                continue
        if global_ctx_only is not None:
            if global_ctx_name != global_ctx_only and not global_ctx_name.startswith(global_ctx_only + "."):
                continue
        global_ctx.stop()
        ctx_delete[global_ctx_name] = global_ctx
    for global_ctx_name, global_ctx in ctx_delete.items():
        GlobalContextMgr.delete(global_ctx_name)
    await Function.waiter_sync()


@bind_hass
async def load_scripts(
    hass: HomeAssistant, config_data: Mapping[str, Any], global_ctx_only: str | None = None
) -> None:
    """Load all python scripts in FOLDER."""

    class SourceFile:
        """Class for information about a source file."""

        def __init__(
            self,
            global_ctx_name=None,
            file_path=None,
            rel_path=None,
            rel_import_path=None,
            fq_mod_name=None,
            check_config=None,
            app_config=None,
            source=None,
            mtime=None,
            autoload=None,
        ):
            self.global_ctx_name = global_ctx_name
            self.file_path = file_path
            self.rel_path = rel_path
            self.rel_import_path = rel_import_path
            self.fq_mod_name = fq_mod_name
            self.check_config = check_config
            self.app_config = app_config
            self.source = source
            self.mtime = mtime
            self.autoload = autoload
            self.force = False

    pyscript_dir = hass.config.path(FOLDER)

    def glob_read_files(
        load_paths: list[tuple[str, str, bool, bool]], apps_config: dict[str, Any] | None
    ) -> dict[str, SourceFile]:
        """Expand globs and read all the source files."""
        ctx2source = {}
        for path, match, check_config, autoload in load_paths:
            for this_path in sorted(glob.glob(os.path.join(pyscript_dir, path, match), recursive=True)):
                rel_import_path = None
                try:
                    rel_path = _relative_script_path(this_path, pyscript_dir)
                except ValueError as exc:
                    _LOGGER.error("load_scripts: skipping %s due to exception %s", this_path, exc)
                    continue
                if rel_path[0] == "#" or rel_path.find("/#") >= 0:
                    # skip "commented" files and directories
                    continue
                mod_name = rel_path[0:-3]
                if mod_name.endswith("/__init__"):
                    rel_import_path = mod_name
                    mod_name = mod_name[: -len("/__init__")]
                mod_name = mod_name.replace("/", ".")
                if path == "":
                    global_ctx_name = f"file.{mod_name}"
                    fq_mod_name = mod_name
                else:
                    fq_mod_name = global_ctx_name = mod_name
                    i = fq_mod_name.find(".")
                    if i >= 0:
                        fq_mod_name = fq_mod_name[i + 1 :]
                app_config = None

                if global_ctx_name in ctx2source:
                    # the globs result in apps/APP/__init__.py matching twice, so skip the 2nd time
                    # also skip apps/APP.py if apps/APP/__init__.py is present
                    continue

                if check_config:
                    app_name = fq_mod_name
                    i = app_name.find(".")
                    if i >= 0:
                        app_name = app_name[0:i]
                    if not isinstance(apps_config, dict) or app_name not in apps_config:
                        _LOGGER.debug(
                            "load_scripts: skipping %s (app_name=%s) because config not present",
                            this_path,
                            app_name,
                        )
                        continue
                    app_config = apps_config[app_name]

                try:
                    with open(this_path, encoding="utf-8") as file_desc:
                        source = file_desc.read()
                    mtime = os.path.getmtime(this_path)
                except Exception as exc:
                    _LOGGER.error("load_scripts: skipping %s due to exception %s", this_path, exc)
                    continue

                ctx2source[global_ctx_name] = SourceFile(
                    global_ctx_name=global_ctx_name,
                    file_path=this_path,
                    rel_path=rel_path,
                    rel_import_path=rel_import_path,
                    fq_mod_name=fq_mod_name,
                    check_config=check_config,
                    app_config=app_config,
                    source=source,
                    mtime=mtime,
                    autoload=autoload,
                )

        return ctx2source

    load_paths: list[tuple[str, str, bool, bool]] = [
        # path, glob, check_config, autoload
        ("", "*.py", False, True),
        ("apps", "*/__init__.py", True, True),
        ("apps", "*.py", True, True),
        ("apps", "*/**/*.py", False, False),
        ("modules", "*/__init__.py", False, False),
        ("modules", "*.py", False, False),
        ("modules", "*/**/*.py", False, False),
        ("scripts", "**/*.py", False, True),
    ]

    #
    # get current global contexts
    #
    ctx_all = {}
    for global_ctx_name, global_ctx in GlobalContextMgr.items():
        idx = global_ctx_name.find(".")
        if idx < 0 or global_ctx_name[0:idx] not in {"file", "apps", "modules", "scripts"}:
            continue
        ctx_all[global_ctx_name] = global_ctx

    #
    # get list and contents of all source files
    #
    apps_config = config_data.get("apps", None)
    ctx2files = await hass.async_add_executor_job(glob_read_files, load_paths, apps_config)

    #
    # figure out what to reload based on global_ctx_only and what's changed
    #
    ctx_delete = set()
    if global_ctx_only is not None and global_ctx_only != "*":
        if global_ctx_only not in ctx_all and global_ctx_only not in ctx2files:
            _LOGGER.error("pyscript.reload: no global context '%s' to reload", global_ctx_only)
            return
        if global_ctx_only not in ctx2files:
            ctx_delete.add(global_ctx_only)
        else:
            ctx2files[global_ctx_only].force = True
    elif global_ctx_only == "*":
        ctx_delete = set(ctx_all.keys())
        for _, src_info in ctx2files.items():
            src_info.force = True
    else:
        # delete all global_ctxs that aren't present in current files
        for global_ctx_name, global_ctx in ctx_all.items():
            if global_ctx_name not in ctx2files:
                ctx_delete.add(global_ctx_name)
        # delete all global_ctxs that have changed source or mtime
        for global_ctx_name, src_info in ctx2files.items():
            if global_ctx_name in ctx_all:
                ctx = ctx_all[global_ctx_name]
                if (
                    src_info.source != ctx.get_source()
                    or src_info.app_config != ctx.get_app_config()
                    or src_info.mtime != ctx.get_mtime()
                ):
                    ctx_delete.add(global_ctx_name)
                    src_info.force = True
            else:
                src_info.force = src_info.autoload

    #
    # force reload if any files uses a module that is bring reloaded by
    # recursively following each import; first find which modules are
    # being reloaded
    #
    will_reload = set()
    for global_ctx_name, src_info in ctx2files.items():
        if global_ctx_name.startswith("modules.") and (global_ctx_name in ctx_delete or src_info.force):
            parts = global_ctx_name.split(".")
            root = f"{parts[0]}.{parts[1]}"
            will_reload.add(root)

    if len(will_reload) > 0:

        def import_recurse(ctx_name, visited, ctx2imports):
            if ctx_name in visited or ctx_name in ctx2imports:
                return ctx2imports.get(ctx_name, set())
            visited.add(ctx_name)
            ctx = GlobalContextMgr.get(ctx_name)
            if not ctx:
                return set()
            ctx2imports[ctx_name] = set()
            for imp_name in ctx.get_imports():
                ctx2imports[ctx_name].add(imp_name)
                ctx2imports[ctx_name].update(import_recurse(imp_name, visited, ctx2imports))
            return ctx2imports[ctx_name]

        ctx2imports: dict[str, set[str]] = {}
        for global_ctx_name, global_ctx in ctx_all.items():
            if global_ctx_name not in ctx2imports:
                visited: set[str] = set()
                import_recurse(global_ctx_name, visited, ctx2imports)
            for mod_name in ctx2imports.get(global_ctx_name, set()):
                parts = mod_name.split(".")
                root = f"{parts[0]}.{parts[1]}"
                if root in will_reload:
                    ctx_delete.add(global_ctx_name)
                    if global_ctx_name in ctx2files:
                        ctx2files[global_ctx_name].force = True

    #
    # if any file in an app or module has changed, then reload just the top-level
    # __init__.py or module/app .py file, and delete everything else
    #
    done = set()
    for global_ctx_name, src_info in ctx2files.items():
        if not src_info.force:
            continue
        if not global_ctx_name.startswith("apps.") and not global_ctx_name.startswith("modules."):
            continue
        parts = global_ctx_name.split(".")
        root = f"{parts[0]}.{parts[1]}"
        if root in done:
            continue
        pkg_path = f"{parts[0]}/{parts[1]}/__init__.py"
        mod_path = f"{parts[0]}/{parts[1]}.py"
        for ctx_name, this_src_info in ctx2files.items():
            if ctx_name == root or ctx_name.startswith(f"{root}."):
                if this_src_info.rel_path in {pkg_path, mod_path}:
                    this_src_info.force = True
                else:
                    this_src_info.force = False
                ctx_delete.add(ctx_name)
        done.add(root)

    #
    # delete contexts that are no longer needed or will be reloaded
    #
    for global_ctx_name in ctx_delete:
        if global_ctx_name in ctx_all:
            global_ctx = ctx_all[global_ctx_name]
            global_ctx.stop()
            if global_ctx_name not in ctx2files or not ctx2files[global_ctx_name].autoload:
                _LOGGER.info("Unloaded %s", global_ctx.get_file_path())
            GlobalContextMgr.delete(global_ctx_name)
    await Function.waiter_sync()

    #
    # now load the requested files, and files that depend on loaded files
    #
    for global_ctx_name, src_info in sorted(ctx2files.items()):
        if not src_info.autoload or not src_info.force:
            continue
        global_ctx = GlobalContext(
            src_info.global_ctx_name,
            global_sym_table={"__name__": src_info.fq_mod_name},
            manager=GlobalContextMgr,
            rel_import_path=src_info.rel_import_path,
            app_config=src_info.app_config,
            source=src_info.source,
            mtime=src_info.mtime,
        )
        reload = src_info.global_ctx_name in ctx_delete
        try:
            await GlobalContextMgr.load_file(
                global_ctx, src_info.file_path, source=src_info.source, reload=reload
            )
        except Exception:
            _LOGGER.error("Failed to load %s", src_info.file_path)
