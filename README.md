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
- `SocketConnector(adopt)` hands the connection to the application as a socket, for servers that do their own socket I/O and TLS.

### SocketConnector

For every connection `SocketConnector` creates a `socket.socketpair()`, awaits `adopt(sock, ip_address)` with one end and the IP address of the remote client, and pumps the bytes between the other end and the multiplexer channel. The bytes are not touched: the application receives the TLS stream of the remote client and terminates TLS itself.

```python
import asyncio
import socket
from ipaddress import IPv4Address, IPv6Address

from snitun.client.client_peer import ClientPeer
from snitun.client.connector import SocketConnector


async def adopt(sock: socket.socket, ip_address: IPv4Address | IPv6Address) -> None:
    # A server with native I/O takes the socket here, for example
    # wirehawk: server.adopt_connection(listener, sock, remote_address=...)
    # With plain asyncio:
    await asyncio.get_running_loop().connect_accepted_socket(
        protocol_factory, sock, ssl=ssl_context
    )


client = ClientPeer("snitun.example.com")
await client.start(SocketConnector(adopt), fernet_token, aes_key, aes_iv)
```

- `sock` is a connected, non-blocking stream socket. It is not a TCP socket, so `getpeername()` says nothing about the client; use `ip_address`.
- When `adopt` returns, the application owns the socket and has to close it. When `adopt` raises, SniTun closes the socket, drops that connection and logs the error; other connections are not affected.
- Closing the socket ends the connection. What the application wrote before is still sent. To refuse a connection, close the socket in `adopt`.
- When the remote client closes the connection, or the connection to the SniTun server is lost, the application first reads the data that already arrived and then end-of-file (or a connection reset, if data it wrote was not forwarded yet).
- There is no half-close: `shutdown(SHUT_WR)` ends the connection like a close does, and data of the client that the application did not read yet is discarded.
- Flow control works in both directions, so a slow reader on either side holds back the writer on the other side instead of filling memory.

## Configuration via environment variables

The following environment variables, which, to be effective, must be set before importing this package, are available to override internal defaults:

- `MULTIPLEXER_INCOMING_QUEUE_MAX_BYTES_CHANNEL` - The maximum number of bytes allowed in the incoming queue for each multiplexer channel.
- `MULTIPLEXER_INCOMING_QUEUE_MAX_BYTES_CHANNEL_V0` - The maximum number of bytes allowed in the incoming queue for protocol version 0 channels (default: 256MB, larger than standard channels since v0 lacks flow control).
- `MULTIPLEXER_INCOMING_QUEUE_LOW_WATERMARK` - The low watermark threshold, in bytes, for the incoming queue for each multiplexer channel.
- `MULTIPLEXER_INCOMING_QUEUE_HIGH_WATERMARK` - The high watermark threshold, in bytes, for the incoming queue for each multiplexer channel.
- `MULTIPLEXER_OUTGOING_QUEUE_MAX_BYTES_CHANNEL` - The maximum number of bytes allowed in the outgoing queue for the multiplexer channel.
- `MULTIPLEXER_OUTGOING_QUEUE_LOW_WATERMARK` - The low watermark threshold, in bytes, for the outgoing queue for each multiplexer channel.
- `MULTIPLEXER_OUTGOING_QUEUE_HIGH_WATERMARK` - The high watermark threshold, in bytes, for the outgoing queue for each multiplexer channel.
