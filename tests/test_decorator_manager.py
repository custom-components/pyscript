"""Unit tests for decorator managers."""

from __future__ import annotations

import ast
import asyncio
from collections.abc import Awaitable
import gc
import logging
from types import SimpleNamespace
from typing import Any, ClassVar
from unittest.mock import Mock, patch
import weakref

import pytest
import voluptuous as vol

from custom_components.pyscript.const import CONF_HASS_IS_GLOBAL, CONFIG_ENTRY, DOMAIN
from custom_components.pyscript.decorator import (
    DecoratorRegistry,
    FunctionDecoratorManager,
    WaitUntilDecoratorManager,
    WaitUntilFunction,
)
from custom_components.pyscript.decorator_abc import (
    CallHandlerDecorator,
    CallResultHandlerDecorator,
    Decorator,
    DecoratorManager,
    DecoratorManagerStatus,
    DecoratorSpec,
    DispatchData,
    TriggerDecorator,
    TriggerHandlerDecorator,
    WaitUntilDecorator,
)
import custom_components.pyscript.decorators.base as decorators_base_module
from custom_components.pyscript.decorators.base import (
    _RESPONSE_FUTURE,
    AutoKwargsDecorator,
    ExpressionDecorator,
    RequestResponseDecorator,
)
from custom_components.pyscript.function import Function
import custom_components.pyscript.global_ctx as global_ctx_module
from custom_components.pyscript.global_ctx import GlobalContext
from custom_components.pyscript.source import FileSource, StringSource
from homeassistant.core import Context, HomeAssistant

_SOURCE = FileSource("hello.py", "", 0)
_MISSING = object()
_REGISTRY_ATTR = "_decorators"
_EXPRESSION_ATTR = "_ast_expression"
_CALL_METHOD = "_call"


@pytest.fixture(autouse=True)
def restore_manager_globals():
    """Restore shared class state touched by these unit tests."""
    old_decorators = get_registry_decorators(default=_MISSING)
    old_hass = getattr(DecoratorManager, "hass", _MISSING)

    yield

    if old_decorators is _MISSING:
        if hasattr(DecoratorRegistry, _REGISTRY_ATTR):
            delattr(DecoratorRegistry, _REGISTRY_ATTR)
    else:
        set_registry_decorators(old_decorators)

    if old_hass is _MISSING:
        if hasattr(DecoratorManager, "hass"):
            delattr(DecoratorManager, "hass")
    else:
        DecoratorManager.hass = old_hass


class DummyAstCtx:
    """Minimal AstEval stub for manager unit tests."""

    def __init__(self, name: str = "file.hello.func") -> None:
        """Initialize a dummy AST context."""
        self.name = name
        self.global_ctx = object()
        self.current_source = _SOURCE
        self.owner_global_ctx = self.global_ctx
        self.logged_exceptions: list[Exception] = []
        self._logger = logging.getLogger(__name__)

    def get_logger(self):
        """Return test logger."""
        return self._logger

    def raise_at(self, node, exc, source, func_name):
        """Raise exc, as AstEval.raise_at does."""
        raise exc

    def get_global_ctx_name(self) -> str:
        """Return global context name."""
        return "file.hello"

    def log_exception(self, exc: Exception) -> None:
        """Record exceptions passed to the AST context."""
        self.logged_exceptions.append(exc)


def make_decorator[DT: Decorator](dec_class: type[DT], *args: Any, ast_ctx: Any = None, **kwargs: Any) -> DT:
    """Return a decorator as if a script had @dec_class(*args, **kwargs)."""
    ast_ctx = ast_ctx or DummyAstCtx()
    node = ast.parse("decorator()", mode="eval").body
    return dec_class(DecoratorSpec.from_ast(ast_ctx, dec_class, list(args), kwargs, node=node))


class DummyManager(DecoratorManager):
    """Concrete manager used to unit-test the abstract base logic."""

    def __init__(self, ast_ctx: DummyAstCtx, name: str = "file.hello.func") -> None:
        """Initialize the dummy manager."""
        super().__init__(ast_ctx, name)  # type: ignore[arg-type]  # a stand-in for AstEval
        self.dispatched: list[DispatchData] = []

    async def dispatch(self, data: DispatchData) -> None:
        """Store dispatched payloads."""
        self.dispatched.append(data)


class RecordingDecorator(Decorator):
    """Decorator that records lifecycle calls."""

    name = "recording"

    label: str
    events: list[tuple[str, str]]
    validate_exc: Exception | None = None
    start_exc: Exception | None = None
    stop_exc: Exception | None = None

    async def validate(self) -> None:
        """Record validation and optionally fail."""
        self.events.append(("validate", self.label))
        if self.validate_exc is not None:
            raise self.validate_exc

    async def start(self) -> None:
        """Record startup and optionally fail."""
        self.events.append(("start", self.label))
        if self.start_exc is not None:
            raise self.start_exc

    async def stop(self) -> None:
        """Record shutdown and optionally fail."""
        self.events.append(("stop", self.label))
        if self.stop_exc is not None:
            raise self.stop_exc


class CancelCallHandler(CallHandlerDecorator):
    """Call handler that cancels the action call."""

    name = "cancel_call"
    seen: list[dict]

    async def handle_call(self, data: DispatchData) -> bool:
        """Cancel the action call."""
        self.seen.append(data.func_args.copy())
        return False


class RecordingResultHandler(CallResultHandlerDecorator):
    """Result handler that stores received results."""

    name = "record_result"
    results: list[object]

    async def handle_call_result(self, data: DispatchData, result: object) -> None:
        """Record action result."""
        self.results.append(result)


class FullRecordingResultHandler(CallResultHandlerDecorator):
    """Result handler that records all three notification methods separately."""

    name = "full_record_result"
    results: list[object]
    exceptions: list[Exception]
    canceled_calls: int

    async def handle_call_result(self, data: DispatchData, result: object) -> None:
        """Record successful result."""
        self.results.append(result)

    async def handle_call_exception(self, data: DispatchData, exc: Exception) -> None:
        """Record exception (override the default that forwards as None)."""
        self.exceptions.append(exc)

    async def handle_call_canceled(self, data: DispatchData) -> None:
        """Record cancellation (override the default that forwards as None)."""
        self.canceled_calls += 1


class CancelDispatchHandler(TriggerHandlerDecorator):
    """Trigger handler that cancels the dispatch."""

    name = "cancel_dispatch"
    seen: list[dict]

    async def handle_dispatch(self, data: DispatchData) -> bool:
        """Cancel the dispatch."""
        self.seen.append(data.func_args.copy())
        return False


class AutoKwargsTestDecorator(AutoKwargsDecorator):
    """Decorator used to test AutoKwargsDecorator behavior."""

    name = "auto_kwargs_test"
    kwargs_schema = vol.Schema(
        {
            vol.Optional("enabled"): bool,
            vol.Optional("count"): int,
            vol.Optional("ignored"): str,
        }
    )

    enabled: bool | None
    count: int | None


class ExpressionTestDecorator(ExpressionDecorator):
    """Decorator used to test ExpressionDecorator behavior."""

    name = "expression_test"


class FailingExpression:
    """Expression stub that always raises during evaluation."""

    async def eval(self, state_vars: dict[str, object]) -> bool:
        """Raise an evaluation error."""
        raise RuntimeError(f"eval failed: {state_vars['value']}")


def make_recording_decorator(
    label: str,
    events: list[tuple[str, str]],
    *,
    validate_exc: Exception | None = None,
    start_exc: Exception | None = None,
    stop_exc: Exception | None = None,
) -> RecordingDecorator:
    """Create a RecordingDecorator without overriding Decorator.__init__."""
    decorator = make_decorator(RecordingDecorator)
    decorator.label = label
    decorator.events = events
    decorator.validate_exc = validate_exc
    decorator.start_exc = start_exc
    decorator.stop_exc = stop_exc
    return decorator


def make_cancel_call_handler() -> CancelCallHandler:
    """Create a canceling call handler."""
    handler = make_decorator(CancelCallHandler)
    handler.seen = []
    return handler


def make_recording_result_handler() -> RecordingResultHandler:
    """Create a recording result handler."""
    handler = make_decorator(RecordingResultHandler)
    handler.results = []
    return handler


def make_full_recording_result_handler() -> FullRecordingResultHandler:
    """Create a full recording result handler."""
    handler = make_decorator(FullRecordingResultHandler)
    handler.results = []
    handler.exceptions = []
    handler.canceled_calls = 0
    return handler


def make_cancel_dispatch_handler() -> CancelDispatchHandler:
    """Create a dispatch-canceling trigger handler."""
    handler = make_decorator(CancelDispatchHandler)
    handler.seen = []
    return handler


def get_registry_decorators(default: object | None = None) -> object | None:
    """Return the decorator registry mapping."""
    return getattr(DecoratorRegistry, _REGISTRY_ATTR, default)


def set_registry_decorators(decorators: object) -> None:
    """Replace the decorator registry mapping."""
    setattr(DecoratorRegistry, _REGISTRY_ATTR, decorators)


def set_decorator_ast_expression(decorator: ExpressionDecorator, expression: object) -> None:
    """Set the internal AstEval expression for a test decorator."""
    setattr(decorator, _EXPRESSION_ATTR, expression)


async def call_function_manager(manager: FunctionDecoratorManager, data: DispatchData) -> None:
    """Invoke the protected function-manager call path in tests."""
    await getattr(manager, _CALL_METHOD)(data)


class FakeAstEvalForExpression:
    """AstEval stub that records create_expression inputs."""

    instances: ClassVar[list["FakeAstEvalForExpression"]] = []

    def __init__(self, global_ctx: object, source: StringSource, *, name: str) -> None:
        """Initialize the fake AstEval stub."""
        self.name = name
        self.global_ctx = global_ctx
        self.source = source
        self.parse_calls: list[tuple[str | bytes, str]] = []
        self.__class__.instances.append(self)

    def parse(self, *, mode: str) -> None:
        """Record parse invocations."""
        self.parse_calls.append((self.source.text, mode))


class DummyEvalFunc:
    """Minimal EvalFunc stub for FunctionDecoratorManager tests."""

    def __init__(self, name: str = "func") -> None:
        """Initialize the dummy eval function."""
        self.name = name
        self.global_ctx_name = "file.hello"
        self.logger = logging.getLogger(__name__)
        # a real FunctionDef with **kwargs, so FunctionDecoratorManager._call() passes everything through
        self.func_def = ast.parse("def _stub(**kwargs): pass").body[0]


class DummyEvalFuncVar:
    """Minimal EvalFuncVar stub for FunctionDecoratorManager tests."""

    def __init__(self, name: str = "func") -> None:
        """Initialize the dummy eval function wrapper."""
        self.func = DummyEvalFunc(name)

    def get_name(self) -> str:
        """Return function name."""
        return self.func.name


class DummyCallAstCtx:
    """Minimal action AstEval stub for manager call tests."""

    def __init__(self, result: object = None, exc: BaseException | None = None) -> None:
        """Initialize the dummy action context."""
        self.result = result
        self.exc = exc
        self.calls: list[tuple[object, object, dict]] = []

    async def call_func(self, func: object, func_name: object, **kwargs: object) -> object:
        """Record the function call and return or raise the configured result."""
        self.calls.append((func, func_name, kwargs))
        if self.exc is not None:
            raise self.exc
        return self.result


class DummyConfigEntry:
    """Minimal config entry stub for GlobalContext tests."""

    def __init__(self, data: dict) -> None:
        """Initialize the dummy config entry."""
        self.data = data


class DummyAsyncManager:
    """Minimal async manager stub for GlobalContext start/stop tests."""

    def __init__(self) -> None:
        """Initialize the dummy async manager."""
        self.status = DecoratorManagerStatus.VALIDATED
        self.start_calls = 0
        self.stop_calls = 0

    async def start(self) -> None:
        """Record manager start."""
        self.start_calls += 1
        self.status = DecoratorManagerStatus.RUNNING

    async def stop(self) -> None:
        """Record manager stop."""
        self.stop_calls += 1

    async def safe_await(self, coro: Awaitable[Any]) -> None:
        """Await ``coro`` without error handling (sufficient for these tests)."""
        await coro


class FakeFunctionDecoratorManager:
    """Patchable manager stub for GlobalContext.create_decorator_manager tests."""

    instances: ClassVar[list["FakeFunctionDecoratorManager"]] = []
    status_after_validate: ClassVar[DecoratorManagerStatus] = DecoratorManagerStatus.VALIDATED
    validate_exception: ClassVar[Exception | None] = None

    def __init__(self, ast_ctx: DummyAstCtx, func_var: DummyEvalFuncVar) -> None:
        """Initialize the fake function decorator manager."""
        self.ast_ctx = ast_ctx
        self.func_var = func_var
        self.status = DecoratorManagerStatus.INIT
        self.added: list = []
        self.validate_calls = 0
        self.start_calls = 0
        self.stop_calls = 0
        self.__class__.instances.append(self)

    async def validate(self) -> None:
        """Record validation and apply the configured result."""
        self.validate_calls += 1
        if self.__class__.validate_exception is not None:
            raise self.__class__.validate_exception
        self.status = self.__class__.status_after_validate

    def add(self, decorator: Decorator) -> None:
        """Record added decorators."""
        self.added.append(decorator)

    async def start(self) -> None:
        """Record manager start."""
        self.start_calls += 1
        self.status = DecoratorManagerStatus.RUNNING

    async def stop(self) -> None:
        """Record manager stop."""
        self.stop_calls += 1

    # Reuse the real implementations — they only need self.ast_ctx.
    safe_await = DecoratorManager.safe_await
    handle_exception = DecoratorManager.handle_exception


def make_dispatch_data(
    func_args: dict[str, object],
    *,
    call_ast_ctx: DummyCallAstCtx | None = None,
    hass_context: Context | None = None,
) -> DispatchData:
    """Build DispatchData from test doubles."""
    return DispatchData(
        func_args,
        call_ast_ctx=call_ast_ctx,  # type: ignore[arg-type]  # a stand-in for AstEval
        hass_context=hass_context,
    )


def setup_global_context_function_hass(hass: HomeAssistant, config_data: dict | None = None) -> None:
    """Configure Function.hass prerequisites needed by GlobalContext."""
    hass.data[DOMAIN] = {CONFIG_ENTRY: DummyConfigEntry(config_data or {})}


@pytest.mark.asyncio
async def test_decorator_manager_no_decorators_and_accessors():
    """Validate empty-manager lifecycle behavior."""
    dm = DummyManager(DummyAstCtx())
    await dm.validate()
    assert dm.status is DecoratorManagerStatus.NO_DECORATORS

    decorators = dm.get_decorators()
    decorators.append("sentinel")
    assert dm.get_decorators() == []

    dm.update_status(DecoratorManagerStatus.NO_DECORATORS)
    assert dm.status is DecoratorManagerStatus.NO_DECORATORS

    with pytest.raises(RuntimeError, match="Starting not valid"):
        await dm.start()


@pytest.mark.asyncio
async def test_decorator_manager_safe_await_returns_silently_on_success():
    """safe_await should await without surfacing anything when the coroutine succeeds."""
    ast_ctx = DummyAstCtx()
    dm = DummyManager(ast_ctx)
    awaited = []

    async def work():
        awaited.append("ran")
        return 42  # value is intentionally discarded by safe_await

    result = await dm.safe_await(work())

    assert result is None
    assert awaited == ["ran"]
    assert not ast_ctx.logged_exceptions


@pytest.mark.asyncio
async def test_decorator_manager_safe_await_routes_exception_through_handle_exception():
    """safe_await should catch the coroutine's exception and forward it to handle_exception."""
    ast_ctx = DummyAstCtx()
    dm = DummyManager(ast_ctx)
    boom = RuntimeError("boom")

    async def work():
        raise boom

    # Must not raise.
    await dm.safe_await(work())

    assert ast_ctx.logged_exceptions == [boom]


@pytest.mark.asyncio
async def test_decorator_manager_start_rolls_back_started_decorators():
    """A later start failure should stop already-started decorators."""
    events: list[tuple[str, str]] = []
    dm = DummyManager(DummyAstCtx())
    first = make_recording_decorator("first", events)
    second = make_recording_decorator("second", events, start_exc=RuntimeError("start failed"))
    dm.add(first)
    dm.add(second)

    await dm.validate()

    with pytest.raises(RuntimeError, match="start failed"):
        await dm.start()

    assert ("start", "first") in events
    assert ("start", "second") in events
    assert ("stop", "first") in events
    assert ("stop", "second") not in events
    assert dm.status is DecoratorManagerStatus.INVALID
    assert dm.startup_time is None
    assert dm.get_decorators() == []


@pytest.mark.asyncio
async def test_auto_kwargs_decorator_validate_sets_only_annotated_attrs():
    """AutoKwargsDecorator should materialize only annotated kwargs."""
    dm = DummyManager(DummyAstCtx())
    decorator = make_decorator(AutoKwargsTestDecorator, enabled=True, ignored="x")
    dm.add(decorator)
    await decorator.validate()

    assert decorator.enabled is True
    assert decorator.count is None
    assert not hasattr(decorator, "ignored")


@pytest.mark.asyncio
async def test_expression_decorator_requires_expression_before_eval():
    """ExpressionDecorator should raise if no expression was created."""
    dm = DummyManager(DummyAstCtx())
    decorator = make_decorator(ExpressionTestDecorator)
    dm.add(decorator)

    with pytest.raises(AttributeError, match="has no expression defined"):
        await decorator.check_expression_vars({})


@pytest.mark.asyncio
async def test_expression_decorator_logs_eval_exceptions_via_manager():
    """ExpressionDecorator should route eval exceptions through the manager."""
    ast_ctx = DummyAstCtx()
    dm = DummyManager(ast_ctx)
    decorator = make_decorator(ExpressionTestDecorator)
    dm.add(decorator)
    set_decorator_ast_expression(decorator, FailingExpression())

    assert await decorator.check_expression_vars({"value": 7}) is False
    assert len(ast_ctx.logged_exceptions) == 1
    assert str(ast_ctx.logged_exceptions[0]) == "eval failed: 7"


def test_expression_decorator_create_expression_uses_origin_context():
    """create_expression() should build AstEval with the global context where the decorator is written."""
    FakeAstEvalForExpression.instances = []
    dm = DummyManager(DummyAstCtx())
    origin_ctx = DummyAstCtx()
    decorator = make_decorator(ExpressionTestDecorator, ast_ctx=origin_ctx)
    dm.add(decorator)

    with (
        patch.object(decorators_base_module, "AstEval", FakeAstEvalForExpression),
    ):
        decorator.create_expression("value > 1")

    assert decorator.has_expression() is True
    assert len(FakeAstEvalForExpression.instances) == 1
    ast_eval = FakeAstEvalForExpression.instances[0]
    assert ast_eval.name == dm.name
    assert ast_eval.source.name == "expression_test"
    assert ast_eval.global_ctx is origin_ctx.global_ctx
    assert ast_eval.parse_calls == [("value > 1", "eval")]


def test_expression_decorator_create_expression_formats_function_manager_name():
    """create_expression() should use @name() form for function decorator managers."""
    FakeAstEvalForExpression.instances = []
    manager = FunctionDecoratorManager(DummyAstCtx(), DummyEvalFuncVar())
    decorator = make_decorator(ExpressionTestDecorator, ast_ctx=manager.ast_ctx)
    manager.add(decorator)

    with (
        patch.object(decorators_base_module, "AstEval", FakeAstEvalForExpression),
    ):
        decorator.create_expression("value > 1")

    assert len(FakeAstEvalForExpression.instances) == 1
    ast_eval = FakeAstEvalForExpression.instances[0]
    assert ast_eval.name == manager.name
    assert ast_eval.source.name == "@expression_test()"
    assert ast_eval.global_ctx is manager.ast_ctx.global_ctx
    assert ast_eval.parse_calls == [("value > 1", "eval")]


@pytest.mark.asyncio
async def test_wait_until_rejects_unknown_arguments(hass):
    """task.wait_until should reject kwargs that do not map to decorators."""
    DecoratorManager.hass = hass
    set_registry_decorators({})

    with pytest.raises(ValueError, match="Unknown arguments"):
        await WaitUntilFunction(DummyAstCtx())(unexpected=1)


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["sentence_trigger", "webhook_handler"])
async def test_wait_until_rejects_unsupported_decorators(hass, name):
    """task.wait_until should reject request/response triggers (#938)."""
    DecoratorRegistry.init(hass)

    with pytest.raises(TypeError, match=rf"task.wait_until\(\) doesn't support {name}"):
        await WaitUntilFunction(DummyAstCtx())(**{name: "anything"})


class LegacyWebhookTrigger(WaitUntilDecorator):
    """Webhook trigger stub for testing legacy wait_until kwargs."""

    name = "webhook_trigger"
    args_schema = vol.Schema([str])
    kwargs_schema = vol.Schema(
        {
            vol.Optional("local_only"): bool,
            vol.Optional("methods"): list,
        }
    )


class LegacyMQTTTrigger(WaitUntilDecorator):
    """MQTT trigger stub for testing legacy wait_until kwargs."""

    name = "mqtt_trigger"
    args_schema = vol.Schema([str])
    kwargs_schema = vol.Schema({vol.Optional("encoding"): str})


@pytest.mark.asyncio
async def test_wait_until_accepts_decorator_kwargs(hass):
    """task.wait_until accepts the same keyword names as the decorators."""
    DecoratorManager.hass = hass
    set_registry_decorators(
        {
            "webhook_trigger": LegacyWebhookTrigger,
            "mqtt_trigger": LegacyMQTTTrigger,
        }
    )
    captured = {}
    original_validate = WaitUntilDecoratorManager.validate

    async def record_validate(self):
        await original_validate(self)
        for dec in self.get_decorators(WaitUntilDecorator):
            captured[dec.name] = dict(dec.kwargs)

    async def noop_start(self):
        return None

    async def noop_wait(self):
        return {}

    with (
        patch.object(WaitUntilDecoratorManager, "validate", record_validate),
        patch.object(WaitUntilDecoratorManager, "start", noop_start),
        patch.object(WaitUntilDecoratorManager, "wait_until", noop_wait),
    ):
        await DecoratorRegistry.wait_until(
            DummyAstCtx(),
            None,
            webhook_trigger="wu_hook",
            local_only=False,
            methods=["GET"],
            mqtt_trigger="topic",
            encoding="latin-1",
        )

    assert captured["webhook_trigger"] == {"local_only": False, "methods": ["GET"]}
    assert captured["mqtt_trigger"] == {"encoding": "latin-1"}


@pytest.mark.asyncio
async def test_wait_until_accepts_legacy_prefixed_kwargs(hass):
    """task.wait_until accepts the legacy prefixed keyword aliases."""
    DecoratorManager.hass = hass
    set_registry_decorators(
        {
            "webhook_trigger": LegacyWebhookTrigger,
            "mqtt_trigger": LegacyMQTTTrigger,
        }
    )
    captured = {}
    original_validate = WaitUntilDecoratorManager.validate

    async def record_validate(self):
        await original_validate(self)
        for dec in self.get_decorators(WaitUntilDecorator):
            captured[dec.name] = dict(dec.kwargs)

    async def noop_start(self):
        return None

    async def noop_wait(self):
        return {}

    with (
        patch.object(WaitUntilDecoratorManager, "validate", record_validate),
        patch.object(WaitUntilDecoratorManager, "start", noop_start),
        patch.object(WaitUntilDecoratorManager, "wait_until", noop_wait),
    ):
        await DecoratorRegistry.wait_until(
            DummyAstCtx(),
            None,
            webhook_trigger="wu_hook",
            webhook_local_only=False,
            webhook_methods=["GET"],
            mqtt_trigger="topic",
            mqtt_trigger_encoding="latin-1",
        )

    assert captured["webhook_trigger"] == {"local_only": False, "methods": ["GET"]}
    assert captured["mqtt_trigger"] == {"encoding": "latin-1"}


@pytest.mark.asyncio
async def test_wait_until_rejects_both_spellings(hass):
    """Giving both a keyword and its legacy alias is an error."""
    DecoratorManager.hass = hass
    set_registry_decorators({"webhook_trigger": LegacyWebhookTrigger})

    with pytest.raises(TypeError, match="multiple values"):
        await DecoratorRegistry.wait_until(
            DummyAstCtx(),
            None,
            webhook_trigger="wu_hook",
            webhook_local_only=False,
            local_only=True,
        )


@pytest.mark.asyncio
async def test_wait_until_positional_webhook_args(hass):
    """The positional form reaches local_only and methods."""

    class PermissiveTrigger(WaitUntilDecorator):
        """Trigger stub that accepts any positional argument."""

        args_schema = vol.Schema([object])
        kwargs_schema = vol.Schema({}, extra=vol.ALLOW_EXTRA)

    DecoratorManager.hass = hass
    set_registry_decorators(
        {
            "state_trigger": type("StateTrigger", (PermissiveTrigger,), {"name": "state_trigger"}),
            "state_check_now": type("StateCheckNow", (PermissiveTrigger,), {"name": "state_check_now"}),
            "time_trigger": type("TimeTrigger", (PermissiveTrigger,), {"name": "time_trigger"}),
            "event_trigger": type("EventTrigger", (PermissiveTrigger,), {"name": "event_trigger"}),
            "mqtt_trigger": LegacyMQTTTrigger,
            "webhook_trigger": LegacyWebhookTrigger,
        }
    )
    captured = {}

    async def record_validate(self):
        for dec in self.get_decorators(WaitUntilDecorator):
            captured[dec.name] = dict(dec.spec.kwargs)

    async def noop_start(self):
        return None

    async def noop_wait(self):
        return {}

    with (
        patch.object(WaitUntilDecoratorManager, "validate", record_validate),
        patch.object(WaitUntilDecoratorManager, "start", noop_start),
        patch.object(WaitUntilDecoratorManager, "wait_until", noop_wait),
    ):
        await DecoratorRegistry.wait_until(
            DummyAstCtx(),
            None,
            "input_boolean.x",
            False,
            False,
            "my_event",
            "topic",
            "latin-1",
            "wu_hook",
            False,
            ["GET"],
        )

    assert captured["webhook_trigger"] == {"local_only": False, "methods": ["GET"]}
    assert captured["mqtt_trigger"] == {"encoding": "latin-1"}


@pytest.mark.asyncio
async def test_wait_until_ignores_dispatch_after_completion(hass):
    """Repeated dispatches after completion should be ignored."""
    DecoratorManager.hass = hass
    dm = WaitUntilDecoratorManager(DummyAstCtx())
    dm.update_status(DecoratorManagerStatus.RUNNING)
    trigger = object()

    await dm.dispatch(DispatchData({"value": 1}, trigger=trigger))
    await dm.dispatch(DispatchData({"value": 2}, trigger=trigger))

    assert await dm.wait_until() == {"value": 1}
    assert dm.status is DecoratorManagerStatus.STOPPED


@pytest.mark.asyncio
async def test_wait_until_ignores_exception_after_completion(hass):
    """Late exceptions should not override an already completed result."""
    DecoratorManager.hass = hass
    dm = WaitUntilDecoratorManager(DummyAstCtx())
    dm.update_status(DecoratorManagerStatus.RUNNING)
    trigger = object()

    await dm.dispatch(DispatchData({"value": 1}, trigger=trigger))
    await dm.handle_exception(RuntimeError("late"))

    assert await dm.wait_until() == {"value": 1}


@pytest.mark.asyncio
async def test_wait_until_stops_decorators_when_cancelled(hass):
    """Cancelling the waiting task should stop the wait's decorators."""
    DecoratorManager.hass = hass
    events: list[tuple[str, str]] = []
    dm = WaitUntilDecoratorManager(DummyAstCtx())
    dm.add(make_recording_decorator("trigger", events))
    await dm.validate()
    await dm.start()

    waiter = asyncio.create_task(dm.wait_until())
    await asyncio.sleep(0)
    waiter.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiter

    assert ("stop", "trigger") in events
    assert dm.status is DecoratorManagerStatus.STOPPED


@pytest.mark.asyncio
async def test_function_decorator_manager_cancel_calls_result_handlers(hass):
    """Canceled calls should still notify result handlers with None."""
    DecoratorManager.hass = hass
    manager = FunctionDecoratorManager(DummyAstCtx(), DummyEvalFuncVar())
    call_handler = make_cancel_call_handler()
    result_handler = make_recording_result_handler()
    call_ast_ctx = DummyCallAstCtx(result="unused")
    manager.add(call_handler)
    manager.add(result_handler)

    await call_function_manager(
        manager,
        make_dispatch_data({"arg1": 1}, call_ast_ctx=call_ast_ctx, hass_context=Context(id="call-parent")),
    )

    assert call_handler.seen == [{"arg1": 1}]
    assert result_handler.results == [None]
    assert not call_ast_ctx.calls


@pytest.mark.asyncio
async def test_function_decorator_manager_success_calls_result_handlers(hass):
    """Successful calls should pass the function result to result handlers."""
    DecoratorManager.hass = hass
    manager = FunctionDecoratorManager(DummyAstCtx(), DummyEvalFuncVar())
    result_handler = make_recording_result_handler()
    call_ast_ctx = DummyCallAstCtx(result="ok")
    manager.add(result_handler)
    hass_context = Context(id="call-parent")
    func_args = {"trigger_type": "state", "var_name": "sensor.x", "value": "on", "arg1": object()}
    fired_events = []

    def event_listener(event):
        fired_events.append(event)

    hass.bus.async_listen("pyscript_running", event_listener)

    with patch.object(Function, "store_hass_context") as store_hass_context:
        await call_function_manager(
            manager,
            make_dispatch_data(func_args, call_ast_ctx=call_ast_ctx, hass_context=hass_context),
        )
        await hass.async_block_till_done()

    assert call_ast_ctx.calls == [(manager.eval_func, None, func_args)]
    assert result_handler.results == ["ok"]
    assert len(fired_events) == 1
    assert fired_events[0].data == {
        "name": "file_hello_func",
        "entity_id": "pyscript.file_hello_func",
        # only the func_args the logbook uses are kept
        "func_args": {"trigger_type": "state", "var_name": "sensor.x", "value": "on"},
    }
    store_hass_context.assert_called_once_with(hass_context)


@pytest.mark.asyncio
async def test_function_decorator_manager_call_drops_undeclared_kwargs(hass):
    """A dispatch kwarg the function doesn't declare (and has no **kwargs) is dropped before the call."""
    DecoratorManager.hass = hass
    manager = FunctionDecoratorManager(DummyAstCtx(), DummyEvalFuncVar())
    manager.eval_func.func_def = ast.parse("def _stub(value=None): pass").body[0]
    call_ast_ctx = DummyCallAstCtx(result="ok")

    with patch.object(Function, "store_hass_context"):
        await call_function_manager(
            manager,
            make_dispatch_data(
                {"value": 1, "extra": "unused"}, call_ast_ctx=call_ast_ctx, hass_context=Context(id="cid")
            ),
        )

    assert call_ast_ctx.calls == [(manager.eval_func, None, {"value": 1})]


@pytest.mark.asyncio
async def test_function_decorator_manager_call_excludes_posonly_args(hass):
    """A positional-only parameter can never be filled by keyword dispatch, so it's excluded from the call."""
    DecoratorManager.hass = hass
    manager = FunctionDecoratorManager(DummyAstCtx(), DummyEvalFuncVar())
    manager.eval_func.func_def = ast.parse("def _stub(value=None, /): pass").body[0]
    call_ast_ctx = DummyCallAstCtx(result="ok")

    with patch.object(Function, "store_hass_context"):
        await call_function_manager(
            manager,
            make_dispatch_data({"value": 1}, call_ast_ctx=call_ast_ctx, hass_context=Context(id="cid")),
        )

    assert call_ast_ctx.calls == [(manager.eval_func, None, {})]


@pytest.mark.asyncio
async def test_function_decorator_manager_call_includes_kwonly_args(hass):
    """A keyword-only parameter can be filled by keyword dispatch, so it's kept in the accepted set."""
    DecoratorManager.hass = hass
    manager = FunctionDecoratorManager(DummyAstCtx(), DummyEvalFuncVar())
    manager.eval_func.func_def = ast.parse("def _stub(*, value=None): pass").body[0]
    call_ast_ctx = DummyCallAstCtx(result="ok")

    with patch.object(Function, "store_hass_context"):
        await call_function_manager(
            manager,
            make_dispatch_data(
                {"value": 1, "extra": "unused"}, call_ast_ctx=call_ast_ctx, hass_context=Context(id="cid")
            ),
        )

    assert call_ast_ctx.calls == [(manager.eval_func, None, {"value": 1})]


@pytest.mark.asyncio
async def test_function_decorator_manager_logs_call_exception(hass):
    """Failed decorated function calls should be routed through the manager."""
    DecoratorManager.hass = hass
    ast_ctx = DummyAstCtx()
    manager = FunctionDecoratorManager(ast_ctx, DummyEvalFuncVar())
    call_ast_ctx = DummyCallAstCtx(exc=RuntimeError("decorated call failed"))

    await call_function_manager(
        manager,
        make_dispatch_data({"arg1": 1}, call_ast_ctx=call_ast_ctx, hass_context=Context(id="call-parent")),
    )

    assert call_ast_ctx.calls == [(manager.eval_func, None, {"arg1": 1})]
    assert len(ast_ctx.logged_exceptions) == 1
    assert str(ast_ctx.logged_exceptions[0]) == "decorated call failed"


@pytest.mark.asyncio
async def test_function_decorator_manager_exception_calls_handle_call_exception(hass):
    """On exception path, result handlers should receive handle_call_exception (not handle_call_result)."""
    DecoratorManager.hass = hass
    ast_ctx = DummyAstCtx()
    manager = FunctionDecoratorManager(ast_ctx, DummyEvalFuncVar())
    result_handler = make_full_recording_result_handler()
    manager.add(result_handler)
    exc = RuntimeError("boom")
    call_ast_ctx = DummyCallAstCtx(exc=exc)

    await call_function_manager(
        manager,
        make_dispatch_data({"arg1": 1}, call_ast_ctx=call_ast_ctx, hass_context=Context(id="call-parent")),
    )

    assert result_handler.exceptions == [exc]
    assert not result_handler.results
    assert result_handler.canceled_calls == 0
    # exception is still logged via the manager
    assert ast_ctx.logged_exceptions == [exc]


@pytest.mark.asyncio
async def test_function_decorator_manager_task_cancelled(hass):
    """A call cancelled while running (e.g. by @task_unique) resolves result handlers and stays cancelled."""
    DecoratorManager.hass = hass
    ast_ctx = DummyAstCtx()
    manager = FunctionDecoratorManager(ast_ctx, DummyEvalFuncVar())
    result_handler = make_full_recording_result_handler()
    manager.add(result_handler)
    call_ast_ctx = DummyCallAstCtx(exc=asyncio.CancelledError())

    with pytest.raises(asyncio.CancelledError):
        await call_function_manager(
            manager,
            make_dispatch_data(
                {"arg1": 1}, call_ast_ctx=call_ast_ctx, hass_context=Context(id="call-parent")
            ),
        )

    assert result_handler.canceled_calls == 1
    assert not result_handler.results
    assert not result_handler.exceptions
    assert not ast_ctx.logged_exceptions


@pytest.mark.asyncio
async def test_function_decorator_manager_cancel_calls_handle_call_canceled(hass):
    """On CallHandler veto, result handlers should receive handle_call_canceled (not handle_call_result)."""
    DecoratorManager.hass = hass
    manager = FunctionDecoratorManager(DummyAstCtx(), DummyEvalFuncVar())
    call_handler = make_cancel_call_handler()
    result_handler = make_full_recording_result_handler()
    call_ast_ctx = DummyCallAstCtx(result="unused")
    manager.add(call_handler)
    manager.add(result_handler)

    await call_function_manager(
        manager,
        make_dispatch_data({"arg1": 1}, call_ast_ctx=call_ast_ctx, hass_context=Context(id="call-parent")),
    )

    assert call_handler.seen == [{"arg1": 1}]
    assert result_handler.canceled_calls == 1
    assert not result_handler.results
    assert not result_handler.exceptions
    assert not call_ast_ctx.calls


@pytest.mark.asyncio
async def test_function_decorator_manager_dispatch_veto_calls_handle_call_canceled(hass):
    """On TriggerHandler veto, result handlers should receive handle_call_canceled."""
    DecoratorManager.hass = hass
    manager = FunctionDecoratorManager(DummyAstCtx(), DummyEvalFuncVar())
    trigger_handler = make_cancel_dispatch_handler()
    result_handler = make_full_recording_result_handler()
    manager.add(trigger_handler)
    manager.add(result_handler)

    await manager.dispatch(make_dispatch_data({"arg1": 1}))

    assert trigger_handler.seen == [{"arg1": 1}]
    assert result_handler.canceled_calls == 1
    assert not result_handler.results
    assert not result_handler.exceptions


@pytest.mark.asyncio
async def test_function_decorator_manager_result_handler_failure_does_not_block_siblings(hass):
    """A buggy result handler should be routed via handle_exception and not stop siblings."""
    DecoratorManager.hass = hass
    ast_ctx = DummyAstCtx()
    manager = FunctionDecoratorManager(ast_ctx, DummyEvalFuncVar())

    handler_bug = RuntimeError("broken handler boom")

    class _BrokenHandler(CallResultHandlerDecorator):
        name = "broken_handler"

        async def handle_call_result(self, data: DispatchData, result: object) -> None:
            raise handler_bug

    broken = make_decorator(_BrokenHandler)
    sibling = make_full_recording_result_handler()
    call_ast_ctx = DummyCallAstCtx(result="ok")
    manager.add(broken)
    manager.add(sibling)

    await call_function_manager(
        manager,
        make_dispatch_data({"arg1": 1}, call_ast_ctx=call_ast_ctx, hass_context=Context(id="cid")),
    )

    assert sibling.results == ["ok"]
    assert ast_ctx.logged_exceptions == [handler_bug]


@pytest.mark.asyncio
async def test_function_decorator_manager_stops_when_function_is_deleted(hass):
    """Deleting the function of a running manager should stop the manager."""
    DecoratorManager.hass = hass
    func_var = DummyEvalFuncVar()
    manager = FunctionDecoratorManager(DummyAstCtx(), func_var)
    manager.update_status(DecoratorManagerStatus.RUNNING)

    del func_var
    gc.collect()
    await hass.async_block_till_done()

    assert manager.status is DecoratorManagerStatus.STOPPED


def test_function_decorator_manager_finalizer_skips_closed_loop():
    """A running manager whose function goes away after HA closed the loop must not schedule stop()."""
    closed_loop = asyncio.new_event_loop()
    closed_loop.close()
    create_task = Mock()
    DecoratorManager.hass = SimpleNamespace(loop=closed_loop, async_create_task=create_task)
    func_var = DummyEvalFuncVar()
    manager = FunctionDecoratorManager(DummyAstCtx(), func_var)
    manager.update_status(DecoratorManagerStatus.RUNNING)

    del func_var
    gc.collect()

    create_task.assert_not_called()
    assert manager.status is DecoratorManagerStatus.RUNNING


def test_function_decorator_manager_finalizer_does_not_keep_manager_alive():
    """The finalizer callback must not keep a manager (and its GlobalContext) alive."""
    func_var = DummyEvalFuncVar()
    manager = FunctionDecoratorManager(DummyAstCtx(), func_var)
    manager_ref = weakref.ref(manager)

    del manager
    gc.collect()

    assert manager_ref() is None


@pytest.mark.asyncio
async def test_function_decorator_manager_finalizer_not_run_at_exit(hass):
    """The finalizer should not run from atexit, after HA has closed the loop."""
    DecoratorManager.hass = hass
    func_var = DummyEvalFuncVar()
    manager = FunctionDecoratorManager(DummyAstCtx(), func_var)

    assert manager.func_var_finalizer.alive
    assert manager.func_var_finalizer.atexit is False


@pytest.mark.asyncio
async def test_function_decorator_manager_finalizer_in_worker_thread(hass, caplog):
    """Deleting the function in a worker thread should stop the manager via the loop."""
    DecoratorManager.hass = hass
    holder = [DummyEvalFuncVar()]
    manager = FunctionDecoratorManager(DummyAstCtx(), holder[0])
    manager.update_status(DecoratorManagerStatus.RUNNING)

    def drop():
        holder.clear()
        gc.collect()

    await hass.async_add_executor_job(drop)
    await hass.async_block_till_done()

    assert manager.status is DecoratorManagerStatus.STOPPED
    assert "thread other than the event loop" not in caplog.text


@pytest.mark.asyncio
async def test_call_result_handler_default_handle_call_exception_forwards_none():
    """Default handle_call_exception should forward the call to handle_call_result with None."""
    handler = make_recording_result_handler()
    await handler.handle_call_exception(make_dispatch_data({}), RuntimeError("boom"))
    assert handler.results == [None]


@pytest.mark.asyncio
async def test_call_result_handler_default_handle_call_canceled_forwards_none():
    """Default handle_call_canceled should forward the call to handle_call_result with None."""
    handler = make_recording_result_handler()
    await handler.handle_call_canceled(make_dispatch_data({}))
    assert handler.results == [None]


def test_decorator_registry_register_requires_name():
    """Registry should reject decorators without a declared name."""

    class NamelessDecorator(Decorator):
        pass

    set_registry_decorators({})

    with pytest.raises(TypeError, match="Decorator name is required"):
        DecoratorRegistry.register(NamelessDecorator)


def test_decorator_registry_warns_on_override(caplog):
    """Registering the same decorator name twice should warn."""

    class FirstDecorator(Decorator):
        name = "duplicate"

    class SecondDecorator(Decorator):
        name = "duplicate"

    set_registry_decorators({})

    DecoratorRegistry.register(FirstDecorator)
    with caplog.at_level(logging.WARNING):
        DecoratorRegistry.register(SecondDecorator)

    assert "Overriding decorator: duplicate" in caplog.text
    assert get_registry_decorators()["duplicate"] is SecondDecorator


def test_global_context_initializes_hass_and_app_config(hass):
    """GlobalContext should expose hass and copy app_config when configured."""
    setup_global_context_function_hass(hass, {CONF_HASS_IS_GLOBAL: True})
    app_config = {"name": "demo"}

    with patch.object(Function, "hass", hass):
        global_ctx = GlobalContext("file.hello", app_config=app_config)

    assert global_ctx.global_sym_table["hass"] is hass
    assert global_ctx.global_sym_table["pyscript.app_config"] == {"name": "demo"}
    assert global_ctx.global_sym_table["pyscript.app_config"] is not app_config


@pytest.mark.asyncio
async def test_global_context_start_and_stop_schedule_decorator_managers(hass):
    """start() and stop() should fan out to delayed decorator managers."""
    setup_global_context_function_hass(hass)

    with patch.object(Function, "hass", hass):
        global_ctx = GlobalContext("file.hello")
        global_ctx.set_auto_start(True)
        manager = DummyAsyncManager()

        global_ctx.dms_delay_start.add(manager)

        global_ctx.start()
        await hass.async_block_till_done()

        assert manager.start_calls == 1
        assert global_ctx.dms_delay_start == set()

        global_ctx.stop()
        await hass.async_block_till_done()

    assert manager.stop_calls == 1
    assert global_ctx.dms == set()
    assert global_ctx.dms_delay_start == set()
    assert global_ctx.auto_start is False


@pytest.mark.asyncio
async def test_global_context_stops_manager_that_is_still_starting(hass):
    """stop() should also stop a manager whose start() hasn't finished yet."""
    setup_global_context_function_hass(hass)
    finish_start = asyncio.Event()

    class SlowManager(DummyAsyncManager):
        """Manager that waits while starting."""

        async def start(self) -> None:
            """Start, but don't return until told to."""
            await super().start()
            await finish_start.wait()

    with patch.object(Function, "hass", hass):
        global_ctx = GlobalContext("file.hello")
        global_ctx.set_auto_start(True)
        manager = SlowManager()
        global_ctx.dms_delay_start.add(manager)

        global_ctx.start()
        await asyncio.sleep(0)
        global_ctx.stop()
        finish_start.set()
        await hass.async_block_till_done()

    assert manager.stop_calls == 1


@pytest.mark.asyncio
async def test_global_context_forgets_manager_that_did_not_start(hass):
    """A manager that isn't running after start() should not stay in the context."""
    setup_global_context_function_hass(hass)

    class InvalidManager(DummyAsyncManager):
        """Manager that turns out to be invalid when it starts."""

        async def start(self) -> None:
            """Refuse to start."""
            self.status = DecoratorManagerStatus.INVALID

    with patch.object(Function, "hass", hass):
        global_ctx = GlobalContext("file.hello")
        global_ctx.set_auto_start(True)
        manager = InvalidManager()
        global_ctx.dms_delay_start.add(manager)

        global_ctx.start()
        await hass.async_block_till_done()
        assert global_ctx.dms == set()

        global_ctx.stop()
        await hass.async_block_till_done()

    assert manager.stop_calls == 0


@pytest.mark.asyncio
async def test_global_context_stopped_before_manager_starts():
    """A manager should not start if its context was stopped first."""
    global_ctx = GlobalContext("file.hello")
    global_ctx.set_auto_start(True)
    manager = DummyAsyncManager()

    starting = global_ctx.start_manager(manager)
    global_ctx.stop()
    await starting

    assert manager.start_calls == 0
    assert global_ctx.dms == set()


@pytest.mark.asyncio
async def test_global_context_create_decorator_manager_delays_or_autostarts(hass):
    """Validated decorator managers should be delayed or started based on auto_start."""
    setup_global_context_function_hass(hass)
    FakeFunctionDecoratorManager.instances = []
    FakeFunctionDecoratorManager.status_after_validate = DecoratorManagerStatus.VALIDATED
    FakeFunctionDecoratorManager.validate_exception = None
    delayed_ast_ctx = DummyAstCtx("file.hello.func_delayed")
    immediate_ast_ctx = DummyAstCtx("file.hello.func_immediate")
    func_var = DummyEvalFuncVar()
    decorators = [make_recording_decorator("one", [])]

    with (
        patch.object(Function, "hass", hass),
        patch.object(global_ctx_module, "FunctionDecoratorManager", FakeFunctionDecoratorManager),
    ):
        delayed_ctx = GlobalContext("file.hello")
        await delayed_ctx.create_decorator_manager(decorators, delayed_ast_ctx, func_var)

        immediate_ctx = GlobalContext("file.hello2")
        immediate_ctx.set_auto_start(True)
        await immediate_ctx.create_decorator_manager(decorators, immediate_ast_ctx, func_var)

    assert len(FakeFunctionDecoratorManager.instances) == 2
    delayed_dm = FakeFunctionDecoratorManager.instances[0]
    immediate_dm = FakeFunctionDecoratorManager.instances[1]

    assert delayed_dm.added == decorators
    assert delayed_dm.validate_calls == 1
    assert delayed_dm.start_calls == 0
    assert delayed_dm not in delayed_ctx.dms
    assert delayed_dm in delayed_ctx.dms_delay_start

    assert immediate_dm.added == decorators
    assert immediate_dm.validate_calls == 1
    assert immediate_dm.start_calls == 1
    assert immediate_dm in immediate_ctx.dms
    assert immediate_dm not in immediate_ctx.dms_delay_start


@pytest.mark.asyncio
async def test_global_context_create_decorator_manager_ignores_non_validated_status(hass):
    """Managers that do not validate successfully should not be registered."""
    setup_global_context_function_hass(hass)
    FakeFunctionDecoratorManager.instances = []
    FakeFunctionDecoratorManager.status_after_validate = DecoratorManagerStatus.NO_DECORATORS
    FakeFunctionDecoratorManager.validate_exception = None
    ast_ctx = DummyAstCtx()

    with (
        patch.object(Function, "hass", hass),
        patch.object(global_ctx_module, "FunctionDecoratorManager", FakeFunctionDecoratorManager),
    ):
        global_ctx = GlobalContext("file.hello")
        await global_ctx.create_decorator_manager(
            [make_recording_decorator("one", [])], ast_ctx, DummyEvalFuncVar()
        )

    assert FakeFunctionDecoratorManager.instances[0].validate_calls == 1
    assert global_ctx.dms == set()
    assert global_ctx.dms_delay_start == set()
    assert not ast_ctx.logged_exceptions


@pytest.mark.asyncio
async def test_global_context_create_decorator_manager_logs_validation_exception(hass):
    """Validation exceptions should be logged on the AST context."""
    setup_global_context_function_hass(hass)
    FakeFunctionDecoratorManager.instances = []
    FakeFunctionDecoratorManager.status_after_validate = DecoratorManagerStatus.VALIDATED
    FakeFunctionDecoratorManager.validate_exception = RuntimeError("validation failed")
    ast_ctx = DummyAstCtx()

    with (
        patch.object(Function, "hass", hass),
        patch.object(global_ctx_module, "FunctionDecoratorManager", FakeFunctionDecoratorManager),
    ):
        global_ctx = GlobalContext("file.hello")
        await global_ctx.create_decorator_manager(
            [make_recording_decorator("one", [])], ast_ctx, DummyEvalFuncVar()
        )

    assert FakeFunctionDecoratorManager.instances[0].validate_calls == 1
    assert len(ast_ctx.logged_exceptions) == 1
    assert str(ast_ctx.logged_exceptions[0]) == "validation failed"
    assert global_ctx.dms == set()
    assert global_ctx.dms_delay_start == set()


class ResultTrigger(TriggerDecorator, RequestResponseDecorator):
    """Minimal trigger with RequestResponseDecorator for unit tests."""

    name = "result_trigger"

    async def dispatch_request(self, data: DispatchData) -> None:
        """Start the call through the trigger handlers."""
        await self.dispatch(data)


@pytest.mark.asyncio
async def test_request_response_decorator_responds_only_to_own_pending_requests(hass):
    """respond() answers only this decorator's requests, and only while the caller is still waiting."""
    own, other = make_decorator(ResultTrigger), make_decorator(ResultTrigger)

    def make_call(trigger: RequestResponseDecorator) -> tuple[DispatchData, asyncio.Future]:
        future = hass.loop.create_future()
        data = DispatchData({}, trigger=trigger, trigger_context={_RESPONSE_FUTURE: future})
        return data, future

    data, future = make_call(other)
    own.respond(data, "ignored")
    assert not future.done()

    data, future = make_call(own)
    await own.handle_call_result(data, "first")
    own.respond(data, "second")
    assert future.result() == "first"

    data, future = make_call(own)
    await own.handle_call_canceled(data)
    assert future.result() is None

    data, future = make_call(own)
    own.respond(data, exc=RuntimeError("boom"))
    assert isinstance(future.exception(), RuntimeError)
