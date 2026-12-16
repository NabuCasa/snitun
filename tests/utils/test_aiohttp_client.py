"""Tests for aiohttp snitun client."""

import ssl
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
from aiohttp import web
import pytest
from pytest_aiohttp import AiohttpServer
import trustme

from snitun.multiplexer.channel import MultiplexerChannel
from snitun.multiplexer.core import Multiplexer
from snitun.multiplexer.transport import ChannelTransport
from snitun.utils.aiohttp_client import SniTunClientAioHttp

from ..client import helpers


async def test_init_client(aiohttp_server: AiohttpServer) -> None:
    """Init aiohttp client for test."""
    app = web.Application()
    server = await aiohttp_server(app)
    client = SniTunClientAioHttp(server.runner, None, "127.0.0.1")

    assert not client.is_connected


async def test_client_stop_no_wait(aiohttp_server: AiohttpServer) -> None:
    """Test that we do not wait if wait is not passed to the stop."""
    app = web.Application()
    server = await aiohttp_server(app)
    client = SniTunClientAioHttp(server.runner, None, "127.0.0.1")
    await client.stop()
    await client.stop(wait=True)
    assert not client.is_connected


async def test_client_connect_with_protocol_version() -> None:
    """Test connecting with a custom protocol version."""
    mock_client_peer = MagicMock()
    mock_client_peer.start = AsyncMock()
    mock_client_peer.is_connected = False

    mock_connector = MagicMock()

    mock_runner = MagicMock()
    mock_runner.server = MagicMock()

    with (
        patch("snitun.utils.aiohttp_client.ClientPeer", return_value=mock_client_peer),
        patch(
            "snitun.utils.aiohttp_client.TransportConnector",
            return_value=mock_connector,
        ),
    ):
        client = SniTunClientAioHttp(mock_runner, None, "127.0.0.1")

        await client.start()
        await client.connect(
            fernet_key=b"test_token",
            aes_key=b"0" * 32,
            aes_iv=b"0" * 16,
        )

        mock_client_peer.start.assert_called_once()
        args = mock_client_peer.start.call_args
        assert "protocol_version" in args.kwargs
        assert args.kwargs["protocol_version"] == 0  # DEFAULT_PROTOCOL_VERSION

        mock_client_peer.start.reset_mock()
        await client.connect(
            fernet_key=b"test_token",
            aes_key=b"0" * 32,
            aes_iv=b"0" * 16,
            protocol_version=0,
        )

        mock_client_peer.start.assert_called_once()
        args = mock_client_peer.start.call_args
        assert "protocol_version" in args.kwargs
        assert args.kwargs["protocol_version"] == 0


async def test_update_ssl_context_before_start(aiohttp_server: AiohttpServer) -> None:
    """Test that a context set before start is used by the connector."""
    app = web.Application()
    server = await aiohttp_server(app)
    initial_context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    new_context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    client = SniTunClientAioHttp(server.runner, initial_context, "127.0.0.1")

    client.update_ssl_context(new_context)
    await client.start()
    try:
        assert client._connector is not None
        assert client._connector.ssl_context is new_context
    finally:
        await client.stop()


async def test_update_ssl_context_applies_to_new_connections(
    multiplexer_client: Multiplexer,
    multiplexer_server: Multiplexer,
    snitun_client_aiohttp: SniTunClientAioHttp,
    client_ssl_context: ssl.SSLContext,
) -> None:
    """Test that a new certificate is served without dropping open connections."""
    assert snitun_client_aiohttp._connector is not None
    multiplexer_client._new_connections = snitun_client_aiohttp._connector.handler

    new_authority = trustme.CA()
    new_server_context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    new_authority.issue_cert("localhost").configure_cert(new_server_context)
    new_client_context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    new_authority.configure_trust(new_client_context)

    transport_creation_calls = 0

    def _count_transport(
        channel: MultiplexerChannel,
        multiplexer: Multiplexer,
    ) -> ChannelTransport:
        nonlocal transport_creation_calls
        transport_creation_calls += 1
        return ChannelTransport(channel, multiplexer)

    async with aiohttp.ClientSession(
        connector=helpers.ChannelConnector(multiplexer_server, client_ssl_context),
    ) as existing_session:
        with patch.object(helpers, "ChannelTransport", _count_transport):
            response = await existing_session.get("https://localhost:4242/")
            assert response.status == 200
            await response.read()

            snitun_client_aiohttp.update_ssl_context(new_server_context)
            assert snitun_client_aiohttp._connector.ssl_context is new_server_context

            # The open connection keeps its TLS session with the previous certificate
            response = await existing_session.get("https://localhost:4242/")
            assert response.status == 200
            assert await response.read() == b"Hello world"

        assert transport_creation_calls == 1

    # New connections are served with the new certificate
    async with aiohttp.ClientSession(
        connector=helpers.ChannelConnector(multiplexer_server, client_ssl_context),
    ) as old_trust_session:
        with pytest.raises(aiohttp.ClientError, match="CERTIFICATE_VERIFY_FAILED"):
            await old_trust_session.get("https://localhost:4242/")

    async with aiohttp.ClientSession(
        connector=helpers.ChannelConnector(multiplexer_server, new_client_context),
    ) as new_trust_session:
        response = await new_trust_session.get("https://localhost:4242/")
        assert response.status == 200
        assert await response.read() == b"Hello world"
