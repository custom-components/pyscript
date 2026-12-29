"""Decorator registry and manager logic for pyscript decorators."""

from __future__ import annotations

import ast
import asyncio
from dataclasses import dataclass
from functools import partial
import logging
from typing import Any, ClassVar
import weakref

from homeassistant.core import Context, HomeAssistant

from .decorator_abc import (
    CallHandlerDecorator,
    CallResultHandlerDecorator,
    Decorator,
    DecoratorManager,
    DecoratorManagerStatus,
    DecoratorSpec,
    DispatchData,
    TriggerHandlerDecorator,
    WaitUntilDecorator,
)
from .eval import AstEval, AstFunction, EvalFunc, EvalFuncVar
from .function import Function
from .logbook import RUNNING_EVENT_FUNC_ARGS
from .state import State

_LOGGER = logging.getLogger(__name__)

LEGACY_WAIT_UNTIL_ARG_ALIASES = {
    "mqtt_trigger_encoding": "encoding",
    "webhook_local_only": "local_only",
    "webhook_methods": "methods",
}

LEGACY_WAIT_UNTIL_ARGS = [
    "state_trigger",
    "state_check_now",
    "time_trigger",
    "event_trigger",
    "mqtt_trigger",
    "mqtt_trigger_encoding",
    "webhook_trigger",
    "webhook_local_only",
    "webhook_methods",
    "timeout",
    "state_hold",
    "state_hold_false",
]


class DecoratorRegistry:
    """Decorator registry."""

    _decorators: dict[str, type[Decorator]]  # decorator name to class
    hass: ClassVar[HomeAssistant]

    @classmethod
    def init(cls, hass: HomeAssistant) -> None:
        """Initialize the decorator registry."""
        cls.hass = hass
        cls._decorators = {}
        DecoratorManager.hass = hass

        Function.register_ast({"task.wait_until": WaitUntilFunction})

        from .decorators import DECORATORS  # pylint: disable=import-outside-toplevel

        for dec_type in DECORATORS:
            cls.register(dec_type)

    @classmethod
    def register(cls, dec_type: type[Decorator]) -> None:
        """Register a decorator."""
        if not dec_type.name:
            raise TypeError(f"Decorator name is required {dec_type}")

        _LOGGER.debug("Registering decorator @%s %s", dec_type.name, dec_type)
        if dec_type.name in cls._decorators:
            _LOGGER.warning(
                "Overriding decorator: %s %s with %s",
                dec_type.name,
                cls._decorators[dec_type.name],
                dec_type,
            )
        cls._decorators[dec_type.name] = dec_type

        if issubclass(dec_type, WaitUntilDecorator):
            # state_trigger("expr") makes a WaitUntilDecoratorSpec
            Function.register_ast({dec_type.name: partial(TriggerFunction, dec_type)})

    @classmethod
    async def get_decorator_by_expr(cls, ast_ctx: AstEval, dec_expr: ast.expr) -> Decorator | None:
        """Return decorator instance from an AST decorator expression."""
        dec_name = ""
        call = None

        if isinstance(dec_expr, ast.Name):  # decorator without ()
            dec_name = dec_expr.id
        elif isinstance(dec_expr, ast.Call) and isinstance(dec_expr.func, ast.Name):
            dec_name = dec_expr.func.id
            call = dec_expr

        if know_decorator := cls._decorators.get(dec_name):
            if call is not None:
                args = await ast_ctx.eval_elt_list(call.args)
                # a **kwargs argument has no name (None), which the decorator's validation reports
                kwargs: dict[Any, Any] = {
                    keyw.arg: await ast_ctx.aeval(keyw.value) for keyw in call.keywords
                }
            else:
                args = []
                kwargs = {}

            spec = DecoratorSpec.from_ast(ast_ctx, know_decorator, args, kwargs, node=dec_expr)
            return spec.create_decorator()

        return None

    @classmethod
    async def wait_until(
        cls, ast_ctx: AstEval, node: ast.Call | None, /, *args: Any, **kwargs: Any
    ) -> dict[str, Any]:
        """
        Build a temporary decorator manager that waits until one of trigger decorators fires.

        The triggers are positional arguments, state_trigger("expr"), or, in the old form,
        keyword arguments, state_trigger="expr".
        """

        kwargs = kwargs.copy()
        for alias, name in LEGACY_WAIT_UNTIL_ARG_ALIASES.items():
            if alias in kwargs:
                if name in kwargs:
                    raise TypeError(f"task.wait_until() got multiple values for argument '{name}'")
                kwargs[name] = kwargs.pop(alias)

        triggers = [arg for arg in args if isinstance(arg, WaitUntilDecoratorSpec)]
        if triggers:
            for arg in args:
                if not isinstance(arg, WaitUntilDecoratorSpec):
                    raise TypeError(
                        "task.wait_until() positional arguments must be triggers, "
                        f"not '{type(arg).__name__}'"
                    )
        elif len(args) > 0:
            # Preserve legacy positional arguments for now; reject them in a future release.
            ast_ctx.get_logger().warning(
                "Ambiguous positional arguments in task.wait_until%s; pass triggers instead, "
                'e.g. task.wait_until(state_trigger("expr"), timeout=5)',
                args,
            )
            for i, arg in enumerate(args):
                key = LEGACY_WAIT_UNTIL_ARGS[i]
                key = LEGACY_WAIT_UNTIL_ARG_ALIASES.get(key, key)
                if key in kwargs:
                    raise TypeError(f"task.wait_until() got multiple values for argument '{key}'")
                kwargs[key] = arg
            # an error can't point at an argument: their positions aren't those of the decorators
            node = None

        if not triggers and not kwargs:
            return {"trigger_type": "none"}

        found_args = {"timeout", "__test_handshake__"}
        timeout = kwargs.get("timeout")
        # for trigger1.wait_until(trigger2), float() below would raise an unclear error
        if isinstance(timeout, WaitUntilDecoratorSpec):
            raise TypeError(
                "wait_until() takes a timeout, not a trigger: "
                "wait on several triggers with task.wait_until(trigger1, trigger2)"
            )
        # float() also takes a state variable's value, which is a string
        dm = WaitUntilDecoratorManager(ast_ctx, None if timeout is None else float(timeout))

        for trigger in triggers:
            dm.add(trigger.create_decorator())

        for dec_name, dec_class in cls._decorators.items():
            # the old form, state_trigger="expr", can't be mixed with triggers
            if triggers or dec_name not in kwargs:
                continue
            if not issubclass(dec_class, WaitUntilDecorator):
                raise TypeError(f"task.wait_until() doesn't support {dec_name}")

            dec_args = kwargs[dec_name]
            if not isinstance(dec_args, list):
                dec_args = [dec_args]
            if any(isinstance(arg, WaitUntilDecoratorSpec) for arg in dec_args):
                # without this, event_trigger would wait for an event named "event_trigger('x')"
                raise TypeError(
                    f"task.wait_until() takes triggers as positional arguments: "
                    f"task.wait_until({dec_name}(...)), not {dec_name}={dec_name}(...)"
                )
            found_args.add(dec_name)

            dec_kwargs = {}
            # by name, not by the schema markers, so an error names the argument plainly
            for key in map(str, dec_class.kwargs_schema.schema.keys()):
                if key in kwargs:
                    dec_kwargs[key] = kwargs[key]
                    found_args.add(key)
            spec = DecoratorSpec.from_ast(ast_ctx, dec_class, dec_args, dec_kwargs, node=node)
            dm.add(spec.create_decorator())

        unknown_args = set(kwargs.keys()).difference(found_args)
        if unknown_args:
            raise ValueError(f"Unknown arguments: {unknown_args}")
        await dm.validate()

        # state_trigger sets __test_handshake__ after the initial checks.
        # In some cases, it returns a value before __test_handshake__ is set.
        if "state_trigger" not in kwargs:
            if test_handshake := kwargs.get("__test_handshake__"):
                #
                # used for testing to avoid race conditions
                # we use this as a handshake that we are about to
                # listen to the queue
                #
                State.set(test_handshake[0], test_handshake[1])
        if dm.status is DecoratorManagerStatus.VALIDATED:
            await dm.start()
        elif timeout is None:
            # nothing to wait for
            return {"trigger_type": "none"}

        return await dm.wait_until()


class TriggerFunction(AstFunction):
    """A decorator's name called as a function, eg: state_trigger("expr"), which makes a trigger."""

    def __init__(self, dec_class: type[WaitUntilDecorator], ast_ctx: AstEval) -> None:
        """Initialize for the decorator class."""
        super().__init__(ast_ctx)
        self.__name__ = dec_class.name
        self.dec_class = dec_class

    def call_at(
        self, ast_ctx: AstEval, node: ast.Call | None, /, *args: Any, **kwargs: Any
    ) -> WaitUntilDecoratorSpec:
        """Make the trigger."""
        if len(args) == 1 and not kwargs and callable(args[0]):
            # tt = time_trigger, then @tt on a function, which would silently become a trigger
            exc = TypeError(
                f"{self.dec_class.name} can't be used as a decorator under another name: "
                f"write @{self.dec_class.name} directly"
            )
            ast_ctx.raise_at(None, exc, None, "")
        return WaitUntilDecoratorSpec.from_ast(ast_ctx, self.dec_class, list(args), kwargs, node=node)


@dataclass(slots=True, repr=False, eq=False)
class WaitUntilDecoratorSpec(DecoratorSpec):
    """
    A trigger made in a script: what state_trigger("expr") returns.

    Wait on it with trigger.wait_until(5), or on several with task.wait_until(trigger, ..., timeout=5).
    Each wait makes a new decorator, so a trigger can be waited on again, and from several tasks at once.
    """

    @property
    def wait_until(self) -> TriggerWaitUntilFunction:
        """Return the function that waits until the trigger fires."""
        # the context is only for calls from native code, a script's call passes its own
        return TriggerWaitUntilFunction(AstEval(self.global_ctx, self.ast_source), self)


class WaitUntilFunction(AstFunction):
    """task.wait_until()."""

    __name__ = "task.wait_until"

    async def call_at(  # pylint: disable=invalid-overridden-method
        self, ast_ctx: AstEval, node: ast.Call | None, /, *args: Any, **kwargs: Any
    ) -> dict[str, Any]:
        """Wait until one of the triggers fires."""
        try:
            return await DecoratorRegistry.wait_until(ast_ctx, node, *args, **kwargs)
        except Exception as exc:
            # like a builtin's, an error points at the call
            ast_ctx.raise_at(None, exc, None, "")


class TriggerWaitUntilFunction(WaitUntilFunction):
    """trigger.wait_until(timeout), the same as task.wait_until(trigger, timeout=timeout)."""

    def __init__(self, ast_ctx: AstEval, spec: WaitUntilDecoratorSpec) -> None:
        """Initialize for the trigger."""
        super().__init__(ast_ctx)
        self.__name__ = f"{spec.dec_class.name}.wait_until"
        self.spec = spec

    async def call_at(
        self, ast_ctx: AstEval, node: ast.Call | None, /, *args: Any, **kwargs: Any
    ) -> dict[str, Any]:
        """Wait until the trigger fires; the only argument is timeout, by position or by name."""
        if len(args) > 1 or (args and "timeout" in kwargs):
            ast_ctx.raise_at(None, TypeError("wait_until() takes at most one argument, timeout"), None, "")
        if args:
            kwargs["timeout"] = args[0]
        return await super().call_at(ast_ctx, node, self.spec, **kwargs)


class WaitUntilDecoratorManager(DecoratorManager):
    """Decorator manager for task.wait_until."""

    def __init__(self, ast_ctx: AstEval, timeout: float | None = None) -> None:
        """Initialize the task.wait_until decorator manager."""
        super().__init__(ast_ctx, ast_ctx.name)
        self.timeout = timeout
        self._future: asyncio.Future[DispatchData] = self.hass.loop.create_future()

    def frame_name(self, decorator: Decorator) -> str:
        """Name a trigger's frame like a lambda's: it runs as code of its own, written where it's made."""
        return f"<{decorator.name}>"

    async def dispatch(self, data: DispatchData) -> None:
        """Resolve the waiting future on the first incoming dispatch."""
        _LOGGER.debug("task.wait_until dispatch: %s", data)
        if self._future.done():
            _LOGGER.debug("task.wait_until future already completed: %s", self._future.exception())
            # ignore another calls
            return
        self._future.set_result(data)

    async def handle_exception(self, exc: Exception) -> None:
        """Propagate an evaluation exception to the waiting caller."""
        if self._future.done():
            _LOGGER.debug("task.wait_until future already completed: %s", self._future.exception())
            return
        self._future.set_exception(exc)

    async def wait_until(self) -> dict[str, Any]:
        """Wait for dispatch and normalize the return payload."""
        try:
            # wait() doesn't cancel the future: stop() can still dispatch "shutdown" to it
            done, _ = await asyncio.wait({self._future}, timeout=self.timeout)
        finally:
            # stopped here, once all the triggers have started: one can fire while the others start
            if self.status is DecoratorManagerStatus.RUNNING:
                await self.stop()
        ret = self._future.result().func_args if done else {"trigger_type": "timeout"}
        _LOGGER.debug("task.wait_until finish: %s", ret)
        return ret


class FunctionDecoratorManager(DecoratorManager):
    """Maintain and validate a set of decorators applied to a function."""

    def __init__(self, ast_ctx: AstEval, eval_func_var: EvalFuncVar) -> None:
        """Initialize the function decorator manager."""
        super().__init__(ast_ctx, f"{ast_ctx.get_global_ctx_name()}.{eval_func_var.get_name()}")
        self.eval_func: EvalFunc = eval_func_var.func
        # the script (or app or Jupyter session) the trigger belongs to, which can differ from the
        # file that defines the function, eg, when a module's function creates it for a script
        self.owner_global_ctx = ast_ctx.owner_global_ctx

        self.logger = self.eval_func.logger

        # The weakref.finalize registry keeps callbacks alive until eval_func_var dies, so
        # the callbacks must not strongly reference this manager. Otherwise the finalizer
        # keeps the old GlobalContext alive forever on every script reload.
        wself = weakref.ref(self)

        def stop_deleted_func():
            manager = wself()
            if manager is not None and manager.status is DecoratorManagerStatus.RUNNING:
                manager.hass.async_create_task(manager.safe_await(manager.stop()))

        def on_func_var_deleted():
            # garbage collection can run this in any thread, so hand off to the loop
            manager = wself()
            if manager is None:
                return
            try:
                manager.hass.loop.call_soon_threadsafe(stop_deleted_func)
            except RuntimeError:
                # once HA has closed the loop at shutdown there is nothing left to stop
                pass

        # not at interpreter exit either, the loop is closed by then
        self.func_var_finalizer = weakref.finalize(eval_func_var, on_func_var_deleted)
        self.func_var_finalizer.atexit = False

    async def start(self) -> None:
        """Start all decorators, unless the function is no longer referenced."""
        # the finalizer runs as soon as the function is deleted, while its callback waits for the loop
        if not self.func_var_finalizer.alive:
            self.logger.warning(
                "function '%s' (%s line %d) is no longer referenced (redefined or deleted), "
                "so its triggers and services won't start",
                self.eval_func.name,
                self.eval_func.source.location(),
                self.eval_func.func_def.lineno,
            )
            self.update_status(DecoratorManagerStatus.INVALID)
            return
        await super().start()

    async def _call(self, data: DispatchData) -> None:
        handlers = self.get_decorators(CallHandlerDecorator)
        result_handlers = self.get_decorators(CallResultHandlerDecorator)

        for handler_dec in handlers:
            if await handler_dec.handle_call(data) is False:
                self.logger.debug("Calling canceled by %s", handler_dec)
                for result_handler_dec in result_handlers:
                    await self.safe_await(result_handler_dec.handle_call_canceled(data))
                return
        # Fire an event indicating that pyscript is running
        # Note: the event must have an entity_id for logbook to work correctly.
        ev_name = self.name.replace(".", "_")
        ev_entity_id = f"pyscript.{ev_name}"

        event_func_args = {
            key: data.func_args[key] for key in RUNNING_EVENT_FUNC_ARGS if key in data.func_args
        }
        event_data = {"name": ev_name, "entity_id": ev_entity_id, "func_args": event_func_args}
        self.hass.bus.async_fire("pyscript_running", event_data, context=data.hass_context)
        # Store HASS Context for this Task
        Function.store_hass_context(data.hass_context)

        try:
            # Calls are always by keyword only, so keep only what the function's signature can accept —
            # excluding posonly params, since they can never be filled this way.
            func_args = self.eval_func.func_def.args
            if func_args.kwarg:
                call_kwargs = data.func_args
            else:
                accepted = {a.arg for a in func_args.args + func_args.kwonlyargs}
                call_kwargs = {k: v for k, v in data.func_args.items() if k in accepted}
            # start_call() sets call_ast_ctx
            call = data.call_ast_ctx.call_func(self.eval_func, None, **call_kwargs)  # type: ignore[union-attr]
            # a traceback starts at the decorator that triggered the call
            result = await self.await_at(data.trigger, call) if data.trigger else await call
        except asyncio.CancelledError:
            # the call was killed while running; let result handlers answer their callers
            self.logger.debug("Call cancelled for %s", self.name)
            for result_handler_dec in result_handlers:
                await self.safe_await(result_handler_dec.handle_call_canceled(data))
            raise
        except Exception as e:
            for result_handler_dec in result_handlers:
                await self.safe_await(result_handler_dec.handle_call_exception(data, e))
            await self.handle_exception(e)
            return

        for result_handler_dec in result_handlers:
            await self.safe_await(result_handler_dec.handle_call_result(data, result))

    async def dispatch(self, data: DispatchData) -> None:
        """Handle a trigger dispatch: run the trigger handlers, then start the call."""
        _LOGGER.debug("Dispatching for %s: %s", self.name, data)

        decorators = self.get_decorators(TriggerHandlerDecorator)
        for dec in decorators:
            if await dec.handle_dispatch(data) is False:
                self.logger.debug("Trigger not active due to %s", dec)
                for result_handler_dec in self.get_decorators(CallResultHandlerDecorator):
                    await self.safe_await(result_handler_dec.handle_call_canceled(data))
                return

        await self.start_call(data)

    async def start_call(self, data: DispatchData) -> None:
        """Create a context and invoke the function; an explicit call starts here, without the trigger handlers."""
        action_ast_ctx = AstEval(
            self.eval_func.global_ctx,
            self.eval_func.source,
            name=f"{self.eval_func.global_ctx_name}.{self.eval_func.name}",
        )
        action_ast_ctx.owner_global_ctx = self.owner_global_ctx
        data.call_ast_ctx = action_ast_ctx

        # Create new HASS Context with incoming as parent
        if "context" in data.func_args and isinstance(data.func_args["context"], Context):
            data.hass_context = Context(parent_id=data.func_args["context"].id)
        else:
            data.hass_context = Context()

        self.logger.debug(
            "trigger %s got %s trigger, running action (kwargs = %s)",
            self.name,
            data.trigger,
            data.func_args,
        )

        task = Function.create_task(self._call(data), ast_ctx=action_ast_ctx)
        data.call_task = task
        Function.task_done_callback_ctx(task, action_ast_ctx)
