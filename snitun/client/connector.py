"""Connector to end resource."""

from __future__ import annotations

from abc import ABC, abstractmethod
import asyncio
from collections.abc import Awaitable, Callable, Coroutine
from contextlib import suppress
import ipaddress
import logging
from ssl import SSLContext, SSLError
from typing import Any

from ..exceptions import MultiplexerTransportClose, MultiplexerTransportError
from ..multiplexer.channel import ChannelFlowControlBase, MultiplexerChannel
from ..multiplexer.const import (
    OUTGOING_QUEUE_HIGH_WATERMARK,
    OUTGOING_QUEUE_LOW_WATERMARK,
)
from ..multiplexer.core import Multiplexer
from ..multiplexer.transport import ChannelTransport
from .access_list import AccessList

_LOGGER = logging.getLogger(__name__)


class Connector(ABC):
    """Abstract connector to an end resource.

    A connector receives new channels from the multiplexer (via
    :meth:`handler`), applies the shared access list policy and then
    delegates the actual bridging of the channel to a concrete
    implementation through :meth:`_handle_connection`.

    The following implementations are provided:

    * :class:`TransportConnector` wraps the channel in a
      :class:`~snitun.multiplexer.transport.ChannelTransport` and upgrades
      it to TLS, connecting an ``asyncio.Protocol`` (e.g. an aiohttp
      ``RequestHandler``) directly to the channel without a loop back
      connection.
    * :class:`ProtocolConnector` hands the raw bytes of the channel to an
      ``asyncio.Protocol`` of the application and gives it an
      ``asyncio.Transport`` over the channel, without TLS and without a
      socket. Use it for a server that terminates TLS itself and can serve
      a connection from memory.
    * :class:`EndpointConnector` forwards the traffic of the channel to
      another ``IP:port`` over a plain TCP connection (the original
      snitun behavior).
    """

    def __init__(self, access_list: AccessList | None = None) -> None:
        """Initialize Connector.

        access_list applies a per-IP policy to incoming channels. When None
        (the default) every IP is allowed.
        """
        self._access_list = access_list

    @property
    def access_list(self) -> AccessList | None:
        """Return the access list applied to incoming channels (or None)."""
        return self._access_list

    def _access_policy(
        self,
        ip_address: ipaddress.IPv4Address | ipaddress.IPv6Address,
    ) -> bool:
        """Return True if the ip address can access to endpoint."""
        return self._access_list is None or self._access_list.check_policy(ip_address)

    async def handler(
        self,
        multiplexer: Multiplexer,
        channel: MultiplexerChannel,
    ) -> None:
        """Handle new connection from SNIProxy."""
        # Check policy
        if not self._access_policy(channel.ip_address):
            _LOGGER.warning("Block request from %s per policy", channel.ip_address)
            multiplexer.delete_channel(channel)
            return

        await self._handle_connection(multiplexer, channel)

    @abstractmethod
    async def _handle_connection(
        self,
        multiplexer: Multiplexer,
        channel: MultiplexerChannel,
    ) -> None:
        """Bridge an accepted channel to the end resource."""


class TransportConnector(Connector):
    """Connector that bridges a channel directly to a protocol via TLS.

    This is the loop-back-free connector introduced to eliminate the
    intermediate localhost TCP connection. Instead of opening a socket to
    an end host, it wraps the multiplexer channel in a
    :class:`~snitun.multiplexer.transport.ChannelTransport` and upgrades it
    to TLS, connecting the protocol produced by ``protocol_factory``
    (e.g. an aiohttp ``RequestHandler``) directly to the channel.

    Protocol contract: the protocol returned by ``protocol_factory`` MUST
    tolerate ``connection_lost()`` being called more than once (i.e. it
    must be reentrant / idempotent). On teardown the protocol can receive
    ``connection_lost()`` both from the SSLProtocol cascade and directly
    from :meth:`ConnectorHandler.start` (see the comment there for why the
    direct call is required for the sendfile case). aiohttp's
    ``RequestHandler`` satisfies this; a custom protocol must too.
    """

    def __init__(
        self,
        protocol_factory: Callable[[], asyncio.Protocol],
        ssl_context: SSLContext,
        access_list: AccessList | None = None,
    ) -> None:
        """Initialize TransportConnector.

        protocol_factory must produce a protocol whose connection_lost()
        is safe to call more than once; see the class docstring.
        """
        super().__init__(access_list)
        self._protocol_factory = protocol_factory
        self._ssl_context = ssl_context

    @property
    def ssl_context(self) -> SSLContext:
        """Return the SSL context used for new connections."""
        return self._ssl_context

    @ssl_context.setter
    def ssl_context(self, ssl_context: SSLContext) -> None:
        """Set the SSL context used for new connections.

        Connections that are already established keep their TLS session.
        """
        self._ssl_context = ssl_context

    async def _handle_connection(
        self,
        multiplexer: Multiplexer,
        channel: MultiplexerChannel,
    ) -> None:
        """Bridge an accepted channel to a TLS protocol."""
        _LOGGER.debug("New connection from %s", channel.ip_address)

        transport = ChannelTransport(channel, multiplexer)

        await ConnectorHandler(multiplexer, channel, transport).start(
            self._protocol_factory,
            self._ssl_context,
        )


class ProtocolConnector(Connector):
    """Connector that hands each channel to an ``asyncio.Protocol`` of the application.

    The bytes of the channel are passed through unchanged, without a socket
    and without a TLS layer in between: the protocol receives exactly what
    the remote client sent (with SniTun that is the client's TLS stream) and
    answers through the transport. This suits a server that terminates TLS
    itself and can serve a connection from memory. SniTun knows nothing
    about that server; the contract is the one of :mod:`asyncio` protocols
    and transports, with the differences listed here.

    ``connect(ip_address)`` is awaited once per channel with the IP address
    of the remote client and returns the protocol for it, a streaming
    protocol (``data_received()``) that is not connected yet. If it raises,
    the channel is closed and the error logged; other channels are not
    affected. Data that arrives meanwhile waits in the channel. SniTun sets
    no time limit for ``connect()``.

    Calls to the protocol, all on the event loop's thread:

    * ``connection_made(transport)`` once, then ``data_received(data)`` for
      every piece of data in the order it arrived, then
      ``connection_lost(exc)`` exactly once. Every protocol that got
      ``connection_made()`` gets ``connection_lost()``, whoever ended the
      connection and also when the multiplexer connection is lost or the
      task serving the channel is cancelled. Nothing is called afterwards.
    * ``exc`` is ``None`` when the remote client or the application closed
      the connection or the multiplexer went away. It is the exception if
      ``connection_made()`` or ``data_received()`` raised one (it is logged
      and the connection closed), and a ``ConnectionAbortedError`` if the
      application wrote more than the channel can queue (see below).
    * ``eof_received()`` is never called. The multiplexer protocol has a
      single CLOSE frame that ends both directions, so there is no
      half-close: when the remote client is done, the connection is lost,
      and nothing could be written after an end-of-file anyway.
    * ``pause_writing()`` and ``resume_writing()`` when the channel cannot
      take more output for now (its queue is above the high-water mark or
      the remote side asked to pause) and when it can again. They are
      called after ``connection_made()`` returned and not once the
      connection is closing. An exception from them is logged; the
      connection goes on.

    The transport:

    * ``write(data)`` never blocks and never raises for a connection that is
      gone. ``bytes`` are queued as they are, other bytes-like objects are
      copied. The queue of a channel is limited
      (``MULTIPLEXER_OUTGOING_QUEUE_MAX_BYTES_CHANNEL``, 12 MiB by default,
      ``pause_writing()`` comes at 1 MiB): a protocol that keeps writing
      beyond the limit loses the connection. ``writelines()`` works too.
    * ``pause_reading()`` and ``resume_reading()``: no ``data_received()``
      while reading is paused. At most one message that was already taken
      from the channel is held back; the rest stays in the channel's queue,
      which tells the remote side to pause when it fills up.
    * ``close()`` ends the connection: no more ``data_received()``, what was
      written before is still sent, then the channel is closed.
      ``connection_lost(None)`` follows from the event loop, not from
      within ``close()``. ``abort()`` does the same; output that was handed
      to the multiplexer cannot be taken back.
    * ``is_closing()``, ``is_reading()``, ``get_protocol()`` and
      ``set_protocol()`` as usual. ``can_write_eof()`` is ``False``.
    * ``get_write_buffer_size()`` is the number of bytes of this channel
      waiting in the multiplexer and ``get_write_buffer_limits()`` its
      water marks. They are the multiplexer's;
      ``set_write_buffer_limits()`` is accepted and changes nothing.
    * ``get_extra_info("peername")`` is ``(ip_address, 0)`` with the IP
      address of the remote client as ``str``; its port is not known.

    While reading is paused and a message is held back, the end of the
    connection is noticed only when the protocol resumes reading, closes,
    or writes (as with a socket transport). Data that the client sent
    before it closed is delivered first, unless the protocol closes or
    writes to the lost connection while reading is paused.
    """

    def __init__(
        self,
        connect: Callable[
            [ipaddress.IPv4Address | ipaddress.IPv6Address],
            Awaitable[asyncio.Protocol],
        ],
        access_list: AccessList | None = None,
    ) -> None:
        """Initialize ProtocolConnector.

        connect returns the protocol of a new connection; see the class
        docstring for the contract.
        """
        super().__init__(access_list)
        self._connect = connect

    async def _handle_connection(
        self,
        multiplexer: Multiplexer,
        channel: MultiplexerChannel,
    ) -> None:
        """Bridge an accepted channel to a protocol."""
        _LOGGER.debug("New connection from %s", channel.ip_address)

        await ProtocolConnectorHandler(multiplexer, channel).start(self._connect)


class EndpointConnector(Connector):
    """Connector that forwards channel traffic to another IP/port over TCP.

    This is the original snitun behavior: each multiplexer channel is
    bridged to a plain TCP connection opened to ``end_host:end_port``.
    """

    def __init__(
        self,
        end_host: str,
        end_port: int | str | None = None,
        access_list: AccessList | None = None,
        endpoint_connection_error_callback: Callable[[], Coroutine[Any, Any, None]]
        | None = None,
    ) -> None:
        """Initialize EndpointConnector."""
        super().__init__(access_list)
        self._end_host = end_host
        self._end_port = end_port or 443
        self._endpoint_connection_error_callback = endpoint_connection_error_callback

    async def _handle_connection(
        self,
        multiplexer: Multiplexer,
        channel: MultiplexerChannel,
    ) -> None:
        """Bridge an accepted channel to a TCP endpoint."""
        _LOGGER.debug(
            "Receive from %s a request for %s",
            channel.ip_address,
            self._end_host,
        )

        await EndpointConnectorHandler(channel).start(
            multiplexer,
            self._end_host,
            self._end_port,
            self._endpoint_connection_error_callback,
        )


class ConnectorHandler:
    """Handle connection to endpoint.

    Bridges channel-level flow control to the SSL/app protocol layer.

    Unlike EndpointConnectorHandler (TCP forwarding), this class does NOT
    inherit from ChannelFlowControlBase because it has no read/write loop
    to pause with a future. Instead, the ChannelTransport owns the reader
    task, and this handler translates channel backpressure signals into
    pause_protocol() / resume_protocol() calls on the transport, which
    in turn call SSLProtocol.pause_writing() / resume_writing().
    """

    def __init__(
        self,
        multiplexer: Multiplexer,
        channel: MultiplexerChannel,
        transport: ChannelTransport,
    ) -> None:
        """Initialize ConnectorHandler."""
        self._multiplexer = multiplexer
        self._channel = channel
        self._transport = transport

    def _pause_resume_reader_callback(self, pause: bool) -> None:
        """Pause and resume reader."""
        _LOGGER.debug(
            "%s reader for %s (%s)",
            "Pause" if pause else "Resume",
            self._channel.ip_address,
            self._channel.id,
        )
        if pause:
            self._transport.pause_protocol()
        else:
            self._transport.resume_protocol()

    async def _fail_to_start_tls(self, ex: Exception | None) -> None:
        """Handle failure to start TLS."""
        channel = self._channel
        _LOGGER.debug(
            "Cannot start TLS for %s (%s): %s",
            channel.ip_address,
            channel.id,
            ex,
        )
        self._multiplexer.delete_channel(channel)
        await self._transport.stop_reader()

    async def start(
        self,
        protocol_factory: Callable[[], asyncio.Protocol],
        ssl_context: SSLContext,
    ) -> None:
        """Start handler."""
        channel = self._channel
        channel.set_pause_resume_reader_callback(self._pause_resume_reader_callback)
        self._transport.start_reader()
        # The request_handler is the aiohttp RequestHandler (or any other protocol)
        # that is generated from the protocol_factory that
        # was passed in the constructor.
        protocol = protocol_factory()

        # Upgrade the transport to TLS
        try:
            new_transport = await asyncio.get_running_loop().start_tls(
                self._transport,
                protocol,
                ssl_context,
                server_side=True,
            )
        except (OSError, SSLError) as ex:
            # This can can be just about any error, but mostly likely it's a TLS error
            # or the connection gets dropped in the middle of the handshake
            await self._fail_to_start_tls(ex)
            return

        if not new_transport:
            await self._fail_to_start_tls(None)
            return

        # Now that we have the connection upgraded to TLS, we can
        # start the request handler and serve the connection.
        #
        # When the channel closes, ChannelTransport._force_close()
        # schedules SSLProtocol.connection_lost() via call_soon, which
        # cascades to the app protocol. We still call connection_lost
        # on the app protocol directly here because during sendfile,
        # SSLProtocol's cascade reaches _SendfileFallbackProtocol
        # instead of the app protocol. aiohttp's connection_lost is
        # reentrant so the double call in the normal case is safe.
        #
        # We intentionally do NOT call new_transport.close() — the
        # SSLProtocol is already torn down by connection_lost from
        # _force_close, and calling close() would start an SSL
        # shutdown that can never complete (the channel is closed so
        # the peer's close_notify never arrives).
        _LOGGER.debug("Connected peer: %s (%s)", channel.ip_address, channel.id)
        exc: Exception | None = None
        try:
            protocol.connection_made(new_transport)
            await self._transport.wait_for_close()
        except Exception as err:  # noqa: BLE001
            # Serve boundary: deliver any terminal error to the protocol's
            # connection_lost() instead of leaking it out of the task.
            # CancelledError and other BaseExceptions intentionally propagate.
            exc = err
            _LOGGER.error(
                "Transport error for %s (%s): %s",
                channel.ip_address,
                channel.id,
                err,
            )
            self._multiplexer.delete_channel(channel)
        else:
            _LOGGER.debug(
                "Peer close connection for %s (%s)",
                channel.ip_address,
                channel.id,
            )
        # connection_lost is called exactly once, with the error (or None).
        protocol.connection_lost(exc)


class ProtocolConnectorHandler(asyncio.Transport):
    """The transport of a channel that is handed to a protocol as it is.

    See :class:`ProtocolConnector` for what the protocol can rely on.

    Channel -> protocol:
        start() reads the channel and calls ``data_received()`` from the
        task of the channel, one task switch per message and no copy.
        After ``pause_reading()`` it holds back the message it has (if any)
        and reads no further until ``resume_reading()``; the channel's
        input queue then fills up and tells the remote side to pause.

    Protocol -> channel:
        ``write()`` puts the data into the channel's output queue without
        waiting and without a buffer of its own. When that queue or the
        remote input queue is under water, the channel fires its
        pause/resume callback, which becomes ``pause_writing()`` /
        ``resume_writing()`` of the protocol.

    Unlike :class:`~snitun.multiplexer.transport.ChannelTransport`, which
    exists for ``loop.start_tls()`` and feeds a ``BufferedProtocol``, this
    transport serves a streaming protocol directly and is the only place
    that calls ``connection_lost()``.
    """

    __slots__ = (
        "_channel",
        "_closing",
        "_connected",
        "_exc",
        "_multiplexer",
        "_protocol",
        "_read_waiter",
        "_write_paused",
    )

    def __init__(self, multiplexer: Multiplexer, channel: MultiplexerChannel) -> None:
        """Initialize ProtocolConnectorHandler."""
        super().__init__(extra={"peername": (str(channel.ip_address), 0)})
        self._multiplexer = multiplexer
        self._channel = channel
        self._protocol: asyncio.Protocol | None = None
        self._connected = False
        self._closing = False
        self._exc: Exception | None = None
        self._write_paused = False
        self._read_waiter: asyncio.Future[None] | None = None

    # -- asyncio.Transport, for the protocol

    def write(self, data: bytes | bytearray | memoryview) -> None:
        """Send data to the remote client."""
        if self._closing or not data:
            return
        if type(data) is not bytes:
            # The message is sent later; the caller may change its buffer.
            data = bytes(data)
        try:
            self._channel.write_no_wait(data)
        except MultiplexerTransportClose:
            # The channel is gone. start() gets there by itself after the
            # data that is still waiting, unless reading is paused.
            if self._read_waiter is not None:
                self.close()
        except MultiplexerTransportError:
            # The protocol was told to pause long before the queue is full.
            # The data cannot be kept and the stream would have a hole.
            _LOGGER.warning(
                "Output queue is full for %s (%s), closing connection",
                self._channel.ip_address,
                self._channel.id,
            )
            self._exc = ConnectionAbortedError(
                "Too much data written while the channel was paused",
            )
            self.close()

    def can_write_eof(self) -> bool:
        """Return False: the multiplexer has no half-close."""
        return False

    def get_write_buffer_size(self) -> int:
        """Return the bytes of this channel that wait in the multiplexer."""
        return self._channel.output_size

    def get_write_buffer_limits(self) -> tuple[int, int]:
        """Return the (low, high) water marks of the channel's output queue."""
        return (OUTGOING_QUEUE_LOW_WATERMARK, OUTGOING_QUEUE_HIGH_WATERMARK)

    def set_write_buffer_limits(
        self,
        high: int | None = None,
        low: int | None = None,
    ) -> None:
        """Do nothing: the water marks are those of the multiplexer."""

    def pause_reading(self) -> None:
        """Stop calling data_received()."""
        if self._read_waiter is None and not self._closing:
            self._read_waiter = asyncio.get_running_loop().create_future()

    def resume_reading(self) -> None:
        """Call data_received() again."""
        waiter, self._read_waiter = self._read_waiter, None
        if waiter is not None:
            waiter.set_result(None)

    def is_reading(self) -> bool:
        """Return True if data is passed to the protocol."""
        return self._read_waiter is None and not self._closing

    def set_protocol(self, protocol: asyncio.BaseProtocol) -> None:
        """Set a new protocol; it gets the calls from now on."""
        self._protocol = protocol  # type: ignore[assignment]

    def get_protocol(self) -> asyncio.BaseProtocol:
        """Return the current protocol."""
        return self._protocol  # type: ignore[return-value]

    def is_closing(self) -> bool:
        """Return True if the connection ends or has ended."""
        return self._closing

    def close(self) -> None:
        """End the connection; what was written is sent before the CLOSE."""
        if self._closing:
            return
        self._closing = True
        # Wakes start(), whether it waits for data or for resume_reading().
        self._channel.close()
        self.resume_reading()

    def abort(self) -> None:
        """End the connection, like close()."""
        self.close()

    # -- channel side

    def _pause_resume_reader_callback(self, pause: bool) -> None:
        """Tell the protocol whether the channel takes more output."""
        # Remember the state: the signal can arrive before the protocol is
        # connected, start() applies it then.
        self._write_paused = pause
        protocol = self._protocol
        if protocol is None or not self._connected or self._closing:
            return
        # This runs inside the multiplexer's reader or writer, or inside
        # write(). An error of the protocol must not get there.
        try:
            if pause:
                protocol.pause_writing()
            else:
                protocol.resume_writing()
        except Exception:
            _LOGGER.exception(
                "Protocol failed to %s writing for %s (%s)",
                "pause" if pause else "resume",
                self._channel.ip_address,
                self._channel.id,
            )

    async def start(
        self,
        connect: Callable[
            [ipaddress.IPv4Address | ipaddress.IPv6Address],
            Awaitable[asyncio.Protocol],
        ],
    ) -> None:
        """Start handler."""
        channel = self._channel
        channel.set_pause_resume_reader_callback(self._pause_resume_reader_callback)
        made = False
        try:
            try:
                self._protocol = await connect(channel.ip_address)
            except Exception:
                _LOGGER.exception(
                    "Application did not take the connection from %s (%s)",
                    channel.ip_address,
                    channel.id,
                )
                return
            made = True
            self._protocol.connection_made(self)
            self._connected = True
            if self._write_paused:
                self._pause_resume_reader_callback(True)
            read = channel.read
            while True:
                data = await read()
                # pause_reading() while the read was waiting: hold the data.
                while (waiter := self._read_waiter) is not None:
                    await waiter
                if self._closing:
                    break
                # Not cached: set_protocol(), and a protocol may replace
                # its data_received.
                self._protocol.data_received(data)  # type: ignore[union-attr]
        except MultiplexerTransportClose:
            _LOGGER.debug("Peer close connection for %s", channel.id)
        except Exception as err:
            _LOGGER.exception(
                "Protocol failed for %s (%s), closing connection",
                channel.ip_address,
                channel.id,
            )
            if self._exc is None:
                self._exc = err
        finally:
            self._closing = True
            self._read_waiter = None
            protocol, self._protocol = self._protocol, None
            try:
                if made and protocol is not None:
                    protocol.connection_lost(self._exc)
            except Exception:
                _LOGGER.exception(
                    "Protocol failed in connection_lost for %s (%s)",
                    channel.ip_address,
                    channel.id,
                )
            finally:
                # Queues the CLOSE behind the data that is waiting to be
                # sent. If the peer closed the channel this only cleans up.
                self._multiplexer.delete_channel(channel)


class EndpointConnectorHandler(ChannelFlowControlBase):
    """Handle connection to a TCP endpoint.

    This is the original handler that forwards the traffic of a channel
    to another ``IP:port`` over a plain TCP connection.
    """

    def __init__(
        self,
        channel: MultiplexerChannel,
    ) -> None:
        """Initialize EndpointConnectorHandler."""
        super().__init__()
        self._channel = channel

    async def start(
        self,
        multiplexer: Multiplexer,
        end_host: str,
        end_port: int | str,
        endpoint_connection_error_callback: Callable[[], Coroutine[Any, Any, None]]
        | None = None,
    ) -> None:
        """Start handler."""
        channel = self._channel
        loop = asyncio.get_running_loop()
        channel.set_pause_resume_reader_callback(self._pause_resume_reader_callback)
        # Open connection to endpoint
        try:
            reader, writer = await asyncio.open_connection(host=end_host, port=end_port)
        except OSError:
            _LOGGER.error(
                "Can't connect to endpoint %s:%s",
                end_host,
                end_port,
            )
            multiplexer.delete_channel(channel)
            if endpoint_connection_error_callback:
                await endpoint_connection_error_callback()
            return

        from_endpoint: asyncio.Future[None] | asyncio.Task[bytes] | None = None
        from_peer: asyncio.Task[bytes] | None = None
        try:
            # Process stream from multiplexer
            while not writer.transport.is_closing():
                if not from_endpoint:
                    # If the multiplexer channel queue is under water, pause the reader
                    # by waiting for the future to be set, once the queue is not under
                    # water the future will be set and cleared to resume the reader
                    from_endpoint = self._pause_future or loop.create_task(
                        reader.read(4096),  # type: ignore[arg-type]
                    )
                if not from_peer:
                    from_peer = loop.create_task(channel.read())

                # Wait until data need to be processed
                await asyncio.wait(
                    [from_endpoint, from_peer],
                    return_when=asyncio.FIRST_COMPLETED,
                )

                # From proxy
                if from_endpoint.done():
                    if from_endpoint_exc := from_endpoint.exception():
                        raise from_endpoint_exc

                    if (from_endpoint_result := from_endpoint.result()) is not None:
                        await channel.write(from_endpoint_result)
                    from_endpoint = None

                # From peer
                if from_peer.done():
                    if from_peer_exc := from_peer.exception():
                        raise from_peer_exc

                    writer.write(from_peer.result())
                    from_peer = None

                    # Flush buffer
                    await writer.drain()

        except (MultiplexerTransportError, OSError, RuntimeError):
            _LOGGER.debug("Transport closed by endpoint for %s", channel.id)
            multiplexer.delete_channel(channel)

        except MultiplexerTransportClose:
            _LOGGER.debug("Peer close connection for %s", channel.id)

        finally:
            # Cleanup peer reader
            if from_peer:
                if not from_peer.done():
                    from_peer.cancel()
                else:
                    # Avoid exception was never retrieved
                    from_peer.exception()

            # Cleanup endpoint reader
            if from_endpoint and not from_endpoint.done():
                from_endpoint.cancel()

            # Close Transport
            if not writer.transport.is_closing():
                with suppress(OSError):
                    writer.close()
