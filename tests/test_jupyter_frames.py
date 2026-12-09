"""Test the Jupyter kernel's ZMQ reader against oversized messages from a peer that doesn't have the key."""

import asyncio
from contextlib import suppress
from struct import pack
import time

import pytest

from custom_components.pyscript import jupyter_kernel
from custom_components.pyscript.jupyter_kernel import ZmqMessageTooLargeError, ZmqSocket

CHUNK = 64 * 1024  # about what a TCP connection hands over at a time
SMALL_LIMIT = 1 << 20  # MAX_MSG_BYTES for the multipart tests
HALF = SMALL_LIMIT // 2


def long_frame(length: int, more: bool = False) -> bytes:
    """Return the header of a ZMQ long frame declaring `length` body bytes."""
    return bytes([0x3 if more else 0x2]) + pack(">Q", length)


async def feed(reader: asyncio.StreamReader, data: bytes, eof: bool = True) -> None:
    """Hand the data over in CHUNK pieces, letting the receiver run in between, like a TCP stream."""
    for pos in range(0, len(data), CHUNK):
        reader.feed_data(data[pos : pos + CHUNK])
        await asyncio.sleep(0)
    if eof:
        reader.feed_eof()


async def recv(data: bytes, multipart: bool = False, eof: bool = True) -> bytes | list[bytes]:
    """Return what ZmqSocket.recv() gives for data sent by the peer."""
    reader = asyncio.StreamReader()
    sock = ZmqSocket(reader, None, "ROUTER")
    feeder = asyncio.create_task(feed(reader, data, eof))
    try:
        return await asyncio.wait_for(sock.recv(multipart=multipart), 5)
    finally:
        feeder.cancel()
        with suppress(asyncio.CancelledError):
            await feeder


@pytest.mark.asyncio
async def test_oversized_frame_refused_before_reading():
    """A frame declaring 1 TiB is refused from its header, without waiting for (or buffering) its body."""
    with pytest.raises(ZmqMessageTooLargeError):
        await recv(long_frame(1 << 40) + b"x" * 100, eof=False)


@pytest.mark.asyncio
async def test_oversized_multipart_message_refused(monkeypatch):
    """The limit is on the whole message, so many frames that are each small can't add up past it."""
    monkeypatch.setattr(jupyter_kernel, "MAX_MSG_BYTES", SMALL_LIMIT)
    data = b"".join(long_frame(HALF, more=True) + b"\0" * HALF for _ in range(3))
    with pytest.raises(ZmqMessageTooLargeError):
        await recv(data, multipart=True, eof=False)


@pytest.mark.asyncio
async def test_message_up_to_the_limit_is_read(monkeypatch):
    """A message that fits the limit exactly is still read whole."""
    monkeypatch.setattr(jupyter_kernel, "MAX_MSG_BYTES", SMALL_LIMIT)
    data = long_frame(HALF, more=True) + b"a" * HALF + long_frame(HALF) + b"b" * HALF
    assert await recv(data, multipart=True) == [b"a" * HALF, b"b" * HALF]


@pytest.mark.asyncio
async def test_disconnect_mid_frame_is_eof():
    """A peer that disconnects in the middle of a frame still ends the listener with an EOFError."""
    with pytest.raises(EOFError):
        await recv(long_frame(1000) + b"x" * 10)


async def time_recv(size: int) -> float:
    """Return how long recv() takes to read a frame of the given size."""
    start = time.perf_counter()
    assert len(await recv(long_frame(size) + b"\0" * size)) == size
    return time.perf_counter() - start


@pytest.mark.asyncio
async def test_read_time_grows_linearly():
    """Reading 4x the data takes about 4x the time, not ~16x as when each chunk copied all read so far."""
    small = await time_recv(8 << 20)
    big = await time_recv(32 << 20)
    assert big / small < 8, f"{big / small:.1f}x the time for 4x the data ({small:.3f}s -> {big:.3f}s)"
