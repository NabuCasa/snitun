"""Test socket client connector (channel <-> socket pair handed to the application).

The tests play both ends of a tunnelled connection:

    remote client (server side multiplexer channel)
        |
    multiplexer_server  ---TCP--->  multiplexer_client
                                        |
                                    SocketConnector (pump)
                                        |
                                    socket pair
                                        |
                                    application (the socket given to adopt)
"""

import asyncio
from collections.abc import AsyncGenerator, Callable, Generator
from contextlib import suppress
from datetime import UTC, datetime, timedelta
import errno
import gc
import hashlib
import ipaddress
import logging
import os
import socket
import ssl
import sys
from typing import Any
from unittest.mock import Mock, patch
import warnings

import pytest

import snitun
from snitun.client.access_list import AccessList, AccessListAction
from snitun.client.client_peer import ClientPeer
from snitun.client.connector import SocketConnector, SocketConnectorHandler
from snitun.exceptions import MultiplexerTransportClose, MultiplexerTransportError
from snitun.multiplexer.channel import MultiplexerChannel
from snitun.multiplexer.const import (
    INCOMING_QUEUE_HIGH_WATERMARK,
    OUTGOING_QUEUE_MAX_BYTES_CHANNEL,
)
from snitun.multiplexer.core import Multiplexer
from snitun.multiplexer.transport import ChannelTransport
from snitun.server.listener_peer import PeerListener
from snitun.server.peer_manager import PeerManager

from ..server.const_fernet import create_peer_config

IP_ADDR = ipaddress.ip_address("8.8.8.8")
IP6_ADDR = ipaddress.ip_address("2001:db8::1")
BAD_ADDR = ipaddress.ip_address("8.8.1.1")

MIB = 1024 * 1024

# A leaked socket or transport is reported from its finalizer; turn those
# reports into test failures.
pytestmark = [
    pytest.mark.filterwarnings("error::ResourceWarning"),
    pytest.mark.filterwarnings("error::pytest.PytestUnraisableExceptionWarning"),
]


class Application:
    """The application side: collects the sockets passed to adopt."""

    def __init__(self) -> None:
        """Initialize the application."""
        self.adopted: asyncio.Queue[
            tuple[socket.socket, ipaddress.IPv4Address | ipaddress.IPv6Address]
        ] = asyncio.Queue()
        self.sockets: list[socket.socket] = []
        self.writers: list[asyncio.StreamWriter] = []

    async def adopt(
        self,
        sock: socket.socket,
        ip_address: ipaddress.IPv4Address | ipaddress.IPv6Address,
    ) -> None:
        """Take over a socket."""
        self.sockets.append(sock)
        self.adopted.put_nowait((sock, ip_address))

    async def next_socket(self) -> socket.socket:
        """Return the next adopted socket."""
        async with asyncio.timeout(2):
            sock, _ = await self.adopted.get()
        return sock

    async def next_streams(self) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        """Return the next adopted socket wrapped in streams."""
        reader, writer = await asyncio.open_connection(sock=await self.next_socket())
        self.writers.append(writer)
        return reader, writer

    async def close(self) -> None:
        """Close everything the application owns."""
        for writer in self.writers:
            writer.close()
            with suppress(OSError):
                await writer.wait_closed()
        for sock in self.sockets:
            sock.close()


@pytest.fixture
async def application() -> AsyncGenerator[Application]:
    """Create the application side."""
    app = Application()
    yield app
    await app.close()


def _open_fds() -> int:
    """Return the number of open file descriptors of this process."""
    return len(os.listdir("/proc/self/fd"))


async def _settle() -> None:
    """Let closed transports finish and collect garbage."""
    for _ in range(5):
        await asyncio.sleep(0)
    gc.collect()
    await asyncio.sleep(0)


@pytest.fixture(autouse=True)
async def no_leaks(
    caplog: pytest.LogCaptureFixture,
    multiplexer_client: Multiplexer,
    multiplexer_server: Multiplexer,
) -> AsyncGenerator[None]:
    """Fail a test that leaves a channel task behind or logs a loop error."""
    # Garbage of earlier tests must not be reported for this one.
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        gc.collect()
    yield
    await _wait_for(lambda: not multiplexer_client._channel_tasks)
    await _settle()
    # "Task exception was never retrieved", "Task was destroyed but it is
    # pending" and fatal transport errors are all reported by the event loop
    # through the asyncio logger.
    loop_errors = [
        record.getMessage()
        for record in caplog.get_records("call")
        if record.name == "asyncio" and record.levelno >= logging.ERROR
    ]
    assert not loop_errors


@pytest.fixture
def handlers() -> Generator[list[SocketConnectorHandler]]:
    """Collect the handlers the connector creates."""
    created: list[SocketConnectorHandler] = []

    def make_handler(
        multiplexer: Multiplexer,
        channel: MultiplexerChannel,
    ) -> SocketConnectorHandler:
        handler = SocketConnectorHandler(multiplexer, channel)
        created.append(handler)
        return handler

    with patch("snitun.client.connector.SocketConnectorHandler", make_handler):
        yield created


async def _wait_for(condition: Callable[[], Any], timeout: float = 3) -> None:
    """Wait until condition is true."""
    async with asyncio.timeout(timeout):
        while not condition():
            await asyncio.sleep(0.005)


async def _read_until_close(channel: MultiplexerChannel) -> bytes:
    """Read a channel until the other side closes it."""
    data = bytearray()
    with suppress(MultiplexerTransportClose):
        async with asyncio.timeout(5):
            while True:
                data += await channel.read()
    return bytes(data)


async def _read_exactly(channel: MultiplexerChannel, size: int) -> bytes:
    """Read size bytes from a channel."""
    data = bytearray()
    async with asyncio.timeout(8):
        while len(data) < size:
            data += await channel.read()
    return bytes(data)


def _client_channel(
    multiplexer_client: Multiplexer,
    ip_address: ipaddress.IPv4Address | ipaddress.IPv6Address = IP_ADDR,
) -> MultiplexerChannel:
    """Create a channel on the client multiplexer, as if the peer opened it."""
    channel = MultiplexerChannel(
        multiplexer_client._queue,
        ip_address,
        snitun.PROTOCOL_VERSION,
    )
    multiplexer_client._channels[channel.id] = channel
    return channel


async def test_echo(
    multiplexer_client: Multiplexer,
    multiplexer_server: Multiplexer,
    application: Application,
) -> None:
    """Data flows unchanged in both directions."""
    connector = SocketConnector(application.adopt)
    multiplexer_client._new_connections = connector.handler

    channel = await multiplexer_server.create_channel(IP_ADDR, lambda _: None)
    reader, writer = await application.next_streams()

    for message in (b"Hallo", b"\x16\x03\x01\x00", b"x" * 70000):
        await channel.write(message)
        data = await reader.readexactly(len(message))
        assert data == message

        writer.write(data[::-1])
        assert await _read_exactly(channel, len(message)) == message[::-1]


async def test_adopt_gets_usable_socket(
    multiplexer_client: Multiplexer,
    multiplexer_server: Multiplexer,
    application: Application,
) -> None:
    """The adopted socket is a connected, non-blocking stream socket."""
    connector = SocketConnector(application.adopt)
    multiplexer_client._new_connections = connector.handler

    channel = await multiplexer_server.create_channel(IP_ADDR, lambda _: None)
    sock = await application.next_socket()

    assert sock.type == socket.SOCK_STREAM
    assert sock.getblocking() is False
    with pytest.raises(BlockingIOError):
        sock.recv(1)

    # Usable without asyncio, as a server with its own I/O would.
    assert sock.send(b"native") == 6
    assert await _read_exactly(channel, 6) == b"native"
    await channel.write(b"reply")
    sock.setblocking(True)
    sock.settimeout(2)
    assert await asyncio.to_thread(sock.recv, 5) == b"reply"


@pytest.mark.parametrize("ip_address", [IP_ADDR, IP6_ADDR])
async def test_client_ip_is_passed(
    multiplexer_client: Multiplexer,
    multiplexer_server: Multiplexer,
    application: Application,
    ip_address: ipaddress.IPv4Address | ipaddress.IPv6Address,
) -> None:
    """Adopt receives the IP address of the remote client."""
    connector = SocketConnector(application.adopt)
    multiplexer_client._new_connections = connector.handler

    await multiplexer_server.create_channel(ip_address, lambda _: None)
    async with asyncio.timeout(2):
        _, adopted_ip = await application.adopted.get()

    assert adopted_ip == ip_address


async def test_multiple_connections(
    multiplexer_client: Multiplexer,
    multiplexer_server: Multiplexer,
    application: Application,
) -> None:
    """Every channel gets its own socket."""
    connector = SocketConnector(application.adopt)
    multiplexer_client._new_connections = connector.handler

    for index in range(5):
        channel = await multiplexer_server.create_channel(IP_ADDR, lambda _: None)
        reader, writer = await application.next_streams()
        message = f"connection {index}".encode()
        await channel.write(message)
        assert await reader.readexactly(len(message)) == message
        writer.write(message.upper())
        assert await _read_exactly(channel, len(message)) == message.upper()

    assert len(multiplexer_client._channels) == 5
    assert len({sock.fileno() for sock in application.sockets}) == 5


async def test_large_transfer_to_application(
    multiplexer_client: Multiplexer,
    multiplexer_server: Multiplexer,
    application: Application,
) -> None:
    """A large upload arrives complete and unchanged."""
    connector = SocketConnector(application.adopt)
    multiplexer_client._new_connections = connector.handler
    payload = os.urandom(8 * MIB)

    can_write = asyncio.Event()
    can_write.set()

    def pause_resume(pause: bool) -> None:
        if pause:
            can_write.clear()
        else:
            can_write.set()

    channel = await multiplexer_server.create_channel(IP_ADDR, pause_resume)
    reader, _ = await application.next_streams()

    async def send() -> None:
        # Uneven message sizes, up to more than the socket buffer.
        offset = 0
        size = 1
        while offset < len(payload):
            await can_write.wait()
            await channel.write(payload[offset : offset + size])
            offset += size
            size = min(size * 3 + 1, 700_000)

    sender = asyncio.create_task(send())
    async with asyncio.timeout(8):
        received = await reader.readexactly(len(payload))
    await sender

    assert received == payload


async def test_large_transfer_from_application(
    multiplexer_client: Multiplexer,
    multiplexer_server: Multiplexer,
    application: Application,
) -> None:
    """A large download arrives complete and unchanged."""
    connector = SocketConnector(application.adopt)
    multiplexer_client._new_connections = connector.handler
    payload = os.urandom(8 * MIB)

    channel = await multiplexer_server.create_channel(IP_ADDR, lambda _: None)
    sock = await application.next_socket()

    sender = asyncio.create_task(
        asyncio.get_running_loop().sock_sendall(sock, payload),
    )
    received = await _read_exactly(channel, len(payload))
    await sender

    assert received == payload


async def test_large_transfer_both_directions_at_once(
    multiplexer_client: Multiplexer,
    multiplexer_server: Multiplexer,
    application: Application,
) -> None:
    """Both directions can carry a large transfer at the same time."""
    connector = SocketConnector(application.adopt)
    multiplexer_client._new_connections = connector.handler
    upload = os.urandom(4 * MIB)
    download = os.urandom(4 * MIB)
    loop = asyncio.get_running_loop()

    can_write = asyncio.Event()
    can_write.set()

    def pause_resume(pause: bool) -> None:
        if pause:
            can_write.clear()
        else:
            can_write.set()

    channel = await multiplexer_server.create_channel(IP_ADDR, pause_resume)
    sock = await application.next_socket()

    async def send_upload() -> None:
        for offset in range(0, len(upload), 100_000):
            await can_write.wait()
            await channel.write(upload[offset : offset + 100_000])

    async def receive_upload() -> bytes:
        data = bytearray()
        while len(data) < len(upload):
            data += await loop.sock_recv(sock, 262144)
        return bytes(data)

    async with asyncio.timeout(8):
        _, uploaded, _, downloaded = await asyncio.gather(
            send_upload(),
            receive_upload(),
            loop.sock_sendall(sock, download),
            _read_exactly(channel, len(download)),
        )

    assert uploaded == upload
    assert downloaded == download


async def test_backpressure_from_application(
    multiplexer_client: Multiplexer,
    multiplexer_server: Multiplexer,
    application: Application,
    handlers: list[SocketConnectorHandler],
) -> None:
    """A client that does not read stops the application from writing."""
    connector = SocketConnector(application.adopt)
    multiplexer_client._new_connections = connector.handler
    payload = os.urandom(24 * MIB)
    loop = asyncio.get_running_loop()

    channel = await multiplexer_server.create_channel(IP_ADDR, lambda _: None)
    sock = await application.next_socket()
    handler = handlers[0]
    client_channel = handler._channel

    # The remote client does not read: the application has to stall
    sender = asyncio.create_task(loop.sock_sendall(sock, payload))
    await _wait_for(lambda: not handler._transport.is_reading())
    await asyncio.sleep(0.3)

    assert not sender.done()
    assert not handler._transport.is_reading()
    # Nothing piles up: the data waits in the application, not in a queue.
    queued = multiplexer_client._queue.size(client_channel.id)
    assert queued < OUTGOING_QUEUE_MAX_BYTES_CHANNEL / 4
    assert channel._input.qsize() < INCOMING_QUEUE_HIGH_WATERMARK + 2 * MIB
    assert queued == multiplexer_client._queue.size(client_channel.id)

    # The client reads again: everything arrives, in order
    received = await _read_exactly(channel, len(payload))
    await sender
    assert hashlib.sha256(received).digest() == hashlib.sha256(payload).digest()
    assert handler._transport.is_reading()


async def test_backpressure_to_application(
    multiplexer_client: Multiplexer,
    multiplexer_server: Multiplexer,
    application: Application,
    handlers: list[SocketConnectorHandler],
) -> None:
    """An application that does not read stops the remote client."""
    connector = SocketConnector(application.adopt)
    multiplexer_client._new_connections = connector.handler
    payload = os.urandom(24 * MIB)
    chunk_size = 65536
    loop = asyncio.get_running_loop()

    can_write = asyncio.Event()
    can_write.set()
    paused: list[bool] = []

    def pause_resume(pause: bool) -> None:
        paused.append(pause)
        if pause:
            can_write.clear()
        else:
            can_write.set()

    channel = await multiplexer_server.create_channel(IP_ADDR, pause_resume)
    sock = await application.next_socket()
    handler = handlers[0]
    client_channel = handler._channel

    async def send() -> None:
        for offset in range(0, len(payload), chunk_size):
            await can_write.wait()
            await channel.write(payload[offset : offset + chunk_size])

    # The application does not read: the remote side has to be paused
    sender = asyncio.create_task(send())
    await _wait_for(
        lambda: client_channel._input._under_water and paused and paused[-1],
    )
    await asyncio.sleep(0.3)

    assert not sender.done()
    assert paused[-1] is True
    assert channel._remote_input_under_water
    # The pump waits instead of reading the channel into the write buffer
    assert handler._drain_waiter is not None
    transport = handler._transport
    low, high = transport.get_write_buffer_limits()
    assert transport.get_write_buffer_size() <= high + chunk_size
    # What was on its way when the pause reached the sender waits in the
    # channel; it is well below the limit and does not grow.
    waiting = client_channel._input.qsize()
    assert INCOMING_QUEUE_HIGH_WATERMARK <= waiting < len(payload) / 2
    buffered = transport.get_write_buffer_size()
    await asyncio.sleep(0.1)
    assert transport.get_write_buffer_size() == buffered
    assert client_channel._input.qsize() == waiting

    # The application reads again: everything arrives, in order
    received = bytearray()
    async with asyncio.timeout(8):
        while len(received) < len(payload):
            received += await loop.sock_recv(sock, 262144)
    await sender
    assert hashlib.sha256(received).digest() == hashlib.sha256(payload).digest()
    assert paused[-1] is False
    assert handler._drain_waiter is None
    assert low < high


async def test_pause_before_connected_and_while_closing(
    multiplexer_client: Multiplexer,
    multiplexer_server: Multiplexer,
    application: Application,
) -> None:
    """A pause signal is kept until the transport exists and is safe after close."""
    channel = _client_channel(multiplexer_client)
    handler = SocketConnectorHandler(multiplexer_client, channel)

    # Before start: nothing to pause yet, must not fail
    handler._pause_resume_reader_callback(True)
    assert handler._transport is None

    forwarded: list[bytes] = []
    write_no_wait = MultiplexerChannel.write_no_wait

    def record(channel: MultiplexerChannel, data: bytes) -> None:
        forwarded.append(data)
        write_no_wait(channel, data)

    with patch.object(MultiplexerChannel, "write_no_wait", record):
        task = asyncio.create_task(handler.start(application.adopt))
        sock = await application.next_socket()
        assert handler._transport is not None
        assert not handler._transport.is_reading()

        # Paused: what the application writes is not taken out of the socket
        sock.send(b"waiting")
        await asyncio.sleep(0.05)
        assert not forwarded

        handler._pause_resume_reader_callback(False)
        assert handler._transport.is_reading()
        await _wait_for(lambda: forwarded == [b"waiting"])

    # Closing and closed transport: both signals are ignored
    transport = handler._transport
    transport.close()
    handler._pause_resume_reader_callback(True)
    handler._pause_resume_reader_callback(False)
    await task
    handler._pause_resume_reader_callback(True)
    handler._pause_resume_reader_callback(False)
    assert transport.is_closing()


async def test_access_list_blocks(
    multiplexer_client: Multiplexer,
    multiplexer_server: Multiplexer,
    application: Application,
) -> None:
    """A blocked IP address never reaches the application."""
    access_list = AccessList(default_action=AccessListAction.ALLOW)
    access_list.add(IP_ADDR)
    connector = SocketConnector(application.adopt, access_list)
    multiplexer_client._new_connections = connector.handler
    assert connector.access_list is access_list
    fds = _open_fds()

    channel = await multiplexer_server.create_channel(BAD_ADDR, lambda _: None)
    with pytest.raises(MultiplexerTransportClose):
        async with asyncio.timeout(2):
            await channel.read()

    assert application.adopted.empty()
    assert not multiplexer_client._channels
    assert _open_fds() == fds

    # An allowed address still works
    channel = await multiplexer_server.create_channel(IP_ADDR, lambda _: None)
    reader, _ = await application.next_streams()
    await channel.write(b"Hallo")
    assert await reader.readexactly(5) == b"Hallo"


async def test_peer_close_delivers_queued_data(
    multiplexer_client: Multiplexer,
    multiplexer_server: Multiplexer,
    application: Application,
) -> None:
    """Data sent before the peer closes reaches the application, then EOF."""
    connector = SocketConnector(application.adopt)
    multiplexer_client._new_connections = connector.handler
    payload = os.urandom(MIB)

    channel = await multiplexer_server.create_channel(IP_ADDR, lambda _: None)
    for offset in range(0, len(payload), 50_000):
        await channel.write(payload[offset : offset + 50_000])
    multiplexer_server.delete_channel(channel)

    # The application only starts to read now
    await asyncio.sleep(0.1)
    reader, writer = await application.next_streams()
    async with asyncio.timeout(5):
        received = await reader.read()

    assert received == payload
    assert reader.at_eof()
    await _wait_for(lambda: not multiplexer_client._channel_tasks)
    assert not multiplexer_client._channels
    assert multiplexer_client.is_connected

    # The connection is gone for the application as well
    writer.write(b"too late")
    with pytest.raises(OSError):  # noqa: PT011
        for _ in range(5):
            writer.write(b"too late")
            await writer.drain()


async def test_application_close_delivers_written_data(
    multiplexer_client: Multiplexer,
    multiplexer_server: Multiplexer,
    application: Application,
) -> None:
    """Data written before the application closes reaches the peer, then CLOSE."""
    connector = SocketConnector(application.adopt)
    multiplexer_client._new_connections = connector.handler
    payload = os.urandom(3 * MIB)
    loop = asyncio.get_running_loop()

    channel = await multiplexer_server.create_channel(IP_ADDR, lambda _: None)
    sock = await application.next_socket()

    async def send_and_close() -> None:
        await loop.sock_sendall(sock, payload)
        sock.close()

    # The client is slow at first, so the application is held back and its
    # close finds data in every buffer on the way.
    sender = asyncio.create_task(send_and_close())
    await asyncio.sleep(0.1)
    assert not sender.done()

    assert await _read_until_close(channel) == payload
    await sender
    await _wait_for(lambda: not multiplexer_client._channel_tasks)
    assert not multiplexer_client._channels
    assert not multiplexer_server._channels
    assert multiplexer_client.is_connected


async def test_application_refuses_connection(
    multiplexer_client: Multiplexer,
    multiplexer_server: Multiplexer,
) -> None:
    """Closing the socket in adopt refuses the connection."""

    async def adopt(
        sock: socket.socket,
        _: ipaddress.IPv4Address | ipaddress.IPv6Address,
    ) -> None:
        sock.close()

    connector = SocketConnector(adopt)
    multiplexer_client._new_connections = connector.handler
    fds = _open_fds()

    channel = await multiplexer_server.create_channel(IP_ADDR, lambda _: None)
    assert await _read_until_close(channel) == b""
    with pytest.raises(MultiplexerTransportClose):
        await channel.read()

    await _wait_for(lambda: not multiplexer_client._channel_tasks)
    await _settle()
    assert not multiplexer_client._channels
    assert _open_fds() == fds


async def test_application_half_close_is_a_close(
    multiplexer_client: Multiplexer,
    multiplexer_server: Multiplexer,
    application: Application,
) -> None:
    """shutdown(SHUT_WR) by the application ends the connection after its data."""
    connector = SocketConnector(application.adopt)
    multiplexer_client._new_connections = connector.handler
    loop = asyncio.get_running_loop()

    channel = await multiplexer_server.create_channel(IP_ADDR, lambda _: None)
    sock = await application.next_socket()

    await loop.sock_sendall(sock, b"last words")
    sock.shutdown(socket.SHUT_WR)

    assert await _read_until_close(channel) == b"last words"
    await _wait_for(lambda: not multiplexer_client._channel_tasks)
    assert not multiplexer_client._channels
    # Our end is closed: the application sees EOF
    async with asyncio.timeout(2):
        assert await loop.sock_recv(sock, 10) == b""


async def test_application_closes_without_reading(
    multiplexer_client: Multiplexer,
    multiplexer_server: Multiplexer,
    application: Application,
    handlers: list[SocketConnectorHandler],
) -> None:
    """An answer written before closing survives a failing write to the socket.

    A server that rejects an upload answers and closes without reading the
    rest. Our next write to the socket then fails, which stops the transport
    while the answer may still be unread in our end of the socket.
    """
    connector = SocketConnector(application.adopt)
    multiplexer_client._new_connections = connector.handler
    answer = os.urandom(100_000)

    channel = await multiplexer_server.create_channel(IP_ADDR, lambda _: None)
    sock = await application.next_socket()
    handler = handlers[0]

    # The channel asked us to stop reading the socket (client is slow) ...
    handler._channel._pause_resume_reader_callback(True)
    assert not handler._transport.is_reading()
    # ... the application answers and closes without reading ...
    assert sock.send(answer) == len(answer)
    sock.close()
    # ... and only then the rest of the upload arrives.
    await channel.write(b"rest of the upload")

    assert await _read_until_close(channel) == answer
    await _wait_for(lambda: not multiplexer_client._channel_tasks)
    assert not multiplexer_client._channels


async def test_multiplexer_shutdown(
    multiplexer_client: Multiplexer,
    multiplexer_server: Multiplexer,
    application: Application,
) -> None:
    """Shutting down the multiplexer ends every connection."""
    connector = SocketConnector(application.adopt)
    multiplexer_client._new_connections = connector.handler

    readers = []
    for _ in range(3):
        channel = await multiplexer_server.create_channel(IP_ADDR, lambda _: None)
        reader, _ = await application.next_streams()
        await channel.write(b"Hallo")
        assert await reader.readexactly(5) == b"Hallo"
        readers.append(reader)
    assert len(multiplexer_client._channel_tasks) == 3

    multiplexer_client.shutdown()

    for reader in readers:
        async with asyncio.timeout(2):
            assert await reader.read() == b""
    await _wait_for(lambda: not multiplexer_client._channel_tasks)
    assert not multiplexer_client._channels


async def test_peer_connection_lost(
    multiplexer_client: Multiplexer,
    multiplexer_server: Multiplexer,
    application: Application,
) -> None:
    """Losing the multiplexer connection ends every connection."""
    connector = SocketConnector(application.adopt)
    multiplexer_client._new_connections = connector.handler

    channel = await multiplexer_server.create_channel(IP_ADDR, lambda _: None)
    reader, _ = await application.next_streams()
    await channel.write(b"Hallo")
    assert await reader.readexactly(5) == b"Hallo"

    multiplexer_server.shutdown()

    async with asyncio.timeout(2):
        assert await reader.read() == b""
    await _wait_for(lambda: not multiplexer_client._channel_tasks)
    assert not multiplexer_client.is_connected


async def test_cancel_while_serving(
    multiplexer_client: Multiplexer,
    multiplexer_server: Multiplexer,
    application: Application,
) -> None:
    """Cancelling the channel task closes the socket and the channel."""
    connector = SocketConnector(application.adopt)
    multiplexer_client._new_connections = connector.handler

    channel = await multiplexer_server.create_channel(IP_ADDR, lambda _: None)
    reader, _ = await application.next_streams()
    await channel.write(b"Hallo")
    assert await reader.readexactly(5) == b"Hallo"

    (task,) = multiplexer_client._channel_tasks
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    async with asyncio.timeout(2):
        assert await reader.read() == b""
    assert await _read_until_close(channel) == b""
    assert not multiplexer_client._channels
    assert multiplexer_client.is_connected


@pytest.mark.parametrize("adopt_blocks", [True, False])
@pytest.mark.parametrize("steps", range(1, 9))
async def test_cancel_at_any_await(
    multiplexer_client: Multiplexer,
    multiplexer_server: Multiplexer,
    adopt_blocks: bool,
    steps: int,
) -> None:
    """Cancellation at any point leaves no socket, task or channel behind.

    The first step is inside connect_accepted_socket, the following ones in
    adopt (when it blocks) or in the wait for the end of the connection.
    """
    adopted: list[socket.socket] = []
    adopt_returned = False

    async def adopt(
        sock: socket.socket,
        _: ipaddress.IPv4Address | ipaddress.IPv6Address,
    ) -> None:
        nonlocal adopt_returned
        adopted.append(sock)
        if adopt_blocks:
            await asyncio.Event().wait()
        adopt_returned = True

    connector = SocketConnector(adopt)
    fds = _open_fds()
    channel = _client_channel(multiplexer_client)

    task = asyncio.create_task(connector.handler(multiplexer_client, channel))
    for _ in range(steps):
        await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert channel.id not in multiplexer_client._channels
    for sock in adopted:
        if adopt_returned:
            # The application owns it: our end is gone, it reads EOF.
            async with asyncio.timeout(2):
                assert await asyncio.get_running_loop().sock_recv(sock, 1) == b""
            sock.close()
        else:
            assert sock.fileno() == -1
    if steps == 1:
        assert not adopted
    elif steps >= 4:
        assert adopted
        assert adopt_returned is not adopt_blocks

    await _settle()
    assert _open_fds() == fds
    assert not [
        task for task in asyncio.all_tasks() if "SocketConnector" in task.get_name()
    ]


async def test_cancel_during_connect_before_connection_made(
    multiplexer_client: Multiplexer,
    multiplexer_server: Multiplexer,
    application: Application,
    handlers: list[SocketConnectorHandler],
) -> None:
    """Cancellation that lands before the transport reported itself is clean."""
    connector = SocketConnector(application.adopt)
    fds = _open_fds()
    channel = _client_channel(multiplexer_client)
    loop = asyncio.get_running_loop()

    async def run() -> None:
        # Queued before the event loop queues connection_made(): the task is
        # cancelled while it waits in connect_accepted_socket and the
        # protocol hears about its transport only afterwards.
        loop.call_soon(task.cancel)
        await connector.handler(multiplexer_client, channel)

    task = asyncio.create_task(run())
    with pytest.raises(asyncio.CancelledError):
        await task

    assert application.adopted.empty()
    assert channel.id not in multiplexer_client._channels
    await _settle()
    assert handlers[0]._transport is None or handlers[0]._transport.is_closing()
    assert _open_fds() == fds


@pytest.mark.parametrize("error", [errno.EMFILE, errno.ENFILE])
async def test_socketpair_fails(
    multiplexer_client: Multiplexer,
    multiplexer_server: Multiplexer,
    application: Application,
    caplog: pytest.LogCaptureFixture,
    error: int,
) -> None:
    """Running out of file descriptors drops the channel, nothing else."""
    connector = SocketConnector(application.adopt)
    multiplexer_client._new_connections = connector.handler

    with patch(
        "snitun.client.connector.socket.socketpair",
        side_effect=OSError(error, os.strerror(error)),
    ):
        channel = await multiplexer_server.create_channel(IP_ADDR, lambda _: None)
        assert await _read_until_close(channel) == b""

    await _wait_for(lambda: not multiplexer_client._channel_tasks)
    assert application.adopted.empty()
    assert not multiplexer_client._channels
    assert "Can't create socket pair for 8.8.8.8" in caplog.text
    assert multiplexer_client.is_connected

    # The next connection works again
    channel = await multiplexer_server.create_channel(IP_ADDR, lambda _: None)
    reader, _ = await application.next_streams()
    await channel.write(b"Hallo")
    assert await reader.readexactly(5) == b"Hallo"


async def test_connect_accepted_socket_fails(
    multiplexer_client: Multiplexer,
    multiplexer_server: Multiplexer,
    application: Application,
) -> None:
    """A failing transport setup closes both sockets and drops the channel."""
    connector = SocketConnector(application.adopt)
    multiplexer_client._new_connections = connector.handler
    fds = _open_fds()

    with patch.object(
        asyncio.get_running_loop(),
        "connect_accepted_socket",
        side_effect=OSError("boom"),
    ):
        channel = await multiplexer_server.create_channel(IP_ADDR, lambda _: None)
        assert await _read_until_close(channel) == b""

    await _wait_for(lambda: not multiplexer_client._channel_tasks)
    assert application.adopted.empty()
    assert not multiplexer_client._channels
    assert _open_fds() == fds


@pytest.mark.parametrize("before_raise", ["nothing", "close", "detach"])
async def test_adopt_raises(
    multiplexer_client: Multiplexer,
    multiplexer_server: Multiplexer,
    application: Application,
    caplog: pytest.LogCaptureFixture,
    before_raise: str,
) -> None:
    """A raising adopt costs only its own connection."""
    detached: list[int] = []
    fail = True

    async def adopt(
        sock: socket.socket,
        ip_address: ipaddress.IPv4Address | ipaddress.IPv6Address,
    ) -> None:
        if not fail:
            await application.adopt(sock, ip_address)
            return
        if before_raise == "close":
            sock.close()
        elif before_raise == "detach":
            detached.append(sock.detach())
        raise ValueError("application is broken")

    connector = SocketConnector(adopt)
    multiplexer_client._new_connections = connector.handler
    fds = _open_fds()

    channel = await multiplexer_server.create_channel(IP_ADDR, lambda _: None)
    assert await _read_until_close(channel) == b""

    await _wait_for(lambda: not multiplexer_client._channel_tasks)
    await _settle()
    for fd in detached:
        # A detached descriptor is the application's to close
        os.close(fd)
    assert not multiplexer_client._channels
    assert _open_fds() == fds
    assert "Application failed to adopt the connection from 8.8.8.8" in caplog.text
    assert "application is broken" in caplog.text
    assert multiplexer_client.is_connected

    # The multiplexer and the connector still serve new connections
    fail = False
    channel = await multiplexer_server.create_channel(IP_ADDR, lambda _: None)
    reader, _ = await application.next_streams()
    await channel.write(b"Hallo")
    assert await reader.readexactly(5) == b"Hallo"


async def test_output_queue_full_closes_connection(
    multiplexer_client: Multiplexer,
    multiplexer_server: Multiplexer,
    application: Application,
    handlers: list[SocketConnectorHandler],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Data that cannot be queued ends the connection instead of being skipped."""
    connector = SocketConnector(application.adopt)
    multiplexer_client._new_connections = connector.handler

    channel = await multiplexer_server.create_channel(IP_ADDR, lambda _: None)
    sock = await application.next_socket()

    with patch.object(
        MultiplexerChannel,
        "write_no_wait",
        side_effect=MultiplexerTransportError,
    ):
        sock.send(b"does not fit")
        await _wait_for(lambda: handlers[0]._transport.is_closing())

    assert await _read_until_close(channel) == b""
    assert "Can't forward data to peer for 8.8.8.8" in caplog.text
    await _wait_for(lambda: not multiplexer_client._channel_tasks)
    assert not multiplexer_client._channels


async def test_application_writes_after_peer_close(
    multiplexer_client: Multiplexer,
    multiplexer_server: Multiplexer,
    application: Application,
) -> None:
    """Writes that race with a close from the peer are dropped silently."""
    connector = SocketConnector(application.adopt)
    multiplexer_client._new_connections = connector.handler

    channel = await multiplexer_server.create_channel(IP_ADDR, lambda _: None)
    sock = await application.next_socket()
    (client_channel,) = multiplexer_client._channels.values()

    # Closed on our side, but the pump did not notice yet
    sock.send(b"crossing the close")
    client_channel.close()
    multiplexer_client._channels.clear()
    multiplexer_client._queue.delete_channel(client_channel.id)

    # The application sees the end of the connection. Its data was still
    # unread in our end, so the kernel reports a reset instead of EOF.
    async with asyncio.timeout(2):
        with pytest.raises(ConnectionResetError):
            await asyncio.get_running_loop().sock_recv(sock, 10)
    await _wait_for(lambda: not multiplexer_client._channel_tasks)
    assert multiplexer_client.is_connected
    multiplexer_server.delete_channel(channel)


async def test_unexpected_error_in_channel_reader(
    multiplexer_client: Multiplexer,
    multiplexer_server: Multiplexer,
    application: Application,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """An unexpected error while reading the channel closes the connection."""
    connector = SocketConnector(application.adopt)
    multiplexer_client._new_connections = connector.handler

    with patch.object(MultiplexerChannel, "read", side_effect=RuntimeError("bug")):
        channel = await multiplexer_server.create_channel(IP_ADDR, lambda _: None)
        sock = await application.next_socket()
        async with asyncio.timeout(2):
            assert await asyncio.get_running_loop().sock_recv(sock, 10) == b""
        await _wait_for(lambda: not multiplexer_client._channel_tasks)

    assert "Unexpected error while forwarding to the socket" in caplog.text
    assert not multiplexer_client._channels
    assert multiplexer_client.is_connected
    multiplexer_server.delete_channel(channel)


async def test_transport_arrives_after_cancellation(
    multiplexer_client: Multiplexer,
    multiplexer_server: Multiplexer,
) -> None:
    """A transport that reports itself after start() ended is aborted."""
    channel = _client_channel(multiplexer_client)
    handler = SocketConnectorHandler(multiplexer_client, channel)
    handler._finished = True
    transport = Mock(spec=asyncio.Transport)

    handler.connection_made(transport)

    transport.abort.assert_called_once_with()
    transport.pause_reading.assert_not_called()
    multiplexer_client.delete_channel(channel)


async def test_data_for_closed_channel_is_dropped(
    multiplexer_client: Multiplexer,
    multiplexer_server: Multiplexer,
) -> None:
    """Data from the application for a channel the peer closed is dropped."""
    channel = _client_channel(multiplexer_client)
    handler = SocketConnectorHandler(multiplexer_client, channel)
    transport = Mock(spec=asyncio.Transport)
    handler.connection_made(transport)
    multiplexer_client.delete_channel(channel)
    channel.close()

    handler.data_received(b"too late")

    # Not an error: the channel reader ends the connection after the flush
    transport.abort.assert_not_called()
    transport.close.assert_not_called()


async def test_salvage_unread(
    multiplexer_client: Multiplexer,
    multiplexer_server: Multiplexer,
) -> None:
    """Salvaging forwards what is in the socket and never raises."""
    channel = _client_channel(multiplexer_client)
    handler = SocketConnectorHandler(multiplexer_client, channel)
    forwarded: list[bytes] = []
    write_no_wait = MultiplexerChannel.write_no_wait

    def record(channel: MultiplexerChannel, data: bytes) -> None:
        forwarded.append(data)
        write_no_wait(channel, data)

    ours, theirs = socket.socketpair()
    with ours, theirs, patch.object(MultiplexerChannel, "write_no_wait", record):
        ours.setblocking(False)

        # No socket: nothing to do
        handler._salvage_unread()
        assert not forwarded

        # Data but no end-of-file: stops when the socket is empty
        handler._sock = ours
        theirs.send(b"answer")
        handler._salvage_unread()
        assert forwarded == [b"answer"]

        # Data and end-of-file
        theirs.send(b"more")
        theirs.close()
        handler._salvage_unread()
        assert forwarded == [b"answer", b"more"]

        # A socket that was closed under us
        ours.close()
        handler._salvage_unread()
        assert forwarded == [b"answer", b"more"]

    # Nowhere to send it: the channel is closed
    ours, theirs = socket.socketpair()
    with ours, theirs:
        ours.setblocking(False)
        handler._sock = ours
        theirs.send(b"lost")
        multiplexer_client.delete_channel(channel)
        channel.close()
        handler._salvage_unread()


@pytest.mark.skipif(
    not sys.platform.startswith("linux"),
    reason="counts descriptors in /proc",
)
async def test_no_fd_leak(
    multiplexer_client: Multiplexer,
    multiplexer_server: Multiplexer,
) -> None:
    """Connections that end in different ways give all descriptors back."""
    loop = asyncio.get_running_loop()
    adopted: asyncio.Queue[socket.socket] = asyncio.Queue()
    mode = "serve"

    async def adopt(
        sock: socket.socket,
        _: ipaddress.IPv4Address | ipaddress.IPv6Address,
    ) -> None:
        if mode == "raise":
            raise ValueError("no")
        if mode == "refuse":
            sock.close()
            return
        adopted.put_nowait(sock)

    connector = SocketConnector(adopt)
    multiplexer_client._new_connections = connector.handler

    async def one_connection(ending: str) -> None:
        nonlocal mode
        mode = ending if ending in ("raise", "refuse") else "serve"
        channel = await multiplexer_server.create_channel(IP_ADDR, lambda _: None)
        if mode != "serve":
            assert await _read_until_close(channel) == b""
            return
        async with asyncio.timeout(2):
            sock = await adopted.get()
        await channel.write(b"ping")
        assert await loop.sock_recv(sock, 4) == b"ping"
        await loop.sock_sendall(sock, b"pong")
        assert await _read_exactly(channel, 4) == b"pong"
        if ending == "peer":
            multiplexer_server.delete_channel(channel)
            async with asyncio.timeout(2):
                assert await loop.sock_recv(sock, 1) == b""
        elif ending == "cancel":
            for task in list(multiplexer_client._channel_tasks):
                task.cancel()
            assert await _read_until_close(channel) == b""
        sock.close()
        if ending == "application":
            assert await _read_until_close(channel) == b""

    # Warm up so that lazily created descriptors are not counted
    await one_connection("peer")
    await _wait_for(lambda: not multiplexer_client._channel_tasks)
    await _settle()
    fds = _open_fds()

    for _ in range(10):
        for ending in ("peer", "application", "cancel", "raise", "refuse"):
            await one_connection(ending)

    await _wait_for(lambda: not multiplexer_client._channel_tasks)
    await _settle()
    assert _open_fds() == fds
    assert not multiplexer_client._channels
    assert not multiplexer_server._channels
    assert multiplexer_client.is_connected


async def test_tls_server_adopts_socket(
    multiplexer_client: Multiplexer,
    multiplexer_server: Multiplexer,
    client_ssl_context: ssl.SSLContext,
    server_ssl_context: ssl.SSLContext,
) -> None:
    """End to end: a TLS server built on plain asyncio serves the adopted socket.

    The server terminates TLS itself on the socket it adopts; the remote
    client speaks TLS through the channel, as a browser does through SniTun.
    """
    loop = asyncio.get_running_loop()
    seen_ips: list[ipaddress.IPv4Address | ipaddress.IPv6Address] = []
    served: list[asyncio.Task[None]] = []

    async def serve(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        """Answer every line with its upper case version."""
        try:
            while line := await reader.readline():
                writer.write(line.upper())
                await writer.drain()
        finally:
            writer.close()
            with suppress(OSError):
                await writer.wait_closed()

    def protocol_factory() -> asyncio.StreamReaderProtocol:
        def connected(
            reader: asyncio.StreamReader,
            writer: asyncio.StreamWriter,
        ) -> None:
            served.append(loop.create_task(serve(reader, writer)))

        return asyncio.StreamReaderProtocol(
            asyncio.StreamReader(limit=4 * MIB),
            connected,
        )

    async def adopt(
        sock: socket.socket,
        ip_address: ipaddress.IPv4Address | ipaddress.IPv6Address,
    ) -> None:
        seen_ips.append(ip_address)
        # Returns once the handshake is done, the pump runs meanwhile.
        await loop.connect_accepted_socket(
            protocol_factory,
            sock,
            ssl=server_ssl_context,
        )

    connector = SocketConnector(adopt)
    multiplexer_client._new_connections = connector.handler

    # The remote client: TLS on top of the server side channel
    channel = await multiplexer_server.create_channel(IP_ADDR, lambda _: None)
    channel_transport = ChannelTransport(channel, multiplexer_server)
    channel_transport.start_reader()
    reader = asyncio.StreamReader()
    protocol = asyncio.StreamReaderProtocol(reader)
    tls_transport = await loop.start_tls(
        channel_transport,
        protocol,
        client_ssl_context,
        server_side=False,
        server_hostname="localhost",
    )
    assert tls_transport is not None
    protocol.connection_made(tls_transport)
    writer = asyncio.StreamWriter(tls_transport, protocol, reader, loop)

    assert tls_transport.get_extra_info("ssl_object").version() is not None
    assert seen_ips == [IP_ADDR]

    writer.write(b"hello through the tunnel\n")
    async with asyncio.timeout(5):
        assert await reader.readline() == b"HELLO THROUGH THE TUNNEL\n"

    # More than fits into any single buffer on the way
    line = b"abcdefghijklmnopqrstuvwxyz" * 40_000 + b"\n"
    writer.write(line)
    async with asyncio.timeout(8):
        assert await reader.readexactly(len(line)) == line.upper()

    # The client ends the TLS session: the server sees EOF and closes its
    # socket, which closes the channel.
    writer.close()
    async with asyncio.timeout(5):
        await asyncio.gather(*served)
    await _wait_for(lambda: channel.closing)
    await _wait_for(lambda: not multiplexer_client._channel_tasks)
    assert not multiplexer_client._channels
    assert not multiplexer_server._channels
    await channel_transport.stop_reader()


async def test_client_peer_accepts_socket_connector(
    peer_listener: PeerListener,
    peer_manager: PeerManager,
    application: Application,
) -> None:
    """ClientPeer runs a SocketConnector without a dedicated wrapper."""
    client = ClientPeer("127.0.0.1", "8893")
    connector = SocketConnector(application.adopt)

    aes_key = os.urandom(32)
    aes_iv = os.urandom(16)
    valid = datetime.now(tz=UTC) + timedelta(days=1)
    fernet_token = create_peer_config(valid.timestamp(), "localhost", aes_key, aes_iv)

    await client.start(
        connector,
        fernet_token,
        aes_key,
        aes_iv,
        protocol_version=snitun.PROTOCOL_VERSION,
    )
    try:
        await _wait_for(lambda: peer_manager.peer_available("localhost"))
        peer = peer_manager.get_peer("localhost")
        assert peer is not None
        assert peer.multiplexer is not None

        channel = await peer.multiplexer.create_channel(IP_ADDR, lambda _: None)
        async with asyncio.timeout(2):
            sock, ip_address = await application.adopted.get()
        assert ip_address == IP_ADDR
        reader, writer = await asyncio.open_connection(sock=sock)
        application.writers.append(writer)
        await channel.write(b"Hallo")
        assert await reader.readexactly(5) == b"Hallo"
        writer.write(b"Hiro")
        assert await _read_exactly(channel, 4) == b"Hiro"
    finally:
        await client.stop()

    async with asyncio.timeout(2):
        assert await reader.read() == b""
    await _wait_for(lambda: not peer_manager.peer_available("localhost"))
