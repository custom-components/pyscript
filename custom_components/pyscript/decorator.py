"""Decorator registry and manager logic for pyscript decorators."""

from __future__ import annotations

import ast
import asyncio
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
    DispatchData,
    TriggerHandlerDecorator,
    WaitUntilDecorator,
)
from .eval import AstEval, EvalFunc, EvalFuncVar, EvalRawFunction
from .function import Function
from .logbook import RUNNING_EVENT_FUNC_ARGS
from .state import State

_LOGGER = logging.getLogger(__name__)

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

# keyword arguments of task.wait_until() itself, besides the triggers
WAIT_UNTIL_KWARGS = ("timeout", "__test_handshake__")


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

        Function.register({"task.wait_until": WaitUntilFunction()})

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
            # calling the decorator name, eg: state_trigger("expr"), makes a TriggerSpec
            Function.register({dec_type.name: TriggerFunction(dec_type)})

    @classmethod
    def get_decorators(cls) -> dict[str, type[Decorator]]:
        """Return the registered decorator classes by name."""
        return cls._decorators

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

            decorator = know_decorator(args, kwargs)
            decorator.ast_node = dec_expr
            decorator.ast_global_ctx = ast_ctx.global_ctx
            return decorator

        return None


def _not_a_decorator_error(shown: str, dec_name: str) -> TypeError:
    """Return the error for using a trigger as a decorator through a variable or an alias."""
    return TypeError(
        f"{shown} can't be used as a decorator here: write @{dec_name}(...) directly, "
        f"or wait on it with .wait_until() or task.wait_until()"
    )


class WaitUntilFunction(EvalRawFunction):
    """task.wait_until() in a script; trigger.wait_until() is one with the trigger already given."""

    def __init__(self, *triggers: TriggerSpec) -> None:
        """Initialize with the triggers to wait on before the ones in the call, if any."""
        self.triggers = triggers

    async def call(
        self, ast_ctx: AstEval, node: ast.Call | None, /, *args: Any, **kwargs: Any
    ) -> dict[str, Any]:
        """Wait until one of the triggers fires; the keyword form points errors at node, the call."""
        args = (*self.triggers, *args)
        if not any(isinstance(arg, TriggerSpec) for arg in args):
            args, kwargs = self._triggers_from_keyword_form(ast_ctx, node, args, kwargs)
        timeout = kwargs.pop("timeout", None)
        test_handshake = kwargs.pop("__test_handshake__", None)

        for arg in args:
            if not isinstance(arg, TriggerSpec):
                raise TypeError(
                    f"task.wait_until() positional arguments must be triggers, like state_trigger(...), "
                    f"not {type(arg).__name__}"
                )
        if kwargs:
            # the old keyword arguments, eg: state_trigger="expr" or state_hold=5, go into the triggers
            raise TypeError(
                f"task.wait_until() got an unexpected keyword argument '{next(iter(kwargs))}' with triggers"
            )
        return await self._wait(ast_ctx, args, timeout, test_handshake)

    def _triggers_from_keyword_form(
        self, ast_ctx: AstEval, node: ast.Call | None, args: tuple[Any, ...], kwargs: dict[str, Any]
    ) -> tuple[tuple[TriggerSpec, ...], dict[str, Any]]:
        """
        Turn the keyword form, eg: task.wait_until(state_trigger="expr", state_hold=5), into triggers.

        Return them with the keyword arguments of task.wait_until() itself, eg: timeout.
        """
        if len(args) > 0:
            # Preserve legacy positional arguments for now; reject them in a future release.
            ast_ctx.get_logger().warning(
                "Ambiguous positional arguments in task.wait_until%s; use keyword arguments instead",
                args,
            )
            kwargs = kwargs.copy()
            for i, arg in enumerate(args):
                key = LEGACY_WAIT_UNTIL_ARGS[i]
                if key in kwargs:
                    raise TypeError(f"task.wait_until() got multiple values for argument '{key}'")
                kwargs[key] = arg

        triggers = []
        found_args = set(WAIT_UNTIL_KWARGS)
        for dec_name, dec_class in DecoratorRegistry.get_decorators().items():
            if dec_name not in kwargs:
                continue
            if not issubclass(dec_class, WaitUntilDecorator):
                raise TypeError(f"task.wait_until() doesn't support {dec_name}")

            dec_args = kwargs[dec_name]
            if not isinstance(dec_args, list):
                dec_args = [dec_args]
            if any(isinstance(arg, TriggerSpec) for arg in dec_args):
                raise TypeError(
                    f"task.wait_until() takes triggers as positional arguments: "
                    f"task.wait_until({dec_name}(...)), not {dec_name}={dec_name}(...)"
                )
            found_args.add(dec_name)

            dec_kwargs = {}
            # by name, not by the schema markers, so an error names the argument plainly;
            # task.wait_until()'s own __test_handshake__ goes to a state trigger in _wait()
            for key in map(str, dec_class.kwargs_schema.schema.keys()):
                if key in kwargs and key not in WAIT_UNTIL_KWARGS:
                    dec_kwargs[key] = kwargs[key]
                    found_args.add(key)
            triggers.append(TriggerSpec(ast_ctx, dec_class, node, *dec_args, **dec_kwargs))

        unknown_args = set(kwargs.keys()).difference(found_args)
        if unknown_args:
            raise ValueError(f"Unknown arguments: {unknown_args}")
        return tuple(triggers), {key: kwargs[key] for key in WAIT_UNTIL_KWARGS if key in kwargs}

    async def _wait(
        self,
        ast_ctx: AstEval,
        triggers: tuple[TriggerSpec, ...],
        timeout: float | None = None,
        test_handshake: list[Any] | None = None,
    ) -> dict[str, Any]:
        """Wait until one of the triggers fires, or for timeout seconds."""
        if not triggers and not timeout:
            # nothing to wait for
            return {"trigger_type": "none"}

        dm = WaitUntilDecoratorManager(ast_ctx, timeout=timeout)
        for trigger in triggers:
            decorator = trigger.create_decorator()
            if (
                test_handshake
                and "__test_handshake__" not in decorator.raw_kwargs
                and any(str(key) == "__test_handshake__" for key in decorator.kwargs_schema.schema)
            ):
                # state_trigger sets __test_handshake__ after the initial checks.
                # In some cases, it returns a value before __test_handshake__ is set.
                decorator.raw_kwargs["__test_handshake__"] = test_handshake
                test_handshake = None
            dm.add(decorator)
        await dm.validate()

        if test_handshake:
            #
            # used for testing to avoid race conditions
            # we use this as a handshake that we are about to
            # listen to the queue
            #
            State.set(test_handshake[0], test_handshake[1])
        await dm.start()

        return await dm.wait_until()

    def __repr__(self) -> str:
        """Represent it as the function or the method it is in a script."""
        if self.triggers:
            return f"<method wait_until of {self.triggers[0]!r}>"
        return "<function task.wait_until>"


class TriggerFunction(EvalRawFunction):
    """A trigger decorator name called as a function in a script, eg: state_trigger("expr")."""

    def __init__(self, dec_class: type[WaitUntilDecorator]) -> None:
        """Initialize for the trigger decorator class."""
        self.dec_class = dec_class

    async def call(
        self, ast_ctx: AstEval, node: ast.Call | None, /, *args: Any, **kwargs: Any
    ) -> TriggerSpec:
        """Make the trigger; its errors point at node, the call."""
        if len(args) == 1 and not kwargs and callable(args[0]) and not isinstance(args[0], TriggerSpec):
            # eg: tt = time_trigger, then @tt on a function
            raise _not_a_decorator_error(self.dec_class.name, self.dec_class.name)
        return TriggerSpec(ast_ctx, self.dec_class, node, *args, **kwargs)

    def __repr__(self) -> str:
        """Represent it as the function it is in a script."""
        return f"<function {self.dec_class.name}>"


class TriggerSpec:
    """
    The arguments of a trigger decorator, made by calling its name, eg: state_trigger("expr").

    Wait on it with trigger.wait_until(timeout=5), or on several with task.wait_until(trigger, ..., timeout=5).
    Each wait makes a new decorator from the arguments, so a trigger can be waited on again, and from
    several tasks at once.
    """

    def __init__(
        self,
        ast_ctx: AstEval,
        dec_class: type[WaitUntilDecorator],
        node: ast.Call | None,
        /,
        *args: Any,
        **kwargs: Any,
    ) -> None:
        """Keep the decorator arguments; they are validated when the trigger is waited on."""
        self.dec_class = dec_class
        self.args = list(args)
        self.kwargs = kwargs
        # the call in the script that made it, eg: state_trigger("expr"), for error locations;
        # code run by eval() or exec() isn't in the file, so there is nothing to point at
        self.ast_node = node if ast_ctx.code_in_file else None
        self.ast_global_ctx = ast_ctx.global_ctx

    @property
    def wait_until(self) -> WaitUntilFunction:
        """trigger.wait_until(timeout=5): the same as task.wait_until(trigger, timeout=5)."""
        return WaitUntilFunction(self)

    def create_decorator(self) -> WaitUntilDecorator:
        """Return a new decorator for one wait."""
        decorator = self.dec_class(self.args.copy(), self.kwargs.copy())
        decorator.ast_node = self.ast_node
        decorator.ast_global_ctx = self.ast_global_ctx
        return decorator

    def __call__(self, *args: Any, **kwargs: Any) -> None:
        """Reject a call, eg: @trigger on a function, since a trigger is only waited on."""
        raise _not_a_decorator_error(repr(self), self.dec_class.name)

    def __repr__(self) -> str:
        """Represent the trigger as the call that made it."""
        parts = [repr(arg) for arg in self.args] + [f"{key}={value!r}" for key, value in self.kwargs.items()]
        return f"{self.dec_class.name}({', '.join(parts)})"


class WaitUntilDecoratorManager(DecoratorManager):
    """Decorator manager for task.wait_until."""

    def __init__(self, ast_ctx: AstEval, **kwargs: Any) -> None:
        """Initialize the task.wait_until decorator manager."""
        super().__init__(ast_ctx, ast_ctx.name)
        self.kwargs = kwargs
        self._future: asyncio.Future[DispatchData] = self.hass.loop.create_future()
        self.timeout_decorator = None
        if timeout := kwargs.get("timeout"):
            to_dec = DecoratorRegistry._decorators["time_trigger"]
            self.timeout_decorator = to_dec([f"once(now + {timeout}s)"], {})
            self.add(self.timeout_decorator)

    async def dispatch(self, data: DispatchData) -> None:
        """Resolve the waiting future on the first incoming dispatch."""
        _LOGGER.debug("task.wait_until dispatch: %s", data)
        if self._future.done():
            _LOGGER.debug("task.wait_until future already completed: %s", self._future.exception())
            # ignore another calls
            return
        await self.stop()
        self._future.set_result(data)

    async def handle_exception(self, exc: Exception) -> None:
        """Propagate an evaluation exception to the waiting caller."""
        if self._future.done():
            _LOGGER.debug("task.wait_until future already completed: %s", self._future.exception())
            return
        await self.stop()
        self._future.set_exception(exc)

    async def wait_until(self) -> dict[str, Any]:
        """Wait for dispatch and normalize the return payload."""
        try:
            data = await self._future
        except asyncio.CancelledError:
            # dispatch() and handle_exception() stop the decorators; a cancelled wait reaches
            # neither, so stop them here unless a trigger fired just before the cancel
            if self.status is DecoratorManagerStatus.RUNNING:
                await self.stop()
            raise
        if data.trigger == self.timeout_decorator:
            ret = {"trigger_type": "timeout"}
        else:
            ret = data.func_args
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

        def stop_deleted_func():
            if self.status is DecoratorManagerStatus.RUNNING:
                self.hass.async_create_task(self.safe_await(self.stop()))

        def on_func_var_deleted():
            # garbage collection can run this in any thread, so hand off to the loop
            try:
                self.hass.loop.call_soon_threadsafe(stop_deleted_func)
            except RuntimeError:
                # once HA has closed the loop at shutdown there is nothing left to stop
                pass

        # not at interpreter exit either, the loop is closed by then
        self.func_var_finalizer = weakref.finalize(eval_func_var, on_func_var_deleted)
        self.func_var_finalizer.atexit = False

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
            result = await data.call_ast_ctx.call_func(  # type: ignore[union-attr]
                self.eval_func, None, **call_kwargs
            )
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
            f"{self.eval_func.global_ctx_name}.{self.eval_func.name}", self.eval_func.global_ctx
        )
        action_ast_ctx.owner_global_ctx = self.owner_global_ctx
        Function.install_ast_funcs(action_ast_ctx)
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
