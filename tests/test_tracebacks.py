"""Test the locations and names of pyscript traceback frames."""

import ast

import pytest

from custom_components.pyscript.const import FOLDER
from custom_components.pyscript.eval import AstEval, EvalExceptionFormatter
from custom_components.pyscript.global_ctx import GlobalContextMgr
from custom_components.pyscript.source import Source


async def test_generator_traceback_in_function(pyscript):
    """Iterating a generator in a builtin keeps the enclosing function's frame."""
    await pyscript.start("""
def compute():
    return sum(1 / x for x in [0])

compute()
""")
    exc = await pyscript.wait_exception(ZeroDivisionError)
    caller, function = EvalExceptionFormatter(exc).stack
    assert caller.line == "compute()"
    assert function.name == "compute"


async def test_generator_traceback_from_module(pyscript):
    """A generator made in a module's function shows the module's code where it's iterated."""
    pyscript.add_file(
        "modules/demo.py",
        """
def values():
    return (1 / x for x in [0])
""",
    )
    await pyscript.start("""
import demo
result = sum(demo.values())
""")
    exc = await pyscript.wait_exception(ZeroDivisionError)

    folder = pyscript.hass.config.path(FOLDER)
    assert (
        "".join(EvalExceptionFormatter(exc).format())
        == f"""\
  File "{folder}/hello.py", line 3, in <module>
    result = sum(demo.values())
  File "{folder}/modules/demo.py", line 3, in values
    return (1 / x for x in [0])
            ~~^~~
ZeroDivisionError: division by zero
"""
    )


async def test_nested_exec_traceback(pyscript):
    """Keep each exec frame even when both snippets have the same filename."""
    script = """exec("exec('1 / 0')")"""
    await pyscript.start(script)
    exc = await pyscript.wait_exception(ZeroDivisionError)
    stack = EvalExceptionFormatter(exc).stack
    assert [frame.line for frame in stack] == [script, "exec('1 / 0')", "1 / 0"]
    assert [frame.filename for frame in stack[1:]] == [f"{stack[0].filename} [exec()]"] * 2


async def test_exec_bytes_traceback(pyscript):
    """Show the lines of a byte string decoded with its own encoding."""
    await pyscript.start(r"""exec(b"# coding: latin-1\n'caf\xe9' / 0")""")
    exc = await pyscript.wait_exception(TypeError)
    frame = EvalExceptionFormatter(exc).stack[-1]
    assert (frame.lineno, frame.line) == (2, "'café' / 0")


async def test_eval_syntax_error_in_module(pyscript):
    """Point to the module's call site and the expression that eval can't parse."""
    pyscript.add_file(
        "modules/demo.py",
        """
def run(expr):
    eval(expr)
""",
    )
    await pyscript.start("""
import demo
demo.run("1 +")
""")
    exc = await pyscript.wait_exception(SyntaxError)
    caller, module, expression = EvalExceptionFormatter(exc).stack
    assert caller.filename.endswith("hello.py")
    assert module.filename.endswith("modules/demo.py")
    assert module.line == "eval(expr)"
    assert expression.filename == f"{module.filename} [eval()]"
    assert expression.name == "<module>"
    assert expression.line == "1 +"
    assert expression.lineno == 1


async def test_chained_error_in_module(pyscript):
    """A cause caught in a module's function shows the module's code, not the caller's."""
    pyscript.add_file(
        "modules/demo.py",
        """
def fail():
    try:
        1 / 0
    except ZeroDivisionError as exc:
        raise ValueError("bad") from exc
""",
    )
    await pyscript.start("""
import demo
demo.fail()
""")
    exc = await pyscript.wait_exception(ValueError)

    folder = pyscript.hass.config.path(FOLDER)
    assert (
        "".join(EvalExceptionFormatter(exc).format())
        == f"""\
  File "{folder}/modules/demo.py", line 4, in fail
    1 / 0
    ~~^~~
ZeroDivisionError: division by zero

The above exception was the direct cause of the following exception:

  File "{folder}/hello.py", line 3, in <module>
    demo.fail()
    ~~~~~~~~~^^
  File "{folder}/modules/demo.py", line 6, in fail
    raise ValueError("bad") from exc
ValueError: bad
"""
    )


async def test_chained_error_returned_from_module(pyscript):
    """A cause returned by a module's function shows the module's code, not the caller's."""
    pyscript.add_file(
        "modules/demo.py",
        """
def get():
    try:
        1 / 0
    except ZeroDivisionError as exc:
        return exc
""",
    )
    await pyscript.start("""
import demo
raise ValueError("bad") from demo.get()
""")
    exc = await pyscript.wait_exception(ValueError)

    folder = pyscript.hass.config.path(FOLDER)
    assert (
        "".join(EvalExceptionFormatter(exc).format())
        == f"""\
  File "{folder}/modules/demo.py", line 4, in get
    1 / 0
    ~~^~~
ZeroDivisionError: division by zero

The above exception was the direct cause of the following exception:

  File "{folder}/hello.py", line 3, in <module>
    raise ValueError("bad") from demo.get()
ValueError: bad
"""
    )


async def test_trigger_traceback_across_modules(pyscript, caplog):
    """Show the trigger, both module calls and the failing expression in the log."""
    pyscript.add_file(
        "modules/report.py",
        """
import calc

def update():
    return calc.average(0)
""",
    )
    pyscript.add_file(
        "modules/calc.py",
        """
def average(count):
    return round(eval("10 / count"), 2)
""",
    )
    pyscript.add_file(
        "hello.py",
        """
import report

@time_trigger("startup")
def on_start():
    report.update()
""",
    )
    await pyscript.start()
    await pyscript.wait_exception(ZeroDivisionError)

    folder = pyscript.hass.config.path(FOLDER)
    expected = f"""
  File "{folder}/hello.py", line 4, in on_start
    @time_trigger("startup")
     ~~~~~~~~~~~~^^^^^^^^^^^
  File "{folder}/hello.py", line 6, in on_start
    report.update()
    ~~~~~~~~~~~~~^^
  File "{folder}/modules/report.py", line 5, in update
    return calc.average(0)
           ~~~~~~~~~~~~^^^
  File "{folder}/modules/calc.py", line 3, in average
    return round(eval("10 / count"), 2)
                 ~~~~^^^^^^^^^^^^^^
  File "{folder}/modules/calc.py [eval()]", line 1, in <module>
    10 / count
    ~~~^~~~~~~
ZeroDivisionError: division by zero
"""
    assert expected in caplog.text


async def test_eval_state_value_traceback(hass, pyscript):
    """A state value runs as code even when its attributes hide the methods of str."""
    hass.states.async_set("pyscript.code", "1 / 0", {"replace": False})
    await pyscript.start("eval(pyscript.code)")
    exc = await pyscript.wait_exception(ZeroDivisionError)
    assert EvalExceptionFormatter(exc).stack[-1].line == "1 / 0"


async def test_eval_bad_list_traceback(pyscript):
    """An error in the arguments of eval() stays in the script, without pyscript's frames."""
    await pyscript.start("eval([1])")
    exc = await pyscript.wait_exception(TypeError)
    assert [frame.line for frame in EvalExceptionFormatter(exc).stack] == ["eval([1])"]


async def test_decorator_without_origin_traceback(pyscript, caplog):
    """A decorator not created from source gets no frame, and its error is shown as it is."""
    await pyscript.start("pass")
    ast_ctx = AstEval(GlobalContextMgr.get("file.hello"), Source("hello.py", "@time_trigger('startup')\n"))
    node = ast.parse("time_trigger('startup')").body[0]
    with pytest.raises(RuntimeError) as exc_info:
        ast_ctx.raise_at(node, RuntimeError("start failed"), None, "func1")

    assert "".join(EvalExceptionFormatter(exc_info.value).format()) == "RuntimeError: start failed\n"

    ast_ctx.log_exception(exc_info.value)
    await pyscript.wait_exception(RuntimeError)
    assert "hello.py:0 file.hello: RuntimeError: start failed" in caplog.text


async def test_kept_trigger_traceback(pyscript, caplog):
    """An error of a trigger kept in a variable shows the wait, then where the trigger is made."""
    await pyscript.start("""
trigger = state_trigger("pyscript.a / 0")

def wait():
    trigger.wait_until()

wait()
""")
    await pyscript.wait_exception(TypeError)

    folder = pyscript.hass.config.path(FOLDER)
    expected = f"""
  File "{folder}/hello.py", line 7, in <module>
    wait()
    ~~~~^^
  File "{folder}/hello.py", line 5, in wait
    trigger.wait_until()
    ~~~~~~~~~~~~~~~~~~^^
  File "{folder}/hello.py", line 2, in <state_trigger>
    trigger = state_trigger("pyscript.a / 0")
  File "{folder}/hello.py [state_trigger]", line 1, in <module>
    pyscript.a / 0
    ~~~~~~~~~~~^~~
TypeError: unsupported operand type(s) for /: 'NoneType' and 'int'
"""
    assert expected in caplog.text


async def test_kept_trigger_traceback_across_snippets(pyscript, caplog):
    """Snippets, like Jupyter cells, share a filename: the wait stays even if the trigger is made on the same line."""
    await pyscript.start("""
exec("trigger = state_trigger('pyscript.a', state_hold=-1)")
exec("trigger.wait_until()")
""")
    await pyscript.wait_exception(TypeError)

    folder = pyscript.hass.config.path(FOLDER)
    expected = f"""
  File "{folder}/hello.py", line 3, in <module>
    exec("trigger.wait_until()")
    ~~~~^^^^^^^^^^^^^^^^^^^^^^^^
  File "{folder}/hello.py [exec()]", line 1, in <module>
    trigger.wait_until()
    ~~~~~~~~~~~~~~~~~~^^
  File "{folder}/hello.py [exec()]", line 1, in <state_trigger>
    trigger = state_trigger('pyscript.a', state_hold=-1)
                                          ^^^^^^^^^^^^^
TypeError: @state_trigger: not a valid value
"""
    assert expected in caplog.text
