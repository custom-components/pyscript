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
        task.wait_until(state_trigger("z +"))
    except SyntaxError as exc:
        log.error(exc)

    try:
        task.wait_until(event_trigger("event", "z+"))
    except SyntaxError as exc:
        log.error(exc)

    try:
        task.wait_until(state_trigger("pyscript.var1 + 1"))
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
    await pyscript.wait_exception(SyntaxError, match="invalid syntax (@state_trigger()")
    assert (
        """hello.py", line 12, in func1
    @state_trigger("z + ")
     ~~~~~~~~~~~~~^^^^^^^^
"""
    ) in caplog.text
    assert (
        """hello.py [@state_trigger()]", line 1, in <module>
    z +
"""
    ) in caplog.text

    await pyscript.wait_exception(SyntaxError, match="'(' was never closed (@event_trigger()")
    assert (
        """hello.py", line 16, in func2
    @event_trigger("some_event", "func(")
     ~~~~~~~~~~~~~^^^^^^^^^^^^^^^^^^^^^^^
"""
    ) in caplog.text
    assert (
        """hello.py [@event_trigger()]", line 1, in <module>
    func(
"""
    ) in caplog.text

    await pyscript.wait_exception(SyntaxError, match="invalid syntax (@state_active()")
    assert (
        """hello.py", line 21, in func3
    @state_active("z = 1")
     ~~~~~~~~~~~~^^^^^^^^^
"""
    ) in caplog.text
    assert (
        """hello.py [@state_active()]", line 1, in <module>
    z = 1
      ^
SyntaxError: invalid syntax
"""
    ) in caplog.text

    seq_num = 0

    seq_num += 1
    # the startup trigger has run
    await pyscript.wait_done(seq_num)

    hass.states.async_set("pyscript.var1", 1)
    hass.states.async_set("pyscript.var1", 0)
    await pyscript.wait_exception(ZeroDivisionError)
    assert (
        """hello.py", line 25, in func5
    @state_trigger("1 / int(pyscript.var1)")
     ~~~~~~~~~~~~~^^^^^^^^^^^^^^^^^^^^^^^^^^
"""
    ) in caplog.text
    assert (
        """hello.py [@state_trigger()]", line 1, in <module>
    1 / int(pyscript.var1)
    ~~^~~~~~~~~~~~~~~~~~~~
ZeroDivisionError: division by zero"""
        in caplog.text
    )

    hass.states.async_set("pyscript.var6", 1)
    await pyscript.wait_exception(TypeError)
    assert (
        """hello.py", line 30, in func6
    @state_active("1 / pyscript.var6")
     ~~~~~~~~~~~~^^^^^^^^^^^^^^^^^^^^^
"""
    ) in caplog.text
    assert (
        """hello.py [@state_active()]", line 1, in <module>
    1 / pyscript.var6
    ~~^~~~~~~~~~~~~~~
TypeError: unsupported operand type(s) for /: 'int' and 'StateVal'"""
        in caplog.text
    )

    seq_num += 1
    hass.states.async_set("pyscript.var7", 1)
    await pyscript.wait_done(seq_num)
    assert "invalid syntax (state_trigger, line 1)" in caplog.text
    assert 'can only concatenate str (not "int") to str' in caplog.text

    seq_num += 1
    hass.states.async_set("pyscript.var_done", 1)
    await pyscript.wait_done(seq_num)
    assert (
        "trigger file.hello.func8: @state_trigger is not watching any variables; will never trigger"
        in caplog.text
    )


@pytest.mark.asyncio
async def test_decorator_errors_missing_trigger(pyscript, caplog):
    """Test decorator syntax and run-time errors."""
    await pyscript.start("""
@state_active("z + ")
def func4():
    pass
""")
    await pyscript.wait_exception(ValueError, match="@state_active: needs at least one trigger decorator")
    assert (
        """\
    @state_active("z + ")
     ~~~~~~~~~~~~^^^^^^^^
ValueError: @state_active: needs at least one trigger decorator
"""
    ) in caplog.text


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
        """hello.py", line 11, in func1
    @event_trigger("test_event", "1 / int(arg1)")
     ~~~~~~~~~~~~~^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^
"""
    ) in caplog.text
    assert (
        """hello.py [@event_trigger()]", line 1, in <module>
    1 / int(arg1)
    ~~^~~~~~~~~~~
ZeroDivisionError: division by zero"""
        in caplog.text
    )

    assert (
        """hello.py", line 18, in func2
    @state_trigger("1 / int(pyscript.var1)")
     ~~~~~~~~~~~~~^^^^^^^^^^^^^^^^^^^^^^^^^^
"""
    ) in caplog.text
    assert (
        """hello.py [@state_trigger()]", line 1, in <module>
    1 / int(pyscript.var1)
    ~~^~~~~~~~~~~~~~~~~~~~
ZeroDivisionError: division by zero"""
        in caplog.text
    )


@pytest.mark.asyncio
async def test_trigger_expression_error_in_called_code(hass, pyscript, caplog):
    """An error in code a trigger expression calls shows that code and the exceptions it chains."""
    await pyscript.start("""
@pyscript_compile
def native_check(x):
    return 1 / x

def chained(x):
    try:
        return {}[x]
    except KeyError as exc:
        raise ValueError("bad key") from exc

@state_trigger("native_check(int(pyscript.a))")
def func1():
    pass

@state_trigger("chained(pyscript.b)")
def func2():
    pass
""")
    hass.states.async_set("pyscript.a", "0")
    await pyscript.wait_exception(ZeroDivisionError)
    assert "line 4, in native_check\nZeroDivisionError: division by zero" in caplog.text

    hass.states.async_set("pyscript.b", "x")
    await pyscript.wait_exception(ValueError, match="bad key")
    assert (
        "KeyError: 'x'\n\nThe above exception was the direct cause of the following exception:"
        in caplog.text
    )
    assert (
        """line 10, in chained
    raise ValueError("bad key") from exc
ValueError: bad key"""
        in caplog.text
    )


async def wait_until_error(pyscript, caplog, call, error):
    """Run call in a function and return the logged traceback of its error, checking it has no pyscript internals."""
    await pyscript.start(f"""
@time_trigger("startup")
def func1():
    try:
        {call}
    finally:
        pyscript.done = 1
""")
    await pyscript.wait_exception(error)
    await pyscript.wait_done(1)
    msg = next(rec.exc_text for rec in caplog.records if call in (rec.exc_text or ""))
    assert "decorator.py" not in msg and "decorator_abc.py" not in msg
    return msg


@pytest.mark.asyncio
async def test_wait_until_expression_error(pyscript, caplog):
    """A run-time error in a task.wait_until() expression shows the call, then the expression."""
    msg = await wait_until_error(
        pyscript, caplog, 'task.wait_until(state_trigger("pyscript.a / 0", state_check_now=True))', TypeError
    )
    assert (
        """line 5, in func1
    task.wait_until(state_trigger("pyscript.a / 0", state_check_now=True))
                    ~~~~~~~~~~~~~^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^
"""
    ) in msg
    assert (
        """hello.py [state_trigger]", line 1, in <module>
    pyscript.a / 0
    ~~~~~~~~~~~^~~
TypeError: unsupported operand type(s) for /: 'NoneType' and 'int'
"""
    ) in msg


@pytest.mark.asyncio
async def test_wait_until_expression_syntax_error(pyscript, caplog):
    """A syntax error in a task.wait_until() expression shows the call, then the expression."""
    msg = await wait_until_error(pyscript, caplog, 'task.wait_until(state_trigger("z +"))', SyntaxError)
    assert (
        """hello.py", line 5, in func1
    task.wait_until(state_trigger("z +"))
                    ~~~~~~~~~~~~~^^^^^^^
"""
    ) in msg
    assert (
        """hello.py [state_trigger]", line 1, in <module>
    z +
"""
    ) in msg


@pytest.mark.asyncio
async def test_wait_until_expression_in_module(pyscript, caplog):
    """The waiting function's module provides the source for the expression."""
    pyscript.add_file(
        "modules/checks.py",
        """
def wait():
    task.wait_until(state_trigger("z +"))
""",
    )
    await pyscript.start("""
import checks

@time_trigger("startup")
def run():
    checks.wait()
""")
    exc = await pyscript.wait_exception(SyntaxError)
    assert exc.filename == "state_trigger"
    assert 'modules/checks.py [state_trigger]", line 1' in caplog.text


@pytest.mark.asyncio
async def test_wait_until_argument_error(pyscript, caplog):
    """An argument error in task.wait_until() shows the call and names the argument."""
    msg = await wait_until_error(
        pyscript, caplog, 'task.wait_until(state_trigger="pyscript.a", state_hold=-1)', TypeError
    )
    assert (
        """line 5, in func1
    task.wait_until(state_trigger="pyscript.a", state_hold=-1)
                                                ^^^^^^^^^^^^^
TypeError: @state_trigger: not a valid value
"""
    ) in msg
    assert msg.count("task.wait_until(") == 1


@pytest.mark.asyncio
async def test_wait_until_legacy_argument_error(pyscript, caplog):
    """With the old positional arguments, an error shows the whole call, not another trigger's argument."""
    msg = await wait_until_error(
        pyscript, caplog, 'task.wait_until("pyscript.a", time_trigger=123, timeout=0)', TypeError
    )
    assert msg.endswith("""line 5, in func1
    task.wait_until("pyscript.a", time_trigger=123, timeout=0)
    ~~~~~~~~~~~~~~~^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^
TypeError: @time_trigger: expected str at '[0]'
""")


@pytest.mark.asyncio
async def test_traceback_starts_in_script(pyscript, caplog):
    """The first frame points to the trigger that started the failing call."""
    await pyscript.start("""
@event_trigger("other")
@time_trigger("startup")
def func1():
    1 / 0
""")
    await pyscript.wait_exception(ZeroDivisionError)
    msg = caplog.text[caplog.text.index("hello.py:5 file.hello: ZeroDivisionError: division by zero\n") :]
    assert msg.splitlines()[1].endswith('hello.py", line 3, in func1')
    assert '@time_trigger("startup")' in msg
    assert "@event_trigger" not in msg
    assert 'hello.py", line 5, in func1' in msg


@pytest.mark.asyncio
async def test_decorator_errors_missing_arg(pyscript, caplog):
    """Test decorator syntax and run-time errors."""
    await pyscript.start("""
@state_trigger
def func8():
    pass
""")
    await pyscript.wait_exception(TypeError, match="@state_trigger: needs at least one argument")
    assert (
        """\
    @state_trigger
     ^^^^^^^^^^^^^
TypeError: @state_trigger: needs at least one argument
"""
    ) in caplog.text


@pytest.mark.asyncio
async def test_decorator_errors_missing_arg2(pyscript, caplog):
    """Test decorator syntax and run-time errors."""
    await pyscript.start("""
@event_trigger
def func9():
    pass
""")
    await pyscript.wait_exception(TypeError, match="@event_trigger: expected 1 or 2 arguments")
    assert (
        """\
    @event_trigger
     ^^^^^^^^^^^^^
TypeError: @event_trigger: expected 1 or 2 arguments
"""
    ) in caplog.text


@pytest.mark.asyncio
async def test_decorator_errors_bad_arg_type(pyscript, caplog):
    """Test decorator syntax and run-time errors."""
    await pyscript.start("""
@state_trigger([None])
def func10():
    pass
""")
    await pyscript.wait_exception(
        TypeError, match="@state_trigger: should be a string, or a list or set of strings"
    )
    assert (
        """\
    @state_trigger([None])
                   ^^^^^^
TypeError: @state_trigger: should be a string, or a list or set of strings
"""
    ) in caplog.text


@pytest.mark.asyncio
async def test_decorator_errors_bad_arg_type2(pyscript, caplog):
    """Test decorator syntax and run-time errors."""
    await pyscript.start("""
@state_trigger(False)
def func11():
    pass
""")
    await pyscript.wait_exception(
        TypeError, match="@state_trigger: should be a string, or a list or set of strings"
    )
    assert (
        """\
    @state_trigger(False)
                   ^^^^^
TypeError: @state_trigger: should be a string, or a list or set of strings
"""
    ) in caplog.text


@pytest.mark.asyncio
async def test_service_state_active_extra_args(pyscript, caplog):
    """Test using extra args to state_active generates an error."""
    await pyscript.start("""
@state_active("arg1", "too many args")
def func4():
    pass
""")
    await pyscript.wait_exception(TypeError, match="@state_active: expected 1 argument")
    assert (
        """\
    @state_active("arg1", "too many args")
     ~~~~~~~~~~~~^^^^^^^^^^^^^^^^^^^^^^^^^
TypeError: @state_active: expected 1 argument
"""
    ) in caplog.text


@pytest.mark.asyncio
async def test_time_trigger_wrong_arg_type(pyscript, caplog):
    """Test using wrong argument type generates an error."""
    await pyscript.start("""
@time_trigger("wrong arg type", 50)
def func6():
    pass
""")
    await pyscript.wait_exception(TypeError, match="@time_trigger: expected str")
    assert (
        """\
    @time_trigger("wrong arg type", 50)
                                    ^^
TypeError: @time_trigger: expected str
"""
    ) in caplog.text


@pytest.mark.asyncio
async def test_decorator_kwargs(pyscript, caplog):
    """Test invalid keyword arguments generates an error."""
    await pyscript.start("""
@time_trigger("invalid kwargs", arg=10)
def func7():
    pass
""")
    await pyscript.wait_exception(TypeError, match="@time_trigger: not a valid option")
    assert (
        """\
    @time_trigger("invalid kwargs", arg=10)
                                    ^^^^^^
TypeError: @time_trigger: not a valid option
"""
    ) in caplog.text


@pytest.mark.asyncio
async def test_decorator_kwargs2(pyscript, caplog):
    """Test invalid keyword arguments generates an error."""
    await pyscript.start("""
@task_unique("invalid kwargs", arg=10)
def func7():
    pass
""")
    await pyscript.wait_exception(TypeError, match="@task_unique: not a valid option")
    assert (
        """\
    @task_unique("invalid kwargs", arg=10)
                                   ^^^^^^
TypeError: @task_unique: not a valid option
"""
    ) in caplog.text


@pytest.mark.asyncio
async def test_decorator_kwargs3(pyscript, caplog):
    """Test invalid keyword arguments type generates an error."""
    await pyscript.start("""
@state_trigger("abc.xyz", kwargs=10)
def func7():
    pass
""")
    await pyscript.wait_exception(TypeError, match="@state_trigger: should be type dict")
    assert (
        """\
    @state_trigger("abc.xyz", kwargs=10)
                              ^^^^^^^^^
TypeError: @state_trigger: should be type dict
"""
    ) in caplog.text


@pytest.mark.asyncio
async def test_decorator_kwargs4(pyscript, caplog):
    """Test invalid keyword arguments type generates an error."""
    await pyscript.start("""
@state_trigger("abc.xyz", watch=10)
def func7():
    pass
""")
    await pyscript.wait_exception(TypeError, match="@state_trigger: should be type list or set")
    assert (
        """\
    @state_trigger("abc.xyz", watch=10)
                              ^^^^^^^^
TypeError: @state_trigger: should be type list or set
"""
    ) in caplog.text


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


@pytest.mark.asyncio
async def test_decorator_error_over_several_lines(pyscript, caplog):
    """An error in a decorator call over several lines underlines its first line."""
    await pyscript.start('''
@state_trigger("pyscript.ok == '1'", """
    pyscript.x == '1' and
    pyscript.y == '1' c
""")
def func1():
    pass
''')
    await pyscript.wait_exception(SyntaxError)
    assert (
        '''\
    @state_trigger("pyscript.ok == '1'", """
     ^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^
'''
    ) in caplog.text


@pytest.mark.asyncio
async def test_decorator_error_in_exec(pyscript, caplog):
    """Point to the decorator inside exec even when its line differs from the script."""
    await pyscript.start('''
exec("""
@state_trigger("z +")
def run():
    pass
""")
''')
    await pyscript.wait_exception(SyntaxError)
    assert (
        """hello.py [exec()]", line 2, in run
    @state_trigger("z +")
     ~~~~~~~~~~~~~^^^^^^^"""
    ) in caplog.text


@pytest.mark.asyncio
async def test_decorator_error_in_module(pyscript, caplog):
    """An error in a decorator that a module applies points at the decorator in the module."""
    pyscript.add_file(
        "modules/wrappers.py",
        """
def wrap(func):
    @state_active("pyscript.a == '1'")
    def inner():
        func()
    return inner
""",
    )
    await pyscript.start("""
import wrappers

@wrappers.wrap
def func1():
    pass
""")
    await pyscript.wait_exception(ValueError, match="@state_active: needs at least one trigger decorator")
    assert (
        """modules/wrappers.py", line 3, in func1
    @state_active("pyscript.a == '1'")
     ~~~~~~~~~~~~^^^^^^^^^^^^^^^^^^^^^
ValueError: @state_active: needs at least one trigger decorator
"""
    ) in caplog.text


@pytest.mark.asyncio
async def test_trigger_expression_in_module_wrapper(pyscript, caplog):
    """Both the decorator and its expression originate in the wrapper's module."""
    pyscript.add_file(
        "modules/checks.py",
        """
def wrap(func):
    @event_trigger("check", "value / 0")
    def action():
        func()
    return action
""",
    )
    await pyscript.start("""
import checks

@checks.wrap
def run():
    pass
""")
    pyscript.hass.bus.async_fire("check", {"value": 1})
    await pyscript.wait_exception(ZeroDivisionError)
    assert 'modules/checks.py", line 3, in run' in caplog.text
    assert 'modules/checks.py [@event_trigger()]", line 1' in caplog.text
    # the record is at the decorator: Home Assistant would merge errors of different expressions at line 1
    assert "checks.py:3 file.hello: ZeroDivisionError: division by zero" in caplog.text


@pytest.mark.asyncio
async def test_decorator_error_with_star_kwargs(pyscript, caplog):
    """An error about keyword arguments passed with ** underlines the whole decorator."""
    await pyscript.start("""
@time_trigger("startup", **{"arg": 1})
def func1():
    pass
""")
    await pyscript.wait_exception(TypeError, match="@time_trigger: not a valid option")
    assert (
        """\
    @time_trigger("startup", **{"arg": 1})
     ~~~~~~~~~~~~^^^^^^^^^^^^^^^^^^^^^^^^^
TypeError: @time_trigger: not a valid option"""
    ) in caplog.text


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
