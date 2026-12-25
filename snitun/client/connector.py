"""Connector to end resource."""

from __future__ import annotations

from abc import ABC, abstractmethod
import asyncio
from collections.abc import Awaitable, Callable, Coroutine
from contextlib import suppress
import ipaddress
import logging
import socket
from ssl import SSLContext, SSLError
from typing import TYPE_CHECKING, Any

from ..exceptions import MultiplexerTransportClose, MultiplexerTransportError
from ..multiplexer.channel import ChannelFlowControlBase, MultiplexerChannel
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

    Three implementations are provided:

    * :class:`TransportConnector` wraps the channel in a
      :class:`~snitun.multiplexer.transport.ChannelTransport` and upgrades
      it to TLS, connecting an ``asyncio.Protocol`` (e.g. an aiohttp
      ``RequestHandler``) directly to the channel without a loop back
      connection.
    * :class:`EndpointConnector` forwards the traffic of the channel to
      another ``IP:port`` over a plain TCP connection (the original
      snitun behavior).
    * :class:`SocketConnector` hands the application one end of a
      ``socket.socketpair()`` per channel and pumps the raw bytes between
      the other end and the channel. Use it for a server that does its own
      socket I/O and TLS and can adopt an already connected socket.

    All three are started the same way, by passing the connector to
    :meth:`snitun.client.client_peer.ClientPeer.start`.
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


class SocketConnector(Connector):
    """Connector that hands each channel to the application as a socket.

    For every channel a ``socket.socketpair()`` is created. One end is given
    to the application through the ``adopt`` callback, the other end is
    pumped to and from the channel. The bytes are passed through unchanged,
    so the application receives exactly what the remote client sent: with
    SniTun that is the client's TLS stream, and it is the application that
    terminates TLS. This suits an HTTP server that does its own socket I/O
    and TLS and can serve an already connected socket (for example
    wirehawk's ``adopt_connection(listener, sock, remote_address=...)``);
    such a server cannot be driven through an ``asyncio.Protocol`` the way
    :class:`TransportConnector` needs.

    The ``adopt`` contract:

    * It is awaited once per channel with a connected, non-blocking stream
      socket and the IP address of the remote client. The socket is not a
      TCP socket (``AF_UNIX`` where available), so ``getpeername()`` tells
      nothing about the client; use the address that is passed.
    * When it returns, the application owns the socket and has to close it.
    * When it raises (this includes cancellation), the socket still belongs
      to the connector, which closes it and drops the channel. An exception
      is logged and does not affect other channels or the multiplexer.
      ``adopt`` must not leave anything behind that still uses the socket
      when it raises; having closed or detached it already is fine.
    * Data of the client is already written to the socket while ``adopt``
      is awaited; nothing is lost if ``adopt`` takes a while to hand the
      socket to its server.

    Closing:

    * The application refuses or ends a connection by closing its socket.
      Everything it wrote before is still sent, then the channel is closed.
    * When the remote client closes the channel, or the multiplexer
      connection is lost or shut down, the application first receives all
      data that already arrived for the channel and then end-of-file. If
      it wrote data that was not forwarded yet, it can get a connection
      reset in place of the end-of-file. The connection stays around until
      the application has read that data or closed its socket.
    * There is no half-close, because the multiplexer protocol has a single
      CLOSE frame and cannot express one. ``shutdown(SHUT_WR)`` by the
      application is treated like a close: data that the client sent and the
      application did not receive yet is discarded.

    Limits:

    * Data waiting in the outgoing queue of the multiplexer is lost if the
      multiplexer connection itself goes down, as with the other connectors.
    * Flow control works in both directions. A slow client pauses reading
      from the socket, which eventually blocks the application's writes, and
      an application that does not read pauses the remote side once the
      socket buffer, the write buffer (up to one channel message above its
      high-water mark) and the channel's incoming queue are full.
    """

    def __init__(
        self,
        adopt: Callable[
            [socket.socket, ipaddress.IPv4Address | ipaddress.IPv6Address],
            Awaitable[None],
        ],
        access_list: AccessList | None = None,
    ) -> None:
        """Initialize SocketConnector.

        adopt takes over one end of the socket pair of a new connection;
        see the class docstring for its contract.
        """
        super().__init__(access_list)
        self._adopt = adopt

    async def _handle_connection(
        self,
        multiplexer: Multiplexer,
        channel: MultiplexerChannel,
    ) -> None:
        """Bridge an accepted channel to a socket pair."""
        _LOGGER.debug("New connection from %s", channel.ip_address)

        await SocketConnectorHandler(multiplexer, channel).start(self._adopt)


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


class SocketConnectorHandler(asyncio.Protocol):
    """Pump the data of a channel to and from one end of a socket pair.

    The handler is the ``asyncio.Protocol`` of our end of the pair:

    Socket -> channel:
        ``data_received()`` puts the data into the channel without waiting.
        When the channel's output queue or the remote input queue is under
        water, the channel fires its pause/resume callback and the handler
        stops or restarts reading from the socket. The kernel socket buffer
        then fills up and the application's writes block.

    Channel -> socket:
        A task reads the channel and writes to the transport. When the
        transport's write buffer is over its high-water mark the transport
        calls ``pause_writing()`` and the task stops reading the channel
        until ``resume_writing()``. The channel's input queue then fills up
        and tells the remote side to pause.
    """

    # Read size used to collect the data that is left in the socket after
    # the transport failed; see _salvage_unread().
    _SALVAGE_READ_SIZE = 262144

    def __init__(self, multiplexer: Multiplexer, channel: MultiplexerChannel) -> None:
        """Initialize SocketConnectorHandler."""
        self._multiplexer = multiplexer
        self._channel = channel
        self._loop = asyncio.get_running_loop()
        self._sock: socket.socket | None = None
        self._transport: asyncio.Transport | None = None
        self._connection_lost: asyncio.Future[None] = self._loop.create_future()
        self._drain_waiter: asyncio.Future[None] | None = None
        self._reading_paused = False
        self._protocol_created = False
        self._finished = False

    def _protocol_factory(self) -> SocketConnectorHandler:
        """Return the protocol for our end of the socket pair.

        The event loop calls this right before it creates the transport, so
        from here on the transport is responsible for closing our socket.
        """
        self._protocol_created = True
        return self

    def _pause_resume_reader_callback(self, pause: bool) -> None:
        """Pause or resume reading from the socket on request of the channel."""
        _LOGGER.debug(
            "%s reader for %s (%s)",
            "Pause" if pause else "Resume",
            self._channel.ip_address,
            self._channel.id,
        )
        # Remember the state: the signal can arrive before the transport is
        # connected, connection_made() applies it then.
        self._reading_paused = pause
        transport = self._transport
        if transport is None or transport.is_closing():
            return
        if pause:
            transport.pause_reading()
        else:
            transport.resume_reading()

    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        """Take the transport of our end of the socket pair."""
        if TYPE_CHECKING:
            assert isinstance(transport, asyncio.Transport)
        self._transport = transport
        if self._finished:
            # start() was cancelled while the transport was being set up.
            transport.abort()
        elif self._reading_paused:
            transport.pause_reading()

    def data_received(self, data: bytes) -> None:
        """Forward data from the application to the channel."""
        try:
            self._channel.write_no_wait(data)
        except MultiplexerTransportClose:
            # The peer closed the channel. The channel reader finishes the
            # connection once the data that is on its way to the application
            # is delivered; what the application still sends has no receiver.
            pass
        except (MultiplexerTransportError, RuntimeError):
            # Reading is paused long before the output queue is full, so this
            # is not expected. The data cannot be kept and the stream would
            # have a hole, so the connection ends here.
            _LOGGER.warning(
                "Can't forward data to peer for %s (%s), closing connection",
                self._channel.ip_address,
                self._channel.id,
            )
            if self._transport is not None:
                self._transport.abort()

    def eof_received(self) -> bool:
        """Handle end-of-file from the application.

        Everything the application wrote is in the channel at this point.
        The multiplexer protocol has no half-close, so this ends the
        connection: start() deletes the channel, which queues the CLOSE
        after the data that is still waiting to be sent.
        """
        if self._transport is not None:
            self._transport.abort()
        return False

    def pause_writing(self) -> None:
        """Stop reading the channel, the socket write buffer is full."""
        if self._drain_waiter is None:
            self._drain_waiter = self._loop.create_future()

    def resume_writing(self) -> None:
        """Continue reading the channel, the socket write buffer drained."""
        waiter, self._drain_waiter = self._drain_waiter, None
        if waiter is not None and not waiter.done():
            waiter.set_result(None)

    def connection_lost(self, exc: Exception | None) -> None:
        """Handle the end of our end of the socket pair."""
        if exc is not None:
            _LOGGER.debug(
                "Socket closed for %s (%s): %s",
                self._channel.ip_address,
                self._channel.id,
                exc,
            )
            if not self._finished:
                self._salvage_unread()
        # The transport closes the socket after this call.
        self._sock = None
        if not self._connection_lost.done():
            self._connection_lost.set_result(None)

    def _salvage_unread(self) -> None:
        """Forward what the application wrote before it closed its end.

        A transport that fails stops reading. That happens when we write to
        an application that already closed its socket, for example a server
        that answers an upload with an error and closes without reading the
        rest. Its answer can then still sit unread in our socket; without
        this it would be lost. The amount is limited by the socket buffer.
        """
        if (sock := self._sock) is None:
            return
        channel = self._channel
        try:
            while data := sock.recv(self._SALVAGE_READ_SIZE):
                channel.write_no_wait(data)
        except (
            OSError,
            MultiplexerTransportClose,
            MultiplexerTransportError,
            RuntimeError,
        ):
            # Nothing (more) to read, or nowhere to send it.
            pass

    async def _channel_to_socket(self, transport: asyncio.Transport) -> None:
        """Forward data from the channel to the application."""
        channel = self._channel
        try:
            while not transport.is_closing():
                while (waiter := self._drain_waiter) is not None:
                    await waiter
                transport.write(await channel.read())
        except MultiplexerTransportClose:
            # The peer closed the channel or the multiplexer went away. All
            # data that was queued has been written; close() delivers what
            # is still buffered before it closes the socket.
            _LOGGER.debug("Peer close connection for %s", channel.id)
            transport.close()
        except Exception:
            _LOGGER.exception(
                "Unexpected error while forwarding to the socket for %s (%s)",
                channel.ip_address,
                channel.id,
            )
            transport.abort()

    async def start(
        self,
        adopt: Callable[
            [socket.socket, ipaddress.IPv4Address | ipaddress.IPv6Address],
            Awaitable[None],
        ],
    ) -> None:
        """Start handler."""
        channel = self._channel
        channel.set_pause_resume_reader_callback(self._pause_resume_reader_callback)
        # The application's end, as long as it is ours to close.
        app_sock: socket.socket | None = None
        reader_task: asyncio.Task[None] | None = None
        try:
            try:
                self._sock, app_sock = socket.socketpair()
                self._sock.setblocking(False)
                app_sock.setblocking(False)
                transport, _ = await self._loop.connect_accepted_socket(
                    self._protocol_factory,
                    self._sock,
                )
            except OSError as err:
                _LOGGER.error(
                    "Can't create socket pair for %s (%s): %s",
                    channel.ip_address,
                    channel.id,
                    err,
                )
                return

            reader_task = self._loop.create_task(
                self._channel_to_socket(transport),
                name=f"SocketConnectorReaderTask {channel.ip_address} ({channel.id})",
            )

            try:
                await adopt(app_sock, channel.ip_address)
            except Exception:
                _LOGGER.exception(
                    "Application failed to adopt the connection from %s (%s)",
                    channel.ip_address,
                    channel.id,
                )
                return
            # The application owns its end from here on.
            app_sock = None

            await self._connection_lost
        finally:
            self._finished = True
            if app_sock is not None:
                # Safe if the application closed or detached it already.
                with suppress(OSError):
                    app_sock.close()
            if self._transport is not None:
                # No-op if the transport is closed already.
                self._transport.abort()
            elif not self._protocol_created and self._sock is not None:
                # The event loop never took our end.
                with suppress(OSError):
                    self._sock.close()
                self._sock = None
            # Queues the CLOSE behind the data that is waiting to be sent. If
            # the peer closed the channel this only cleans up.
            self._multiplexer.delete_channel(channel)
            if reader_task is not None:
                await self._stop_reader(reader_task)

    @staticmethod
    async def _stop_reader(reader_task: asyncio.Task[None]) -> None:
        """Cancel the channel reader and wait until it is gone."""
        reader_task.cancel()
        try:
            await reader_task
        except asyncio.CancelledError:
            # Don't swallow our own cancellation
            if (current_task := asyncio.current_task()) and current_task.cancelling():
                raise
