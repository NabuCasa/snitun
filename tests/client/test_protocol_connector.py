"""Test protocol client connector (channel <-> asyncio.Protocol of the application)."""

import asyncio
from contextlib import suppress
import hashlib
import ipaddress
import os

import pytest

from snitun.client.access_list import AccessList, AccessListAction
from snitun.client.connector import ProtocolConnector
from snitun.exceptions import MultiplexerTransportClose
from snitun.multiplexer.channel import MultiplexerChannel
from snitun.multiplexer.const import (
    OUTGOING_QUEUE_HIGH_WATERMARK,
    OUTGOING_QUEUE_LOW_WATERMARK,
    OUTGOING_QUEUE_MAX_BYTES_CHANNEL,
)
from snitun.multiplexer.core import Multiplexer

IP_ADDR = ipaddress.ip_address("8.8.8.8")
MIB = 1024 * 1024


class App(asyncio.Protocol):
    """The application's end of one connection."""

    def __init__(self) -> None:
        """Initialize."""
        self.transport: asyncio.Transport | None = None
        self.data = bytearray()
        self.events: list[str] = []
        self.lost = 0
        self.exc: Exception | None = None
        self.paused = 0
        self.resumed = asyncio.Event()
        self.resumed.set()
        self.changed = asyncio.Event()

    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        """Take the transport."""
        assert isinstance(transport, asyncio.Transport)
        self.events.append("made")
        self.transport = transport
        self.changed.set()

    def data_received(self, data: bytes) -> None:
        """Collect input."""
        assert type(data) is bytes
        self.events.append("data")
        self.data += data
        self.changed.set()

    def eof_received(self) -> bool:
        """Never called."""
        self.events.append("eof")
        return True

    def pause_writing(self) -> None:
        """Stop writing."""
        self.events.append("pause")
        self.paused += 1
        self.resumed.clear()
        self.changed.set()

    def resume_writing(self) -> None:
        """Write again."""
        self.events.append("resume")
        self.resumed.set()

    def connection_lost(self, exc: Exception | None) -> None:
        """Count the end of the connection."""
        self.events.append("lost")
        self.exc = exc
        self.lost += 1
        self.changed.set()

    async def until(self, done) -> None:  # noqa: ANN001
        """Wait until done() holds."""
        async with asyncio.timeout(8):
            while not done():
                self.changed.clear()
                if done():
                    return
                await self.changed.wait()


class Apps:
    """Hands out protocols as a server would."""

    def __init__(self) -> None:
        """Initialize."""
        self.apps: list[App] = []
        self.addresses: list[object] = []
        self.fail = False
        self.factory: type[App] = App
        self.gate: asyncio.Event | None = None
        self.called = asyncio.Event()
        self.handed = 0

    async def connect(self, ip_address: object) -> asyncio.Protocol:
        """Return the protocol of a new connection."""
        self.addresses.append(ip_address)
        self.called.set()
        if self.gate is not None:
            await self.gate.wait()
        if self.fail:
            raise RuntimeError("no room")
        app = self.factory()
        self.apps.append(app)
        return app

    async def next(self) -> App:
        """Wait for the next connected application protocol."""
        async with asyncio.timeout(5):
            while (
                len(self.apps) <= self.handed
                or self.apps[self.handed].transport is None
            ):
                await asyncio.sleep(0)
        self.handed += 1
        return self.apps[self.handed - 1]


async def _read_exactly(channel: MultiplexerChannel, size: int) -> bytes:
    data = bytearray()
    async with asyncio.timeout(8):
        while len(data) < size:
            data += await channel.read()
    return bytes(data)


async def _closed(channel: MultiplexerChannel) -> bytes:
    """Read until the channel is closed; return what came before."""
    data = bytearray()
    async with asyncio.timeout(5):
        try:
            while True:
                data += await channel.read()
        except MultiplexerTransportClose:
            return bytes(data)


def _use(multiplexer: Multiplexer, connector: ProtocolConnector) -> None:
    multiplexer._new_connections = connector.handler  # noqa: SLF001


def _channels(multiplexer: Multiplexer) -> list[MultiplexerChannel]:
    return list(multiplexer._channels.values())  # noqa: SLF001


def _tasks(multiplexer: Multiplexer) -> list[asyncio.Task[None]]:
    return list(multiplexer._channel_tasks)  # noqa: SLF001


async def _nothing_left(multiplexer: Multiplexer) -> None:
    """No channel and no task serving one is left."""
    async with asyncio.timeout(5):
        while _tasks(multiplexer) or _channels(multiplexer):
            await asyncio.sleep(0)


@pytest.fixture
def apps(multiplexer_client: Multiplexer) -> Apps:
    """Connect a ProtocolConnector to the client multiplexer."""
    apps = Apps()
    _use(multiplexer_client, ProtocolConnector(apps.connect))
    return apps


async def test_echo(multiplexer_server: Multiplexer, apps: Apps) -> None:
    """Data flows unchanged in both directions; the client address is passed."""
    channel = await multiplexer_server.create_channel(IP_ADDR, lambda _: None)
    app = await apps.next()
    assert apps.addresses == [IP_ADDR]
    assert app.transport is not None
    assert app.transport.get_extra_info("peername") == ("8.8.8.8", 0)
    assert app.transport.get_extra_info("socket") is None
    assert app.transport.get_protocol() is app
    assert app.transport.is_reading()
    assert not app.transport.is_closing()

    for message in (b"Hallo", b"\x16\x03\x01\x00", b"x" * 70000):
        del app.data[:]
        await channel.write(message)
        await app.until(lambda m=message: len(app.data) >= len(m))
        assert bytes(app.data) == message
        app.transport.write(message[::-1])
        assert await _read_exactly(channel, len(message)) == message[::-1]
    assert app.events[0] == "made"
    assert set(app.events[1:]) == {"data"}


async def test_peername_ipv6(multiplexer_server: Multiplexer, apps: Apps) -> None:
    """An IPv6 client address is passed the same way."""
    address = ipaddress.ip_address("2001:db8::1")
    await multiplexer_server.create_channel(address, lambda _: None)
    app = await apps.next()
    assert apps.addresses == [address]
    assert app.transport is not None
    assert app.transport.get_extra_info("peername") == ("2001:db8::1", 0)


async def test_write_forms(multiplexer_server: Multiplexer, apps: Apps) -> None:
    """Empty writes are ignored, bytes-like objects are copied, writelines works."""
    channel = await multiplexer_server.create_channel(IP_ADDR, lambda _: None)
    app = await apps.next()
    assert app.transport is not None
    buffer = bytearray(b"abc")
    app.transport.write(b"")
    app.transport.write(buffer)
    buffer[:] = b"XYZ"
    app.transport.write(memoryview(b"def"))
    app.transport.write(bytearray())
    app.transport.writelines([b"gh", b"i"])
    assert await _read_exactly(channel, 9) == b"abcdefghi"
    assert not app.transport.can_write_eof()
    with pytest.raises(NotImplementedError):
        app.transport.write_eof()
    with pytest.raises(TypeError):
        app.transport.write("text")  # type: ignore[arg-type]
    assert app.lost == 0


async def test_peer_closes(
    multiplexer_client: Multiplexer,
    multiplexer_server: Multiplexer,
    apps: Apps,
) -> None:
    """connection_lost() is called once when the remote client goes away."""
    channel = await multiplexer_server.create_channel(IP_ADDR, lambda _: None)
    app = await apps.next()
    await channel.write(b"last")
    multiplexer_server.delete_channel(channel)
    await app.until(lambda: app.lost)
    assert bytes(app.data) == b"last"
    assert app.events == ["made", "data", "lost"]  # no eof_received()
    assert app.exc is None
    assert app.transport is not None
    assert app.transport.is_closing()
    assert not app.transport.is_reading()
    app.transport.write(b"ignored")
    app.transport.pause_reading()
    app.transport.resume_reading()
    app.transport.close()
    app.transport.abort()
    await asyncio.sleep(0.05)
    assert app.lost == 1
    await _nothing_left(multiplexer_client)


async def test_application_closes(
    multiplexer_client: Multiplexer,
    multiplexer_server: Multiplexer,
    apps: Apps,
) -> None:
    """What was written before close() arrives, then the channel closes."""
    channel = await multiplexer_server.create_channel(IP_ADDR, lambda _: None)
    app = await apps.next()
    assert app.transport is not None
    app.transport.write(b"bye" * 1000)
    app.transport.close()
    assert app.lost == 0  # not from within close()
    assert app.transport.is_closing()
    app.transport.close()
    app.transport.write(b"too late")
    assert await _closed(channel) == b"bye" * 1000
    await app.until(lambda: app.lost)
    assert app.events == ["made", "lost"]
    assert app.exc is None
    await _nothing_left(multiplexer_client)


async def test_application_aborts(
    multiplexer_client: Multiplexer,
    multiplexer_server: Multiplexer,
    apps: Apps,
) -> None:
    """abort() ends the connection like close()."""
    channel = await multiplexer_server.create_channel(IP_ADDR, lambda _: None)
    app = await apps.next()
    assert app.transport is not None
    app.transport.write(b"bye")
    app.transport.abort()
    assert await _closed(channel) == b"bye"
    await app.until(lambda: app.lost)
    assert app.events == ["made", "lost"]
    await _nothing_left(multiplexer_client)


async def test_no_data_after_close(
    multiplexer_server: Multiplexer,
    apps: Apps,
) -> None:
    """Data that arrives after close() is not passed to the protocol."""

    class ClosesOnData(App):
        def data_received(self, data: bytes) -> None:
            super().data_received(data)
            assert self.transport is not None
            self.transport.close()

    apps.factory = ClosesOnData
    channel = await multiplexer_server.create_channel(IP_ADDR, lambda _: None)
    app = await apps.next()
    await channel.write(b"one")
    await channel.write(b"two")
    await channel.write(b"three")
    await _closed(channel)
    await app.until(lambda: app.lost)
    assert app.events == ["made", "data", "lost"]
    assert bytes(app.data) == b"one"


async def test_application_closes_in_connection_made(
    multiplexer_client: Multiplexer,
    multiplexer_server: Multiplexer,
    apps: Apps,
) -> None:
    """A protocol can refuse the connection in connection_made()."""

    class Refuses(App):
        def connection_made(self, transport: asyncio.BaseTransport) -> None:
            super().connection_made(transport)
            assert self.transport is not None
            self.transport.write(b"go away")
            self.transport.close()

    apps.factory = Refuses
    channel = await multiplexer_server.create_channel(IP_ADDR, lambda _: None)
    await channel.write(b"hello")
    assert await _closed(channel) == b"go away"
    app = await apps.next()
    await app.until(lambda: app.lost)
    assert app.events == ["made", "lost"]
    assert app.exc is None
    await _nothing_left(multiplexer_client)


async def test_application_closes_while_paused(
    multiplexer_server: Multiplexer,
    apps: Apps,
) -> None:
    """close() ends a connection whose reading is paused."""
    channel = await multiplexer_server.create_channel(IP_ADDR, lambda _: None)
    app = await apps.next()
    assert app.transport is not None
    app.transport.pause_reading()
    assert not app.transport.is_reading()
    await channel.write(b"held back")
    await asyncio.sleep(0.05)
    app.transport.close()
    await _closed(channel)
    await app.until(lambda: app.lost)
    assert app.events == ["made", "lost"]


async def test_connect_fails(
    multiplexer_client: Multiplexer,
    multiplexer_server: Multiplexer,
    apps: Apps,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A failing connect() drops the channel."""
    apps.fail = True
    channel = await multiplexer_server.create_channel(IP_ADDR, lambda _: None)
    await _closed(channel)
    assert "Application did not take the connection" in caplog.text
    assert not apps.apps
    await _nothing_left(multiplexer_client)
    assert multiplexer_client.is_connected

    # The next connection is served.
    apps.fail = False
    channel = await multiplexer_server.create_channel(IP_ADDR, lambda _: None)
    app = await apps.next()
    await channel.write(b"hi")
    await app.until(lambda: bytes(app.data) == b"hi")


async def test_connect_cancelled(
    multiplexer_client: Multiplexer,
    multiplexer_server: Multiplexer,
    apps: Apps,
) -> None:
    """Cancelling the channel's task during connect() drops the channel."""
    apps.gate = asyncio.Event()
    channel = await multiplexer_server.create_channel(IP_ADDR, lambda _: None)
    await asyncio.wait_for(apps.called.wait(), 5)
    (task,) = _tasks(multiplexer_client)
    task.cancel()
    await _closed(channel)
    assert task.cancelled()
    assert not apps.apps
    await _nothing_left(multiplexer_client)


async def test_data_and_close_during_connect(
    multiplexer_client: Multiplexer,
    multiplexer_server: Multiplexer,
    apps: Apps,
) -> None:
    """What the client sent while connect() was awaited is delivered, then the loss."""
    apps.gate = asyncio.Event()
    channel = await multiplexer_server.create_channel(IP_ADDR, lambda _: None)
    await asyncio.wait_for(apps.called.wait(), 5)
    await channel.write(b"early")
    multiplexer_server.delete_channel(channel)
    await asyncio.sleep(0.05)
    assert not apps.apps
    apps.gate.set()
    app = await apps.next()
    await app.until(lambda: app.lost)
    assert app.events == ["made", "data", "lost"]
    assert bytes(app.data) == b"early"
    await _nothing_left(multiplexer_client)


async def test_serving_cancelled(
    multiplexer_client: Multiplexer,
    multiplexer_server: Multiplexer,
    apps: Apps,
) -> None:
    """Cancelling the channel's task tells the protocol and closes the channel."""
    channel = await multiplexer_server.create_channel(IP_ADDR, lambda _: None)
    app = await apps.next()
    assert app.transport is not None
    (task,) = _tasks(multiplexer_client)
    task.cancel()
    await _closed(channel)
    assert task.cancelled()
    assert app.events == ["made", "lost"]
    assert app.exc is None
    assert app.transport.is_closing()
    await _nothing_left(multiplexer_client)


async def test_serving_cancelled_while_paused(
    multiplexer_client: Multiplexer,
    multiplexer_server: Multiplexer,
    apps: Apps,
) -> None:
    """Cancellation also ends a connection that holds back data."""
    channel = await multiplexer_server.create_channel(IP_ADDR, lambda _: None)
    app = await apps.next()
    assert app.transport is not None
    app.transport.pause_reading()
    await channel.write(b"held back")
    await asyncio.sleep(0.05)
    (task,) = _tasks(multiplexer_client)
    task.cancel()
    await _closed(channel)
    assert app.events == ["made", "lost"]
    app.transport.resume_reading()
    await _nothing_left(multiplexer_client)


async def test_connection_made_fails(
    multiplexer_client: Multiplexer,
    multiplexer_server: Multiplexer,
    apps: Apps,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """An exception in connection_made() closes the connection and is reported."""

    class Broken(App):
        def connection_made(self, transport: asyncio.BaseTransport) -> None:
            super().connection_made(transport)
            raise ValueError("made")

    apps.factory = Broken
    channel = await multiplexer_server.create_channel(IP_ADDR, lambda _: None)
    await _closed(channel)
    app = await apps.next()
    assert app.events == ["made", "lost"]
    assert isinstance(app.exc, ValueError)
    assert "Protocol failed for 8.8.8.8" in caplog.text
    await _nothing_left(multiplexer_client)
    assert multiplexer_client.is_connected


async def test_data_received_fails(
    multiplexer_client: Multiplexer,
    multiplexer_server: Multiplexer,
    apps: Apps,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """An exception in data_received() closes the connection and is reported."""

    class Broken(App):
        def data_received(self, data: bytes) -> None:
            super().data_received(data)
            assert self.transport is not None
            self.transport.write(b"sent before")
            raise ValueError("data")

    apps.factory = Broken
    channel = await multiplexer_server.create_channel(IP_ADDR, lambda _: None)
    app = await apps.next()
    await channel.write(b"one")
    await channel.write(b"two")
    assert await _closed(channel) == b"sent before"
    await app.until(lambda: app.lost)
    assert app.events == ["made", "data", "lost"]
    assert isinstance(app.exc, ValueError)
    assert "Protocol failed for 8.8.8.8" in caplog.text
    await _nothing_left(multiplexer_client)
    assert multiplexer_client.is_connected


async def test_connection_lost_fails(
    multiplexer_client: Multiplexer,
    multiplexer_server: Multiplexer,
    apps: Apps,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """An exception in connection_lost() is logged; the channel is cleaned up."""

    class Broken(App):
        def connection_lost(self, exc: Exception | None) -> None:
            super().connection_lost(exc)
            raise ValueError("lost")

    apps.factory = Broken
    channel = await multiplexer_server.create_channel(IP_ADDR, lambda _: None)
    app = await apps.next()
    (task,) = _tasks(multiplexer_client)
    multiplexer_server.delete_channel(channel)
    await app.until(lambda: app.lost)
    await _nothing_left(multiplexer_client)
    assert task.exception() is None
    assert app.lost == 1
    assert "Protocol failed in connection_lost" in caplog.text


async def test_pause_reading(multiplexer_server: Multiplexer, apps: Apps) -> None:
    """Nothing is delivered while reading is paused, and nothing is lost."""
    channel = await multiplexer_server.create_channel(IP_ADDR, lambda _: None)
    app = await apps.next()
    assert app.transport is not None
    await channel.write(b"one")
    await app.until(lambda: bytes(app.data) == b"one")
    # The handler waits for the next message already.
    app.transport.pause_reading()
    app.transport.pause_reading()
    assert not app.transport.is_reading()
    await channel.write(b"two")
    await asyncio.sleep(0.05)
    await channel.write(b"three")
    await asyncio.sleep(0.05)
    assert bytes(app.data) == b"one"
    # A resume and pause in a row keeps it paused.
    app.transport.resume_reading()
    app.transport.pause_reading()
    await asyncio.sleep(0.05)
    assert bytes(app.data) == b"one"
    app.transport.resume_reading()
    app.transport.resume_reading()
    assert app.transport.is_reading()
    await app.until(lambda: len(app.data) == 11)
    assert bytes(app.data) == b"onetwothree"


async def test_pause_reading_in_data_received(
    multiplexer_server: Multiplexer,
    apps: Apps,
) -> None:
    """A protocol that pauses in data_received() gets one message per resume."""

    class OneByOne(App):
        def data_received(self, data: bytes) -> None:
            assert self.transport is not None
            assert self.transport.is_reading()
            super().data_received(data)
            self.transport.pause_reading()

    apps.factory = OneByOne
    channel = await multiplexer_server.create_channel(IP_ADDR, lambda _: None)
    app = await apps.next()
    assert app.transport is not None
    for number in range(5):
        await channel.write(b"%d" % number)
    for number in range(5):
        await app.until(lambda n=number: len(app.data) == n + 1)
        await asyncio.sleep(0.02)
        assert len(app.data) == number + 1
        app.transport.resume_reading()
    assert bytes(app.data) == b"01234"


async def test_peer_closes_while_paused(
    multiplexer_client: Multiplexer,
    multiplexer_server: Multiplexer,
    apps: Apps,
) -> None:
    """A paused protocol without pending data learns about the loss at once."""
    channel = await multiplexer_server.create_channel(IP_ADDR, lambda _: None)
    app = await apps.next()
    assert app.transport is not None
    app.transport.pause_reading()
    multiplexer_server.delete_channel(channel)
    await app.until(lambda: app.lost)
    assert app.events == ["made", "lost"]
    await _nothing_left(multiplexer_client)


async def test_peer_closes_while_paused_with_data(
    multiplexer_client: Multiplexer,
    multiplexer_server: Multiplexer,
    apps: Apps,
) -> None:
    """Data that came before the close is delivered when reading resumes."""
    channel = await multiplexer_server.create_channel(IP_ADDR, lambda _: None)
    app = await apps.next()
    assert app.transport is not None
    app.transport.pause_reading()
    await channel.write(b"one")
    await channel.write(b"two")
    multiplexer_server.delete_channel(channel)
    await asyncio.sleep(0.05)
    assert app.events == ["made"]
    assert not app.transport.is_closing()
    app.transport.resume_reading()
    await app.until(lambda: app.lost)
    assert app.events == ["made", "data", "data", "lost"]
    assert bytes(app.data) == b"onetwo"
    await _nothing_left(multiplexer_client)


async def test_write_to_lost_connection_while_paused(
    multiplexer_client: Multiplexer,
    multiplexer_server: Multiplexer,
    apps: Apps,
) -> None:
    """A paused protocol learns about the loss when it writes."""
    channel = await multiplexer_server.create_channel(IP_ADDR, lambda _: None)
    app = await apps.next()
    assert app.transport is not None
    app.transport.pause_reading()
    await channel.write(b"one")
    multiplexer_server.delete_channel(channel)
    await asyncio.sleep(0.05)
    assert app.lost == 0
    app.transport.write(b"answer")
    assert app.transport.is_closing()
    assert app.lost == 0  # not from within write()
    await app.until(lambda: app.lost)
    assert app.events == ["made", "lost"]
    assert app.exc is None
    await _nothing_left(multiplexer_client)


async def test_write_to_lost_connection(
    multiplexer_client: Multiplexer,
    multiplexer_server: Multiplexer,
    apps: Apps,
) -> None:
    """A write to a connection that just went away is dropped without an error."""
    channel = await multiplexer_server.create_channel(IP_ADDR, lambda _: None)
    app = await apps.next()
    assert app.transport is not None
    await channel.write(b"one")
    await app.until(lambda: app.data)
    multiplexer_client.shutdown()
    assert not app.transport.is_closing()
    app.transport.write(b"answer")
    await app.until(lambda: app.lost)
    assert app.events == ["made", "data", "lost"]
    assert app.exc is None


async def test_multiplexer_shutdown(
    multiplexer_client: Multiplexer,
    multiplexer_server: Multiplexer,
    apps: Apps,
) -> None:
    """Every open connection is lost once when the multiplexer shuts down."""
    for _ in range(4):
        await multiplexer_server.create_channel(IP_ADDR, lambda _: None)
        await apps.next()
    assert len(apps.apps) == 4
    first, second = apps.apps[:2]
    assert first.transport is not None
    assert second.transport is not None
    first.transport.pause_reading()
    second.transport.write(b"x" * 100000)

    multiplexer_client.shutdown()
    for app in apps.apps:
        await app.until(lambda a=app: a.lost)
        assert app.events == ["made", "lost"]
        assert app.exc is None
    await multiplexer_client.wait()
    await _nothing_left(multiplexer_client)
    assert [app.lost for app in apps.apps] == [1, 1, 1, 1]


async def test_multiplexer_connection_lost(
    multiplexer_client: Multiplexer,
    multiplexer_server: Multiplexer,
    apps: Apps,
) -> None:
    """The connections are lost when the other end of the multiplexer goes away."""
    await multiplexer_server.create_channel(IP_ADDR, lambda _: None)
    app = await apps.next()
    multiplexer_server.shutdown()
    await app.until(lambda: app.lost)
    assert app.events == ["made", "lost"]
    await _nothing_left(multiplexer_client)


async def test_access_list(
    multiplexer_client: Multiplexer,
    multiplexer_server: Multiplexer,
) -> None:
    """A client that the access list blocks never reaches connect()."""
    apps = Apps()
    access_list = AccessList(default_action=AccessListAction.ALLOW)
    access_list.add(IP_ADDR)
    connector = ProtocolConnector(apps.connect, access_list)
    assert connector.access_list is access_list
    _use(multiplexer_client, connector)

    blocked = await multiplexer_server.create_channel(
        ipaddress.ip_address("8.8.1.1"),
        lambda _: None,
    )
    await _closed(blocked)
    assert not apps.addresses
    await _nothing_left(multiplexer_client)

    channel = await multiplexer_server.create_channel(IP_ADDR, lambda _: None)
    app = await apps.next()
    await channel.write(b"hi")
    await app.until(lambda: bytes(app.data) == b"hi")


async def test_set_protocol(multiplexer_server: Multiplexer, apps: Apps) -> None:
    """set_protocol() moves the connection to another protocol."""
    channel = await multiplexer_server.create_channel(IP_ADDR, lambda _: None)
    app = await apps.next()
    assert app.transport is not None
    await channel.write(b"one")
    await app.until(lambda: app.data)
    upgraded = App()
    app.transport.set_protocol(upgraded)
    assert app.transport.get_protocol() is upgraded
    await channel.write(b"two")
    await upgraded.until(lambda: upgraded.data)
    multiplexer_server.delete_channel(channel)
    await upgraded.until(lambda: upgraded.lost)
    assert app.events == ["made", "data"]
    assert bytes(app.data) == b"one"
    assert upgraded.events == ["data", "lost"]
    assert bytes(upgraded.data) == b"two"


async def test_replaced_data_received(
    multiplexer_server: Multiplexer,
    apps: Apps,
) -> None:
    """A protocol may replace its data_received at any time."""
    channel = await multiplexer_server.create_channel(IP_ADDR, lambda _: None)
    app = await apps.next()
    await channel.write(b"one")
    await app.until(lambda: app.data)
    other = bytearray()
    done = asyncio.Event()

    def data_received(data: bytes) -> None:
        other.extend(data)
        done.set()

    app.data_received = data_received  # type: ignore[method-assign]
    await channel.write(b"two")
    await asyncio.wait_for(done.wait(), 5)
    assert (bytes(app.data), bytes(other)) == (b"one", b"two")


async def test_write_buffer(multiplexer_server: Multiplexer, apps: Apps) -> None:
    """The write buffer is the channel's queue in the multiplexer."""
    channel = await multiplexer_server.create_channel(IP_ADDR, lambda _: None)
    app = await apps.next()
    assert app.transport is not None
    assert app.transport.get_write_buffer_size() == 0
    assert app.transport.get_write_buffer_limits() == (
        OUTGOING_QUEUE_LOW_WATERMARK,
        OUTGOING_QUEUE_HIGH_WATERMARK,
    )
    app.transport.set_write_buffer_limits(high=10, low=1)
    app.transport.set_write_buffer_limits()
    assert app.transport.get_write_buffer_limits()[1] == OUTGOING_QUEUE_HIGH_WATERMARK

    app.transport.write(b"x" * 5000)
    assert app.transport.get_write_buffer_size() >= 5000
    assert await _read_exactly(channel, 5000) == b"x" * 5000
    assert app.transport.get_write_buffer_size() == 0
    assert app.paused == 0

    # Above the high-water mark the protocol is paused from within write().
    app.transport.write(b"x" * OUTGOING_QUEUE_HIGH_WATERMARK)
    assert app.events == ["made", "pause"]
    await _read_exactly(channel, OUTGOING_QUEUE_HIGH_WATERMARK)
    await asyncio.wait_for(app.resumed.wait(), 5)
    assert app.events == ["made", "pause", "resume"]


async def test_paused_before_connected(
    multiplexer_client: Multiplexer,
    multiplexer_server: Multiplexer,
    apps: Apps,
) -> None:
    """A pause that arrives during connect() is passed on after connection_made()."""
    apps.gate = asyncio.Event()
    await multiplexer_server.create_channel(IP_ADDR, lambda _: None)
    await asyncio.wait_for(apps.called.wait(), 5)
    (client_channel,) = _channels(multiplexer_client)
    client_channel.on_remote_input_under_water(True)
    apps.gate.set()
    app = await apps.next()
    assert app.events == ["made", "pause"]
    client_channel.on_remote_input_under_water(False)
    assert app.events == ["made", "pause", "resume"]


async def test_pause_writing_fails(
    multiplexer_client: Multiplexer,
    multiplexer_server: Multiplexer,
    apps: Apps,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """An exception in pause_writing()/resume_writing() is logged, nothing else."""

    class Broken(App):
        def pause_writing(self) -> None:
            super().pause_writing()
            raise ValueError("pause")

        def resume_writing(self) -> None:
            super().resume_writing()
            raise ValueError("resume")

    apps.factory = Broken
    channel = await multiplexer_server.create_channel(IP_ADDR, lambda _: None)
    app = await apps.next()
    assert app.transport is not None
    # From within write() and from the multiplexer's writer ...
    app.transport.write(b"x" * OUTGOING_QUEUE_HIGH_WATERMARK)
    await _read_exactly(channel, OUTGOING_QUEUE_HIGH_WATERMARK)
    await asyncio.wait_for(app.resumed.wait(), 5)
    # ... and from its reader, as a PAUSE/RESUME of the remote side does.
    (client_channel,) = _channels(multiplexer_client)
    client_channel.on_remote_input_under_water(True)
    client_channel.on_remote_input_under_water(False)
    assert app.events == ["made", "pause", "resume", "pause", "resume"]
    assert "Protocol failed to pause writing" in caplog.text
    assert "Protocol failed to resume writing" in caplog.text
    assert multiplexer_client.is_connected
    assert app.lost == 0

    await channel.write(b"still there")
    await app.until(lambda: app.data)
    app.transport.write(b"yes")
    assert await _read_exactly(channel, 3) == b"yes"


async def test_no_pause_after_close(
    multiplexer_client: Multiplexer,
    multiplexer_server: Multiplexer,
    apps: Apps,
) -> None:
    """The protocol is not told to pause or resume once it closed."""
    channel = await multiplexer_server.create_channel(IP_ADDR, lambda _: None)
    app = await apps.next()
    assert app.transport is not None
    app.transport.write(b"x" * OUTGOING_QUEUE_HIGH_WATERMARK)
    app.transport.close()
    assert len(await _closed(channel)) == OUTGOING_QUEUE_HIGH_WATERMARK
    await app.until(lambda: app.lost)
    await _nothing_left(multiplexer_client)
    assert app.events == ["made", "pause", "lost"]


async def test_write_beyond_the_limit(
    multiplexer_client: Multiplexer,
    multiplexer_server: Multiplexer,
    apps: Apps,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A protocol that ignores pause_writing() loses the connection at the limit."""
    channel = await multiplexer_server.create_channel(IP_ADDR, lambda _: None)
    app = await apps.next()
    assert app.transport is not None
    chunk = b"x" * MIB
    written = 0
    while not app.transport.is_closing():
        app.transport.write(chunk)
        written += len(chunk)
        assert written <= OUTGOING_QUEUE_MAX_BYTES_CHANNEL + MIB
    assert app.transport.get_write_buffer_size() <= OUTGOING_QUEUE_MAX_BYTES_CHANNEL
    assert app.lost == 0  # not from within write()
    await app.until(lambda: app.lost)
    assert isinstance(app.exc, ConnectionAbortedError)
    assert app.events == ["made", "pause", "lost"]
    assert "Output queue is full" in caplog.text
    # What was accepted is still sent, then the channel is closed.
    assert len(await _closed(channel)) == written - len(chunk)
    await _nothing_left(multiplexer_client)
    assert multiplexer_client.is_connected


async def test_write_beyond_the_limit_and_fail(
    multiplexer_server: Multiplexer,
    apps: Apps,
) -> None:
    """The first error of a connection is the one that is reported."""

    class Broken(App):
        def data_received(self, data: bytes) -> None:
            super().data_received(data)
            assert self.transport is not None
            while not self.transport.is_closing():
                self.transport.write(b"x" * MIB)
            raise ValueError("data")

    apps.factory = Broken
    channel = await multiplexer_server.create_channel(IP_ADDR, lambda _: None)
    app = await apps.next()
    await channel.write(b"one")
    await app.until(lambda: app.lost)
    assert isinstance(app.exc, ConnectionAbortedError)
    assert app.events == ["made", "data", "pause", "lost"]


async def test_many_connections(
    multiplexer_client: Multiplexer,
    multiplexer_server: Multiplexer,
    apps: Apps,
) -> None:
    """Connections that come and go leave nothing behind."""
    for number in range(60):
        channel = await multiplexer_server.create_channel(IP_ADDR, lambda _: None)
        app = await apps.next()
        assert app.transport is not None
        await channel.write(b"ping")
        await app.until(lambda a=app: bytes(a.data) == b"ping")
        app.transport.write(b"pong")
        assert await _read_exactly(channel, 4) == b"pong"
        if number % 2:
            app.transport.close()
            await _closed(channel)
        else:
            multiplexer_server.delete_channel(channel)
        await app.until(lambda a=app: a.lost)
    await _nothing_left(multiplexer_client)
    assert [app.lost for app in apps.apps] == [1] * 60
    assert all(app.events == ["made", "data", "lost"] for app in apps.apps)


async def test_large_upload_slow_application(
    multiplexer_server: Multiplexer,
    apps: Apps,
) -> None:
    """8 MiB to an application that pauses reading arrive byte for byte."""
    channel = await multiplexer_server.create_channel(IP_ADDR, lambda _: None)
    app = await apps.next()
    assert app.transport is not None
    payload = os.urandom(8 * MIB)

    async def send() -> None:
        for at in range(0, len(payload), 64 * 1024):
            await channel.write(payload[at : at + 64 * 1024])

    sender = asyncio.create_task(send())
    pauses = 0
    while len(app.data) < len(payload):
        app.transport.pause_reading()
        pauses += 1
        seen = len(app.data)
        await asyncio.sleep(0.002)
        # At most the one message that was on its way is held back, not passed.
        assert len(app.data) == seen
        app.transport.resume_reading()
        with suppress(TimeoutError):
            await asyncio.wait_for(app.until(lambda s=seen: len(app.data) > s), 8)
    await sender
    assert pauses > 1
    assert hashlib.sha256(app.data).digest() == hashlib.sha256(payload).digest()


async def test_large_download_slow_client(
    multiplexer_server: Multiplexer,
    apps: Apps,
) -> None:
    """8 MiB to a slow remote client: the application is paused, nothing is lost."""
    channel = await multiplexer_server.create_channel(IP_ADDR, lambda _: None)
    app = await apps.next()
    assert app.transport is not None
    payload = os.urandom(8 * MIB)
    most = 0

    async def send() -> None:
        nonlocal most
        for at in range(0, len(payload), 32 * 1024):
            await app.resumed.wait()
            assert app.transport is not None
            app.transport.write(payload[at : at + 32 * 1024])
            most = max(most, app.transport.get_write_buffer_size())
            await asyncio.sleep(0)

    sender = asyncio.create_task(send())
    # The client reads nothing at first: the application has to stop.
    await app.until(lambda: app.paused)
    await asyncio.sleep(0.05)
    assert not sender.done()
    data = bytearray()
    async with asyncio.timeout(30):
        while len(data) < len(payload):
            data += await channel.read()
            if len(data) % 7 == 0:
                await asyncio.sleep(0.001)
    await sender
    # A protocol that honours pause_writing() stays near the high-water mark.
    assert most < OUTGOING_QUEUE_HIGH_WATERMARK + 64 * 1024
    assert hashlib.sha256(data).digest() == hashlib.sha256(payload).digest()
    assert app.lost == 0
