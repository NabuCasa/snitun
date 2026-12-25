# SniTun

End-to-End encryption with SNI proxy on top of a TCP multiplexer

## Connection flow

```mermaid
sequenceDiagram
    participant E as Endpoint
    participant C as Client
    participant M as Session Master
    participant S as SniTun
    participant D as Device

    Note over C,M: Trusted connection
    C->>M: Auth / config
    M-->>C: Fernet token

    Note over C,S: Insecure connection
    C->>S: Fernet token
    S->>C: Challenge (AES/CBC)
    C->>S: Response (AES/CBC)

    Note over C,S: Client enters multiplexer mode
    D->>S: External connection (TLS / SNI)
    S->>C: Forward over multiplexer (AES/CBC)
    C->>E: Open local connection

    Note over E,D: End-to-end SSL (trusted connection)
```

## Protocol

The protocol is specified in [`docs/protocol`](docs/protocol):

- [Architecture](docs/protocol/architecture.md) — terminology, connection lifecycle, keepalive, channel state machines and protocol versions.
- [Handshake](docs/protocol/handshake.md) — the Fernet token, its payload, and the AES challenge/response.
- [Frame](docs/protocol/frame.md) — the multiplexer header layout, encryption and frame types.
- [TLS connections](docs/protocol/tls_connections.md) — SNI routing of inbound TLS connections.

Note: SniTun server does not perform any user authentication! Holding a valid token issued by the session master is what authorizes a client.

## Server

The server in [`snitun/server`](snitun/server) is a test server and reference implementation. It is not recommended for production use; see its [README](snitun/server/README.md).

## Client connectors

A connector decides what the client does with a connection that arrives over the multiplexer. All of them accept an optional `AccessList` and are passed to `ClientPeer.start()`; they live in [`snitun/client/connector.py`](snitun/client/connector.py).

- `EndpointConnector(end_host, end_port)` forwards the connection to another `IP:port` over plain TCP.
- `TransportConnector(protocol_factory, ssl_context)` terminates TLS inside SniTun and connects an `asyncio.Protocol` (for example an aiohttp `RequestHandler`) directly to the channel. `SniTunClientAioHttp` is built on it.
- `ProtocolConnector(connect)` hands the connection to an `asyncio.Protocol` of the application as raw bytes, for servers that terminate TLS themselves and can serve a connection from memory.

### ProtocolConnector

For every connection `ProtocolConnector` awaits `connect(ip_address)` with the IP address of the remote client. It returns an `asyncio.Protocol`, and SniTun connects it to an `asyncio.Transport` over the multiplexer channel. There is no socket and no TLS layer in between: `data_received()` gets the TLS stream of the remote client as it is, and what the protocol writes goes back to the client unchanged. Neither side needs to know the other; the contract is the one of asyncio protocols and transports.

```python
import asyncio
from ipaddress import IPv4Address, IPv6Address

from snitun.client.client_peer import ClientPeer
from snitun.client.connector import ProtocolConnector


class Connection(asyncio.Protocol):
    """One connection of a remote client, here an echo of the raw bytes."""

    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        self.transport = transport  # peer: transport.get_extra_info("peername")

    def data_received(self, data: bytes) -> None:
        self.transport.write(data)

    def pause_writing(self) -> None: ...  # stop writing until resume_writing()

    def resume_writing(self) -> None: ...

    def connection_lost(self, exc: Exception | None) -> None: ...


async def connect(ip_address: IPv4Address | IPv6Address) -> asyncio.Protocol:
    # A server that serves connections from memory returns its protocol here.
    return Connection()


client = ClientPeer("snitun.example.com")
await client.start(ProtocolConnector(connect), fernet_token, aes_key, aes_iv)
```

- The protocol gets `connection_made(transport)`, `data_received(data)` in order, and `connection_lost(exc)` exactly once, whoever ended the connection. `exc` is `None` unless the protocol itself failed. Everything is called on the event loop's thread.
- `eof_received()` is never called and `transport.can_write_eof()` is `False`. The multiplexer has no half-close: when the remote client is done, the connection is lost.
- When `connect` raises, SniTun closes that connection and logs the error; other connections are not affected.
- `transport.close()` ends the connection. What was written before is still sent. `transport.abort()` does the same.
- Flow control works in both directions. `pause_writing()` tells the protocol that the channel cannot take more for now; a protocol that keeps writing far beyond that (12 MiB by default) loses the connection. After `transport.pause_reading()` no data is delivered and the remote side is held back instead of filling memory.
- `transport.get_extra_info("peername")` is `(ip_address, 0)`; the port of the remote client is not known.

The full contract is in the docstring of `ProtocolConnector`.

## Configuration via environment variables

The following environment variables, which, to be effective, must be set before importing this package, are available to override internal defaults:

- `MULTIPLEXER_INCOMING_QUEUE_MAX_BYTES_CHANNEL` - The maximum number of bytes allowed in the incoming queue for each multiplexer channel.
- `MULTIPLEXER_INCOMING_QUEUE_MAX_BYTES_CHANNEL_V0` - The maximum number of bytes allowed in the incoming queue for protocol version 0 channels (default: 256MB, larger than standard channels since v0 lacks flow control).
- `MULTIPLEXER_INCOMING_QUEUE_LOW_WATERMARK` - The low watermark threshold, in bytes, for the incoming queue for each multiplexer channel.
- `MULTIPLEXER_INCOMING_QUEUE_HIGH_WATERMARK` - The high watermark threshold, in bytes, for the incoming queue for each multiplexer channel.
- `MULTIPLEXER_OUTGOING_QUEUE_MAX_BYTES_CHANNEL` - The maximum number of bytes allowed in the outgoing queue for the multiplexer channel.
- `MULTIPLEXER_OUTGOING_QUEUE_LOW_WATERMARK` - The low watermark threshold, in bytes, for the outgoing queue for each multiplexer channel.
- `MULTIPLEXER_OUTGOING_QUEUE_HIGH_WATERMARK` - The high watermark threshold, in bytes, for the outgoing queue for each multiplexer channel.
