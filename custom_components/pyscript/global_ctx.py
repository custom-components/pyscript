"""Global context handling."""

import ast
from collections.abc import Awaitable, Callable
import logging
import os
from os.path import isfile as os_path_isfile
from types import ModuleType
from typing import Any, ClassVar

from homeassistant.config_entries import ConfigEntry

from .const import CONF_HASS_IS_GLOBAL, CONFIG_ENTRY, DOMAIN, FOLDER, LOGGER_PATH
from .decorator import DecoratorRegistry, FunctionDecoratorManager
from .decorator_abc import Decorator, DecoratorManagerStatus, TriggerDecorator
from .eval import AstEval, EvalFuncVar, SymTable
from .function import Function
from .source import FileSource

_LOGGER = logging.getLogger(LOGGER_PATH + ".global_ctx")


class GlobalContext:
    """Define class for global variables and trigger context."""

    def __init__(
        self,
        name: str,
        global_sym_table: SymTable | None = None,
        manager: type["GlobalContextMgr"] | None = None,
        rel_import_path: str | None = None,
        app_config: dict[str, Any] | None = None,
    ) -> None:
        """Initialize GlobalContext."""
        self.name: str = name
        self.global_sym_table: SymTable = global_sym_table if global_sym_table else {}
        self.dms: set[FunctionDecoratorManager] = set()
        self.dms_delay_start: set[FunctionDecoratorManager] = set()
        self.logger: logging.Logger = logging.getLogger(LOGGER_PATH + "." + name)
        self.manager: type[GlobalContextMgr] = manager if manager is not None else GlobalContextMgr
        self.auto_start: bool = False
        self.module: ModuleType | None = None
        # the context whose import is loading this module; None once it is loaded
        self.importer: GlobalContext | None = None
        self.rel_import_path: str | None = rel_import_path
        # the base the old rules used for relative imports, kept as a fallback for now
        self.legacy_rel_import_path: str | None = rel_import_path
        # the snapshot load_file() ran, which reload compares with the file; None for a Jupyter session
        self.file: FileSource | None = None
        self.app_config = app_config
        self.imports: set[str] = set()
        config_entry: ConfigEntry = Function.hass.data.get(DOMAIN, {}).get(CONFIG_ENTRY, {})
        if config_entry.data.get(CONF_HASS_IS_GLOBAL, False):
            #
            # expose hass as a global variable if configured
            #
            self.global_sym_table["hass"] = Function.hass
        if app_config:
            self.global_sym_table["pyscript.app_config"] = app_config.copy()

    async def get_decorator_by_expr(self, ast_ctx: AstEval, dec: ast.expr) -> Decorator | None:
        """Return decorator instance from an AST decorator expression."""
        return await DecoratorRegistry.get_decorator_by_expr(ast_ctx, dec)

    async def create_decorator_manager(
        self, decs: list[Decorator], ast_ctx: AstEval, func_var: EvalFuncVar
    ) -> None:
        """Create decorator manager from an AST decorator expression."""
        dm = FunctionDecoratorManager(ast_ctx, func_var)
        for dec in decs:
            dm.add(dec)

        await dm.safe_await(dm.validate())
        if dm.status is DecoratorManagerStatus.VALIDATED:
            self.dms.add(dm)
            if self.auto_start:
                await dm.safe_await(dm.start())
            else:
                self.dms_delay_start.add(dm)

    def set_auto_start(self, auto_start: bool) -> None:
        """Set the auto-start flag."""
        self.auto_start = auto_start

    def start(self) -> None:
        """Start any unstarted triggers."""
        for dm in self.dms_delay_start:
            finalizer = getattr(dm, "func_var_finalizer", None)
            if finalizer is not None and not finalizer.alive and dm.get_decorators(TriggerDecorator):
                func = dm.eval_func
                _LOGGER.warning(
                    "function '%s' (%s line %d) was redefined or deleted before its triggers started",
                    func.get_name(),
                    func.source.location(),
                    func.func_def.lineno,
                )
                dm.update_status(DecoratorManagerStatus.STOPPED)
                self.dms.discard(dm)
                continue
            Function.hass.async_create_task(dm.safe_await(dm.start()))
        self.dms_delay_start = set()

    def stop(self) -> None:
        """Stop all triggers and auto_start."""
        for dm in self.dms:
            Function.hass.async_create_task(dm.safe_await(dm.stop()))
        self.dms = set()
        self.dms_delay_start = set()
        self.set_auto_start(False)

    def get_name(self) -> str:
        """Return the global context name."""
        return self.name

    def set_logger_name(self, name: str) -> None:
        """Set the global context logging name."""
        self.logger = logging.getLogger(LOGGER_PATH + "." + name)

    def get_global_sym_table(self) -> dict[str, Any]:
        """Return the global symbol table."""
        return self.global_sym_table

    def get_app_config(self) -> dict[str, Any] | None:
        """Return the app config."""
        return self.app_config

    def get_file_path(self) -> str | None:
        """Return the file path."""
        return self.file.name if self.file else None

    def get_imports(self) -> set[str]:
        """Return the imports."""
        return self.imports

    def relative_import_name(self, target: str) -> str:
        """Return the relative import name of a pyscript folder path, from this file's folder."""
        # only called for relative imports, which need rel_import_path
        base = (self.rel_import_path or "").removesuffix("/__init__").split("/")
        parts = target.split("/")
        common = len(os.path.commonprefix([base, parts]))
        if common == len(parts):
            # the target is our own folder or one above it, so name it from its parent
            common -= 1
        return "." * (len(base) - common + 1) + ".".join(parts[common:])

    def find_module_ctx(self, ctx_name: str) -> "GlobalContext | None":
        """Return the context of a module that is loaded, or is loading and led to this import."""
        ctx = self.manager.get(ctx_name)
        if ctx and ctx.module:
            return ctx
        ctx = self
        while ctx and not (ctx.module and ctx.name == ctx_name):
            ctx = ctx.importer
        return ctx

    async def submodule_import(self, package: ModuleType, name: str) -> ModuleType | None:
        """Import a submodule of a pyscript package; return None if there is no such submodule."""
        for folder in ("apps", "modules"):
            ctx = self.find_module_ctx(f"{folder}.{package.__name__}")
            if ctx and ctx.module is package and ctx.file and ctx.file.name.endswith("/__init__.py"):
                mod = await self.module_import(name, 0, package_path=ctx.rel_import_path)
                if mod and self.manager.get(f"{ctx.name}.{name}"):
                    # as in Python, the package has the submodule as an attribute once it is loaded
                    setattr(package, name, mod)
                return mod
        return None

    async def module_import(
        self, module_name: str, import_level: int, package_path: str | None = None
    ) -> ModuleType | None:
        """Import a pyscript module from the package_path, pyscript/modules or apps folder."""

        pyscript_dir = Function.hass.config.path(FOLDER)
        module_path = module_name.replace(".", "/")
        # each candidate is (context name, path, its rel_import_path)
        file_paths: list[tuple[str, str, str | None]] = []
        legacy_file_paths: list[tuple[str, str, str | None]] = []
        import_name = "." * import_level + module_name

        def find_first_file(
            file_paths: list[tuple[str, str, str | None]],
        ) -> tuple[str, str, str | None] | None:
            for ctx_name, path, rel_path in file_paths:
                abs_path = os.path.join(pyscript_dir, path)
                if os_path_isfile(abs_path):
                    return ctx_name, abs_path, rel_path
            return None

        def candidates(path: str) -> list[tuple[str, str, str | None]]:
            # the context name follows the file's location, so each file has one context,
            # and a module's relative imports start from its own folder
            ctx_name = f"{path}/{module_path}".replace("/", ".")
            return [
                (ctx_name, f"{path}/{module_path}/__init__.py", f"{path}/{module_path}"),
                (ctx_name, f"{path}/{module_path}.py", os.path.dirname(f"{path}/{module_path}.py")),
            ]

        #
        # first build a list of potential import files
        #
        if package_path is not None:
            file_paths = candidates(package_path)
        elif import_level > 0:
            if self.rel_import_path is None:
                raise ImportError("attempted relative import with no known parent package")

            def base_path(path: str) -> str | None:
                path = path.removesuffix("/__init__")
                for _ in range(import_level - 1):
                    path = os.path.dirname(path)
                    if path.find("/") < 0:
                        return None  # above the parent package
                return path

            path = base_path(self.rel_import_path)
            legacy_path = base_path(self.legacy_rel_import_path or self.rel_import_path)
            if path is None and legacy_path is None:
                raise ImportError("attempted relative import above parent package")
            if path is not None:
                file_paths = candidates(path)
            if legacy_path is not None and legacy_path != path:
                legacy_file_paths = candidates(legacy_path)

        else:
            # relative imports in a module of a package start from the folder of the package
            parent_path = os.path.dirname(module_path)
            if self.rel_import_path is not None and self.rel_import_path.startswith("apps/"):
                ctx_name = f"apps.{module_name}"
                file_paths.append((ctx_name, f"apps/{module_path}/__init__.py", f"apps/{module_path}"))
                file_paths.append((ctx_name, f"apps/{module_path}.py", f"apps/{parent_path or module_path}"))

            ctx_name = f"modules.{module_name}"
            file_paths.append((ctx_name, f"modules/{module_path}/__init__.py", f"modules/{module_path}"))
            file_paths.append(
                (ctx_name, f"modules/{module_path}.py", f"modules/{parent_path}" if parent_path else None)
            )

        def find_loaded(file_paths: list[tuple[str, str, str | None]]) -> ModuleType | None:
            for ctx_name, _, _ in file_paths:
                if mod_ctx := self.find_module_ctx(ctx_name):
                    self.imports.add(mod_ctx.get_name())
                    return mod_ctx.module
            return None

        #
        # now see if we have loaded it already
        #
        if mod := find_loaded(file_paths):
            return mod

        #
        # not loaded already, so try to find and import it
        #
        file_info = await Function.hass.async_add_executor_job(find_first_file, file_paths)
        if not file_info and legacy_file_paths:
            #
            # fall back to the old rules, where a plain module's relative imports started from
            # the folder its importer's import started from, not from the module's own folder
            #
            path = legacy_path  # this import starts here with the old rules
            mod = find_loaded(legacy_file_paths)
            if not mod:
                file_info = await Function.hass.async_add_executor_job(find_first_file, legacy_file_paths)
            if mod or file_info:
                _LOGGER.warning(
                    "%s: the relative import %s was found only with the old rules, which are deprecated "
                    "and will be removed in a future release; relative imports now start from the "
                    "importing file's own folder, as in Python, so write it as %s",
                    self.name,
                    import_name,
                    self.relative_import_name(f"{path}/{module_path}"),
                )
            if mod:
                return mod
        if not file_info:
            return None

        ctx_name, file_path, rel_import_path = file_info
        module_name = ctx_name[ctx_name.find(".") + 1 :]

        mod = ModuleType(module_name)
        global_ctx = GlobalContext(
            ctx_name, global_sym_table=mod.__dict__, manager=self.manager, rel_import_path=rel_import_path
        )
        if not file_path.endswith("/__init__.py"):
            # with the old rules, a plain module's relative imports started where this one did,
            # or from a folder with the module's name if an app imported it by its full name
            if import_level > 0:
                global_ctx.legacy_rel_import_path = path
            elif ctx_name.startswith("apps.") and package_path is None:
                global_ctx.legacy_rel_import_path = f"apps/{module_path}"
        global_ctx.set_auto_start(self.auto_start)
        global_ctx.module = mod
        global_ctx.importer = self
        try:
            file = await Function.hass.async_add_executor_job(FileSource.read, file_path)
            await self.manager.load_file(global_ctx, file)
        except Exception:
            _LOGGER.error(
                "module_import: failed to load module %s, ctx = %s, path = %s",
                module_name,
                ctx_name,
                file_path,
            )
            global_ctx.stop()
            raise
        finally:
            global_ctx.importer = None
        self.imports.add(ctx_name)
        return mod


class GlobalContextMgr:
    """Define class for all global contexts."""

    #
    # map of context names to contexts
    #
    contexts: ClassVar[dict[str, GlobalContext]] = {}

    #
    # sequence number for sessions
    #
    name_seq: ClassVar[int] = 0

    def __init__(self) -> None:
        """Report an error if GlobalContextMgr in instantiated."""
        _LOGGER.error("GlobalContextMgr class is not meant to be instantiated")

    @classmethod
    def init(cls) -> None:
        """Initialize GlobalContextMgr."""

        def get_global_ctx_factory(ast_ctx: AstEval) -> Callable[[], Awaitable[str]]:
            """Generate a pyscript.get_global_ctx() function with given ast_ctx."""

            async def get_global_ctx() -> str:
                return ast_ctx.get_global_ctx_name()

            return get_global_ctx

        def list_global_ctx_factory(ast_ctx: AstEval) -> Callable[[], Awaitable[list[str]]]:
            """Generate a pyscript.list_global_ctx() function with given ast_ctx."""

            async def list_global_ctx() -> list[str]:
                ctx_names = set(cls.contexts.keys())
                curr_ctx_name = ast_ctx.get_global_ctx_name()
                ctx_names.discard(curr_ctx_name)
                return [curr_ctx_name, *sorted(ctx_names)]

            return list_global_ctx

        def set_global_ctx_factory(ast_ctx: AstEval) -> Callable[[str], Awaitable[None]]:
            """Generate a pyscript.set_global_ctx() function with given ast_ctx."""

            async def set_global_ctx(name: str) -> None:
                global_ctx = cls.get(name)
                if global_ctx is None:
                    raise NameError(f"global context '{name}' does not exist")
                ast_ctx.set_global_ctx(global_ctx)
                ast_ctx.set_logger_name(global_ctx.name)

            return set_global_ctx

        ast_funcs = {
            "pyscript.get_global_ctx": get_global_ctx_factory,
            "pyscript.list_global_ctx": list_global_ctx_factory,
            "pyscript.set_global_ctx": set_global_ctx_factory,
        }

        Function.register_ast(ast_funcs)

    @classmethod
    def get(cls, name: str) -> GlobalContext | None:
        """Return the GlobalContext given a name."""
        return cls.contexts.get(name, None)

    @classmethod
    def set(cls, name: str, global_ctx: GlobalContext) -> None:
        """Save the GlobalContext by name."""
        cls.contexts[name] = global_ctx

    @classmethod
    def items(cls) -> list[tuple[str, GlobalContext]]:
        """Return all the global context items."""
        return sorted(cls.contexts.items())

    @classmethod
    def delete(cls, name: str) -> None:
        """Delete the given GlobalContext."""
        if name in cls.contexts:
            global_ctx = cls.contexts[name]
            global_ctx.stop()
            del cls.contexts[name]

    @classmethod
    def new_name(cls, root: str) -> str:
        """Find a unique new name by appending a sequence number to root."""
        while True:
            name = f"{root}{cls.name_seq}"
            cls.name_seq += 1
            if name not in cls.contexts:
                return name

    @classmethod
    async def load_file(cls, global_ctx: GlobalContext, file: FileSource, reload: bool = False) -> None:
        """Parse and run a script or module from a snapshot of its file."""
        ctx_curr = cls.get(global_ctx.get_name())
        if ctx_curr:
            # stop triggers and destroy old global context
            ctx_curr.stop()
            cls.delete(global_ctx.get_name())

        #
        # create new ast eval context and parse source file
        #
        ast_ctx = AstEval(global_ctx, file)
        Function.install_ast_funcs(ast_ctx)
        global_ctx.file = file
        try:
            ast_ctx.parse()
            await ast_ctx.eval()
        except Exception as e:
            global_ctx.stop()
            ast_ctx.log_exception(e)
            raise
        cls.set(global_ctx.get_name(), global_ctx)

        _LOGGER.info("%s %s", "Reloaded" if reload else "Loaded", file.name)
