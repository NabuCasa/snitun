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

## Configuration via environment variables

The following environment variables, which, to be effective, must be set before importing this package, are available to override internal defaults:

- `MULTIPLEXER_INCOMING_QUEUE_MAX_BYTES_CHANNEL` - The maximum number of bytes allowed in the incoming queue for each multiplexer channel.
- `MULTIPLEXER_INCOMING_QUEUE_MAX_BYTES_CHANNEL_V0` - The maximum number of bytes allowed in the incoming queue for protocol version 0 channels (default: 256MB, larger than standard channels since v0 lacks flow control).
- `MULTIPLEXER_INCOMING_QUEUE_LOW_WATERMARK` - The low watermark threshold, in bytes, for the incoming queue for each multiplexer channel.
- `MULTIPLEXER_INCOMING_QUEUE_HIGH_WATERMARK` - The high watermark threshold, in bytes, for the incoming queue for each multiplexer channel.
- `MULTIPLEXER_OUTGOING_QUEUE_MAX_BYTES_CHANNEL` - The maximum number of bytes allowed in the outgoing queue for the multiplexer channel.
- `MULTIPLEXER_OUTGOING_QUEUE_LOW_WATERMARK` - The low watermark threshold, in bytes, for the outgoing queue for each multiplexer channel.
- `MULTIPLEXER_OUTGOING_QUEUE_HIGH_WATERMARK` - The high watermark threshold, in bytes, for the outgoing queue for each multiplexer channel.
