# Architecture

SniTun provides secure remote access without opening inbound ports. A client
connects outbound to the server over a single persistent TCP connection. That
connection carries many independent logical channels — one per proxied TLS
connection — using encrypted [frames](frame.md). External users connect to the
server with standard TLS; the server inspects the SNI header to identify the
target hostname and routes the connection to the correct client through a new
multiplexed channel.

This specification covers protocol versions 0 and 1 with the `aes-cbc` cipher.

## Terminology

| Term           | Also called (SniTun code) | Description                                                                                                                                                   |
| -------------- | ------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Client         | Tunnel client             | A backend service that opens a persistent, multiplexed TCP connection to the server. It receives proxied TLS traffic and terminates it locally.               |
| Server         | SniTun server             | The public-facing server that accepts connections from both clients and end users, reads the SNI of each TLS connection and routes it to the matching client. |
| Session master | Token issuer              | An external, trusted service that authenticates clients and issues the [token](handshake.md#token-payload) they present to the server.                        |
| Multiplexer    | Multiplexer               | The framing layer on the TCP connection between a client and the server. A single TCP socket carries many logical channels, each identified by a 16-byte ID.  |
| TLS connection | External connection       | An inbound TLS connection from an end user. The server forwards the TLS stream opaquely and never terminates it.                                              |
| Channel        | Multiplexer channel       | A single logical stream inside the multiplexer corresponding to one proxied TLS connection.                                                                   |
| Frame          | Message                   | A single unit of data sent on the multiplexer: a 32-byte encrypted header followed by an optional payload. See the [frame specification](frame.md).           |
| Handshake      | Challenge/Response        | The token exchange and AES challenge/response that authenticate a client before the multiplexer starts. See the [handshake specification](handshake.md).      |
| Token          | Fernet token              | A Fernet-encrypted blob issued by the session master that carries the client's hostname, AES key, AES IV, protocol version and expiry.                        |

## Connection lifecycle

The diagram below shows the complete lifecycle of a client connection, from
the initial handshake through normal operation to teardown.

```mermaid
sequenceDiagram
    participant C as Client
    participant S as Server
    participant U as End User (TLS client)

    Note over C,S: Handshake (see Handshake specification)
    C->>S: TCP connect
    C->>S: Fernet token
    S->>C: Encrypted challenge
    C->>S: Encrypted answer
    Note over C,S: Handshake complete — multiplexer active

    Note over C,S: Normal operation — multiplexed frames
    loop Keepalive
        C->>S: Ping frame
        S->>C: Pong frame
    end

    U->>S: TLS ClientHello (SNI: device.example.com)
    S->>S: Parse SNI, look up client
    S->>C: New frame (channel ID, caller IP)
    U->>S: TLS traffic
    S->>C: Data frame (channel ID, TLS bytes)
    C->>S: Data frame (channel ID, TLS bytes)
    S->>U: TLS traffic

    alt Either side closes
        S->>C: Close frame (channel ID)
    end
```

The handshake is summarized above as a single block. See the
[handshake specification](handshake.md) for the full two-phase sequence
diagram and protocol details.

Once the handshake completes, the connection enters normal operating mode. All
communication uses the multiplexer frame format described in the
[frame specification](frame.md). Key points:

- **All new channels originate from the server.** The client never sends a
  frame of type `New`. When an external TLS connection arrives for a hostname
  that a client has registered, the server generates a channel ID and sends a
  frame of type `New` to that client.
- **Data flows bidirectionally.** Either side can send frames of type `Data`
  on an open channel.
- **Either side can close a channel.** A frame of type `Close` from either end
  tears down the channel.
- **Ping/Pong is independent of channels.** Each keepalive exchange uses a
  random channel ID that does not correspond to any open channel. The
  multiplexer handles `Ping` frames directly without routing them to a channel.

## Keepalive

Either side may send a `Ping`, and the other side must answer it with a `Pong`
carrying the same channel ID (see [Ping](frame.md#ping-0x08)). A side that
stops answering can be declared dead by the other.

The client pings every 50 seconds, whether or not there is traffic, and closes
the connection if no `Pong` arrives within 90 seconds. It sends one `Ping` and
waits for the `Pong` before sending another. A server that does not answer the
client's `Ping` therefore loses every client connection, busy or idle.

A server may also send `Ping`s of its own to detect half-open client
connections. When it does, its deadline for the answer should sit above the
client's own windows, so the two sides do not race to declare each other dead.

## SNI routing

When the server receives a new TCP connection on its public-facing port, it
must determine which client should handle the connection. This is done by
inspecting the TLS ClientHello message before any TLS negotiation takes place.
See [TLS connections](tls_connections.md) for the details.

1. **Read the ClientHello** — The server reads TLS records from the new TCP
   connection until it has enough data to parse the ClientHello handshake
   message and its extensions. The ClientHello may span multiple TLS records.
2. **Parse the ClientHello** — The server parses just enough of the
   ClientHello to locate the Server Name Indication (SNI) extension. This
   extension contains the hostname the end user is trying to reach.
3. **Look up the client** — The server matches the SNI hostname against its
   registry of connected clients. Each client registered a hostname (and
   optional aliases) through its token during the handshake.
4. **Open a channel** — If a matching client is found, the server generates a
   new 16-byte channel ID, records the caller's IP address, and sends a `New`
   frame to the client.
5. **Bridge traffic** — From this point on, all bytes from the end user's TCP
   connection are wrapped in `Data` frames and sent to the client on this
   channel. Bytes from the client on this channel are forwarded back to the end
   user. The server performs SNI inspection only, not TLS termination — it
   forwards the encrypted stream opaquely without decrypting it.
6. **No match** — If no client is registered for the SNI hostname, the server
   closes the TCP connection.
7. **No SNI** — If the ClientHello is malformed, the SNI extension is missing,
   or the hostname cannot be extracted, the server closes the TCP connection.

The server does not need a TLS certificate for the proxied hostnames. The TLS
handshake happens end-to-end between the end user and the client.

## Channel state machine

Each channel progresses through a defined set of states. The state determines
which frame types are valid. The two protocol versions have different state
machines.

### Protocol v0

```mermaid
stateDiagram-v2
    [*] --> Open: New

    state Open {
        [*] --> Receiving
        Receiving --> Receiving: Data
    }

    Open --> Closed: Close
    Closed --> [*]
```

| State  | Valid incoming frames | Description                                                      |
| ------ | --------------------- | ---------------------------------------------------------------- |
| Open   | `Data`, `Close`       | Channel is active. `Data` frames flow freely in both directions. |
| Closed | None                  | Channel is torn down. Both sides release resources.              |

`Pause` and `Resume` are not part of v0.

### Protocol v1

Protocol v1 adds flow control with `Pause` and `Resume` frames.

```mermaid
stateDiagram-v2
    [*] --> Open: New

    state Open {
        [*] --> Receiving
        Receiving --> Receiving: Data
    }

    Open --> Paused: Pause
    Open --> Closed: Close

    state Paused {
        [*] --> Waiting
        Waiting --> Waiting: Data (in-flight)
    }

    Paused --> Open: Resume
    Paused --> Closed: Close

    Closed --> [*]
```

| State  | Valid incoming frames     | Description                                                                                                                                                                                                                                       |
| ------ | ------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Open   | `Data`, `Pause`, `Close`  | Channel is active. `Data` frames flow freely in both directions.                                                                                                                                                                                  |
| Paused | `Data`, `Resume`, `Close` | Back-pressure is applied. The paused side must stop sending `Data` frames on this channel until it receives a `Resume`. **Note:** `Data` frames that were in flight before the sender received the `Pause` may still arrive and must be accepted. |
| Closed | None                      | Channel is torn down. Both sides release resources associated with the channel ID.                                                                                                                                                                |

### Notes

- **`New` is not a state transition for the client** — the client receives a
  `New` frame and creates the channel directly in the Open state.
- **`Pause` and `Resume` are directional** — each side of the channel has its
  own flow-control state. One side can be paused while the other is sending
  freely. The diagrams above show the states from one side's perspective.
- **Close is always valid** — either side can send a frame of type `Close` at
  any time, regardless of the current state. This ensures channels can always
  be torn down, even if the other side is misbehaving.

### Frames the state machines do not allow

- **`Data`, `Close`, `Pause` or `Resume` for a channel that is not open** —
  dropped, and the connection stays open. A side forgets a channel once it has
  closed it, while frames the other side sent before it learned of the close
  are still on their way, so these arrive in normal operation.
- **`Pause` or `Resume` on a v0 connection** — not defined in v0; a receiver
  should drop them and keep the connection open.
- **`New` from the client** — a protocol violation, since only the server
  opens channels.
- **A header that cannot be decoded** — a header of a type the receiver does
  not know, a `Data` header declaring no payload, or a header of any other type
  declaring one. Once one header is wrong the receiver cannot reliably tell
  where the next frame begins, so closing the connection is the safe response.

## Protocol versions

The protocol version is embedded in the token payload as `protocol_version`
and applies to the entire lifetime of the client connection. The server
operates in the mode declared by each client's token.

### Version 0

The original protocol. Supports four frame types: `New`, `Data`, `Close`, and
`Ping`. There is no flow control — a fast sender can overwhelm a slow
receiver's buffers.

### Version 1

Adds flow control through two new frame types: `Pause` and `Resume`. A `Pause`
frame signals the other side to stop sending `Data` frames on that channel. A
`Resume` frame lifts the restriction. The protocol does not prescribe when to
send these frames — that decision is left to the implementation. SniTun uses
high/low watermarks on a per-channel buffer to trigger `Pause` and `Resume`
respectively.

### Versioning rules

- The client is responsible for the `protocol_version` in the token it
  requests. If no `protocol_version` is provided, the server must assume
  protocol version 0.
- The server side must always be updated first when incrementing the protocol
  version, as the client assumes that the server supports the version it was
  issued.
- When new frame types are added to the multiplexer, the protocol version must
  be incremented.
- Both ends of a connection must agree on the protocol version. The version is
  symmetric for the lifetime of the connection.

## Further reading

- [Handshake specification](handshake.md) — full details on the two-phase
  authentication and cipher setup.
- [Frame specification](frame.md) — header layout, encryption, and the
  complete reference for each frame type.
- [TLS connections](tls_connections.md) — how inbound TLS connections are
  routed to clients.
