"""Test pyscript decorator syntax error and eval-time exception reporting."""

import pytest


@pytest.mark.asyncio
async def test_decorator_errors(hass, pyscript, caplog):
    """Test decorator syntax and run-time errors."""
    await pyscript.start("""
seq_num = 0

@time_trigger("startup")
def func_startup_sync(trigger_type=None, trigger_time=None):
    global seq_num

    seq_num += 1
    log.info(f"func_startup_sync setting pyscript.done = {seq_num}, trigger_type = {trigger_type}, trigger_time = {trigger_time}")
    pyscript.done = seq_num

@state_trigger("z + ")
def func1():
    pass

@event_trigger("some_event", "func(")
def func2():
    pass

@state_trigger("True")
@state_active("z = 1")
def func3():
    pass

@state_trigger("1 / int(pyscript.var1)")
def func5():
    pass

@state_trigger("False", ["False", "False", "pyscript.var6"])
@state_active("1 / pyscript.var6")
def func6():
    pass

@state_trigger("False", "False", ["pyscript.var7"])
def func7():
    global seq_num

    try:
        task.wait_until(state_trigger="z +")
    except SyntaxError as exc:
        log.error(exc)

    try:
        task.wait_until(event_trigger=["event", "z+"])
    except SyntaxError as exc:
        log.error(exc)

    try:
        task.wait_until(state_trigger="pyscript.var1 + 1")
    except TypeError as exc:
        log.error(exc)

    seq_num += 1
    pyscript.done = seq_num

@state_trigger("pyscript.var_done")
def func_wrapup():
    global seq_num

    seq_num += 1
    pyscript.done = seq_num

@state_trigger("z")
def func8():
    pass

""")
    # the decorators with syntax errors fail when the script loads
    await pyscript.wait_exception(SyntaxError, match="invalid syntax (file.hello.func1 @state_trigger()")
    assert "line 1, in file.hello.func1 @state_trigger()" in caplog.text

    await pyscript.wait_exception(
        SyntaxError, match="'(' was never closed (file.hello.func2 @event_trigger()"
    )
    assert "line 1, in file.hello.func2 @event_trigger()" in caplog.text

    await pyscript.wait_exception(SyntaxError, match="invalid syntax (file.hello.func3 @state_active()")
    assert "line 1, in file.hello.func3 @state_active()" in caplog.text

    seq_num = 0

    seq_num += 1
    # the startup trigger has run
    await pyscript.wait_done(seq_num)

    hass.states.async_set("pyscript.var1", 1)
    hass.states.async_set("pyscript.var1", 0)
    await pyscript.wait_exception(ZeroDivisionError)
    assert (
        """line 1, in file.hello.func5 @state_trigger()
    1 / int(pyscript.var1)
    ~~^~~~~~~~~~~~~~~~~~~~
ZeroDivisionError: division by zero"""
        in caplog.text
    )

    hass.states.async_set("pyscript.var6", 1)
    await pyscript.wait_exception(TypeError)
    assert (
        """line 1, in file.hello.func6 @state_active()
    1 / pyscript.var6
    ~~^~~~~~~~~~~~~~~
TypeError: unsupported operand type(s) for /: 'int' and 'StateVal'"""
        in caplog.text
    )

    seq_num += 1
    hass.states.async_set("pyscript.var7", 1)
    await pyscript.wait_done(seq_num)
    # assert "unexpected EOF while parsing (file.hello.func7 state_trigger, line 1)" in caplog.text   # <= 3.9
    assert "invalid syntax (file.hello.func7 state_trigger, line 1)" in caplog.text
    assert 'can only concatenate str (not "int") to str' in caplog.text

    seq_num += 1
    hass.states.async_set("pyscript.var_done", 1)
    await pyscript.wait_done(seq_num)
    assert (
        "trigger file.hello.func8: @state_trigger is not watching any variables; will never trigger"
        in caplog.text
    )


@pytest.mark.asyncio
async def test_decorator_errors_missing_trigger(pyscript):
    """Test decorator syntax and run-time errors."""
    await pyscript.start("""
@state_active("z + ")
def func4():
    pass
""")
    await pyscript.wait_exception(
        ValueError,
        match="func4 defined in file.hello: needs at least one trigger decorator (ie: event_trigger, mqtt_trigger, sentence_trigger, state_trigger, time_trigger, webhook_trigger)",
    )


@pytest.mark.asyncio
async def test_trigger_expression_errors(hass, pyscript, caplog):
    """Legacy trigger expression errors should not stop trigger loops."""
    await pyscript.start("""
seq_num = 0

@time_trigger("startup")
def func_startup_sync(trigger_type=None, trigger_time=None):
    global seq_num

    seq_num += 1
    pyscript.done = seq_num

@event_trigger("test_event", "1 / int(arg1)")
def func1(arg1=None):
    global seq_num

    seq_num += 1
    pyscript.done = ["event", seq_num, arg1]

@state_trigger("1 / int(pyscript.var1)")
def func2(var_name=None, value=None):
    global seq_num

    seq_num += 1
    pyscript.done = ["state", seq_num, var_name, int(value)]
""")
    await pyscript.wait_done(1)

    hass.bus.async_fire("test_event", {"arg1": 0})
    await pyscript.wait_exception(ZeroDivisionError)
    await hass.async_block_till_done()
    assert pyscript.done.empty()

    hass.states.async_set("pyscript.var1", 0)
    await pyscript.wait_exception(ZeroDivisionError)
    await hass.async_block_till_done()
    assert pyscript.done.empty()

    hass.bus.async_fire("test_event", {"arg1": 1})
    await pyscript.wait_done(["event", 2, 1])

    hass.states.async_set("pyscript.var1", 1)
    await pyscript.wait_done(["state", 3, "pyscript.var1", 1])

    assert (
        """line 1, in file.hello.func1 @event_trigger()
    1 / int(arg1)
    ~~^~~~~~~~~~~
ZeroDivisionError: division by zero"""
        in caplog.text
    )

    assert (
        """line 1, in file.hello.func2 @state_trigger()
    1 / int(pyscript.var1)
    ~~^~~~~~~~~~~~~~~~~~~~
ZeroDivisionError: division by zero"""
        in caplog.text
    )


@pytest.mark.asyncio
async def test_traceback_starts_in_script(pyscript, caplog):
    """A traceback starts at the script, not in the pyscript code that caught the exception."""
    await pyscript.start("""
@time_trigger("startup")
def func1():
    1 / 0
""")
    await pyscript.wait_exception(ZeroDivisionError)
    msg = next(rec.getMessage() for rec in caplog.records if "ZeroDivisionError" in rec.getMessage())
    assert msg.splitlines()[1].endswith('hello.py", line 4, in func1')


@pytest.mark.asyncio
async def test_decorator_errors_missing_arg(pyscript):
    """Test decorator syntax and run-time errors."""
    await pyscript.start("""
@state_trigger
def func8():
    pass
""")
    await pyscript.wait_exception(
        TypeError,
        match="function 'func8' defined in file.hello: decorator @state_trigger needs at least one argument",
    )


@pytest.mark.asyncio
async def test_decorator_errors_missing_arg2(pyscript):
    """Test decorator syntax and run-time errors."""
    await pyscript.start("""
@event_trigger
def func9():
    pass
""")
    await pyscript.wait_exception(
        TypeError,
        match="function 'func9' defined in file.hello: decorator @event_trigger needs at least one argument",
    )


@pytest.mark.asyncio
async def test_decorator_errors_bad_arg_type(pyscript):
    """Test decorator syntax and run-time errors."""
    await pyscript.start("""
@state_trigger([None])
def func10():
    pass
""")
    await pyscript.wait_exception(
        TypeError,
        match="function 'func10' defined in file.hello: decorator @state_trigger argument 1 should be a string, or list, or set",
    )


@pytest.mark.asyncio
async def test_decorator_errors_bad_arg_type2(pyscript):
    """Test decorator syntax and run-time errors."""
    await pyscript.start("""
@state_trigger(False)
def func11():
    pass
""")
    await pyscript.wait_exception(
        TypeError,
        match="function 'func11' defined in file.hello: decorator @state_trigger argument 1 should be a string",
    )


@pytest.mark.asyncio
async def test_service_state_active_extra_args(pyscript):
    """Test using extra args to state_active generates an error."""
    await pyscript.start("""
@state_active("arg1", "too many args")
def func4():
    pass
""")
    await pyscript.wait_exception(
        TypeError,
        match="function 'func4' defined in file.hello: decorator @state_active got 2 arguments, expected 1",
    )


@pytest.mark.asyncio
async def test_time_trigger_wrong_arg_type(pyscript):
    """Test using wrong argument type generates an error."""
    await pyscript.start("""
@time_trigger("wrong arg type", 50)
def func6():
    pass
""")
    await pyscript.wait_exception(
        TypeError,
        match="function 'func6' defined in file.hello: decorator @time_trigger argument 2 should be a string",
    )


@pytest.mark.asyncio
async def test_decorator_kwargs(pyscript):
    """Test invalid keyword arguments generates an error."""
    await pyscript.start("""
@time_trigger("invalid kwargs", arg=10)
def func7():
    pass
""")
    await pyscript.wait_exception(
        TypeError,
        match="function 'func7' defined in file.hello: decorator @time_trigger invalid keyword argument 'arg'",
    )


@pytest.mark.asyncio
async def test_decorator_kwargs2(pyscript):
    """Test invalid keyword arguments generates an error."""
    await pyscript.start("""
@task_unique("invalid kwargs", arg=10)
def func7():
    pass
""")
    await pyscript.wait_exception(
        TypeError,
        match="function 'func7' defined in file.hello: decorator @task_unique invalid keyword argument 'arg'",
    )


@pytest.mark.asyncio
async def test_decorator_kwargs3(pyscript):
    """Test invalid keyword arguments type generates an error."""
    await pyscript.start("""
@state_trigger("abc.xyz", kwargs=10)
def func7():
    pass
""")
    await pyscript.wait_exception(
        TypeError,
        match="function 'func7' defined in file.hello: decorator @state_trigger keyword 'kwargs' should be type dict",
    )


@pytest.mark.asyncio
async def test_decorator_kwargs4(pyscript):
    """Test invalid keyword arguments type generates an error."""
    await pyscript.start("""
@state_trigger("abc.xyz", watch=10)
def func7():
    pass
""")
    await pyscript.wait_exception(
        TypeError,
        match="function 'func7' defined in file.hello: decorator @state_trigger keyword 'watch' should be type list or set",
    )


TRIGGER_WHITESPACE_SOURCE = r"""
@time_trigger("startup")
def func_startup():
    pyscript.done = "startup"

@state_trigger(" pyscript.a == '1'\n")
def func_blanks(value=None):
    pyscript.done = "blanks"

@state_trigger('''
    (pyscript.d == '1' and
     pyscript.e == '1')
''')
def func_multiline(value=None):
    pyscript.done = "multiline"

@state_trigger("  pyscript.f  ", "\n pyscript.g == '1'")
def func_any(var_name=None):
    pyscript.done = var_name

@state_trigger(" pyscript.h == '1'")
@state_active("\n pyscript.active == '1'\n")
def func_active():
    pyscript.done = "active"

@event_trigger("test_event", "\n arg1 == 1 \n")
def func_event(arg1=None):
    pyscript.done = "event"
"""


@pytest.mark.asyncio
async def test_trigger_expression_whitespace(hass, pyscript, caplog):
    """Trigger expressions may start and end with spaces, tabs and new lines."""
    await pyscript.start(TRIGGER_WHITESPACE_SOURCE)
    await pyscript.wait_done("startup")

    async def check(expected):
        await pyscript.wait_done(expected)

    hass.states.async_set("pyscript.a", "1")
    await check("blanks")
    hass.states.async_set("pyscript.d", "1")
    hass.states.async_set("pyscript.e", "1")
    await check("multiline")

    # the entity name is trimmed too, so it still means "any change" (even to a false value)
    # and the name is exact
    hass.states.async_set("pyscript.f", "")
    await check("pyscript.f")
    hass.states.async_set("pyscript.g", "1")
    await check("pyscript.g")

    hass.states.async_set("pyscript.h", "1")
    await hass.async_block_till_done()
    assert pyscript.done.empty()
    hass.states.async_set("pyscript.active", "1")
    hass.states.async_set("pyscript.h", "0")
    hass.states.async_set("pyscript.h", "1")
    await check("active")

    hass.bus.async_fire("test_event", {"arg1": 0})
    await hass.async_block_till_done()
    assert pyscript.done.empty()
    hass.bus.async_fire("test_event", {"arg1": 1})
    await check("event")

    assert "IndentationError" not in caplog.text


TRIGGER_COMMENT_SOURCE = r"""
@time_trigger("startup")
def func_startup():
    pyscript.done = "startup"

@state_trigger("pyscript.c1 == '1' # first condition\n", "pyscript.c2 == '1'\t# last condition")
def func_comments(var_name=None):
    pyscript.done = var_name

@state_trigger("  pyscript.c3 == '1'  # only condition\n")
def func_single_comment():
    pyscript.done = "single"
"""


@pytest.mark.asyncio
async def test_trigger_expression_comments(hass, pyscript, caplog):
    """A # comment ending a trigger expression never swallows what follows it."""
    await pyscript.start(TRIGGER_COMMENT_SOURCE)
    await pyscript.wait_done("startup")

    hass.states.async_set("pyscript.c1", "1")
    await pyscript.wait_done("pyscript.c1")
    hass.states.async_set("pyscript.c2", "1")
    await pyscript.wait_done("pyscript.c2")
    hass.states.async_set("pyscript.c3", "1")
    await pyscript.wait_done("single")

    assert "SyntaxError" not in caplog.text
