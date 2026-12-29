"""Python interpreter for pyscript."""

from abc import ABC, abstractmethod
import ast
import asyncio
import builtins
from collections.abc import Iterator, MutableMapping
import contextlib
import copy
import functools
import importlib
import inspect
import itertools
import keyword
import logging
import operator
import sys
import time
import traceback
from types import (
    CellType,
    CodeType,
    FunctionType,
    MethodType,
    TracebackType,
    prepare_class,
    resolve_bases,
)
from typing import TYPE_CHECKING, Any, ClassVar, NoReturn, get_origin
import weakref

from .const import (
    ALLOWED_IMPORTS,
    CONF_ALLOW_ALL_IMPORTS,
    CONFIG_ENTRY,
    DOMAIN,
    LOGGER_PATH,
)
from .function import Function
from .source import Source, StringSource
from .state import STATE_VIRTUAL_ATTRS, State, StateVal, state_val_attributes

if TYPE_CHECKING:
    from .decorator_abc import Decorator
    from .global_ctx import GlobalContext

type SymTable = dict[str, Any]

_LOGGER = logging.getLogger(LOGGER_PATH + ".eval")

#
# Built-ins that pyscript code can't use: breakpoint, input and open would block the event
# loop, and print is replaced by a pyscript function that logs at debug level (see
# Function.init()). compile and memoryview are excluded too.
#
BUILTIN_EXCLUDE = {
    "breakpoint",
    "compile",
    "input",
    "memoryview",
    "open",
    "print",
}

COMP_DECORATORS = {
    "pyscript_compile",
    "pyscript_executor",
}

#
# the message of the RuntimeError that Python raises when a StopIteration leaves a coroutine
#
STOP_ITERATION_REPLACED = "coroutine raised StopIteration"

#
# AstEval attributes that hold the scope a generator expression's elements are evaluated in
#
GENEXP_SCOPE_ATTRS = (
    "global_ctx",
    "global_sym_table",
    "sym_table",
    "sym_table_stack",
    "curr_func",
    "genexp_iter",
    "genexp_id",
    "class_sym_table",
    "class_sym_tables",
    "class_global_names",
    "class_local_names",
    "loop_scopes",
)


def ast_eval_exec_factory(ast_ctx, mode):
    """Generate a function that executes eval() or exec() with given ast_ctx."""

    async def eval_func(arg_str, eval_globals=None, eval_locals=None):
        if isinstance(arg_str, list):
            arg_str = "\n".join(arg_str)
        source = StringSource.from_code(f"{mode}()", arg_str, origin=ast_ctx.current_source)
        eval_ast = AstEval(ast_ctx.global_ctx, source, name=ast_ctx.name)
        eval_ast.owner_global_ctx = ast_ctx.owner_global_ctx
        eval_ast.parse(mode=mode)
        eval_ast.external_vars = ast_ctx.external_vars
        if eval_globals is not None:
            eval_ast.global_sym_table = eval_globals
            if eval_locals is not None:
                eval_ast.sym_table_stack = [eval_globals]
                eval_ast.sym_table = eval_locals
            else:
                eval_ast.sym_table_stack = []
                eval_ast.sym_table = eval_globals
        else:
            eval_ast.sym_table_stack = ast_ctx.sym_table_stack.copy()
            if ast_ctx.sym_table is ast_ctx.global_sym_table:
                eval_ast.sym_table = ast_ctx.sym_table
            else:
                eval_ast.sym_table = ast_ctx.sym_table.copy()
                eval_ast.sym_table.update(ast_ctx.user_locals)
                to_delete = set()
                for var, value in eval_ast.sym_table.items():
                    if isinstance(value, EvalLocalVar):
                        if value.is_defined():
                            eval_ast.sym_table[var] = value.get()
                        else:
                            to_delete.add(var)
                for var in to_delete:
                    del eval_ast.sym_table[var]

        eval_ast.curr_func = None
        eval_result = await eval_ast.aeval(eval_ast.ast)
        #
        # save variables only in the locals scope
        #
        if eval_globals is None and eval_ast.sym_table is not ast_ctx.sym_table:
            for var, value in eval_ast.sym_table.items():
                if var in ast_ctx.global_sym_table and value == ast_ctx.global_sym_table[var]:
                    continue
                if var not in ast_ctx.sym_table and (
                    ast_ctx.curr_func is None or var not in ast_ctx.curr_func.local_names
                ):
                    ast_ctx.user_locals[var] = value
        return eval_result

    return eval_func


def ast_eval_factory(ast_ctx):
    """Generate a function that executes eval() with given ast_ctx."""
    return ast_eval_exec_factory(ast_ctx, "eval")


def ast_exec_factory(ast_ctx):
    """Generate a function that executes exec() with given ast_ctx."""
    return ast_eval_exec_factory(ast_ctx, "exec")


def ast_globals_factory(ast_ctx):
    """Generate a globals() function with given ast_ctx."""

    async def globals_func():
        return ast_ctx.global_sym_table

    return globals_func


def ast_locals_factory(ast_ctx):
    """Generate a locals() function with given ast_ctx."""

    async def locals_func():
        if ast_ctx.sym_table is ast_ctx.global_sym_table:
            return ast_ctx.sym_table
        local_sym_table = ast_ctx.sym_table.copy()
        local_sym_table.update(ast_ctx.user_locals)
        to_delete = set()
        for var, value in local_sym_table.items():
            if isinstance(value, EvalLocalVar):
                if value.is_defined():
                    local_sym_table[var] = value.get()
                else:
                    to_delete.add(var)
        for var in to_delete:
            del local_sym_table[var]
        return local_sym_table

    return locals_func


#
# Built-in functions that are also passed the ast context
#
Function.register_ast(
    {
        "eval": ast_eval_factory,
        "exec": ast_exec_factory,
        "globals": ast_globals_factory,
        "locals": ast_locals_factory,
    }
)


#
# Objects returned by return, break and continue statements that change execution flow,
# or objects returned that capture particular information
#
class EvalStopFlow:
    """Denotes a statement or action that stops execution flow, eg: return, break etc."""

    _name: ClassVar[str]

    def name(self) -> str:
        """Return short name."""
        return self._name


class EvalReturn(EvalStopFlow):
    """Return statement."""

    _name = "return"

    def __init__(self, value):
        """Initialize return statement value."""
        self.value = value


class EvalBreak(EvalStopFlow):
    """Break statement."""

    _name = "break"


class EvalContinue(EvalStopFlow):
    """Continue statement."""

    _name = "continue"


class LoopScope:
    """The bindings a comprehension's loop variables replaced in a function's symbol table."""

    MISSING = object()

    def __init__(self, sym_table, var_names):
        """Save the current bindings of var_names in sym_table."""
        self.sym_table = sym_table
        self.var_names = var_names
        # the replaced bindings; a name that isn't here wasn't bound
        self.saved = {name: sym_table[name] for name in var_names if name in sym_table}

    def bindings(self):
        """Return the current bindings of our names."""
        return {name: self.sym_table.get(name, self.MISSING) for name in self.var_names}

    def set_bindings(self, bindings):
        """Bind each of our names to its entry in bindings, or remove it if it has none."""
        for name in self.var_names:
            entry = bindings.get(name, self.MISSING)
            if entry is self.MISSING:
                self.sym_table.pop(name, None)
            else:
                self.sym_table[name] = entry

    def restore(self):
        """Put back the saved bindings, returning the ones they replaced."""
        current = self.bindings()
        self.set_bindings(self.saved)
        return current


def param_names(func_ast):
    """Return the parameter names of a function or lambda."""
    args = func_ast.args
    params = [arg.arg for arg in args.posonlyargs + args.args + args.kwonlyargs]
    for arg in (args.vararg, args.kwarg):
        if arg is not None:
            params.append(arg.arg)
    return set(params)


def lambda_body_names(lambda_ast):
    """Return the names used anywhere in a lambda's body, a superset of the ones it reads from outside."""
    return {node.id for node in ast.walk(lambda_ast.body) if isinstance(node, ast.Name)}


def strip_qualname_prefix(code, prefix):
    """Return code, and the code nested in it (eg, an inner lambda), without prefix on their qualified names."""
    consts = tuple(
        strip_qualname_prefix(const, prefix) if isinstance(const, CodeType) else const
        for const in code.co_consts
    )
    return code.replace(co_qualname=code.co_qualname.removeprefix(prefix), co_consts=consts)


class _LocalSymTable(MutableMapping[str, Any]):
    """Read-through view of a local sym_table that unwraps EvalLocalVar entries for exec()."""

    def __init__(self, sym_table: SymTable) -> None:
        """Initialize with the enclosing function's local symbol table."""
        self.sym_table = sym_table
        self.assigned: SymTable = {}

    def __getitem__(self, key: str) -> Any:
        """Return assigned value or unwrapped EvalLocalVar value."""
        if key in self.assigned:
            return self.assigned[key]
        val = self.sym_table[key]
        if isinstance(val, EvalLocalVar):
            if not val.is_defined():
                raise UnboundLocalError(unbound_local_msg(key))
            return val.get()
        return val

    def __setitem__(self, key: str, value: Any) -> None:
        """Record an assignment made by exec() without mutating sym_table."""
        self.assigned[key] = value

    def __delitem__(self, key: str) -> None:
        """Delete an assigned entry."""
        del self.assigned[key]

    def __iter__(self) -> Iterator[str]:
        """Iterate over all keys visible in the local symbol table."""
        return iter(self.sym_table.keys() | self.assigned.keys())

    def __len__(self) -> int:
        """Return total number of keys visible in the local symbol table."""
        return len(self.sym_table.keys() | self.assigned.keys())


class EvalLocalVar:
    """Wrapper for local variable symtable entry."""

    __slots__ = ("cell", "name")

    def __init__(self, name, *value):
        """Initialize local symbol, with the optional value; without one, it's undefined."""
        self.name = name
        # the value is kept in a Python cell, so a lambda compiled to native code can share it
        self.cell = CellType(*value)

    def get(self):
        """Get value of local symbol."""
        try:
            return self.cell.cell_contents
        except ValueError:
            raise NameError(f"name '{self.name}' is not defined") from None

    def get_cell(self):
        """Get the Python cell that holds the value of local symbol."""
        return self.cell

    def get_name(self):
        """Get name of local symbol."""
        return self.name

    def set(self, value):
        """Set value of local symbol."""
        self.cell.cell_contents = value

    def is_defined(self):
        """Return whether value is defined."""
        try:
            _ = self.cell.cell_contents
        except ValueError:
            return False
        return True

    def set_undefined(self):
        """Set local symbol to undefined."""
        if self.is_defined():
            del self.cell.cell_contents

    def __getattr__(self, attr):
        """Get attribute of local variable."""
        if attr == "cell":
            # not set yet (eg, while copying an instance), so don't recurse
            raise AttributeError(attr)
        return getattr(self.get(), attr)

    def __repr__(self):
        """Generate string with address and value."""
        return f"EvalLocalVar @{hex(id(self))} = {self.get() if self.is_defined() else 'undefined'}"


class EvalLoopVar(EvalLocalVar):
    """A comprehension's or generator expression's own loop variable."""

    __slots__ = ("genexp_id",)

    def __init__(self, name, genexp_id):
        """Initialize loop variable, local to the generator expression with genexp_id (or None)."""
        super().__init__(name)
        self.genexp_id = genexp_id


def is_pyscript_func(func):
    """Return True if func is a pyscript (async) function."""
    return isinstance(func, (EvalFunc, EvalFuncVar))


def pyscript_property(obj, attr, hook):
    """
    Return the property for obj.attr if Python would use one, otherwise None.

    Python calls a property's getter, setter and deleter itself, which doesn't work for
    pyscript functions since they are async, so pyscript calls them instead. A subclass of
    property is left to Python, since it can override __get__, __set__ and __delete__. hook
    is the name of the attribute method (__getattribute__, __setattr__ or __delattr__) that
    Python would call first; if the class overrides it, the property isn't used here, so
    that the override still runs.
    """
    for klass in type(obj).__mro__:
        if attr in klass.__dict__:
            value = klass.__dict__[attr]
            if type(value) is not property:  # pylint: disable=unidiomatic-typecheck
                return None
            if getattr(type(obj), hook) not in (getattr(object, hook), getattr(type, hook)):
                return None
            return value
    return None


# a super object forwards attribute reads to the classes it searches, and a metaclass can
# intercept a class's, so these read the built-in members directly, as Python does
SUPER_SELF = super.__dict__["__self__"].__get__
SUPER_SELF_CLASS = super.__dict__["__self_class__"].__get__
SUPER_THISCLASS = super.__dict__["__thisclass__"].__get__
TYPE_MRO = type.__dict__["__mro__"].__get__
TYPE_DICT = type.__dict__["__dict__"].__get__
# an exception subclass can override these, which Python doesn't use when it raises or converts one
EXC_TRACEBACK = BaseException.__dict__["__traceback__"].__get__
EXC_WITH_TRACEBACK = BaseException.with_traceback


def super_property(sup, attr):
    """
    Return the property whose getter Python would call for sup.attr, otherwise None.

    Like Python, this searches the mro of sup.__self_class__ after sup.__thisclass__, and
    stops at the first class that has attr. Python's super doesn't use the class's own
    __getattribute__ or __getattr__, never searches for __class__, and returns the property
    itself rather than calling its getter when sup.__self__ is sup.__self_class__, as for
    super(C, cls) on a class.
    """
    self_class = SUPER_SELF_CLASS(sup)
    if self_class is None or SUPER_SELF(sup) is self_class or attr == "__class__":
        return None
    mro = TYPE_MRO(self_class)
    thisclass = SUPER_THISCLASS(sup)
    for start, klass in enumerate(mro):
        if klass is thisclass:
            break
    else:
        # __thisclass__ is no longer in the mro (e.g. __bases__ changed); Python raises its own error
        return None
    for klass in mro[start + 1 :]:
        klass_dict = TYPE_DICT(klass)
        if attr in klass_dict:
            value = klass_dict[attr]
            return value if type(value) is property else None  # pylint: disable=unidiomatic-typecheck
    return None


def unwrap_stop_iteration(exc):
    """Return the StopIteration that Python replaced when it left one of our coroutines, else exc."""
    # pylint: disable=unidiomatic-typecheck
    if type(exc) is RuntimeError and issubclass(type(exc.__cause__), StopIteration) and len(exc.args) == 1:
        if type(exc.args[0]) is str and exc.args[0] == STOP_ITERATION_REPLACED:
            return exc.__cause__
    return exc


# the in-place operator function for each augmented assignment operator
AUGASSIGN_OPS = {
    ast.Add: operator.iadd,
    ast.Sub: operator.isub,
    ast.Mult: operator.imul,
    ast.MatMult: operator.imatmul,
    ast.Div: operator.itruediv,
    ast.FloorDiv: operator.ifloordiv,
    ast.Mod: operator.imod,
    ast.Pow: operator.ipow,
    ast.LShift: operator.ilshift,
    ast.RShift: operator.irshift,
    ast.BitOr: operator.ior,
    ast.BitXor: operator.ixor,
    ast.BitAnd: operator.iand,
}


# the function for each comparison operator
COMPARE_OPS = {
    ast.Eq: operator.eq,
    ast.NotEq: operator.ne,
    ast.Lt: operator.lt,
    ast.LtE: operator.le,
    ast.Gt: operator.gt,
    ast.GtE: operator.ge,
    ast.Is: operator.is_,
    ast.IsNot: operator.is_not,
    ast.In: lambda left, right: left in right,
    ast.NotIn: lambda left, right: left not in right,  # codespell:ignore notin
}


# special methods that pyscript leaves as they are: it calls __init__ and __new__ itself, __del__
# runs whenever the object is freed, Python calls __getattribute__, __setattr__ and __delattr__ for
# every attribute access, which pyscript handles itself (eg, for @property), and the async ones
# already return awaitables
SPECIAL_METHODS_UNCHANGED = frozenset(
    {
        "__init__",
        "__new__",
        "__del__",
        "__getattribute__",
        "__setattr__",
        "__delattr__",
        "__aenter__",
        "__aexit__",
        "__anext__",
        "__await__",
    }
)


def is_special_method(name):
    """Return True for a special method name that pyscript makes callable by Python."""
    return len(name) > 4 and name[:2] == name[-2:] == "__" and name not in SPECIAL_METHODS_UNCHANGED


# special methods that can still wait when pyscript code calls them (eg, in a with statement),
# as they could before pyscript made special methods callable by Python
SPECIAL_METHODS_CAN_WAIT = frozenset({"__enter__", "__exit__"})

# those pyscript methods, keyed by the regular function that stands in for each one
CAN_WAIT_METHODS: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()


def script_traceback(stop, exc):
    """Return the traceback of StopIteration stop, with the script frames of exc, which replaced it, first."""
    stop_tb, frames, tb = EXC_TRACEBACK(stop), [], exc.__traceback__
    while tb:
        frames.append(tb)
        tb = tb.tb_next
    for tb in reversed(frames):
        stop_tb = TracebackType(stop_tb, tb.tb_frame, tb.tb_lasti, tb.tb_lineno)
    return stop_tb


def make_special_method(func_var, qualname):
    """
    Return a regular function that Python can call for a pyscript special method.

    Python calls a special method itself and needs its result right away, so this runs the
    method to the end at once, as generator expressions do with their elements, and a method
    that has to wait (eg, for task.sleep()) raises RuntimeError. When pyscript code calls
    __enter__ or __exit__ (eg, in a with statement), call_func() calls the pyscript method
    itself instead, so those can still wait.
    """
    loop = asyncio.get_running_loop()

    def special_method(*args, **kwargs):
        try:
            running_loop = asyncio.get_running_loop()
        except RuntimeError:
            running_loop = None
        if running_loop is not loop:
            # pyscript code isn't thread safe, so it can't run in another thread (eg, task.executor)
            raise RuntimeError(f"{qualname}() is a pyscript method, so it can only run in the event loop")
        coro = func_var(*args, **kwargs)
        stop = None
        try:
            coro.send(None)
        except StopIteration as exc:
            return exc.value
        except RuntimeError as exc:
            # the method raised StopIteration (eg, to end iteration in __next__)
            stop = unwrap_stop_iteration(exc)
            if stop is exc:
                raise
            stop_tb = script_traceback(stop, exc)
        else:
            #
            # the method has to wait, which can't be done here, so stop it; whatever it
            # was waiting for (eg, a task or a service call) carries on by itself
            #
            try:
                coro.close()
            finally:
                # raise this even if the method's cleanup (eg, a finally block) tries to wait too
                raise RuntimeError(
                    f"{qualname}() can't wait (eg, for task.sleep()): it runs as a regular function,"
                    " so Python can call it"
                )
        # raised outside the handler, so it keeps its own __cause__ and __context__
        raise EXC_WITH_TRACEBACK(stop, stop_tb)

    special_method.__name__ = qualname.rsplit(".", 1)[-1]
    special_method.__qualname__ = qualname
    special_method.__doc__ = func_var.__doc__
    # share the method's attributes (eg, __isabstractmethod__ from @abstractmethod, or a decorator's)
    special_method.__dict__ = func_var.__dict__
    if special_method.__name__ in SPECIAL_METHODS_CAN_WAIT:
        CAN_WAIT_METHODS[special_method] = func_var
    return special_method


# the SyntaxError message for break or continue outside a loop, as in Python
STOP_FLOW_OUTSIDE_LOOP = {
    "break": "'break' outside loop",
    "continue": "'continue' not properly in loop",
}


def unbound_local_msg(name):
    """Return Python's message for reading or deleting a local variable that has no value."""
    return f"cannot access local variable '{name}' where it is not associated with a value"


def unbound_free_msg(name):
    """Return Python's message for reading or deleting an enclosing function's variable that has no value."""
    return f"cannot access free variable '{name}' where it is not associated with a value in enclosing scope"


def plural(items):
    """Return "s" unless items has exactly one element, for messages that count them."""
    return "" if len(items) == 1 else "s"


def quoted_names(names):
    """Quote and join argument names as Python's errors do: 'a', 'a' and 'b', or 'a', 'b', and 'c'."""
    quoted = [f"'{name}'" for name in names]
    if len(quoted) <= 2:
        return " and ".join(quoted)
    return ", ".join(quoted[:-1]) + ", and " + quoted[-1]


class EvalName:
    """Identifier that hasn't yet been resolved."""

    def __init__(self, name):
        """Initialize identifier to name."""
        self.name = name

    def __getattr__(self, attr):
        """Get attribute for EvalName."""
        raise NameError(f"name '{self.name}.{attr}' is not defined")


class EvalAttrSet:
    """Class for object and attribute on lhs of assignment."""

    def __init__(self, obj, attr):
        """Initialize identifier to name."""
        self.obj = obj
        self.attr = attr

    async def setattr_async(self, ast_ctx, value):
        """Set the attribute value, calling a pyscript property setter ourselves."""
        prop = pyscript_property(self.obj, self.attr, "__setattr__")
        if prop is not None and is_pyscript_func(prop.fset):
            await prop.fset.call(ast_ctx, self.obj, value)
        else:
            self.setattr(value)

    def setattr(self, value):
        """Set the attribute value."""
        setattr(self.obj, self.attr, value)

    def getattr(self):
        """Get the attribute value."""
        return getattr(self.obj, self.attr)

    async def delattr_async(self, ast_ctx):
        """Delete the attribute, calling a pyscript property deleter ourselves."""
        prop = pyscript_property(self.obj, self.attr, "__delattr__")
        if prop is not None and is_pyscript_func(prop.fdel):
            await prop.fdel.call(ast_ctx, self.obj)
        else:
            self.delattr()

    def delattr(self):
        """Delete the attribute."""
        delattr(self.obj, self.attr)


class EvalFunc:
    """Class for a callable pyscript function."""

    def __init__(
        self,
        func_def: ast.FunctionDef,
        source: Source,
        global_ctx: "GlobalContext",
        async_func: bool = False,
    ) -> None:
        """Initialize a function calling context."""
        self.func_def = func_def
        self.name = func_def.name
        # the code that defines the function, which it keeps when called from another source
        self.source = source
        self.global_ctx = global_ctx
        self.global_ctx_name = global_ctx.get_name()
        self.logger = logging.getLogger(LOGGER_PATH + "." + self.global_ctx_name)
        self.defaults: list[Any] = []
        self.kw_defaults: list[dict[str, Any]] = []
        self.dm_decorators: list[Decorator] = []
        self.global_names: set[str] = set()
        self.nonlocal_names: set[str] = set()
        self.local_names = None
        self.local_sym_table: SymTable = {}
        self.doc_string = ast.get_docstring(func_def)
        self.num_posonly_arg = len(self.func_def.args.posonlyargs)
        self.num_posn_arg = self.num_posonly_arg + len(self.func_def.args.args) - len(self.defaults)
        # like Python's __class__ cell: holds the class whose body defined this method, for super()
        self.class_cell: list[type | None] | None = None
        self.async_func = async_func

    def get_name(self):
        """Return the function name."""
        return self.name

    def set_name(self, name):
        """Set the function name."""
        self.name = name

    async def eval_defaults(self, ast_ctx):
        """Evaluate the default function arguments."""
        self.defaults = []
        for val in self.func_def.args.defaults:
            self.defaults.append(await ast_ctx.aeval(val))
        self.num_posn_arg = self.num_posonly_arg + len(self.func_def.args.args) - len(self.defaults)
        self.kw_defaults = []
        for val in self.func_def.args.kw_defaults:
            self.kw_defaults.append({"ok": bool(val), "val": None if not val else await ast_ctx.aeval(val)})

    def set_global_ctx_name(self, global_ctx):
        """Log and name calls after global_ctx, eg: for a function returned by a decorator from another module."""
        name = global_ctx.get_name()
        self.logger = logging.getLogger(LOGGER_PATH + "." + name)
        self.global_ctx.set_logger_name(name)
        self.global_ctx_name = name

    async def eval_decorators(self, ast_ctx):
        """Evaluate the function decorators arguments."""
        dec_other = []
        dec_dm = []
        for dec in self.func_def.decorator_list:
            if known_dec := await ast_ctx.global_ctx.get_decorator_by_expr(ast_ctx, dec):
                dec_dm.append(known_dec)
            else:
                dec_other.append(await ast_ctx.aeval(dec))

        return reversed(dec_other), dec_dm

    async def resolve_nonlocals(self, ast_ctx):
        """Tag local variables and resolve nonlocals."""

        #
        # determine the list of local variables, nonlocal and global
        # arguments are local variables too
        #
        args = self.get_positional_args()
        if self.func_def.args.vararg:
            args.append(self.func_def.args.vararg.arg)
        if self.func_def.args.kwarg:
            args.append(self.func_def.args.kwarg.arg)
        for kwonlyarg in self.func_def.args.kwonlyargs:
            args.append(kwonlyarg.arg)
        nonlocal_names = set()
        global_names = set()
        var_names = set(args)
        self.local_names = set(args)
        for stmt in self.func_def.body:
            var_names = var_names.union(
                await ast_ctx.get_names(
                    stmt,
                    nonlocal_names=nonlocal_names,
                    global_names=global_names,
                    local_names=self.local_names,
                )
            )
        # as in Python, share only the variables of the function we're written in, never a caller's
        enclosing_sym_table = ast_ctx.enclosing_sym_table()
        for var_name in var_names:
            got_dot = var_name.find(".")
            if got_dot >= 0:
                var_name = var_name[0:got_dot]

            if var_name in global_names:
                continue

            if var_name in self.local_names and var_name not in nonlocal_names:
                # our own variable, which gets a new EvalLocalVar for each call
                self.local_sym_table[var_name] = None
                continue

            if var_name in enclosing_sym_table and isinstance(enclosing_sym_table[var_name], EvalLocalVar):
                self.local_sym_table[var_name] = enclosing_sym_table[var_name]
            elif var_name in nonlocal_names:
                val = await ast_ctx.ast_name(ast.Name(id=var_name, ctx=ast.Load()))
                if isinstance(val, EvalName) and got_dot < 0:
                    raise SyntaxError(f"no binding for nonlocal '{var_name}' found")

    def get_doc_string(self):
        """Return the function doc_string."""
        return self.doc_string

    def get_positional_args(self):
        """Return the function positional arguments."""
        args = []
        for arg in self.func_def.args.posonlyargs + self.func_def.args.args:
            args.append(arg.arg)
        return args

    async def call(self, ast_ctx, /, *args, **kwargs):
        """Call the function with the given context and arguments."""
        sym_table = {}
        if args is None:
            args = []
        kwargs = kwargs.copy() if kwargs else {}
        bad_kwargs = []
        missing = []
        has_var_kwargs = self.func_def.args.kwarg is not None
        for i, func_def_arg in enumerate(self.func_def.args.posonlyargs + self.func_def.args.args):
            var_name = func_def_arg.arg
            val = None
            # as in Python, a keyword matching a positional-only parameter goes to **kwargs if present
            by_keyword = var_name in kwargs and not (i < self.num_posonly_arg and has_var_kwargs)
            if i < len(args):
                val = args[i]
                if by_keyword:
                    raise TypeError(f"{self.name}() got multiple values for argument '{var_name}'")
            elif by_keyword:
                if i < self.num_posonly_arg:
                    bad_kwargs.append(var_name)
                val = kwargs[var_name]
                del kwargs[var_name]
            elif self.num_posn_arg <= i < len(self.defaults) + self.num_posn_arg:
                val = self.defaults[i - self.num_posn_arg]
            else:
                missing.append(var_name)
                continue
            sym_table[var_name] = val
        if len(bad_kwargs) > 0:
            raise TypeError(
                f"{self.name}() got some positional-only arguments passed as keyword arguments: '{', '.join(bad_kwargs)}'"
            )
        if missing:
            raise TypeError(
                f"{self.name}() missing {len(missing)} required positional argument{plural(missing)}: "
                f"{quoted_names(missing)}"
            )

        num_kwonly_given = 0
        for i, kwonlyarg in enumerate(self.func_def.args.kwonlyargs):
            var_name = kwonlyarg.arg
            if var_name in kwargs:
                val = kwargs[var_name]
                del kwargs[var_name]
                num_kwonly_given += 1
            elif i < len(self.kw_defaults) and self.kw_defaults[i]["ok"]:
                val = self.kw_defaults[i]["val"]
            else:
                missing.append(var_name)
                continue
            sym_table[var_name] = val
        if missing:
            raise TypeError(
                f"{self.name}() missing {len(missing)} required keyword-only argument{plural(missing)}: "
                f"{quoted_names(missing)}"
            )
        if self.func_def.args.kwarg:
            sym_table[self.func_def.args.kwarg.arg] = kwargs
        elif kwargs:
            raise TypeError(f"{self.name}() got an unexpected keyword argument '{next(iter(kwargs))}'")
        num_posn = self.num_posonly_arg + len(self.func_def.args.args)
        if self.func_def.args.vararg:
            if len(args) > num_posn:
                sym_table[self.func_def.args.vararg.arg] = tuple(args[num_posn:])
            else:
                sym_table[self.func_def.args.vararg.arg] = ()
        elif len(args) > num_posn:
            if self.defaults:
                takes = f"from {num_posn - len(self.defaults)} to {num_posn} positional arguments"
            else:
                takes = f"{num_posn} positional argument{plural(range(num_posn))}"
            given = f"{len(args)}"
            if num_kwonly_given:
                given += (
                    f" positional argument{plural(args)} (and {num_kwonly_given}"
                    f" keyword-only argument{plural(range(num_kwonly_given))})"
                )
            was = "was" if len(args) == 1 and not num_kwonly_given else "were"
            raise TypeError(f"{self.name}() takes {takes} but {given} {was} given")
        for name, value in self.local_sym_table.items():
            if name in sym_table:
                sym_table[name] = EvalLocalVar(name, sym_table[name])
            elif value is not None and value.is_defined():
                sym_table[name] = value
            else:
                sym_table[name] = EvalLocalVar(name)
        if ast_ctx.global_ctx != self.global_ctx:
            #
            # switch to the global symbol table in the global context
            # where the function was defined
            #
            prev_sym_table = [
                ast_ctx.global_sym_table,
                ast_ctx.sym_table,
                ast_ctx.sym_table_stack,
                ast_ctx.global_ctx,
            ]
            ast_ctx.global_sym_table = self.global_ctx.get_global_sym_table()
            ast_ctx.sym_table_stack = [ast_ctx.global_sym_table]
            ast_ctx.global_ctx = self.global_ctx
        else:
            ast_ctx.sym_table_stack.append(ast_ctx.sym_table)
            prev_sym_table = None
        ast_ctx.sym_table = sym_table
        prev_func = ast_ctx.curr_func
        prev_genexp = ast_ctx.genexp_iter, ast_ctx.genexp_id
        ast_ctx.genexp_iter = ast_ctx.genexp_id = None
        save_user_locals = ast_ctx.user_locals
        ast_ctx.user_locals = {}
        ast_ctx.curr_func = self
        del args, kwargs
        try:
            for arg1 in self.func_def.body:
                val = await ast_ctx.aeval(arg1)
                if isinstance(val, EvalReturn):
                    return val.value
            # return None at end if there isn't a return
            return None
        finally:
            ast_ctx.curr_func = prev_func
            ast_ctx.genexp_iter, ast_ctx.genexp_id = prev_genexp
            ast_ctx.user_locals = save_user_locals
            if prev_sym_table is not None:
                (
                    ast_ctx.global_sym_table,
                    ast_ctx.sym_table,
                    ast_ctx.sym_table_stack,
                    ast_ctx.global_ctx,
                ) = prev_sym_table
            else:
                ast_ctx.sym_table = ast_ctx.sym_table_stack.pop()


class EvalFuncVar:
    """Class for a callable pyscript function."""

    # keep our own fields out of __dict__, so functools.wraps() can't copy them onto a wrapper
    __slots__ = ("__dict__", "__weakref__", "ast_ctx", "func")

    def __init__(self, func: EvalFunc) -> None:
        """Initialize instance with given EvalFunc function."""
        self.func = func
        self.ast_ctx: AstEval | None = None

    @property
    def __name__(self):
        """Return the function name, like a Python function."""
        return self.func.get_name()

    @__name__.setter
    def __name__(self, name):
        """Set the function name, eg by functools.wraps()."""
        self.func.set_name(name)

    @property
    def __doc__(self):
        """Return the function doc string, like a Python function."""
        return self.func.get_doc_string()

    @__doc__.setter
    def __doc__(self, doc_string):
        """Set the function doc string, eg by functools.wraps()."""
        self.func.doc_string = doc_string

    def get_func(self) -> EvalFunc:
        """Return the EvalFunc function."""
        return self.func

    async def call(self, ast_ctx, /, *args, **kwargs):
        """Call the EvalFunc function."""
        return await self.func.call(ast_ctx, *args, **kwargs)

    def get_name(self):
        """Return the function name."""
        return self.func.get_name()

    def set_name(self, name):
        """Set the function name."""
        self.func.set_name(name)

    def set_ast_ctx(self, ast_ctx):
        """Set the ast context."""
        self.ast_ctx = ast_ctx

    def get_ast_ctx(self):
        """Return the ast context."""
        return self.ast_ctx

    def __get__(self, obj, objtype=None):
        """Support descriptor protocol so class attributes bind to instances."""
        if obj is None:
            return self
        # like a Python bound method, hold a strong reference to the instance, so a method
        # of a temporary instance (eg, Foo().method()) still has it when called; this
        # doesn't create a cycle, since a new bound method is made on each attribute access
        return EvalFuncVarClassInst(self.func, self.ast_ctx, obj)

    async def __call__(self, /, *args, **kwargs):
        """Call the EvalFunc function using our saved ast ctx."""
        return await self.func.call(self.ast_ctx, *args, **kwargs)


class EvalFuncVarClassInst(EvalFuncVar):
    """Class for a callable pyscript class instance function."""

    __slots__ = ("class_inst",)
    # our class doc string would otherwise hide the __doc__ property, which returns the method's
    __doc__ = EvalFuncVar.__doc__

    def __init__(self, func: EvalFunc, ast_ctx: "AstEval", class_inst: Any) -> None:
        """Initialize instance with given EvalFunc function."""
        super().__init__(func)
        self.ast_ctx = ast_ctx
        self.class_inst = class_inst

    async def call(self, ast_ctx, /, *args, **kwargs):
        """Call the EvalFunc function."""
        return await self.func.call(ast_ctx, self.class_inst, *args, **kwargs)

    async def __call__(self, /, *args, **kwargs):
        """Call the function using our saved ast ctx and class instance."""
        return await self.func.call(self.ast_ctx, self.class_inst, *args, **kwargs)


class AstFunction(ABC):
    """
    A function that receives the context and the node of its call.

    Register the class with Function.register_ast().
    """

    # the name in a script, eg, for the log name of a task that runs it
    __name__: str

    def __init__(self, ast_ctx: "AstEval") -> None:
        """Initialize with the context for calls from native code."""
        self.ast_ctx = ast_ctx
        if inspect.iscoroutinefunction(self.call_at):
            # so call_func() awaits a functools.partial() of it, and task.executor() rejects it
            inspect.markcoroutinefunction(self)

    def __repr__(self) -> str:
        """Represent it as the function it is in a script."""
        return f"<function {self.__name__}>"

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        """Handle a call from native code."""
        return self.call_at(self.ast_ctx, None, *args, **kwargs)

    @abstractmethod
    def call_at(self, ast_ctx: "AstEval", node: ast.Call | None, /, *args: Any, **kwargs: Any) -> Any:
        """Handle a call, maybe async; node is None if the call isn't written in a script."""


class AstEval:
    """Python interpreter AST object evaluator."""

    # set while call_func() formats a call's arguments for debug logging, which can run pyscript code
    formatting_call_args = False

    def __init__(self, global_ctx: "GlobalContext", source: Source, *, name: str | None = None) -> None:
        """Initialize an interpreter that runs source with global_ctx's globals."""
        # what runs, for logs and messages; kept when pyscript.set_global_ctx() switches the globals
        self.name = global_ctx.get_name() if name is None else name
        self.str = None
        self.ast: ast.AST | None = None
        self.global_ctx = global_ctx
        # global_ctx switches while a call runs a function from another file; owner_global_ctx
        # doesn't, so triggers created by that call are stopped when this context is reloaded
        self.owner_global_ctx = global_ctx
        self.global_sym_table: SymTable = global_ctx.get_global_sym_table() if global_ctx else {}
        self.sym_table_stack: list[SymTable] = []
        self.sym_table = self.global_sym_table
        # Function.ast_functions that this context has used, by name
        self.ast_funcs: dict[str, Any] = {}
        # variables passed to eval(), eg, for a decorator's expression
        self.external_vars: SymTable = {}
        self.user_locals: SymTable = {}
        self.curr_func: EvalFunc | None = None
        self.genexp_iter = None  # the outermost iterator of the generator expression being evaluated
        self.genexp_id = None  # an object that identifies that generator expression
        self._source = source
        self.logger_handlers: set[logging.Handler] = set()
        self.logger = None
        self.set_logger_name(self.name)
        self.config_entry = Function.hass.data.get(DOMAIN, {}).get(CONFIG_ENTRY, {})
        self.dec_eval_depth = 0
        self.class_sym_table: SymTable | None = None
        self.class_sym_tables: tuple[SymTable, ...] = ()
        self.class_cell: list[type | None] | None = None
        self.class_global_names: set[str] = set()
        self.class_local_names: set[str] = set()
        self.class_name: str | None = None
        self.loop_scopes: tuple[LoopScope, ...] = ()
        self.class_pending_annotations: list[tuple[str, ast.expr]] = []

    @property
    def source(self) -> Source:
        """Return the code this interpreter was created to run."""
        return self._source

    @property
    def current_source(self) -> Source:
        """Use a running function's definition even when called from another source."""
        return self.curr_func.source if self.curr_func else self.source

    async def ast_not_implemented(self, arg, *args):
        """Raise NotImplementedError exception for unimplemented AST types."""
        name = "ast_" + arg.__class__.__name__.lower()
        raise NotImplementedError(f"{self.name}: not implemented ast " + name)

    async def aeval(self, arg: ast.AST, undefined_check: bool = True) -> Any:
        """Vector to specific function based on ast class type."""
        name = "ast_" + arg.__class__.__name__.lower()
        val = await getattr(self, name, self.ast_not_implemented)(arg)
        if undefined_check and isinstance(val, EvalName):
            raise NameError(f"name '{val.name}' is not defined")
        return val

    # Statements return NONE, EvalBreak, EvalContinue, EvalReturn
    async def ast_module(self, arg):
        """Execute ast_module - a list of statements."""
        val = None
        for arg1 in arg.body:
            val = await self.aeval(arg1)
            if isinstance(val, EvalReturn):
                raise SyntaxError(f"'{val.name()}' outside function")
            if isinstance(val, EvalStopFlow):
                raise SyntaxError(STOP_FLOW_OUTSIDE_LOOP[val.name()])
        return val

    async def ast_import(self, arg):
        """Execute import."""
        for imp in arg.names:
            mod = await self.global_ctx.module_import(imp.name, 0)
            if not mod:
                if (
                    not self.config_entry.data.get(CONF_ALLOW_ALL_IMPORTS, False)
                    and imp.name not in ALLOWED_IMPORTS
                ):
                    raise ModuleNotFoundError(f"import of {imp.name} not allowed")
                if imp.name not in sys.modules:
                    mod = await Function.hass.async_add_executor_job(importlib.import_module, imp.name)
                else:
                    mod = sys.modules[imp.name]
            self.assign_name(imp.name if imp.asname is None else imp.asname, mod)

    async def ast_importfrom(self, arg):
        """Execute from X import Y."""
        if arg.module is None:
            # handle: "from . import xyz"
            for imp in arg.names:
                mod = await self.global_ctx.module_import(imp.name, arg.level)
                if not mod:
                    raise ModuleNotFoundError(f"module '{imp.name}' not found")
                self.assign_name(imp.name if imp.asname is None else imp.asname, mod)
            return
        if arg.module == "stubs" or arg.module.startswith("stubs."):
            for imp in arg.names:
                if imp.asname is not None:
                    raise ModuleNotFoundError(
                        f"from {arg.module} import {imp.name} *as {imp.asname}* not supported for stubs"
                    )
            _LOGGER.debug("Skipping stubs import %s", arg.module)
            return
        mod = await self.global_ctx.module_import(arg.module, arg.level)
        is_pyscript_mod = mod is not None
        if not mod:
            if (
                not self.config_entry.data.get(CONF_ALLOW_ALL_IMPORTS, False)
                and arg.module not in ALLOWED_IMPORTS
            ):
                raise ModuleNotFoundError(f"import from {arg.module} not allowed")
            if arg.module not in sys.modules:
                mod = await Function.hass.async_add_executor_job(importlib.import_module, arg.module)
            else:
                mod = sys.modules[arg.module]
        for imp in arg.names:
            if imp.name == "*":
                for name, value in mod.__dict__.items():
                    if name[0] != "_":
                        self.assign_name(name, value)
            else:
                if hasattr(mod, imp.name):
                    value = getattr(mod, imp.name)
                else:
                    # as in Python, the name can be a submodule that isn't loaded yet
                    if is_pyscript_mod:
                        value = await self.global_ctx.submodule_import(mod, imp.name)
                    else:
                        value = await self.import_submodule(mod, imp.name)
                    if value is None:
                        raise ImportError(
                            f"cannot import name '{imp.name}' from '{mod.__name__}' "
                            f"({getattr(mod, '__file__', None) or 'unknown location'})"
                        )
                self.assign_name(imp.name if imp.asname is None else imp.asname, value)

    async def import_submodule(self, mod, name):
        """Import a submodule of an installed package; return None if there is no such submodule."""
        if not hasattr(mod, "__path__"):
            return None
        full_name = f"{mod.__name__}.{name}"
        try:
            return await Function.hass.async_add_executor_job(importlib.import_module, full_name)
        except ModuleNotFoundError as err:
            if err.name != full_name:
                raise
            return None

    async def ast_if(self, arg):
        """Execute if statement."""
        val = None
        if await self.aeval(arg.test):
            for arg1 in arg.body:
                val = await self.aeval(arg1)
                if isinstance(val, EvalStopFlow):
                    return val
        else:
            for arg1 in arg.orelse:
                val = await self.aeval(arg1)
                if isinstance(val, EvalStopFlow):
                    return val
        return val

    async def ast_for(self, arg):
        """Execute for statement."""
        for loop_var in await self.aeval(arg.iter):
            await self.recurse_assign(arg.target, loop_var)
            for arg1 in arg.body:
                val = await self.aeval(arg1)
                if isinstance(val, EvalStopFlow):
                    break
            if isinstance(val, EvalBreak):
                break
            if isinstance(val, EvalReturn):
                return val
        else:
            for arg1 in arg.orelse:
                val = await self.aeval(arg1)
                if isinstance(val, EvalStopFlow):
                    return val
        return None

    async def ast_asyncfor(self, arg):
        """Execute async for statement."""
        return await self.ast_for(arg)

    async def ast_while(self, arg):
        """Execute while statement."""
        while await self.aeval(arg.test):
            for arg1 in arg.body:
                val = await self.aeval(arg1)
                if isinstance(val, EvalStopFlow):
                    break
            if isinstance(val, EvalBreak):
                break
            if isinstance(val, EvalReturn):
                return val
        else:
            for arg1 in arg.orelse:
                val = await self.aeval(arg1)
                if isinstance(val, EvalStopFlow):
                    return val
        return None

    async def ast_classdef(self, arg):
        """Evaluate class definition."""
        orig_bases = tuple(await self.eval_elt_list(arg.bases))
        keywords = {kw.arg: await self.aeval(kw.value) for kw in arg.keywords}
        #
        # as in Python, a base like NamedTuple or Generic[T] is replaced by the classes it stands for,
        # and the most derived metaclass of all the bases is used (eg, EnumType for (str, Enum))
        #
        bases = resolve_bases(orig_bases)
        metaclass, sym_table, keywords = prepare_class(arg.name, bases, keywords)
        # the names the body binds or declares global, which aren't the enclosing function's variables
        class_local_names: set[str] = set()
        for arg1 in arg.body:
            await self.get_names(arg1, global_names=class_local_names, local_names=class_local_names)
        self.sym_table_stack.append(self.sym_table)
        self.sym_table = sym_table
        prev_class_sym_table, self.class_sym_table = self.class_sym_table, sym_table
        prev_class_sym_tables, self.class_sym_tables = (
            self.class_sym_tables,
            (*self.class_sym_tables, sym_table),
        )
        class_cell: list[type | None] = [None]
        prev_class_cell, self.class_cell = self.class_cell, class_cell
        prev_class_global_names, self.class_global_names = self.class_global_names, set()
        prev_class_local_names, self.class_local_names = self.class_local_names, class_local_names
        prev_class_name, self.class_name = self.class_name, arg.name
        prev_pending, self.class_pending_annotations = self.class_pending_annotations, []
        try:
            # as in Python, the docstring is in the namespace before the body runs
            doc_string = ast.get_docstring(arg)
            if doc_string is not None:
                sym_table["__doc__"] = doc_string
            for arg1 in arg.body:
                val = await self.aeval(arg1)
                if isinstance(val, EvalReturn):
                    raise SyntaxError(f"'{val.name()}' outside function")
                if isinstance(val, EvalStopFlow):
                    raise SyntaxError(STOP_FLOW_OUTSIDE_LOOP[val.name()])
        finally:
            # restore the enclosing scope even if the class body raises and the exception is caught
            self.class_sym_table = prev_class_sym_table
            self.class_sym_tables = prev_class_sym_tables
            self.class_cell = prev_class_cell
            self.class_global_names = prev_class_global_names
            self.class_local_names = prev_class_local_names
            self.class_name = prev_class_name
            pending, self.class_pending_annotations = self.class_pending_annotations, prev_pending
            self.sym_table = self.sym_table_stack.pop()

        decorators = [await self.aeval(dec) for dec in arg.decorator_list]
        init_func = sym_table["__init__"] if "__init__" in sym_table else None
        if isinstance(init_func, staticmethod):
            init_func = init_func.__func__
        if isinstance(init_func, (EvalFunc, EvalFuncVar)):
            #
            # Python can't call our async __init__, so rename it; call_func() calls
            # it when it creates an instance (a compiled __init__ is left to Python)
            #
            sym_table["__init__evalfunc_wrap__"] = sym_table["__init__"]
            del sym_table["__init__"]
        if bases is not orig_bases:
            sym_table["__orig_bases__"] = orig_bases
            # NamedTuple reads it from here; this is what type() sets for the other classes
            if "__module__" not in sym_table:
                sym_table["__module__"] = __name__
        # create the class like any other instance, so a pyscript metaclass __new__ or __init__ is called
        cls = await self.call_func(metaclass, None, arg.name, bases, sym_table, **keywords)
        if inspect.iscoroutine(cls):
            cls = await cls
        class_cell[0] = cls
        if pending:
            await self.eval_pending_annotations(cls, arg.name, pending, class_local_names)
        for dec_func in reversed(decorators):
            cls = await self.call_func(dec_func, None, cls)
        # as in Python, the name is bound only once the class has been created
        self.assign_name(arg.name, cls)

    async def eval_pending_annotations(self, cls, cls_name, pending, class_local_names):
        """Evaluate class annotations that named the class itself, now that it exists."""
        annotations = cls.__dict__.get("__annotations__")
        if not isinstance(annotations, dict):
            return
        enclosing_vars = {}
        if self.curr_func:
            enclosing_vars = {
                name: var
                for name, var in self.enclosing_sym_table().items()
                if name not in class_local_names
            }
        self.sym_table_stack.append(self.sym_table)
        # as in Python, an annotation sees the class's own names first, eg a type alias
        self.sym_table = {**enclosing_vars, cls_name: cls, **cls.__dict__}
        try:
            for name, annotation in pending:
                try:
                    annotations[name] = await self.aeval(annotation)
                except NameError:
                    pass
        finally:
            self.sym_table = self.sym_table_stack.pop()

    async def ast_functiondef(self, arg, async_func=False):
        """Evaluate function definition."""
        other_dec = []
        dec_name = None
        pyscript_compile = None
        for dec in arg.decorator_list:
            if isinstance(dec, ast.Name) and dec.id in COMP_DECORATORS:
                dec_name = dec.id
            elif (
                isinstance(dec, ast.Call)
                and isinstance(dec.func, ast.Name)
                and dec.func.id in COMP_DECORATORS
            ):
                dec_name = dec.func.id
            else:
                other_dec.append(dec)
                continue
            if pyscript_compile:
                raise SyntaxError(
                    f"can only specify single decorator of {', '.join(sorted(COMP_DECORATORS))}"
                )
            pyscript_compile = dec

        if pyscript_compile:
            if isinstance(pyscript_compile, ast.Call):
                if len(pyscript_compile.args) > 0:
                    raise TypeError(f"@{dec_name}() takes 0 positional arguments")
                if len(pyscript_compile.keywords) > 0:
                    raise TypeError(f"@{dec_name}() takes no keyword arguments")
            arg.decorator_list = other_dec
            code = compile(
                ast.Module(body=[arg], type_ignores=[]),
                filename=self.current_source.name,
                mode="exec",
            )
            # in a function, locals are kept in EvalLocalVar cells; unwrap them for exec()
            # so defaults/decorators see values rather than cells, and don't overwrite the cell
            exec_locals: MutableMapping[str, Any] = (
                _LocalSymTable(self.sym_table) if self.in_local_scope() else self.sym_table
            )
            exec(code, self.global_sym_table, exec_locals)  # pylint: disable=exec-used

            func = exec_locals[arg.name]
            if dec_name == "pyscript_executor":
                if not inspect.iscoroutinefunction(func):

                    def executor_wrap_factory(func):
                        async def executor_wrap(*args, **kwargs):
                            return await Function.hass.async_add_executor_job(
                                functools.partial(func, **kwargs), *args
                            )

                        return executor_wrap

                    func = executor_wrap_factory(func)
                else:
                    raise TypeError("@pyscript_executor() needs a regular, not async, function")

            if arg.name in self.sym_table and isinstance(self.sym_table[arg.name], EvalLocalVar):
                # closures may already hold the cell, so store func in it
                self.sym_table[arg.name].set(func)
            else:
                self.sym_table[arg.name] = func
            return

        func = EvalFunc(arg, self.current_source, self.global_ctx, async_func)
        if self.sym_table is self.class_sym_table:
            func.class_cell = self.class_cell
        elif self.curr_func:
            # as in Python, a function inside a method shares that method's __class__
            func.class_cell = self.curr_func.class_cell
        await func.eval_defaults(self)
        await func.resolve_nonlocals(self)
        name = func.get_name()
        dec_other, dec_dm = await func.eval_decorators(self)
        self.dec_eval_depth += 1
        for dec_func in dec_other:
            if isinstance(func, EvalFunc):
                # pass decorators an EvalFuncVar, like a Python function object; functools.wraps()
                # then only updates its __dict__, not the fields of the wrapper's EvalFunc
                func = EvalFuncVar(func)
                func.set_ast_ctx(self)
            func_arg = func
            func = await self.call_func(dec_func, None, func_arg)
            if isinstance(func, EvalFuncVar):
                # set the function name back to its original instead of the decorator function we just called
                func.set_name(name)
                if func is not func_arg:
                    dec_dm += func.get_func().dm_decorators
            elif isinstance(func, EvalFunc):
                func.set_name(name)
        self.dec_eval_depth -= 1
        if isinstance(func, EvalFunc):
            func = EvalFuncVar(func)
        if isinstance(func, EvalFuncVar):
            # keep the EvalFuncVar a decorator returned, since the decorator may hold
            # references to it and may have set attributes like __wrapped__ on it
            func_var = func
            func_var.set_ast_ctx(self)
            func = func_var.get_func()
            func.dm_decorators = dec_dm
            if self.dec_eval_depth == 0:
                func.set_global_ctx_name(self.global_ctx)
                if len(dec_dm) > 0:
                    await self.owner_global_ctx.create_decorator_manager(dec_dm, self, func_var)
        else:
            func_var = func

        if self.binds_global(name):
            sym_table = self.global_sym_table
        else:
            sym_table = self.sym_table
        if sym_table is self.class_sym_table:
            func_var = self.class_body_value(name, func_var)
        if name in sym_table and isinstance(sym_table[name], EvalLocalVar):
            sym_table[name].set(func_var)
        else:
            sym_table[name] = func_var

    async def ast_lambda(self, arg):
        """Evaluate lambda definition by compiling it to a native Python function."""
        lambda_args = arg.args
        # as in Python, the defaults are evaluated now, in this scope
        defaults = [await self.aeval(default) for default in lambda_args.defaults]
        kw_defaults = {}
        for kwonlyarg, default in zip(lambda_args.kwonlyargs, lambda_args.kw_defaults, strict=True):
            if default is not None:
                kw_defaults[kwonlyarg.arg] = await self.aeval(default)
        #
        # In a function, the lambda can read the function's variables (and the ones it shares
        # with enclosing functions). Compile the lambda inside a native function that has those
        # names as its parameters, so Python's compiler works out which of them the lambda reads,
        # exactly as Python would; they become the lambda's free variables, which we bind to the
        # cells of our EvalLocalVar variables, so the lambda reads their current values. In a
        # class body, those are the variables of the function the class is in.
        #
        enclosing_names = []
        enclosing_sym_table = self.enclosing_sym_table()
        if enclosing_sym_table is not self.global_sym_table:
            enclosing_names = sorted(
                name
                for name in lambda_body_names(arg) - param_names(arg)
                if isinstance(enclosing_sym_table.get(name), EvalLocalVar)
            )
        lambda_code = self.cached_lambda_code(arg, enclosing_names)
        closure = tuple(enclosing_sym_table[name].get_cell() for name in lambda_code.co_freevars)
        # as in Python, a lambda without defaults has __defaults__ None
        func = FunctionType(lambda_code, self.global_sym_table, None, tuple(defaults) or None, closure)
        if kw_defaults:
            func.__kwdefaults__ = kw_defaults
        return func

    def lambda_free_names(self, arg):
        """Return the names a lambda reads from the scope it's in, exactly as Python works them out."""
        candidates = sorted(lambda_body_names(arg))
        try:
            return set(self.cached_lambda_code(arg, candidates).co_freevars)
        except SyntaxError:
            # its body isn't native Python, so it fails when it's evaluated; until then, assume any name
            return set(candidates) - param_names(arg)

    def cached_lambda_code(self, arg, enclosing_names):
        """Return the compiled code of a lambda that can read enclosing_names, compiling it once."""
        # the compiled code depends only on the lambda and the names it might read from here
        cache_key = (tuple(enclosing_names), self.current_source.name)
        code_cache = arg.__dict__.setdefault("pyscript_lambda_code", {})
        lambda_code = code_cache.get(cache_key)
        if lambda_code is None:
            lambda_code = code_cache[cache_key] = self.compile_lambda(arg, enclosing_names)
        return lambda_code

    def compile_lambda(self, arg, enclosing_names):
        """Compile a lambda to native code, inside a function whose parameters are enclosing_names."""
        lambda_args = arg.args
        native_lambda = ast.Lambda(
            args=ast.arguments(
                posonlyargs=lambda_args.posonlyargs,
                args=lambda_args.args,
                vararg=lambda_args.vararg,
                kwonlyargs=lambda_args.kwonlyargs,
                kw_defaults=[None] * len(lambda_args.kwonlyargs),
                kwarg=lambda_args.kwarg,
                defaults=[],
            ),
            body=arg.body,
        )
        scope_func = ast.FunctionDef(
            name="__lambda_scope__",
            args=ast.arguments(
                posonlyargs=[],
                args=[ast.arg(arg=name) for name in enclosing_names],
                kwonlyargs=[],
                kw_defaults=[],
                defaults=[],
            ),
            body=[ast.Return(value=native_lambda)],
            decorator_list=[],
        )
        for node in (native_lambda, native_lambda.args, scope_func, scope_func.args, *scope_func.args.args):
            ast.copy_location(node, arg)
        ast.fix_missing_locations(scope_func)
        module_code = compile(
            ast.Module(body=[scope_func], type_ignores=[]),
            filename=self.current_source.name,
            mode="exec",
        )
        scope_code = next(const for const in module_code.co_consts if isinstance(const, CodeType))
        lambda_code = next(const for const in scope_code.co_consts if isinstance(const, CodeType))
        lambda_code = strip_qualname_prefix(lambda_code, f"{scope_func.name}.<locals>.")
        return lambda_code

    async def ast_asyncfunctiondef(self, arg):
        """Evaluate async function definition."""
        return await self.ast_functiondef(arg, async_func=True)

    async def ast_try(self, arg):
        """Execute try...except statement."""
        try:
            for arg1 in arg.body:
                val = await self.aeval(arg1)
                if isinstance(val, EvalStopFlow):
                    return val
        except Exception as err:
            # where it was caught, for the formatter: the interpreter is unwound by the time it runs
            formatter_caught_at = self.current_source, self.curr_func  # noqa: F841  # pylint: disable=unused-variable
            # match and bind the StopIteration Python replaced; if nothing matches, raise err unchanged
            visible_err = unwrap_stop_iteration(err)
            for handler in arg.handlers:
                match = False
                if handler.type:
                    exc_list = await self.aeval(handler.type)
                    if not isinstance(exc_list, tuple):
                        exc_list = [exc_list]
                    for exc in exc_list:
                        if isinstance(visible_err, exc):
                            match = True
                            break
                else:
                    match = True
                if match:
                    if handler.name is not None:
                        if handler.name in self.sym_table and isinstance(
                            self.sym_table[handler.name], EvalLocalVar
                        ):
                            self.sym_table[handler.name].set(visible_err)
                        else:
                            self.sym_table[handler.name] = visible_err
                    try:
                        for arg1 in handler.body:
                            val = await self.aeval(arg1)
                            if isinstance(val, EvalStopFlow):
                                return val
                    finally:
                        if handler.name is not None:
                            if isinstance(self.sym_table.get(handler.name), EvalLocalVar):
                                # like del, so a lambda or inner function sharing it sees it's unbound
                                self.sym_table[handler.name].set_undefined()
                            else:
                                self.sym_table.pop(handler.name, None)
                    break
            else:
                raise err
        else:
            for arg1 in arg.orelse:
                val = await self.aeval(arg1)
                if isinstance(val, EvalStopFlow):
                    return val
        finally:
            for arg1 in arg.finalbody:
                val = await self.aeval(arg1)
                if isinstance(val, EvalStopFlow):
                    return val  # pylint: disable=lost-exception,return-in-finally
        return None

    async def ast_raise(self, arg):
        """Execute raise statement."""
        if arg.exc:
            exc = await self.aeval(arg.exc)
            if inspect.isclass(exc) and issubclass(exc, BaseException):
                # create the instance here, so a pyscript __init__ is called
                exc = await self.call_func(exc, None)
            if arg.cause:
                cause = await self.aeval(arg.cause)
                raise exc from cause
            raise exc
        raise  # pylint: disable=misplaced-bare-raise

    async def ast_with(self, arg, async_attr=""):
        """Execute with statement; several items behave like nested with statements."""
        return await self.with_items(arg, arg.items, async_attr)

    async def with_items(self, arg, items, async_attr):
        """Enter the first manager, run the remaining items and the body inside it, then exit it."""
        if not items:
            val = None
            for arg1 in arg.body:
                val = await self.aeval(arg1)
                if isinstance(val, EvalStopFlow):
                    break
            return val
        item = items[0]
        manager = await self.aeval(item.context_expr)
        enter_attr = f"__{async_attr}enter__"
        exit_attr = f"__{async_attr}exit__"
        enter_func = getattr(type(manager), enter_attr)
        exit_func = getattr(type(manager), exit_attr)
        value = await self.call_func(enter_func, enter_attr, manager)
        try:
            if item.optional_vars:
                await self.recurse_assign(item.optional_vars, value)
            val = await self.with_items(arg, items[1:], async_attr)
        except (asyncio.CancelledError, GeneratorExit, KeyboardInterrupt, SystemExit):
            # unlike Python, the exit can't suppress these, so tasks can always be stopped, and so can
            # a special method or a generator expression element that tries to wait (GeneratorExit)
            await self.call_func(exit_func, exit_attr, manager, *sys.exc_info())
            raise
        except Exception as err:  # pylint: disable=broad-exception-caught
            # where it was caught, for the formatter: the interpreter is unwound by the time it runs
            formatter_caught_at = self.current_source, self.curr_func  # noqa: F841  # pylint: disable=unused-variable
            # pass __exit__ the StopIteration Python replaced; if it isn't suppressed, raise err unchanged
            exc = unwrap_stop_iteration(err)
            if not await self.call_func(exit_func, exit_attr, manager, type(exc), exc, EXC_TRACEBACK(exc)):
                raise
            return None
        await self.call_func(exit_func, exit_attr, manager, None, None, None)
        return val

    async def ast_asyncwith(self, arg):
        """Execute async with statement."""
        return await self.ast_with(arg, async_attr="a")

    async def ast_pass(self, arg):
        """Execute pass statement."""

    async def ast_expression(self, arg):
        """Execute expression statement."""
        return await self.aeval(arg.body)

    async def ast_expr(self, arg):
        """Execute expression statement."""
        return await self.aeval(arg.value)

    async def ast_break(self, arg):
        """Execute break statement - return special class."""
        return EvalBreak()

    async def ast_continue(self, arg):
        """Execute continue statement - return special class."""
        return EvalContinue()

    async def ast_return(self, arg):
        """Execute return statement - return special class."""
        return EvalReturn(await self.aeval(arg.value) if arg.value else None)

    async def ast_global(self, arg):
        """Execute global statement."""
        if self.sym_table is self.class_sym_table:
            # a class body's global declarations apply to the class body only
            self.class_global_names.update(arg.names)
            return
        if not self.curr_func:
            raise SyntaxError("global statement outside function")
        for var_name in arg.names:
            self.curr_func.global_names.add(var_name)

    async def ast_nonlocal(self, arg):
        """Execute nonlocal statement."""
        if not self.curr_func:
            raise SyntaxError("nonlocal declaration not allowed at module level")
        for var_name in arg.names:
            self.curr_func.nonlocal_names.add(var_name)

    async def recurse_assign(self, lhs, val):
        """Recursive assignment."""
        if isinstance(lhs, (ast.Tuple, ast.List)):
            try:
                vals_iter = iter(val)
            except TypeError:
                raise TypeError(f"cannot unpack non-iterable {type(val).__name__} object") from None
            got_star = 0
            for lhs_elt in lhs.elts:
                if isinstance(lhs_elt, ast.Starred):
                    got_star = 1
                    break
            # as in Python, without a starred target only one extra value is taken, to know there are too many
            vals = [*(vals_iter if got_star else itertools.islice(vals_iter, len(lhs.elts) + 1))]
            if len(lhs.elts) > len(vals) + got_star:
                if got_star:
                    err_msg = f"at least {len(lhs.elts) - got_star}"
                else:
                    err_msg = f"{len(lhs.elts)}"
                raise ValueError(f"not enough values to unpack (expected {err_msg}, got {len(vals)})")
            if len(lhs.elts) < len(vals) and got_star == 0:
                # as in Python, the count is given only for a list, tuple or dict
                got = f", got {len(val)}" if type(val) in (list, tuple, dict) else ""
                raise ValueError(f"too many values to unpack (expected {len(lhs.elts)}{got})")
            val_idx = 0
            for lhs_elt in lhs.elts:
                if isinstance(lhs_elt, ast.Starred):
                    star_len = len(vals) - len(lhs.elts) + 1
                    await self.recurse_assign(lhs_elt.value, vals[val_idx : val_idx + star_len])
                    val_idx += star_len
                else:
                    await self.recurse_assign(lhs_elt, vals[val_idx])
                    val_idx += 1
        elif isinstance(lhs, ast.Subscript):
            var = await self.aeval(lhs.value)
            var[await self.aeval(lhs.slice)] = val
        else:
            var_name = await self.aeval(lhs)
            if isinstance(var_name, EvalAttrSet):
                await var_name.setattr_async(self, val)
                return
            if not isinstance(var_name, str):
                raise NotImplementedError(f"unknown lhs type {lhs} (got {var_name}) in assign")
            dot_count = var_name.count(".")
            if dot_count == 1:
                State.set(var_name, val)
                return
            if dot_count == 2:
                State.setattr(var_name, val)
                return
            if dot_count > 0:
                raise NameError(
                    f"invalid name '{var_name}' (should be 'domain.entity' or 'domain.entity.attr')"
                )
            self.assign_name(var_name, val)

    def enclosing_sym_table(self):
        """Return the symbol table of the function or module a function defined here is written in."""
        # as in Python, a class body isn't an enclosing scope of its methods, so look through it
        sym_table, idx = self.sym_table, len(self.sym_table_stack)
        while idx > 0 and any(sym_table is table for table in self.class_sym_tables):
            idx -= 1
            sym_table = self.sym_table_stack[idx]
        return sym_table

    def in_local_scope(self):
        """Return whether names are bound in a function's local scope, not at module level or in a class body."""
        return self.sym_table is not self.global_sym_table and self.sym_table is not self.class_sym_table

    def binds_global(self, var_name):
        """Return whether var_name is bound in the global symbol table by a global declaration."""
        if self.sym_table is self.class_sym_table:
            # a class body binds in its own namespace, whatever an enclosing function declares
            return var_name in self.class_global_names
        return bool(self.curr_func and var_name in self.curr_func.global_names)

    def class_body_value(self, name, value):
        """Return what a class body binds to name: a function Python can call, for a pyscript special method."""
        if not is_special_method(name):
            return value
        if isinstance(value, (classmethod, staticmethod)):
            # eg, __init_subclass__ written with @classmethod
            func = self.class_body_value(name, value.__func__)
            return value if func is value.__func__ else type(value)(func)
        # pylint: disable-next=unidiomatic-typecheck
        if type(value) is EvalFuncVar and not value.get_func().async_func:
            # an async special method returns an awaitable, as in Python
            return make_special_method(value, f"{self.class_name}.{name}")
        return value

    def assign_name(self, var_name, val):
        """Bind a plain variable name to val, updating an existing EvalLocalVar in place."""
        if self.binds_global(var_name):
            self.global_sym_table[var_name] = val
            return
        if self.sym_table is self.class_sym_table:
            # a class body binds plainly in the class namespace (see binds_global)
            self.sym_table[var_name] = self.class_body_value(var_name, val)
            return
        if var_name in self.sym_table and isinstance(self.sym_table[var_name], EvalLocalVar):
            self.sym_table[var_name].set(val)
        else:
            self.sym_table[var_name] = val

    async def ast_assign(self, arg):
        """Execute assignment statement."""
        rhs = await self.aeval(arg.value)
        for target in arg.targets:
            await self.recurse_assign(target, rhs)

    async def ast_augassign(self, arg):
        """Execute augmented assignment statement (lhs <op>= value)."""
        #
        # as in Python, evaluate the target's object and index once, update the value in place
        # if it supports that (eg, list +=), and store the result back
        #
        target = arg.target
        if isinstance(target, ast.Subscript):
            obj, index = await self.aeval(target.value), await self.aeval(target.slice)
            target = ast.copy_location(
                ast.Subscript(value=ast.Constant(obj), slice=ast.Constant(index)), target
            )
        elif isinstance(target, ast.Attribute) and await self.ast_attribute_collapse(target) is None:
            obj = await self.aeval(target.value)
            target = ast.copy_location(ast.Attribute(value=ast.Constant(obj), attr=target.attr), target)
        else:
            # a name, or a state variable or its attribute
            target = copy.copy(target)
        target.ctx = ast.Load()
        new_val = AUGASSIGN_OPS[type(arg.op)](await self.aeval(target), await self.aeval(arg.value))
        target.ctx = ast.Store()
        await self.recurse_assign(target, new_val)

    async def ast_annassign(self, arg):
        """Execute type hint assignment statement and track __annotations__."""
        # as in Python, the annotation of a function's local variable is never evaluated or stored
        if isinstance(arg.target, ast.Name) and not self.in_local_scope():
            annotations = self.sym_table.setdefault("__annotations__", {})
            if arg.annotation:
                try:
                    annotations[arg.target.id] = await self.aeval(arg.annotation)
                except NameError:
                    # it can name something not defined yet (eg, the class being defined), so
                    # keep its source, as with "from __future__ import annotations"
                    annotations[arg.target.id] = ast.unparse(arg.annotation)
                    if self.sym_table is self.class_sym_table:
                        self.class_pending_annotations.append((arg.target.id, arg.annotation))
        if arg.value is not None:
            rhs = await self.aeval(arg.value)
            await self.recurse_assign(arg.target, rhs)

    async def ast_namedexpr(self, arg):
        """Execute named expression."""
        val = await self.aeval(arg.value)
        await self.recurse_assign(arg.target, val)
        return val

    async def ast_delete(self, arg):
        """Execute del statement."""
        for arg1 in arg.targets:
            if isinstance(arg1, (ast.Tuple, ast.List)):
                await self.ast_delete(ast.Delete(targets=arg1.elts))
            elif isinstance(arg1, ast.Subscript):
                var = await self.aeval(arg1.value)
                del var[await self.aeval(arg1.slice)]
            elif isinstance(arg1, ast.Name):
                if self.binds_global(arg1.id):
                    if arg1.id not in self.global_sym_table:
                        raise NameError(f"name '{arg1.id}' is not defined")
                    del self.global_sym_table[arg1.id]
                elif arg1.id in self.sym_table:
                    if isinstance(self.sym_table[arg1.id], EvalLocalVar):
                        if self.sym_table[arg1.id].is_defined():
                            self.sym_table[arg1.id].set_undefined()
                        elif self.curr_func and arg1.id in self.curr_func.nonlocal_names:
                            raise NameError(unbound_free_msg(arg1.id))
                        elif self.curr_func and arg1.id in self.curr_func.local_names:
                            raise UnboundLocalError(unbound_local_msg(arg1.id))
                        else:
                            raise NameError(f"name '{arg1.id}' is not defined")
                    else:
                        del self.sym_table[arg1.id]
                else:
                    raise NameError(f"name '{arg1.id}' is not defined")
            elif isinstance(arg1, ast.Attribute):
                # as with assignment, a dotted name is a state only if its first part isn't defined
                var_name = await self.ast_attribute_collapse(arg1)
                if var_name is not None:
                    State.delete(var_name)
                else:
                    await EvalAttrSet(await self.aeval(arg1.value), arg1.attr).delattr_async(self)
            else:
                raise NotImplementedError(f"unknown target type {arg1} in del")

    async def ast_assert(self, arg):
        """Execute assert statement."""
        if not await self.aeval(arg.test):
            if arg.msg:
                raise AssertionError(await self.aeval(arg.msg))
            raise AssertionError

    async def ast_attribute_collapse(self, arg, check_undef=True):
        """Combine dotted attributes to allow variable names to have dots."""
        # collapse dotted names, eg:
        #   Attribute(value=Attribute(value=Name(id='i', ctx=Load()), attr='j', ctx=Load()), attr='k', ctx=Store())
        name = arg.attr
        val = arg.value
        while isinstance(val, ast.Attribute):
            name = val.attr + "." + name
            val = val.value
        if isinstance(val, ast.Name):
            name = val.id + "." + name
            # ensure the first portion of name is undefined
            if check_undef and not isinstance(
                await self.ast_name(ast.Name(id=val.id, ctx=ast.Load())), EvalName
            ):
                return None
            return name
        return None

    async def ast_attribute(self, arg):
        """Apply attributes."""
        full_name = await self.ast_attribute_collapse(arg)
        if full_name is not None:
            if isinstance(arg.ctx, ast.Store):
                return full_name
            val = await self.ast_name(ast.Name(id=full_name, ctx=arg.ctx))
            if not isinstance(val, EvalName):
                return val
        val = await self.aeval(arg.value)
        if isinstance(arg.ctx, ast.Store):
            return EvalAttrSet(val, arg.attr)
        if arg.attr == "__init__" and (init_func := self.init_attr(val)) is not None:
            return init_func
        if type(val) is super:  # pylint: disable=unidiomatic-typecheck
            prop = super_property(val, arg.attr)
            # check the getter's real type, since isinstance() would read a native getter's __class__
            if prop is not None and issubclass(type(prop.fget), (EvalFunc, EvalFuncVar)):
                # as in Python, an AttributeError from the getter isn't passed to __getattr__
                return await prop.fget.call(self, SUPER_SELF(val))
        prop = pyscript_property(val, arg.attr, "__getattribute__")
        if prop is not None and is_pyscript_func(prop.fget):
            try:
                return await prop.fget.call(self, val)
            except AttributeError:
                # as in Python, an AttributeError from the getter falls back to __getattr__
                getattr_func = inspect.getattr_static(type(val), "__getattr__", None)
                if getattr_func is None:
                    raise
                if hasattr(getattr_func, "__get__"):
                    getattr_func = getattr_func.__get__(val, type(val))  # pylint: disable=unnecessary-dunder-call
                return await self.call_func(getattr_func, "__getattr__", arg.attr)
        return getattr(val, arg.attr)

    async def ast_name(self, arg):
        """Look up value of identifier on load, or returns name on set."""
        if isinstance(arg.ctx, ast.Load):
            #
            # check other scopes if required by global declarations
            #
            in_class = self.sym_table is self.class_sym_table
            if (in_class and arg.id in self.class_global_names) or (
                self.curr_func and arg.id in self.curr_func.global_names
            ):
                if in_class and arg.id not in self.class_global_names and arg.id in self.sym_table:
                    # a class body finds its own names first, unless it declares them global
                    val = self.sym_table[arg.id]
                    return val.get() if isinstance(val, EvalLocalVar) else val
                if arg.id in self.global_sym_table:
                    return self.global_sym_table[arg.id]
                raise NameError(f"name '{arg.id}' is not defined")
            #
            # now check in our current symbol table, and then some other places; as in Python, a
            # class body in a function also sees the function's variables, except for the names it binds
            #
            sym_table = self.sym_table
            if (
                in_class
                and self.curr_func
                and arg.id not in sym_table
                and arg.id not in self.class_local_names
            ):
                sym_table = self.enclosing_sym_table()
            if arg.id in sym_table:
                val = sym_table[arg.id]
                if isinstance(val, EvalLocalVar):
                    try:
                        return val.cell.cell_contents
                    except ValueError:
                        pass
                    # in a generator expression, the function's variables and an enclosing generator
                    # expression's loop variables are free variables, so an empty one gives NameError
                    if isinstance(val, EvalLoopVar):
                        is_local = val.genexp_id is self.genexp_id
                    else:
                        is_local = (
                            self.curr_func
                            and not in_class
                            and self.genexp_id is None
                            and arg.id in self.curr_func.local_names
                        )
                    if is_local:
                        raise UnboundLocalError(unbound_local_msg(arg.id))
                    raise NameError(unbound_free_msg(arg.id))
                return val
            if arg.id in self.external_vars:
                return self.external_vars[arg.id]
            if arg.id in self.global_sym_table:
                if self.curr_func and not in_class and arg.id in self.curr_func.local_names:
                    raise UnboundLocalError(unbound_local_msg(arg.id))
                return self.global_sym_table[arg.id]
            if arg.id in Function.ast_functions:
                if arg.id not in self.ast_funcs:
                    self.ast_funcs[arg.id] = Function.ast_functions[arg.id](self)
                return self.ast_funcs[arg.id]
            if hasattr(builtins, arg.id) and arg.id not in BUILTIN_EXCLUDE and arg.id[0] != "_":
                return getattr(builtins, arg.id)
            if Function.get(arg.id):
                return Function.get(arg.id)
            num_dots = arg.id.count(".")
            #
            # any single-dot name could be a state variable
            # a two-dot name for state.attr needs to exist
            #
            if num_dots == 1 or (num_dots == 2 and State.exist(arg.id)):
                return State.get(arg.id)
            #
            # Couldn't find it, so return just the name wrapped in EvalName to
            # distinguish from a string variable value.  This is to support
            # names with ".", which are joined by ast_attribute
            #
            return EvalName(arg.id)
        return arg.id

    async def ast_binop(self, arg):
        """Evaluate binary operators by calling function based on class."""
        name = "ast_binop_" + arg.op.__class__.__name__.lower()
        return await getattr(self, name, self.ast_not_implemented)(arg.left, arg.right)

    async def ast_binop_add(self, arg0, arg1):
        """Evaluate binary operator: +."""
        return (await self.aeval(arg0)) + (await self.aeval(arg1))

    async def ast_binop_sub(self, arg0, arg1):
        """Evaluate binary operator: -."""
        return (await self.aeval(arg0)) - (await self.aeval(arg1))

    async def ast_binop_mult(self, arg0, arg1):
        """Evaluate binary operator: *."""
        return (await self.aeval(arg0)) * (await self.aeval(arg1))

    async def ast_binop_matmult(self, arg0, arg1):
        """Evaluate binary operator: @."""
        return (await self.aeval(arg0)) @ (await self.aeval(arg1))

    async def ast_binop_div(self, arg0, arg1):
        """Evaluate binary operator: /."""
        return (await self.aeval(arg0)) / (await self.aeval(arg1))

    async def ast_binop_mod(self, arg0, arg1):
        """Evaluate binary operator: %."""
        return (await self.aeval(arg0)) % (await self.aeval(arg1))

    async def ast_binop_pow(self, arg0, arg1):
        """Evaluate binary operator: **."""
        return (await self.aeval(arg0)) ** (await self.aeval(arg1))

    async def ast_binop_lshift(self, arg0, arg1):
        """Evaluate binary operator: <<."""
        return (await self.aeval(arg0)) << (await self.aeval(arg1))

    async def ast_binop_rshift(self, arg0, arg1):
        """Evaluate binary operator: >>."""
        return (await self.aeval(arg0)) >> (await self.aeval(arg1))

    async def ast_binop_bitor(self, arg0, arg1):
        """Evaluate binary operator: |."""
        return (await self.aeval(arg0)) | (await self.aeval(arg1))

    async def ast_binop_bitxor(self, arg0, arg1):
        """Evaluate binary operator: ^."""
        return (await self.aeval(arg0)) ^ (await self.aeval(arg1))

    async def ast_binop_bitand(self, arg0, arg1):
        """Evaluate binary operator: &."""
        return (await self.aeval(arg0)) & (await self.aeval(arg1))

    async def ast_binop_floordiv(self, arg0, arg1):
        """Evaluate binary operator: //."""
        return (await self.aeval(arg0)) // (await self.aeval(arg1))

    async def ast_unaryop(self, arg):
        """Evaluate unary operators by calling function based on class."""
        name = "ast_unaryop_" + arg.op.__class__.__name__.lower()
        return await getattr(self, name, self.ast_not_implemented)(arg.operand)

    async def ast_unaryop_not(self, arg0):
        """Evaluate unary operator: not."""
        return not (await self.aeval(arg0))

    async def ast_unaryop_invert(self, arg0):
        """Evaluate unary operator: ~."""
        return ~(await self.aeval(arg0))

    async def ast_unaryop_uadd(self, arg0):
        """Evaluate unary operator: +."""
        return +(await self.aeval(arg0))

    async def ast_unaryop_usub(self, arg0):
        """Evaluate unary operator: -."""
        return -(await self.aeval(arg0))

    async def ast_compare(self, arg):
        """Evaluate a comparison, each operand once as in Python; the result is the last comparison made."""
        left = await self.aeval(arg.left)
        last = len(arg.ops) - 1
        for idx, (cmp_op, comparator) in enumerate(zip(arg.ops, arg.comparators)):
            right = await self.aeval(comparator)
            val = COMPARE_OPS[type(cmp_op)](left, right)
            if idx == last or not val:
                return val
            left = right

    async def ast_boolop(self, arg):
        """Evaluate boolean operators and and or; the last operand is returned without testing it."""
        is_and = isinstance(arg.op, ast.And)
        for arg1 in arg.values[:-1]:
            val = await self.aeval(arg1)
            if (not val) if is_and else val:
                return val
        return await self.aeval(arg.values[-1])

    async def eval_elt_list(self, elts):
        """Evaluate and star list elements."""
        val = []
        for arg in elts:
            if isinstance(arg, ast.Starred):
                val += await self.aeval(arg.value)
            else:
                val.append(await self.aeval(arg))
        return val

    async def ast_list(self, arg):
        """Evaluate list."""
        if isinstance(arg.ctx, ast.Load):
            return await self.eval_elt_list(arg.elts)

    async def loopvar_scope_save(self, generators):
        """Return current scope variables that match looping target vars."""
        #
        # looping variables are in their own implicit nested scope, so save/restore
        # variables in the current scope with the same names
        #
        lvars = set()
        for gen in generators:
            await self.get_names(
                ast.Assign(targets=[gen.target], value=ast.Constant(value=None)), local_names=lvars
            )
        return lvars, {var: self.sym_table[var] for var in lvars if var in self.sym_table}

    def shares_locals(self):
        """Return whether we're running a function, whose variables inner functions and lambdas can share."""
        return self.in_local_scope() and self.curr_func is not None

    def new_loop_vars(self, var_names, genexp_id):
        """Return new local variables for a comprehension's loop vars, which a lambda in it can share."""
        if not self.shares_locals():
            return {}
        # loop variables bound by a global declaration stay global
        return {
            var_name: EvalLoopVar(var_name, genexp_id)
            for var_name in var_names
            if var_name.isidentifier() and not self.binds_global(var_name)
        }

    async def loopvar_scope_enter(self, generators):
        """Save current scope variables that match looping target vars, and give the loop vars their own."""
        var_names, _ = await self.loopvar_scope_save(generators)
        loop_scope = LoopScope(self.sym_table, var_names)
        prev_loop_scopes = self.loop_scopes
        if self.shares_locals():
            #
            # in a function, the loop variables are new locals, so the function's own variables
            # with these names aren't changed; a generator expression made before this
            # comprehension sees the bindings they replace (see genexp_loop)
            #
            self.loop_scopes = (*prev_loop_scopes, loop_scope)
            self.sym_table.update(self.new_loop_vars(var_names, self.genexp_id))
        return loop_scope, prev_loop_scopes

    async def loopvar_scope_exit(self, loop_scope, prev_loop_scopes):
        """Restore current scope variables that match looping target vars."""
        loop_scope.restore()
        self.loop_scopes = prev_loop_scopes

    async def listcomp_loop(self, generators, elt, loop_iter):
        """Recursive list comprehension."""
        out = []
        gen = generators[0]
        for loop_var in loop_iter:
            await self.recurse_assign(gen.target, loop_var)
            for cond in gen.ifs:
                if not await self.aeval(cond):
                    break
            else:
                if len(generators) == 1:
                    out.append(await self.aeval(elt))
                else:
                    out += await self.listcomp_loop(
                        generators[1:], elt, await self.aeval(generators[1].iter)
                    )
        return out

    async def ast_listcomp(self, arg):
        """Evaluate list comprehension."""
        # as in Python, the outermost iterable is evaluated in the enclosing scope
        loop_iter = await self.aeval(arg.generators[0].iter)
        loop_scope, prev_loop_scopes = await self.loopvar_scope_enter(arg.generators)
        try:
            return await self.listcomp_loop(arg.generators, arg.elt, loop_iter)
        finally:
            await self.loopvar_scope_exit(loop_scope, prev_loop_scopes)

    async def ast_tuple(self, arg):
        """Evaluate Tuple."""
        return tuple(await self.eval_elt_list(arg.elts))

    async def ast_dict(self, arg):
        """Evaluate dict."""
        val = {}
        for key_ast, val_ast in zip(arg.keys, arg.values):
            if key_ast is None:
                val.update(await self.aeval(val_ast))
            else:
                key = await self.aeval(key_ast)
                val[key] = await self.aeval(val_ast)
        return val

    async def dictcomp_loop(self, generators, key, value, loop_iter):
        """Recursive dict comprehension."""
        out = {}
        gen = generators[0]
        for loop_var in loop_iter:
            await self.recurse_assign(gen.target, loop_var)
            for cond in gen.ifs:
                if not await self.aeval(cond):
                    break
            else:
                if len(generators) == 1:
                    #
                    # key is evaluated before value starting in 3.8
                    #
                    key_val = await self.aeval(key)
                    out[key_val] = await self.aeval(value)
                else:
                    out.update(
                        await self.dictcomp_loop(
                            generators[1:], key, value, await self.aeval(generators[1].iter)
                        )
                    )
        return out

    async def ast_dictcomp(self, arg):
        """Evaluate dict comprehension."""
        loop_iter = await self.aeval(arg.generators[0].iter)
        loop_scope, prev_loop_scopes = await self.loopvar_scope_enter(arg.generators)
        try:
            return await self.dictcomp_loop(arg.generators, arg.key, arg.value, loop_iter)
        finally:
            await self.loopvar_scope_exit(loop_scope, prev_loop_scopes)

    async def ast_set(self, arg):
        """Evaluate set."""
        ret = set()
        for elt in await self.eval_elt_list(arg.elts):
            ret.add(elt)
        return ret

    async def setcomp_loop(self, generators, elt, loop_iter):
        """Recursive list comprehension."""
        out = set()
        gen = generators[0]
        for loop_var in loop_iter:
            await self.recurse_assign(gen.target, loop_var)
            for cond in gen.ifs:
                if not await self.aeval(cond):
                    break
            else:
                if len(generators) == 1:
                    out.add(await self.aeval(elt))
                else:
                    out.update(
                        await self.setcomp_loop(generators[1:], elt, await self.aeval(generators[1].iter))
                    )
        return out

    async def ast_setcomp(self, arg):
        """Evaluate set comprehension."""
        loop_iter = await self.aeval(arg.generators[0].iter)
        loop_scope, prev_loop_scopes = await self.loopvar_scope_enter(arg.generators)
        try:
            return await self.setcomp_loop(arg.generators, arg.elt, loop_iter)
        finally:
            await self.loopvar_scope_exit(loop_scope, prev_loop_scopes)

    async def genexp_next(self, arg, iters):
        """Evaluate the next element of a generator expression, returning it in a tuple, or () at the end."""
        generators = arg.generators
        while iters:
            level = len(iters) - 1
            try:
                loop_var = next(iters[level])
            except StopIteration:
                iters.pop()
                continue
            gen = generators[level]
            await self.recurse_assign(gen.target, loop_var)
            for cond in gen.ifs:
                if not await self.aeval(cond):
                    break
            else:
                if level + 1 == len(generators):
                    return (await self.aeval(arg.elt),)
                iters.append(iter(await self.aeval(generators[level + 1].iter)))
        return ()

    def genexp_loop(self, arg, iters, loop_vars, gen_vars, gen_scope, scope, loop):
        """Yield the elements of a generator expression, evaluating each one only when it's asked for."""
        #
        # native code (eg, sum(), any() or "".join()) iterates synchronously, so each element is
        # evaluated by running our async code to completion without returning to the event loop,
        # in the scope where the generator expression was created
        #
        gen_loop_scopes = (*scope["loop_scopes"], gen_scope)
        while True:
            try:
                running_loop = asyncio.get_running_loop()
            except RuntimeError:
                running_loop = None
            if running_loop is not loop:
                # pyscript code isn't thread safe, so it can't run in another thread (eg, task.executor)
                raise RuntimeError("a generator expression can only be iterated in the event loop")
            save_scope = {attr: getattr(self, attr) for attr in scope}
            for attr, value in scope.items():
                setattr(self, attr, value)
            self.sym_table_stack = scope["sym_table_stack"].copy()
            sym_table = self.sym_table
            #
            # a comprehension started after we were made (eg, the one iterating over us) has
            # its own loop variables in this scope; put back the bindings it replaced, newest first
            #
            hidden = []
            if save_scope["loop_scopes"] is not scope["loop_scopes"]:
                hidden = [
                    (loop_scope, loop_scope.restore())
                    for loop_scope in reversed(save_scope["loop_scopes"])
                    if loop_scope.sym_table is sym_table and loop_scope not in scope["loop_scopes"]
                ]
            # the loop variables are in their own scope, so hide any with the same names in this one
            outer_vars = {var: sym_table.pop(var) for var in loop_vars if var in sym_table}
            sym_table.update(gen_vars)
            if gen_scope is not None:
                # they replace bindings too, for any generator expression an element uses
                gen_scope.saved = outer_vars
                self.loop_scopes = gen_loop_scopes
            coro = self.genexp_next(arg, iters)
            stop = None
            try:
                coro.send(None)  # pylint: disable=no-member
            except StopIteration as exc:
                elt = exc.value
            except RuntimeError as exc:
                # an element, a condition or an inner iterable raised StopIteration
                stop = unwrap_stop_iteration(exc)
                if stop is exc:
                    raise
                stop_tb = script_traceback(stop, exc)
            else:
                #
                # the element has to wait, which can't be done here, so stop it; whatever
                # it was waiting for (eg, a task or a service call) carries on by itself
                #
                try:
                    coro.close()  # pylint: disable=no-member
                finally:
                    # raise this even if the element's cleanup (eg, a finally block) tries to wait too
                    raise RuntimeError(
                        "a generator expression element can't wait (eg, for task.sleep());"
                        " use a list comprehension instead"
                    )
            finally:
                gen_vars = {var: sym_table.pop(var) for var in loop_vars if var in sym_table}
                sym_table.update(outer_vars)
                # an assignment in the element (eg, with :=) sets the value of a binding we put back
                # but doesn't replace the binding, so swapping the bindings again keeps the value
                for loop_scope, bindings in reversed(hidden):
                    loop_scope.set_bindings(bindings)
                for attr, value in save_scope.items():
                    setattr(self, attr, value)
            if stop is not None:
                # raised outside the handler, so Python gives RuntimeError("generator raised StopIteration")
                raise EXC_WITH_TRACEBACK(stop, stop_tb)
            if not elt:
                return
            yield elt[0]

    async def ast_generatorexp(self, arg):
        """Evaluate generator expression, returning a generator that evaluates each element lazily."""
        # as in Python, the outermost iterable is evaluated right away
        iters = [iter(await self.aeval(arg.generators[0].iter))]
        loop_vars, _ = await self.loopvar_scope_save(arg.generators)
        genexp_id = object()
        gen_vars = self.new_loop_vars(loop_vars, genexp_id)
        gen_scope = LoopScope(self.sym_table, loop_vars) if self.shares_locals() else None
        scope = {attr: getattr(self, attr) for attr in GENEXP_SCOPE_ATTRS}
        scope["sym_table_stack"] = self.sym_table_stack.copy()
        scope["genexp_iter"] = iters[0]  # what Python passes to the generator as its first argument
        scope["genexp_id"] = genexp_id
        gen = self.genexp_loop(arg, iters, loop_vars, gen_vars, gen_scope, scope, asyncio.get_running_loop())
        gen.__name__ = gen.__qualname__ = "<genexpr>"
        return gen

    async def ast_subscript(self, arg):
        """Evaluate subscript."""
        var = await self.aeval(arg.value)
        if isinstance(arg.ctx, ast.Load):
            return var[await self.aeval(arg.slice)]
        return None

    async def ast_index(self, arg):
        """Evaluate index."""
        return await self.aeval(arg.value)

    async def ast_slice(self, arg):
        """Evaluate slice."""
        lower = (await self.aeval(arg.lower)) if arg.lower else None
        upper = (await self.aeval(arg.upper)) if arg.upper else None
        step = (await self.aeval(arg.step)) if arg.step else None
        return slice(lower, upper, step)

    async def ast_call(self, arg):
        """Evaluate function call."""
        func = await self.aeval(arg.func)
        #
        # as in Python, the positional arguments are evaluated first, even a *args after a keyword;
        # a *args which is the only positional argument is unpacked after the keywords
        #
        only_star = len(arg.args) == 1 and isinstance(arg.args[0], ast.Starred)
        if only_star:
            args = await self.aeval(arg.args[0].value)
        else:
            args = await self.eval_elt_list(arg.args)
        kwargs = {}
        for kw_arg in arg.keywords:
            val = await self.aeval(kw_arg.value)
            if kw_arg.arg is None and not hasattr(val, "keys"):
                raise TypeError(
                    f"{ast.unparse(arg.func)}() argument after ** must be a mapping, not {type(val).__name__}"
                )
            for name, value in dict(val).items() if kw_arg.arg is None else [(kw_arg.arg, val)]:
                if name in kwargs:
                    raise TypeError(
                        f"{ast.unparse(arg.func)}() got multiple values for keyword argument '{name}'"
                    )
                kwargs[name] = value
        if only_star:
            args = tuple(args)
        if isinstance(func, AstFunction):
            result = func.call_at(self, arg, *args, **kwargs)
            return await result if inspect.iscoroutine(result) else result
        #
        # try to deduce function name, although this only works in simple cases
        #
        func_name = None
        if isinstance(arg.func, ast.Name):
            func_name = arg.func.id
        elif isinstance(arg.func, ast.Attribute):
            func_name = arg.func.attr
        if isinstance(func, EvalLocalVar):
            func_name = func.get_name()
            func = func.get()
        return await self.call_func(func, func_name, *args, **kwargs)

    @staticmethod
    def class_init(mro):
        """Return the renamed pyscript __init__ Python would find first in mro, or None if it's native."""
        for klass in mro:
            if "__init__evalfunc_wrap__" in klass.__dict__:
                return klass.__dict__["__init__evalfunc_wrap__"]
            if "__init__" in klass.__dict__:
                return None
        return None

    @staticmethod
    def bind_init(init_func, obj, cls):
        """Bind a renamed __init__ to obj like Python's attribute lookup does; a static one stays unbound."""
        return init_func.__get__(obj, cls)  # pylint: disable=unnecessary-dunder-call

    def init_attr(self, val):
        """Return the pyscript __init__ for val.__init__, or None to use Python's attribute lookup."""
        if isinstance(val, super):
            #
            # super(cls, obj).__init__ searches the mro of obj (or of its type) after cls
            #
            mro = val.__self_class__.__mro__ if val.__self_class__ is not None else ()
            init_func = self.class_init(mro[mro.index(val.__thisclass__) + 1 :] if mro else ())
            if init_func is None:
                return None
            obj = None if val.__self__ is val.__self_class__ else val.__self__
            return self.bind_init(init_func, obj, val.__self_class__)
        if inspect.isclass(val):
            init_func = self.class_init(val.__mro__)
            return None if init_func is None else self.bind_init(init_func, None, val)
        if "__init__" in getattr(val, "__dict__", {}):
            # as in Python, an __init__ set on the instance comes before the class's
            return None
        init_func = self.class_init(type(val).__mro__)
        return None if init_func is None else self.bind_init(init_func, val, type(val))

    def super_args(self):
        """Return the arguments of a zero-argument super(), which Python finds in the calling method."""
        func = self.curr_func
        if self.genexp_iter is not None:
            # in a generator expression's element, Python's first argument is the outermost iterator
            if not func or func.class_cell is None:
                raise RuntimeError("super(): __class__ cell not found")
            if func.class_cell[0] is None:
                raise RuntimeError("super(): empty __class__ cell")
            return func.class_cell[0], self.genexp_iter
        func_args = func.func_def.args.posonlyargs + func.func_def.args.args if func else []
        if not func or not func_args:
            raise RuntimeError("super(): no arguments")
        if func.class_cell is None:
            raise RuntimeError("super(): __class__ cell not found")
        if func.class_cell[0] is None:
            raise RuntimeError("super(): empty __class__ cell")
        first_arg = self.sym_table.get(func_args[0].arg, EvalLocalVar(func_args[0].arg))
        if isinstance(first_arg, EvalLocalVar):
            # a method keeps its local variables in EvalLocalVars
            if not first_arg.is_defined():
                raise RuntimeError("super(): arg[0] deleted")
            first_arg = first_arg.get()
        return func.class_cell[0], first_arg

    async def call_func(self, func, func_name, /, *args, **kwargs):
        """Call a function with the given arguments."""
        if func_name is None:
            try:
                if isinstance(func, (EvalFunc, EvalFuncVar)):
                    func_name = func.get_name()
                else:
                    func_name = func.__name__
            except Exception:
                func_name = "<function>"
        if _LOGGER.isEnabledFor(logging.DEBUG):
            if AstEval.formatting_call_args:
                # eg, a pyscript __str__ that calls functions while another call's arguments are formatted
                arg_str = kwargs_str = "..."
            else:
                AstEval.formatting_call_args = True
                try:
                    arg_str = ", ".join(
                        ['"' + elt + '"' if isinstance(elt, str) else str(elt) for elt in args]
                    )
                    kwargs_str = str(kwargs)
                except Exception:
                    # eg, an instance whose __init__ hasn't run yet
                    arg_str = kwargs_str = "..."
                finally:
                    AstEval.formatting_call_args = False
            _LOGGER.debug("%s: calling %s(%s, %s)", self.name, func_name, arg_str, kwargs_str)
        if isinstance(func, (EvalFunc, EvalFuncVar)):
            return await func.call(self, *args, **kwargs)
        if isinstance(func, AstFunction):
            # func() would use the context it was taken from, which may run another file's code by now
            result = func.call_at(self, None, *args, **kwargs)
            return await result if inspect.iscoroutine(result) else result
        if isinstance(func, MethodType) and is_pyscript_func(func.__func__):
            # eg, a pyscript function wrapped by classmethod(), bound to the class
            return await func.__func__.call(self, func.__self__, *args, **kwargs)
        target = func.__func__ if isinstance(func, MethodType) else func
        if isinstance(target, FunctionType) and target.__name__ in SPECIAL_METHODS_CAN_WAIT:
            method = CAN_WAIT_METHODS.get(target)
            if method is not None:
                # eg, a with statement or super().__enter__(): call the pyscript method, which can wait
                if target is not func:
                    return await method.call(self, func.__self__, *args, **kwargs)
                return await method.call(self, *args, **kwargs)
        if func is super and not args and not kwargs:
            return super(*self.super_args())
        origin = get_origin(func)
        if inspect.isclass(origin) and (
            self.class_init(origin.__mro__) is not None or is_pyscript_func(origin.__new__)
        ):
            #
            # eg, Box[int](): Python would call the class itself, without our __init__ or __new__,
            # so create the instance here, and then set __orig_class__ as Python does
            #
            inst = await self.call_func(origin, func_name, *args, **kwargs)
            with contextlib.suppress(Exception):
                inst.__orig_class__ = func
            return inst
        if inspect.isclass(func):
            init_func = self.class_init(func.__mro__)
            new_func = func.__new__
            if type(func).__call__ is not type.__call__:
                #
                # the metaclass has its own __call__, so let it create the instance,
                # and then call our __init__, which Python doesn't see
                #
                if init_func is not None:
                    inst = func()
                    await self.bind_init(init_func, inst, type(inst)).call(self, *args, **kwargs)
                    return inst
            elif init_func is not None or is_pyscript_func(new_func):
                #
                # Python can't call our async __init__ or __new__, so create the instance
                # like type.__call__ does: call __new__, and then __init__ if __new__
                # returned an instance of the class
                #
                if is_pyscript_func(new_func):
                    inst = await new_func.call(self, func, *args, **kwargs)
                elif new_func is object.__new__:
                    # object.__new__ rejects extra arguments, since our __init__ is renamed
                    inst = object.__new__(func)
                else:
                    # a native __new__ (eg, of str, tuple or Exception) needs the arguments
                    inst = new_func(func, *args, **kwargs)
                if not isinstance(inst, func):
                    return inst
                init_func = self.class_init(type(inst).__mro__)
                if init_func is None:
                    type(inst).__init__(inst, *args, **kwargs)  # pylint: disable=unnecessary-dunder-call
                    return inst
                ret = await self.bind_init(init_func, inst, type(inst)).call(self, *args, **kwargs)
                if ret is not None:
                    raise TypeError(f"__init__() should return None, not '{type(ret).__name__}'")
                return inst
        if inspect.iscoroutinefunction(func):
            return await func(*args, **kwargs)
        if callable(func):
            if func is time.sleep:
                _LOGGER.warning(
                    "%s calls blocking time.sleep(); replaced with asyncio.sleep()",
                    self.current_source.location(),
                )
                return await asyncio.sleep(*args, **kwargs)
            return func(*args, **kwargs)
        raise TypeError(f"'{func_name}' is not callable (got {func})")

    async def ast_ifexp(self, arg):
        """Evaluate if expression."""
        return await self.aeval(arg.body) if (await self.aeval(arg.test)) else await self.aeval(arg.orelse)

    async def ast_num(self, arg):
        """Evaluate number."""
        return arg.n

    async def ast_str(self, arg):
        """Evaluate string."""
        return arg.s

    async def ast_nameconstant(self, arg):
        """Evaluate name constant."""
        return arg.value

    async def ast_constant(self, arg):
        """Evaluate constant."""
        return arg.value

    async def ast_joinedstr(self, arg):
        """Evaluate joined string."""
        val = ""
        for arg1 in arg.values:
            this_val = await self.aeval(arg1)
            val = val + str(this_val)
        return val

    async def ast_formattedvalue(self, arg):
        """Evaluate formatted value."""
        val = await self.aeval(arg.value)
        if arg.conversion == ord("r"):
            val = repr(val)
        elif arg.conversion == ord("s"):
            val = str(val)
        elif arg.conversion == ord("a"):
            val = ascii(val)
        if arg.format_spec is not None:
            fmt = await self.aeval(arg.format_spec)
            return f"{val:{fmt}}"
        return f"{val}"

    async def ast_await(self, arg):
        """Evaluate await expr."""
        coro = await self.aeval(arg.value)
        if coro and (asyncio.iscoroutine(coro) or asyncio.isfuture(coro)):
            return await coro
        return coro

    async def get_target_names(self, lhs):
        """Recursively find all the target names mentioned in the AST tree."""
        names = set()
        if isinstance(lhs, (ast.Tuple, ast.List)):
            for lhs_elt in lhs.elts:
                names = names.union(await self.get_target_names(lhs_elt))
        elif isinstance(lhs, ast.Starred):
            names = await self.get_target_names(lhs.value)
        elif isinstance(lhs, ast.Attribute):
            var_name = await self.ast_attribute_collapse(lhs, check_undef=False)
            if isinstance(var_name, str):
                names.add(var_name)
        elif isinstance(lhs, ast.Name):
            names.add(lhs.id)
        return names

    async def get_names_set(self, arg, names, nonlocal_names, global_names, local_names, inner_free=None):
        """
        Recursively find all the names mentioned in the AST tree.

        In a class body, inner_free collects the names its functions and classes read from outside,
        which the class body's own names and global declarations don't hide.
        """

        cls_name = arg.__class__.__name__
        if cls_name == "Attribute":
            full_name = await self.ast_attribute_collapse(arg, check_undef=False)
            if full_name is not None:
                names.add(full_name)
                return
        if cls_name == "Name":
            names.add(arg.id)
            return
        if cls_name == "Call" and isinstance(arg.func, ast.Attribute):
            # a method call reads the object it's called on, not a variable named after the method
            for child in [arg.func.value, *arg.args, *arg.keywords]:
                await self.get_names_set(child, names, nonlocal_names, global_names, local_names, inner_free)
            return
        if cls_name == "Nonlocal" and nonlocal_names is not None:
            for var_name in arg.names:
                nonlocal_names.add(var_name)
                names.add(var_name)
            return
        if cls_name == "Global" and global_names is not None:
            for var_name in arg.names:
                global_names.add(var_name)
                names.add(var_name)
            return
        if local_names is not None:
            #
            # find all the local variables by looking for assignments;
            # also, don't recurse into function definitions
            #
            if cls_name == "Assign":
                for target in arg.targets:
                    for name in await self.get_target_names(target):
                        local_names.add(name)
                        names.add(name)
            elif cls_name in {"AnnAssign", "AugAssign", "For", "AsyncFor", "NamedExpr"}:
                for name in await self.get_target_names(arg.target):
                    local_names.add(name)
                    names.add(name)
            elif cls_name in {"With", "AsyncWith"}:
                for item in arg.items:
                    if item.optional_vars:
                        for name in await self.get_target_names(item.optional_vars):
                            local_names.add(name)
                            names.add(name)
            elif cls_name in {"Import", "ImportFrom"}:
                # imported names are local too, so nested functions can share their binding
                for alias in arg.names:
                    name = alias.name if alias.asname is None else alias.asname
                    if name != "*" and "." not in name:
                        local_names.add(name)
                        names.add(name)
            elif cls_name == "Try":
                for handler in arg.handlers:
                    if handler.name is not None:
                        local_names.add(handler.name)
                        names.add(handler.name)
            elif cls_name == "Call":
                await self.get_names_set(arg.func, names, nonlocal_names, global_names, local_names)
                for this_arg in arg.args:
                    await self.get_names_set(this_arg, names, nonlocal_names, global_names, local_names)
                for this_arg in arg.keywords or []:
                    await self.get_names_set(this_arg, names, nonlocal_names, global_names, local_names)
                return
            elif cls_name in {"FunctionDef", "ClassDef", "AsyncFunctionDef"}:
                local_names.add(arg.name)
                names.add(arg.name)
                # a function's defaults and a class's bases and keywords are in this scope, like decorators
                if cls_name == "ClassDef":
                    exprs = [*arg.decorator_list, *arg.bases, *arg.keywords]
                else:
                    exprs = [*arg.decorator_list, *arg.args.defaults, *filter(None, arg.args.kw_defaults)]
                for expr in exprs:
                    await self.get_names_set(expr, names, nonlocal_names, global_names, local_names)
                #
                # find unbound names from the body of the function or class; a name a nested
                # function declares nonlocal comes from outside, even if it assigns it
                #
                inner_global, inner_names, inner_nonlocal = set(), set(), set()
                if cls_name == "ClassDef":
                    inner_local, class_inner_free = set(), set()
                else:
                    # a function's parameters are its own variables
                    inner_local, class_inner_free = param_names(arg), None
                for child in arg.body:
                    await self.get_names_set(
                        child, inner_names, inner_nonlocal, inner_global, inner_local, class_inner_free
                    )
                free_names = names if inner_free is None else inner_free
                for name in inner_names:
                    # x.attr reads the variable x
                    var_name = name.split(".", 1)[0]
                    if var_name in inner_nonlocal or (
                        var_name not in inner_local and var_name not in inner_global
                    ):
                        free_names.add(name)
                if class_inner_free is not None:
                    # as in Python, the functions in a class body don't see its names
                    free_names.update(class_inner_free)
                return
            elif cls_name == "Lambda":
                # the defaults are in this scope; nothing in the body binds a name here
                for default in arg.args.defaults + [kwd for kwd in arg.args.kw_defaults if kwd is not None]:
                    await self.get_names_set(default, names, nonlocal_names, global_names, local_names)
                names.update(self.lambda_free_names(arg))
                return
            elif cls_name in {"ListComp", "SetComp", "DictComp", "GeneratorExp"}:
                # the first iterable is read here; the loop variables belong to the comprehension
                comp_names, loop_names = set(), set()
                for gen in arg.generators:
                    loop_names.update(
                        await self.get_loop_target_names(
                            gen.target, comp_names, nonlocal_names, global_names, local_names
                        )
                    )
                    for node in [gen.iter, *gen.ifs]:
                        node_names = names if node is arg.generators[0].iter else comp_names
                        await self.get_names_set(node, node_names, nonlocal_names, global_names, local_names)
                for node in (getattr(arg, field, None) for field in ("elt", "key", "value")):
                    if node is not None:
                        await self.get_names_set(node, comp_names, nonlocal_names, global_names, local_names)
                names.update(name for name in comp_names if name.split(".", 1)[0] not in loop_names)
                return
            elif cls_name == "Delete":
                targets = list(arg.targets)
                for arg1 in targets:
                    if isinstance(arg1, (ast.Tuple, ast.List)):
                        targets.extend(arg1.elts)
                    elif isinstance(arg1, ast.Name):
                        local_names.add(arg1.id)
        for child in ast.iter_child_nodes(arg):
            await self.get_names_set(child, names, nonlocal_names, global_names, local_names, inner_free)

    async def get_loop_target_names(self, target, names, nonlocal_names, global_names, local_names):
        """Return the names a comprehension's loop target binds, adding the names it reads to names."""
        if isinstance(target, ast.Name):
            return {target.id}
        if isinstance(target, ast.Starred):
            return await self.get_loop_target_names(
                target.value, names, nonlocal_names, global_names, local_names
            )
        if isinstance(target, (ast.Tuple, ast.List)):
            bound = set()
            for elt in target.elts:
                bound |= await self.get_loop_target_names(
                    elt, names, nonlocal_names, global_names, local_names
                )
            return bound
        # assigning to obj.attr or items[index] reads obj, items and index
        for child in ast.iter_child_nodes(target):
            await self.get_names_set(child, names, nonlocal_names, global_names, local_names)
        return set()

    async def get_names(self, this_ast=None, nonlocal_names=None, global_names=None, local_names=None):
        """Return set of all the names mentioned in our AST tree."""
        names = set()
        this_ast = this_ast or self.ast
        if this_ast:
            await self.get_names_set(this_ast, names, nonlocal_names, global_names, local_names)
        return names

    def parse(self, *, mode: str = "exec") -> None:
        """Parse the source, keeping the AST for repeated evaluation."""
        self.ast = None
        source = self.source
        self.ast = ast.parse(source.text, filename=source.name, mode=mode)

    def raise_at(
        self, node: ast.AST | None, exc: BaseException, source: Source | None, func_name: str
    ) -> NoReturn:
        """Point the traceback at the node in its source, in a frame named after func_name."""
        raise exc

    def log_exception(self, exc: Exception) -> None:
        """Log eval exception."""
        try:
            logger = self.get_logger()
            if logger.isEnabledFor(logging.ERROR):
                fmt = EvalExceptionFormatter(exc)
                lines = fmt.format()
                message = f"{self.name}: {fmt.format_exception_only()[0]}"
                frame = fmt.file_frame or traceback.FrameSummary(self.source.root.name, None, "")
                # HA's log page keeps line breaks only in exc_text, and groups errors by the record's location
                exc_info = (type(exc), exc, None)
                record = logger.makeRecord(
                    logger.name, logging.ERROR, frame.filename, frame.lineno or 0, message, (), exc_info
                )
                record.exc_text = "".join(lines)
                logger.handle(record)

            if _LOGGER.isEnabledFor(logging.DEBUG):
                msg = "\n" + "".join(traceback.format_tb(exc.__traceback__))
                _LOGGER.error(msg)
        except Exception:
            _LOGGER.exception("Error while formatting ast exception")

    def set_global_ctx(self, global_ctx):
        """Set the global context."""
        self.global_ctx = global_ctx
        self.owner_global_ctx = global_ctx
        if self.sym_table is self.global_sym_table:
            self.global_sym_table = global_ctx.get_global_sym_table()
            self.sym_table = self.global_sym_table
        else:
            self.global_sym_table = global_ctx.get_global_sym_table()
        if len(self.sym_table_stack) > 0:
            self.sym_table_stack[0] = self.global_sym_table
        self.ast_funcs.clear()

    def get_global_ctx(self):
        """Return the global context."""
        return self.global_ctx

    def get_global_ctx_name(self):
        """Return the global context name."""
        return self.global_ctx.get_name()

    def set_logger_name(self, name):
        """Set the context's logger name."""
        if self.logger:
            for handler in self.logger_handlers:
                self.logger.removeHandler(handler)
        self.logger_name = name
        self.logger = logging.getLogger(LOGGER_PATH + "." + name)
        for handler in self.logger_handlers:
            self.logger.addHandler(handler)

    def get_logger_name(self):
        """Get the context's logger name."""
        return self.logger_name

    def get_logger(self):
        """Get the context's logger."""
        return self.logger

    def add_logger_handler(self, handler):
        """Add logger handler to this context."""
        self.logger.addHandler(handler)
        self.logger_handlers.add(handler)

    def remove_logger_handler(self, handler):
        """Remove logger handler to this context."""
        self.logger.removeHandler(handler)
        self.logger_handlers.discard(handler)

    def completions(self, root):
        """Return potential variable, function or attribute matches."""
        words = set()
        num_period = root.count(".")
        if num_period >= 1:
            last_period = root.rfind(".")
            name = root[0:last_period]
            attr_root = root[last_period + 1 :]
            if name in self.global_sym_table:
                var = self.global_sym_table[name]
                try:
                    if isinstance(var, StateVal):
                        # the entity's attributes and the virtual ones, not StateVal's internal key
                        attrs = state_val_attributes(var).keys() | STATE_VIRTUAL_ATTRS
                    else:
                        attrs = var.__dict__
                    for attr in attrs:
                        if attr.lower().startswith(attr_root) and (attr_root != "" or attr[0:1] != "_"):
                            words.add(f"{name}.{attr}")
                except Exception:  # noqa: S110
                    pass
        for keyw in set(keyword.kwlist) - {"yield"}:
            if keyw.lower().startswith(root):
                words.add(keyw)
        sym_table = {}
        for name, value in builtins.__dict__.items():
            if name[0] != "_" and name not in BUILTIN_EXCLUDE:
                sym_table[name] = value
        sym_table.update(self.global_sym_table.items())
        for name, value in sym_table.items():
            if name.lower().startswith(root):
                words.add(name)
        return words

    async def eval(self, external_vars: SymTable | None = None) -> Any:
        """Execute parsed code, with the optional external variables added to the scope."""
        if external_vars is not None:
            self.external_vars = external_vars
        if self.ast:
            val = await self.aeval(self.ast)
            if isinstance(val, EvalStopFlow):
                return None
            return val
        return None

    def dump(self, this_ast=None):
        """Dump the AST tree for debugging."""
        return ast.dump(this_ast if this_ast else self.ast)


class EvalExceptionFormatter:
    """Format exceptions using pyscript-aware traceback frames."""

    def __init__(self, exc: BaseException, seen: set[int] | None = None) -> None:
        """Initialize exception formatter state."""
        # show the StopIteration Python replaced, with the script frames from the replacement's traceback
        self.exc = unwrap_stop_iteration(exc)

        self.current_func: str | None = None
        self._last_source: Source | None = None
        self._last_node: ast.AST = ast.Pass()
        # the frames of the stack up to the last script frame
        self.script_frames = 0
        # the last frame of a file or a notebook cell, not of an expression or eval() code
        self.file_frame: traceback.FrameSummary | None = None
        self.lineno: int = 1
        self.col_offset: int = 0
        self.end_col_offset: int = 0

        self.stack = traceback.StackSummary()
        self._build_stack(exc.__traceback__)
        if self.exc is not exc:
            self._build_stack(self.exc.__traceback__)
        self.chained_msg: str = ""
        self.chained_exc: EvalExceptionFormatter | None = None
        # stop if the chain loops back, eg, after "raise exc" in "except StopIteration as exc"
        seen = set() if seen is None else seen
        seen.update((id(exc), id(self.exc)))
        # traceback's own wording for chained exceptions, which it doesn't export
        chained, chained_msg = self.exc.__cause__, traceback._cause_message  # type: ignore[attr-defined]
        if chained is None and not self.exc.__suppress_context__:
            chained, chained_msg = self.exc.__context__, traceback._context_message  # type: ignore[attr-defined]
        elif chained is not None:
            # eg, "raise ValueError() from exc": the script frames are on what replaced exc, in the context
            context, walked = self.exc.__context__, set()
            while context is not None and id(context) not in walked:
                if unwrap_stop_iteration(context) is chained:
                    chained = context
                    break
                walked.add(id(context))
                context = context.__context__
        if chained is not None and not seen.intersection((id(chained), id(unwrap_stop_iteration(chained)))):
            self.chained_msg = chained_msg
            self.chained_exc = EvalExceptionFormatter(chained, seen)

    def format(self) -> list[str]:
        """Return formatted traceback lines for this exception."""
        result = []

        if self.chained_exc:
            result.extend(self.chained_exc.format())
            result.append(self.chained_msg)

        result.extend(self.stack.format())
        result.extend(self.format_exception_only())

        return result

    def format_exception_only(self) -> list[str]:
        """Return the exception line, then its notes."""
        if isinstance(self.exc, SyntaxError):
            return [f"{type(self.exc).__name__}: {self.exc.msg}\n"]
        return traceback.format_exception_only(self.exc)

    def _build_stack(self, current_tb: TracebackType | None) -> None:
        """Build stack summary from traceback frames."""
        current_ctx: AstEval | None = None
        source: Source
        while current_tb:
            frame = current_tb.tb_frame
            code = frame.f_code

            if code.co_filename == __file__:
                if code.co_qualname == EvalFunc.call.__qualname__:
                    eval_func = frame.f_locals.get("self")
                    if isinstance(eval_func, EvalFunc):
                        self.current_func = eval_func.get_name()
                        # The interpreter has already restored the caller's globals.
                        current_ctx = frame.f_locals["ast_ctx"]
                        source = eval_func.source
                elif code.co_qualname in (AstEval.ast_try.__qualname__, AstEval.with_items.__qualname__):
                    # a cause's traceback starts at the handler frame, without the EvalFunc.call around it
                    if current_ctx is None and "formatter_caught_at" in frame.f_locals:
                        current_ctx = frame.f_locals["self"]
                        source, func = frame.f_locals["formatter_caught_at"]
                        self.current_func = func.get_name() if func else None
                elif code.co_qualname == AstEval.call_func.__qualname__ and self.current_func is None:
                    self.current_func = frame.f_locals.get("func_name", None)
                elif code.co_qualname == AstEval.parse.__qualname__ and isinstance(self.exc, SyntaxError):
                    self.current_func = None
                    source = frame.f_locals["source"]
                    # ast.parse() always sets the location
                    self.lineno = self.exc.lineno or 1
                    self.col_offset = (self.exc.offset or 1) - 1
                    self.end_col_offset = (self.exc.end_offset or 1) - 1
                    self.ast_frame(source)
                    # cancel frames from ast.py
                    return
                elif code.co_qualname == AstEval.genexp_loop.__qualname__:
                    # an element runs where the generator expression was made, not where it's iterated
                    func = frame.f_locals["scope"]["curr_func"]
                    if func is not None:
                        current_ctx = frame.f_locals["self"]
                        source, self.current_func = func.source, func.get_name()
                elif code.co_qualname in [
                    AstEval.aeval.__qualname__,
                    AstEval.recurse_assign.__qualname__,
                    AstEval.raise_at.__qualname__,
                ]:
                    raise_at = code.co_qualname == AstEval.raise_at.__qualname__
                    ctx: AstEval = frame.f_locals["self"]
                    if raise_at:
                        # the error belongs to the script source; drop the internal frames that raised it
                        del self.stack[self.script_frames :]
                        source = frame.f_locals["source"]
                        if source is not None:
                            # a trigger written in the call that waits on it is in the frame of the call
                            node = frame.f_locals["node"]
                            in_call = any(node is val for val in ast.walk(self._last_node))
                            self.current_func = (
                                self.stack[-1].name if in_call else frame.f_locals["func_name"]
                            )
                    elif ctx is not current_ctx:
                        # code run by eval() or exec() is outside the calling function
                        if current_ctx is not None:
                            self.current_func = None
                        current_ctx = ctx
                        source = ctx.current_source

                    # where a decorator not created from source is written isn't known: no frame for it
                    for val in frame.f_locals.values() if source is not None else ():
                        if isinstance(val, (ast.expr, ast.stmt, ast.keyword)) and hasattr(val, "lineno"):
                            self._last_node = val
                            self.lineno = val.lineno
                            self.col_offset = val.col_offset
                            self.end_col_offset = (
                                val.end_col_offset if val.end_col_offset is not None else val.col_offset
                            )
                            if raise_at and val.end_lineno != val.lineno and val.lineno <= len(source.lines):
                                # only its first line is shown: underline to the end of it
                                self.end_col_offset = len(source.lines[self.lineno - 1].rstrip())
                            self.ast_frame(source)
                            break
                    if raise_at:
                        # an expression of that place or the function it started may follow, in frames of their own
                        if source is not None:
                            current_ctx = self.current_func = self._last_source = None
                        # skip the internals that raised it, up to the script code that runs there
                        while (
                            current_tb.tb_next and current_tb.tb_next.tb_frame.f_code.co_filename != __file__
                        ):
                            current_tb = current_tb.tb_next
            else:
                self.stack.extend(traceback.extract_tb(current_tb, limit=1))

            current_tb = current_tb.tb_next

    def ast_frame(self, source: Source) -> None:
        """Add or replace a frame that points to AST source."""
        if not self.script_frames:
            # the frames before the first script frame are pyscript's own, which caught the exception
            del self.stack[:]
        filename = source.location()
        if self.lineno <= len(source.lines):
            codeline = source.lines[self.lineno - 1]
        else:
            _LOGGER.error("Source code is unavailable for %s.", filename)
            codeline = None

        new_frame = traceback.FrameSummary(
            filename=filename,
            lineno=self.lineno,
            # like Python: code outside a function runs in <module>
            name=self.current_func or "<module>",
            colno=self.col_offset,
            line=codeline,
            lookup_line=False,
            end_lineno=self.lineno,
            end_colno=self.end_col_offset,
        )

        if source.root is source:
            self.file_frame = new_frame

        # Nested eval/exec calls can share a filename and name but have distinct sources.
        if (
            self._last_source is source
            and len(self.stack) == self.script_frames
            and self.stack[-1].name == new_frame.name
        ):
            # Replace with more detailed (deeper) data
            self.stack[-1] = new_frame
        else:
            self.stack.append(new_frame)
        self._last_source = source
        self.script_frames = len(self.stack)
