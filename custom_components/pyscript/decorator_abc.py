"""Base abstractions for pyscript decorators and decorator managers."""

from __future__ import annotations

from abc import ABC, abstractmethod
import ast
import asyncio
from collections.abc import Awaitable
from dataclasses import dataclass, field
import datetime as dt
from enum import StrEnum
import logging
from typing import TYPE_CHECKING, Any, ClassVar, Self, final

import voluptuous as vol

from homeassistant.core import Context, HomeAssistant

from .eval import AstEval

if TYPE_CHECKING:
    from .global_ctx import GlobalContext
    from .source import Source

_LOGGER = logging.getLogger(__name__)


def dt_now():
    """Return current time; tests patch this function."""
    return dt.datetime.now()


class DecoratorManagerStatus(StrEnum):
    """Status of a decorator manager."""

    INIT = "init"  # initial status when created
    NO_DECORATORS = "no_decorators"  # no decorators found
    VALIDATED = "validated"
    INVALID = "invalid"
    RUNNING = "running"
    STOPPED = "stopped"


@dataclass()
class DispatchData:
    """Data for a dispatch event."""

    func_args: dict[str, Any]
    # the decorator that started the call: a trigger, or one making an explicit call
    trigger: Decorator | None = field(default=None, kw_only=True)
    trigger_context: dict[str, Any] = field(default_factory=dict, kw_only=True)

    call_ast_ctx: AstEval | None = field(default=None, kw_only=True)
    hass_context: Context | None = field(default=None, kw_only=True)
    # the task running the function, set by the manager once the call is started
    call_task: asyncio.Task | None = field(default=None, kw_only=True)


@dataclass(slots=True, repr=False, eq=False)
class DecoratorSpec:
    """A decorator as written in a script: its class, arguments and place."""

    dec_class: type[Decorator]
    args: list[Any]
    kwargs: dict[str, Any]
    # for error locations; None if unknown, eg, for the old positional arguments of task.wait_until()
    ast_node: ast.expr | None
    # the code that has the decorator and its globals, which can be a module's
    ast_source: Source
    global_ctx: GlobalContext

    @classmethod
    def from_ast(
        cls,
        ast_ctx: AstEval,
        dec_class: type[Decorator],
        args: list[Any],
        kwargs: dict[str, Any],
        *,
        node: ast.expr | None = None,
    ) -> Self:
        """Return the decorator written at node, in the code that ast_ctx runs now."""
        return cls(
            dec_class=dec_class,
            args=args,
            kwargs=kwargs,
            ast_node=node,
            ast_source=ast_ctx.current_source,
            global_ctx=ast_ctx.global_ctx,
        )

    def create_decorator(self) -> Decorator:
        """Return a new decorator, for a function or for one wait."""
        return self.dec_class(self)

    def __repr__(self) -> str:
        """Represent it as the call that made it."""
        parts = [repr(arg) for arg in self.args] + [f"{key}={value!r}" for key, value in self.kwargs.items()]
        return f"{self.dec_class.name}({', '.join(parts)})"


class Decorator(ABC):
    """Generic decorator abstraction."""

    # Subclasses should override.
    name: ClassVar[str] = ""
    # without args by default
    args_schema: ClassVar[vol.Schema] = vol.Schema([], extra=vol.PREVENT_EXTRA)
    # without kwargs by default
    kwargs_schema: ClassVar[vol.Schema] = vol.Schema({}, extra=vol.PREVENT_EXTRA)

    # instance attributes
    dm: DecoratorManager
    args: list[Any]
    kwargs: dict[str, Any]
    # the argument in the script that validate() rejected, if its error is about one
    invalid_arg: ast.AST | None = None

    @final
    def __init__(self, spec: DecoratorSpec) -> None:
        """Initialize the decorator from what is written in the script."""
        self.spec = spec

    async def validate(self) -> None:
        """Validate the arguments."""

        _LOGGER.debug("Validating %s", self.name)

        try:
            self.args = self.args_schema(self.spec.args)
            self.kwargs = self.kwargs_schema(self.spec.kwargs)
        except vol.Invalid as err:
            # point the error at the argument it is about, if there is one
            self.invalid_arg = arg = self._arg_node(err.path)
            # the underline shows which argument it is; a longer path still says where in it
            msg = err.msg if arg is not None and len(err.path) == 1 else str(err)
            raise TypeError(f"@{self.name}: {msg}") from None

    def _arg_node(self, path: list) -> ast.AST | None:
        """Return the argument at the start of path (index or keyword) in the decorator call, if written there."""
        if not path or not isinstance(self.spec.ast_node, ast.Call):
            return None
        key, call = path[0], self.spec.ast_node
        if isinstance(key, str):
            return next((kw for kw in call.keywords if kw.arg == key), None)
        if not isinstance(key, int) or any(isinstance(arg, ast.Starred) for arg in call.args[: key + 1]):
            return None
        return call.args[key] if key < len(call.args) else None

    async def start(self):  # noqa: B027
        """Start the decorator."""

    async def stop(self):  # noqa: B027
        """Stop the decorator."""

    def __repr__(self):
        """Represent the decorator as a string with the decorator name and arguments."""
        return f"@{self.spec!r}"


class DecoratorManager(ABC):
    """Maintain and validate a set of decorators."""

    hass: ClassVar[HomeAssistant]

    def __init__(self, ast_ctx: AstEval, name: str) -> None:
        """Initialize the manager."""
        self.ast_ctx = ast_ctx
        self.name = name
        self.func_name = name.rsplit(".", maxsplit=1)[-1]
        self.logger = ast_ctx.get_logger()

        self.status: DecoratorManagerStatus = DecoratorManagerStatus.INIT
        self.startup_time = None
        self._decorators: list[Decorator] = []

    def update_status(self, new_status: DecoratorManagerStatus) -> None:
        """Update the manager status."""
        if self.status is new_status:
            return
        _LOGGER.debug("DM %s status: %s -> %s", self.name, self.status.value, new_status.value)
        self.status = new_status

        if new_status in (DecoratorManagerStatus.STOPPED, DecoratorManagerStatus.INVALID):
            del self._decorators[:]

    def add(self, decorator: Decorator) -> None:
        """Add a decorator to the manager."""
        _LOGGER.debug("Add %s to %s", decorator, self)
        self._decorators.append(decorator)
        decorator.dm = self

    def get_decorators[DT](self, decorator_type: type[DT] | None = None) -> list[DT]:
        """Get decorators of a specific type."""
        if decorator_type is None:
            return self._decorators.copy()  # type: ignore[return-value]
        return [dec for dec in self._decorators if isinstance(dec, decorator_type)]

    async def validate(self) -> None:
        """Validate all decorators."""
        try:
            for decorator in self._decorators:
                _LOGGER.debug("Validating decorator: %s", decorator)
                await self.await_at(decorator, decorator.validate())
        except Exception:
            self.update_status(DecoratorManagerStatus.INVALID)
            raise

        if len(self._decorators) == 0:
            self.update_status(DecoratorManagerStatus.NO_DECORATORS)
        else:
            self.update_status(DecoratorManagerStatus.VALIDATED)

    async def start(self):
        """Start all decorators."""
        if self.status is not DecoratorManagerStatus.VALIDATED:
            raise RuntimeError(f"Starting not valid {self}")

        self.startup_time = dt_now()
        self.update_status(DecoratorManagerStatus.RUNNING)
        started = []
        for decorator in self._decorators:
            _LOGGER.debug("Starting decorator: %s", decorator)
            try:
                await self.await_at(decorator, decorator.start())
                started.append(decorator)
            except BaseException:
                # a cancelled task.wait_until() too
                for started_dec in started:
                    await self._stop_decorator(started_dec)
                self.startup_time = None
                self.update_status(DecoratorManagerStatus.INVALID)
                raise

    async def await_at[T](self, decorator: Decorator, coro: Awaitable[T]) -> T:
        """Await a coroutine of the decorator; an error in it points at the decorator in the script."""
        try:
            return await coro
        except Exception as exc:
            # the traceback names the frame after the decorated function
            node = decorator.invalid_arg or decorator.spec.ast_node
            self.ast_ctx.raise_at(node, exc, decorator.spec.ast_source, self.frame_name(decorator))

    def frame_name(self, decorator: Decorator) -> str:
        """Name the decorator's traceback frame after the decorated function."""
        return self.func_name

    async def _stop_decorator(self, decorator: Decorator) -> None:
        try:
            await decorator.stop()
        except Exception as err:
            _LOGGER.exception("%s stop failed: %s", self, err)

    async def stop(self):
        """Stop all decorators."""
        if self.status is not DecoratorManagerStatus.RUNNING:
            _LOGGER.warning("Stopping before starting for %s (status=%s)", self.name, self.status.value)
            return

        _LOGGER.debug("Stopping all decorators %s", self)
        for decorator in self._decorators:
            await self._stop_decorator(decorator)

        self.update_status(DecoratorManagerStatus.STOPPED)

    async def handle_exception(self, exc: Exception) -> None:
        """Handle a decorator exception."""
        self.ast_ctx.log_exception(exc)

    async def safe_await(self, coro: Awaitable[Any]) -> None:
        """
        Await a coroutine, routing (but not propagating) bugs through ``handle_exception``.

        Intended for extension points where a defective subclass shouldn't break
        sibling work: the exception surfaces in the same place as user-code errors,
        and the caller carries on.
        """
        try:
            await coro
        except Exception as err:
            await self.handle_exception(err)

    @abstractmethod
    async def dispatch(self, data: DispatchData) -> None:
        """Dispatch a trigger call."""

    def __repr__(self):
        """Return a string representation of the manager with status and decorators."""
        return f"{self.__class__.__name__}({self.status}) {self._decorators} for {self.name}()>"


class TriggerDecorator(Decorator, ABC):
    """Base class for trigger-based decorators."""

    def __init_subclass__(cls, **kwargs):
        """Initialize the decorator class."""
        super().__init_subclass__(**kwargs)
        # kwargs for all triggers
        if "kwargs" not in cls.kwargs_schema.schema.keys():
            cls.kwargs_schema = cls.kwargs_schema.extend(
                {vol.Optional("kwargs"): vol.Coerce(dict[str, Any], msg="should be type dict")}
            )

    async def dispatch(self, data: DispatchData) -> None:
        """Dispatch a trigger call to the function."""
        if not data.trigger:
            data.trigger = self

        data.func_args.update(self.kwargs.get("kwargs", {}))

        await self.dm.dispatch(data)


class WaitUntilDecorator(TriggerDecorator, ABC):
    """Trigger decorator that task.wait_until() accepts; it rejects every other decorator."""


class TriggerHandlerDecorator(Decorator, ABC):
    """Base class for trigger handler decorators."""

    async def validate(self) -> None:
        """Validate the decorated function."""
        await super().validate()
        decorators = self.dm.get_decorators(TriggerDecorator)
        if len(decorators) == 0:
            raise ValueError(f"@{self.name}: needs at least one trigger decorator")

    @abstractmethod
    async def handle_dispatch(self, data: DispatchData) -> bool | None:
        """Handle a trigger dispatch call. Return False for stop dispatching."""


class CallHandlerDecorator(Decorator, ABC):
    """Base class for call-based handlers."""

    @abstractmethod
    async def handle_call(self, data: DispatchData) -> bool | None:
        """Handle an action call. Return False for stop calling."""


class CallResultHandlerDecorator(Decorator, ABC):
    """Base class for call-based result handlers."""

    @abstractmethod
    async def handle_call_result(self, data: DispatchData, result: Any) -> None:
        """Handle an action call result."""

    async def handle_call_exception(self, data: DispatchData, exc: Exception) -> None:
        """Handle an exception raised by the action call. Default: forward as None result."""
        await self.handle_call_result(data, None)

    async def handle_call_canceled(self, data: DispatchData) -> None:
        """Handle a canceled action call (skipped by a handler or trigger). Default: forward as None result."""
        await self.handle_call_result(data, None)
