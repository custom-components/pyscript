"""Test the pyscript Jupyter kernel."""

from ast import literal_eval
import asyncio
from datetime import datetime as dt
import hashlib
import hmac
import json
import logging
import re
from unittest.mock import patch
import uuid
import weakref

from mock_open import MockOpen
import pytest

from custom_components.pyscript import decorator_abc
from custom_components.pyscript.const import DOMAIN, FOLDER
from custom_components.pyscript.eval import EvalExceptionFormatter
from custom_components.pyscript.function import Function
from custom_components.pyscript.global_ctx import GlobalContext, GlobalContextMgr
from custom_components.pyscript.jupyter_kernel import (
    DEFAULT_BIND_ADDRESS,
    JupyterAstEval,
    Kernel,
    KernelLogHandler,
    ZmqSocket,
)
from custom_components.pyscript.source import Source
from homeassistant.const import EVENT_HOMEASSISTANT_STARTED, EVENT_HOMEASSISTANT_STOP
from homeassistant.setup import async_setup_component

SECRET_KEY = b"0123456789abcdef"
DELIM = b"<IDS|MSG>"


def str_to_bytes(string):
    """Encode a string in bytes."""
    return string.encode("utf-8")


def msg_id():
    """Return a new uuid for message id."""
    return str(uuid.uuid4())


def msg_sign(msg_lst, secret_key=SECRET_KEY):
    """Sign a message with a secure signature."""
    auth_hmac = hmac.HMAC(secret_key, digestmod=hashlib.sha256)
    for msg in msg_lst:
        auth_hmac.update(msg)
    return str_to_bytes(auth_hmac.hexdigest())


def deserialize_wire_msg(wire_msg):
    """Split the routing prefix and message frames from a message on the wire."""
    delim_idx = wire_msg.index(DELIM)
    m_signature = wire_msg[delim_idx + 1]
    msg_frames = wire_msg[delim_idx + 2 :]

    def decode(msg):
        return json.loads(msg.decode("utf-8"))

    msg = {}
    msg["header"] = decode(msg_frames[0])
    msg["parent_header"] = decode(msg_frames[1])
    msg["metadata"] = decode(msg_frames[2])
    msg["content"] = decode(msg_frames[3])
    check_sig = msg_sign(msg_frames)
    assert check_sig == m_signature
    return msg


def new_header(msg_type):
    """Make a new header."""
    engine_id = str(uuid.uuid4())
    return {
        "date": dt.now().isoformat(),
        "msg_id": msg_id(),
        "username": "kernel",
        "session": engine_id,
        "msg_type": msg_type,
        "version": "5.3",
    }


async def send(
    zmq_sock,
    msg_type,
    content=None,
    parent_header=None,
    metadata=None,
    identities=None,
    secret_key=SECRET_KEY,
):
    """Send message to the Jupyter client."""
    header = new_header(msg_type)

    def encode(msg):
        return str_to_bytes(json.dumps(msg))

    msg_lst = [
        encode(header),
        encode(parent_header if parent_header else {}),
        encode(metadata if metadata else {}),
        encode(content if content else {}),
    ]
    signature = msg_sign(msg_lst, secret_key=secret_key)
    parts = [DELIM, signature, msg_lst[0], msg_lst[1], msg_lst[2], msg_lst[3]]
    if identities:
        parts = identities + parts
    if zmq_sock:
        await zmq_sock.send_multipart(parts)


IO_pub_msgs: dict[str, list] = {}

PORT_NAMES = ["hb_port", "stdin_port", "shell_port", "iopub_port", "control_port"]


async def setup_script(hass, now, source, no_connect=False, config=None):
    """Initialize and load the given pyscript."""

    conf_dir = hass.config.path(FOLDER)

    file_contents = {f"{conf_dir}/hello.py": source}

    mock_open = MockOpen()
    for key, value in file_contents.items():
        mock_open[key].read_data = value

    def isfile_side_effect(arg):
        return arg in file_contents

    def glob_side_effect(path, recursive=None, root_dir=None, dir_fd=None, include_hidden=False):
        result = []
        path_re = path.replace("*", "[^/]*").replace(".", "\\.")
        path_re = path_re.replace("[^/]*[^/]*/", ".*")
        for this_path in file_contents:
            if re.match(path_re, this_path):
                result.append(this_path)
        return result

    with (
        patch("custom_components.pyscript.os.path.isdir", return_value=True),
        patch("custom_components.pyscript.glob.iglob") as mock_glob,
        patch("custom_components.pyscript.source.open", mock_open),
        patch("custom_components.pyscript.decorator_abc.dt_now", return_value=now),
        patch(
            "homeassistant.config.load_yaml_config_file",
            return_value={DOMAIN: config} if config else {},
        ),
        patch(
            "custom_components.pyscript.install_requirements",
            return_value=None,
        ),
        patch("custom_components.pyscript.watchdog_start", return_value=None),
        patch("custom_components.pyscript.source.os.path.getmtime", return_value=1000),
        patch("custom_components.pyscript.global_ctx.os_path_isfile") as mock_isfile,
    ):
        mock_isfile.side_effect = isfile_side_effect
        mock_glob.side_effect = glob_side_effect
        assert await async_setup_component(hass, "pyscript", {DOMAIN: config or {}})

    #
    # I'm not sure how to run the mock all the time, so just force the dt_now()
    # trigger function to return the given list of times in now.
    #
    def return_next_time():
        if isinstance(now, list):
            if len(now) > 1:
                return now.pop(0)
            return now[0]
        return now

    decorator_abc.__dict__["dt_now"] = return_next_time

    kernel_state_var = "pyscript.jupyter_ports_1234"
    kernel_cfg = {
        "ip": "127.0.0.1",
        "key": SECRET_KEY.decode("utf-8"),
        "signature_scheme": "hmac-sha256",
        "state_var": kernel_state_var,
    }
    if no_connect:
        kernel_cfg["no_connect_timeout"] = 0.0
    await hass.services.async_call("pyscript", "jupyter_kernel_start", kernel_cfg)

    while True:
        ports_state = hass.states.get(kernel_state_var)
        if ports_state is not None:
            break
        await asyncio.sleep(2e-3)

    port_nums = json.loads(ports_state.state)

    sock = {}

    if no_connect:
        return sock, port_nums

    for name in PORT_NAMES:
        kernel_reader, kernel_writer = await asyncio.open_connection("127.0.0.1", port_nums[name])
        sock[name] = ZmqSocket(kernel_reader, kernel_writer, "ROUTER")
        await sock[name].handshake()

    return sock, port_nums


async def shutdown(sock):
    """Shutdown the client session."""
    await send(sock["control_port"], "shutdown_request", {}, parent_header={}, identities={})
    reply = deserialize_wire_msg(await sock["control_port"].recv_multipart())
    assert reply["header"]["msg_type"] == "shutdown_reply"

    for zmq_sock in sock.values():
        zmq_sock.close()


async def get_iopub_msg(sock, msg_types):
    """Get next iopub message of a particular type, and queue others."""
    msg_types = {msg_types} if not isinstance(msg_types, set) else msg_types
    for msg_type in msg_types:
        if msg_type in IO_pub_msgs and len(IO_pub_msgs[msg_type]) > 0:
            return IO_pub_msgs[msg_type].pop(0)
    while True:
        msg = deserialize_wire_msg(await sock["iopub_port"].recv_multipart())
        if msg["header"]["msg_type"] in msg_types:
            return msg
        if msg["header"]["msg_type"] not in IO_pub_msgs:
            IO_pub_msgs[msg["header"]["msg_type"]] = []
        IO_pub_msgs[msg["header"]["msg_type"]].append(msg)


async def shell_msg(sock, msg_type, msg_content, execute=False):
    """Send a shell command and receive the results."""
    #
    # With execute=True, it executes code, but expects a result reply
    # or error.
    #
    await send(
        sock["shell_port"],
        msg_type,
        msg_content,
        parent_header={},
        identities={},
    )
    #
    # we expect a busy status on iopub
    #
    status_msg = await get_iopub_msg(sock, "status")
    assert status_msg["content"]["execution_state"] == "busy"

    if execute:
        #
        # we expect execute_input and execute_result on iopub
        #
        msg = await get_iopub_msg(sock, "execute_input")
        assert msg["header"]["msg_type"] == "execute_input"

        reply_msg = await get_iopub_msg(sock, {"execute_result", "error"})

        msg = deserialize_wire_msg(await sock["shell_port"].recv_multipart())
        assert msg["header"]["msg_type"] == "execute_reply"

    else:
        reply_msg = deserialize_wire_msg(await sock["shell_port"].recv_multipart())

    #
    # we expect an idle status on iopub
    #
    status_msg = await get_iopub_msg(sock, "status")
    assert status_msg["content"]["execution_state"] == "idle"

    return reply_msg


def jupyter_ast(name: str) -> JupyterAstEval:
    """Create the interpreter of a Jupyter session, as jupyter_kernel_start does."""
    global_ctx = GlobalContext(name, global_sym_table={"__name__": name})
    ast_ctx = JupyterAstEval(global_ctx, Source(name, ""))
    return ast_ctx


async def test_jupyter_source_after_context_switch(pyscript):
    """Code from a cell keeps the cell's source after switching to a script's globals."""
    await pyscript.start("pass")
    ctx = jupyter_ast("jupyter_test")
    await ctx.execute_cell("""pyscript.set_global_ctx("file.hello")

def f():
    return 1 / 0
""")
    assert ctx.global_ctx is GlobalContextMgr.get("file.hello")
    with pytest.raises(ZeroDivisionError) as exc:
        await ctx.execute_cell("f()")
    frames = [
        (frame.filename, frame.lineno, frame.line) for frame in EvalExceptionFormatter(exc.value).stack
    ]
    assert frames == [("jupyter_test", 1, "f()"), ("jupyter_test", 4, "return 1 / 0")]


async def test_jupyter_source_across_cells(pyscript):
    """A nested function's traceback shows its definition in the earlier cell."""
    await pyscript.start("pass")
    ctx = jupyter_ast("jupyter_test")
    await ctx.execute_cell("""
def make():
    def f():
        return 1 / 0
    return f
""")
    source = ctx.source
    with pytest.raises(ZeroDivisionError) as exc:
        await ctx.execute_cell("make()()")
    assert ctx.source is not source
    assert ctx.global_sym_table["make"].get_func().source is source
    assert "return 1 / 0" in "".join(EvalExceptionFormatter(exc.value).format())


async def test_jupyter_syntax_error_drops_previous_cell(pyscript):
    """A cell that fails to parse leaves no AST of the previous cell to run again."""
    await pyscript.start("pass")
    ctx = jupyter_ast("jupyter_test")
    await ctx.execute_cell("xs = [1]")
    with pytest.raises(SyntaxError):
        await ctx.execute_cell("oops =")
    assert ctx.source.text == "oops ="
    assert ctx.ast is None


@pytest.mark.asyncio
async def test_jupyter_kernel_msgs(hass, caplog, socket_enabled):
    """Test Jupyter kernel messages."""
    sock, _ = await setup_script(hass, [dt(2020, 7, 1, 11, 0, 0, 0)], "")

    hass.bus.async_fire(EVENT_HOMEASSISTANT_STARTED)
    #
    # test the heartbeat loopback with some long and short messages
    # also send messages to stdin and iopub, which ignore them
    #
    for i in range(5):
        if i & 1:
            msg = (f"hello {i} " * 40).encode()
        else:
            msg = f"hello {i}".encode()
        await sock["hb_port"].send(msg)
        await sock["iopub_port"].send(msg)
        await sock["stdin_port"].send(msg)
        assert await sock["hb_port"].recv() == msg

    #
    # now send some shell messages and check the responses
    #
    reply = await shell_msg(sock, "kernel_info_request", {})
    assert reply["header"]["msg_type"] == "kernel_info_reply"

    reply = await shell_msg(sock, "comm_info_request", {})
    assert reply["header"]["msg_type"] == "comm_info_reply"

    reply = await shell_msg(sock, "history_request", {})
    assert reply["header"]["msg_type"] == "history_reply"

    #
    # test completions
    #
    code = "whi"
    reply = await shell_msg(sock, "complete_request", {"code": code, "cursor_pos": len(code)})
    assert reply["header"]["msg_type"] == "complete_reply"
    assert reply["content"]["matches"] == ["while"]

    #
    # test completions
    #
    code = "1+2\n3+4\nwhi"
    reply = await shell_msg(sock, "complete_request", {"code": code, "cursor_pos": len(code)})
    assert reply["header"]["msg_type"] == "complete_reply"
    assert reply["content"]["matches"] == ["while"]

    code = "pyscr"
    reply = await shell_msg(sock, "complete_request", {"code": code, "cursor_pos": len(code)})
    assert reply["header"]["msg_type"] == "complete_reply"
    assert reply["content"]["matches"] == [
        "pyscript",
        "pyscript.config",
        "pyscript.get_global_ctx",
        "pyscript.list_global_ctx",
        "pyscript.set_global_ctx",
    ]

    hass.states.async_set("pyscript.f1var1", 0)
    reply = await shell_msg(
        sock, "complete_request", {"code": "pyscript.f", "cursor_pos": len("pyscript.f")}
    )
    assert reply["header"]["msg_type"] == "complete_reply"
    assert reply["content"]["matches"] == ["pyscript.f1var1"]

    hass.states.async_set("pyscript.f1var1", 0, {"attr1": 5, "attr2": 10})
    reply = await shell_msg(
        sock, "complete_request", {"code": "pyscript.f1var1.a", "cursor_pos": len("pyscript.f1var1.a")}
    )
    assert reply["header"]["msg_type"] == "complete_reply"
    assert reply["content"]["matches"] == ["pyscript.f1var1.attr1", "pyscript.f1var1.attr2"]

    #
    # test is_complete
    #
    reply = await shell_msg(sock, "is_complete_request", {"code": "x = 1"})
    assert reply["header"]["msg_type"] == "is_complete_reply"
    assert reply["content"]["status"] == "complete"

    reply = await shell_msg(sock, "is_complete_request", {"code": "def func():\n    pass"})
    assert reply["header"]["msg_type"] == "is_complete_reply"
    assert reply["content"]["status"] == "incomplete"

    reply = await shell_msg(sock, "is_complete_request", {"code": "def func():\n    pass\n"})
    assert reply["header"]["msg_type"] == "is_complete_reply"
    assert reply["content"]["status"] == "complete"

    reply = await shell_msg(sock, "is_complete_request", {"code": "x = "})
    assert reply["header"]["msg_type"] == "is_complete_reply"
    assert reply["content"]["status"] == "invalid"

    reply = await shell_msg(sock, "is_complete_request", {"code": "if 1:\n"})
    assert reply["header"]["msg_type"] == "is_complete_reply"
    assert reply["content"]["status"] == "incomplete"

    reply = await shell_msg(sock, "is_complete_request", {"code": "if 1:    \n"})
    assert reply["header"]["msg_type"] == "is_complete_reply"
    assert reply["content"]["status"] == "incomplete"

    #
    # test code execution
    #
    reply = await shell_msg(sock, "execute_request", {"code": "x = 123; x + 1 + 2"}, execute=True)
    assert reply["content"]["data"]["text/plain"] == "126"

    reply = await shell_msg(sock, "execute_request", {"code": "import math; x + 5"}, execute=True)
    assert reply["content"]["data"]["text/plain"] == "128"

    #
    # do a reload to make sure our global context is preserved
    #
    with patch("homeassistant.config.load_yaml_config_file", return_value={}):
        await hass.services.async_call("pyscript", "reload", {}, blocking=True)

    reply = await shell_msg(sock, "execute_request", {"code": "x + 10"}, execute=True)
    assert reply["content"]["data"]["text/plain"] == "133"

    #
    # test completion of object attribute now that we've loaded math above
    #
    code = "import math; math.sq"
    reply = await shell_msg(sock, "complete_request", {"code": code, "cursor_pos": len(code)})
    assert reply["header"]["msg_type"] == "complete_reply"
    assert reply["content"]["matches"] == ["math.sqrt"]

    #
    # run-time error
    #
    reply = await shell_msg(sock, "execute_request", {"code": "xyz"}, execute=True)
    assert reply["content"]["evalue"] == "name 'xyz' is not defined"

    #
    # an uncaught StopIteration is reported as itself, in the reply and in the published error
    #
    await send(
        sock["shell_port"],
        "execute_request",
        {"code": "x = 1\nraise StopIteration(5)"},
        parent_header={},
        identities={},
    )
    assert (await get_iopub_msg(sock, "status"))["content"]["execution_state"] == "busy"
    await get_iopub_msg(sock, "execute_input")
    error = await get_iopub_msg(sock, "error")
    reply = deserialize_wire_msg(await sock["shell_port"].recv_multipart())
    assert reply["header"]["msg_type"] == "execute_reply"
    assert (await get_iopub_msg(sock, "status"))["content"]["execution_state"] == "idle"
    for content in [reply["content"], error["content"]]:
        assert [content["ename"], content["evalue"]] == ["StopIteration", "5"]
        assert content["traceback"][-2:] == [
            '  File "jupyter_0", line 2, in <module>\n    raise StopIteration(5)\n',
            "StopIteration: 5\n",
        ]
        assert "RuntimeError" not in "".join(content["traceback"])

    #
    # syntax error
    #
    reply = await shell_msg(sock, "execute_request", {"code": "1 + "}, execute=True)
    assert reply["content"]["evalue"] == "invalid syntax (jupyter_0, line 1)"

    hass.bus.async_fire(EVENT_HOMEASSISTANT_STOP)

    await shutdown(sock)


@pytest.mark.asyncio
async def test_jupyter_kernel_port_close(hass, caplog, socket_enabled):
    """Test Jupyter kernel closing ports."""
    sock, port_nums = await setup_script(hass, [dt(2020, 7, 1, 11, 0, 0, 0)], "")

    #
    # test the heartbeat loopback with some long and short messages
    # also send messages to stdin and iopub, which ignore them
    #
    for i in range(5):
        if i & 1:
            msg = (f"hello {i} " * 40).encode()
        else:
            msg = f"hello {i}".encode()
        await sock["hb_port"].send(msg)
        await sock["iopub_port"].send(msg)
        await sock["stdin_port"].send(msg)
        assert await sock["hb_port"].recv() == msg

    #
    # now close and re-open each por
    #
    for name in PORT_NAMES:
        sock[name].close()
        kernel_reader, kernel_writer = await asyncio.open_connection("127.0.0.1", port_nums[name])
        sock[name] = ZmqSocket(kernel_reader, kernel_writer, "ROUTER")
        await sock[name].handshake()

    #
    # test the heartbeat loopback again
    # also send messages to stdin and iopub, which ignore them
    #
    for i in range(5):
        if i & 1:
            msg = (f"hello {i} " * 40).encode()
        else:
            msg = f"hello {i}".encode()
        await sock["hb_port"].send(msg)
        await sock["iopub_port"].send(msg)
        await sock["stdin_port"].send(msg)
        assert await sock["hb_port"].recv() == msg

    hass.bus.async_fire(EVENT_HOMEASSISTANT_STARTED)

    #
    # shut down the session via signature mismatch with bad key
    #
    await send(
        sock["control_port"], "shutdown_request", {}, parent_header={}, identities={}, secret_key=b"bad_key"
    )

    #
    # wait until the session ends, so the log receives the error message we check below
    #
    try:
        await sock["iopub_port"].recv()
    except EOFError:
        pass

    assert "signature mismatch on a received message" in caplog.text
    assert SECRET_KEY.decode("utf-8") not in caplog.text


@pytest.mark.asyncio
async def test_jupyter_kernel_redefine_func(hass, caplog, socket_enabled):
    """Test Jupyter kernel redefining trigger function."""
    sock, _ = await setup_script(hass, [dt(2020, 7, 1, 11, 0, 0, 0)], "")

    reply = await shell_msg(
        sock,
        "execute_request",
        {
            "code": """
@time_trigger("once(2019/9/7 12:00)")
@state_trigger("pyscript.var1 == '1'")
@event_trigger("test_event")
@webhook_trigger("test_hook1")
def func():
    pass
123
"""
        },
        execute=True,
    )
    assert reply["content"]["data"]["text/plain"] == "123"

    reply = await shell_msg(
        sock,
        "execute_request",
        {
            "code": """
@time_trigger("once(2019/9/7 13:00)")
@state_trigger("pyscript.var1 == '1'")
@event_trigger("test_event2")
@webhook_trigger("test_hook1")
def func():
    pass
321
"""
        },
        execute=True,
    )
    assert reply["content"]["data"]["text/plain"] == "321"

    await shutdown(sock)


@pytest.mark.asyncio
async def test_jupyter_kernel_global_ctx_func(hass, caplog, socket_enabled):
    """Test Jupyter kernel global_ctx functions."""
    sock, _ = await setup_script(hass, [dt(2020, 7, 1, 11, 0, 0, 0)], "")

    reply = await shell_msg(sock, "execute_request", {"code": "pyscript.get_global_ctx()"}, execute=True)
    assert literal_eval(reply["content"]["data"]["text/plain"]).startswith("jupyter_")

    reply = await shell_msg(sock, "execute_request", {"code": "pyscript.list_global_ctx()"}, execute=True)
    ctx_list = literal_eval(reply["content"]["data"]["text/plain"])
    assert len(ctx_list) == 2
    assert ctx_list[0].startswith("jupyter_")
    assert ctx_list[1] == "file.hello"
    script = GlobalContextMgr.get("file.hello")
    script_file = script.file

    reply = await shell_msg(
        sock, "execute_request", {"code": "pyscript.set_global_ctx('file.hello'); 456"}, execute=True
    )
    assert literal_eval(reply["content"]["data"]["text/plain"]) == 456

    # the cell is named after the session and leaves the script's file alone
    reply = await shell_msg(sock, "execute_request", {"code": "x ="}, execute=True)
    assert reply["content"]["evalue"] == f"invalid syntax ({ctx_list[0]}, line 1)"
    assert script.file is script_file

    await shutdown(sock)


@pytest.mark.asyncio
async def test_jupyter_kernel_stdout(hass, caplog, socket_enabled):
    """Test Jupyter kernel stdout."""
    sock, _ = await setup_script(hass, [dt(2020, 7, 1, 11, 0, 0, 0)], "")

    reply = await shell_msg(sock, "execute_request", {"code": "log.info('hello'); 123"}, execute=True)
    assert reply["header"]["msg_type"] == "execute_result"
    assert reply["content"]["data"]["text/plain"] == "123"
    stdout_msg = await get_iopub_msg(sock, "stream")
    assert stdout_msg["content"]["text"] == "hello\n"

    await shutdown(sock)


def test_jupyter_log_handler_releases_record():
    """The log handler sends the message and doesn't keep the record."""
    queue = asyncio.Queue()
    handler = KernelLogHandler(queue)
    record = logging.makeLogRecord({"msg": "hello"})
    record_ref = weakref.ref(record)
    handler.handle(record)
    assert queue.get_nowait() == ["stdout", "hello"]
    del record
    assert record_ref() is None


@pytest.mark.asyncio
async def test_jupyter_kernel_no_connection_timeout(hass, caplog, socket_enabled):
    """Test Jupyter kernel timeout on no connection."""
    await setup_script(hass, [dt(2020, 7, 1, 11, 0, 0, 0)], "", no_connect=True)

    #
    # There is a race condition waiting for the log message, so we need to poll
    #
    for _ in range(1000):
        if "No connections to session jupyter_" in caplog.text:
            break
        await asyncio.sleep(2e-3)

    assert "No connections to session jupyter_" in caplog.text
    await Function.waiter_sync()
    await Function.waiter_stop()
    await Function.reaper_stop()


@pytest.mark.parametrize(
    ("config", "expected_host"),
    [
        ({}, DEFAULT_BIND_ADDRESS),
        ({"jupyter_bind_address": "127.0.0.1"}, "127.0.0.1"),
    ],
)
@pytest.mark.asyncio
async def test_jupyter_kernel_bind_address(hass, caplog, socket_enabled, config, expected_host):
    """Test the Jupyter kernel servers listen on the configured address."""
    start_server = asyncio.start_server
    with patch(
        "custom_components.pyscript.jupyter_kernel.asyncio.start_server", side_effect=start_server
    ) as mock_start_server:
        sock, _ = await setup_script(hass, [dt(2020, 7, 1, 11, 0, 0, 0)], "", config=config)

    hosts = [call.args[1] for call in mock_start_server.call_args_list]
    assert len(hosts) >= len(PORT_NAMES)
    assert set(hosts) == {expected_host}

    await shutdown(sock)


@pytest.mark.asyncio
async def test_jupyter_kernel_bind_error_logged(caplog):
    """Test the last bind error is logged when no port can be bound."""
    kernel = Kernel.__new__(Kernel)
    kernel.avail_port = 50321
    kernel.bind_address = "192.0.2.1"

    with patch(
        "custom_components.pyscript.jupyter_kernel.asyncio.start_server",
        side_effect=OSError(99, "Cannot assign requested address"),
    ):
        assert await kernel.start_one_server(None) == (None, None)

    assert "unable to find an available port from 50321 to 52368 on 192.0.2.1" in caplog.text
    assert "Cannot assign requested address" in caplog.text


async def test_log_after_set_global_ctx(pyscript, caplog):
    """log.* writes to the new context's logger after pyscript.set_global_ctx(), also if used before."""
    await pyscript.start("")
    ctx = jupyter_ast("jupyter_0")
    await ctx.execute_cell("log.warning('one')")
    await ctx.execute_cell("pyscript.set_global_ctx('file.hello')")
    await ctx.execute_cell("log.warning('two')")
    loggers = {rec.message: rec.name for rec in caplog.records if rec.message in ("one", "two")}
    assert loggers == {
        "one": "custom_components.pyscript.jupyter_0",
        "two": "custom_components.pyscript.file.hello",
    }
