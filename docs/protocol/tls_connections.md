# TLS connections

This document specifies how the server handles inbound TLS connections from
end users, routes them to the correct client, and the TLS version requirements
that apply.

## Overview

The server acts as an **SNI proxy** — it accepts TLS connections from end
users on its public-facing port but never terminates them. Instead, it reads
the Server Name Indication (SNI) extension from the TLS ClientHello message to
determine which client should receive the connection, then bridges the raw TCP
bytes through a multiplexed
[channel](architecture.md#channel-state-machine).

TLS termination happens end-to-end between the end user and the client. The
server has no access to the plaintext content of the connection and does not
need TLS certificates for the proxied hostnames.

```mermaid
sequenceDiagram
    participant U as End User
    participant S as Server
    participant C as Client

    U->>S: TCP connect (port 443)
    U->>S: TLS ClientHello (SNI: device.example.com)
    S->>S: Extract SNI hostname
    S->>S: Look up client for hostname

    alt Client found
        S->>C: New frame (channel ID, caller IP)
        S->>C: Data frame (ClientHello bytes)
        Note over U,C: TLS handshake completes end-to-end
        C->>S: Data frame (ServerHello + certificate + …)
        S->>U: TLS handshake response bytes
        Note over U,C: Encrypted application data flows bidirectionally
        U->>S: TLS application data
        S->>C: Data frame
        C->>S: Data frame
        S->>U: TLS application data
    else No matching client
        S--xU: Close TCP connection
    end
```

## SNI routing

When a new TCP connection arrives on the public-facing port, the server steers
it to the correct client through the following steps:

1. **Read the ClientHello** — Read TLS records from the TCP connection until
   the full ClientHello handshake message and its extensions are available. A
   ClientHello may span multiple TLS records.
2. **Parse the SNI extension** — Parse only enough of the ClientHello to
   locate the Server Name Indication extension. This extension contains the
   hostname the end user is trying to reach. No other extensions need to be
   inspected.
3. **Look up the client** — Match the SNI hostname against the registry of
   connected clients. Each client registered a primary hostname and optional
   aliases through its [token](handshake.md#token-payload).
4. **Open a channel** — If a matching client is found, generate a new 16-byte
   channel ID, record the caller's IP address, and send a
   [`New` frame](frame.md#new-0x01) to the client.
5. **Forward the ClientHello** — The bytes already read from the end user (the
   raw ClientHello) are sent as the first [`Data` frame](frame.md#data-0x02)
   on the new channel. The client needs the complete ClientHello to perform the
   TLS handshake.
6. **Bridge traffic** — From this point on, the server forwards bytes
   bidirectionally between the end user's TCP connection and the multiplexed
   channel. All bytes are opaque to the server.
7. **Tear down** — When either side closes the connection, the server sends a
   [`Close` frame](frame.md#close-0x04) on the channel (or closes the TCP
   connection to the end user if the close originated from the client).

### Routing failures

The server closes the TCP connection when any of the following occur:

| Condition             | Response         | Reason                                                                                                                                       |
| --------------------- | ---------------- | -------------------------------------------------------------------------------------------------------------------------------------------- |
| Malformed ClientHello | Close TCP socket | The data received is not a valid TLS ClientHello message, so the peer may not speak TLS at all.                                              |
| Missing SNI           | Close TCP socket | The ClientHello is valid but does not contain an SNI extension.                                                                              |
| No matching client    | Close TCP socket | No client is currently connected for the given hostname or any of its aliases. This includes [ECH](#encrypted-client-hello-ech) connections. |

The server sends nothing before closing. It never emits TLS bytes of its own —
it reads the ClientHello and forwards the stream opaquely, so the close is the
whole response.

## TLS version requirements

The end-to-end TLS connection between the end user and the client should use a
modern TLS version. The client's TLS stack should be configured as follows:

| Version | Status   | Notes                                                           |
| ------- | -------- | --------------------------------------------------------------- |
| TLS 1.3 | Required | Preferred version. Must be offered and supported.               |
| TLS 1.2 | Fallback | Accepted for end users that do not support TLS 1.3.             |
| TLS 1.1 | Rejected | Must be refused. These versions have known security weaknesses. |
| TLS 1.0 | Rejected | Must be refused. These versions have known security weaknesses. |
| SSL 3.0 | Rejected | Must be refused. These versions have known security weaknesses. |

The server does not enforce these requirements — it forwards TLS bytes
opaquely and cannot inspect the negotiated version. Enforcement is the
responsibility of the client's TLS stack.

## Security considerations

### SNI is transmitted in plaintext

The SNI extension in the TLS ClientHello is not encrypted. The hostname the
end user is connecting to is visible to any observer on the network path
between the end user and the server. The server relies on this plaintext
hostname to perform routing. This does not introduce additional exposure
beyond what standard TLS already reveals.

### Encrypted Client Hello (ECH)

Encrypted Client Hello (ECH) is an extension for TLS 1.3 that encrypts the SNI
and other sensitive extensions inside the ClientHello.

**The protocol does not support ECH.** An ECH-enabled ClientHello still
carries a cleartext outer SNI — the `public_name` from the ECH configuration —
which the server can read normally. However, this outer SNI is a generic name
used for ECH key discovery, not the real destination hostname, which is
encrypted in the inner ClientHello. The server routes based on the outer SNI,
which will not match any registered client, so the connection is closed as a
normal routing failure.

### Connections per client

Each client maintains a single persistent TCP connection to the server. All
TLS connections routed to that client are multiplexed as channels over this
single connection. This has several implications:

- **Throughput ceiling** — The aggregate bandwidth of all concurrent TLS
  connections to a single client is bounded by the throughput of the
  underlying TCP connection.
- **Head-of-line blocking** — TCP guarantees in-order delivery. If a packet is
  lost on the multiplexer connection, all channels stall until retransmission
  completes, even channels whose data was not affected.
- **Channel limits** — Implementations should define a maximum number of
  concurrent channels per client. Without a limit, a flood of incoming TLS
  connections could exhaust memory or processing capacity on either the
  server or the client.
- **Flow control** — [Protocol v1](architecture.md#protocol-versions) provides
  per-channel flow control through `Pause` and `Resume` frames. This prevents
  a fast end user from overwhelming a slow client by allowing the client to
  signal back-pressure on individual channels. Protocol v0 has no flow control
  and is more susceptible to buffer exhaustion.

### ClientHello parsing limits

The server must bound the amount of data it reads while waiting for a complete
ClientHello. Without a limit, a malicious end user could send an unbounded
stream of bytes that never forms a valid ClientHello, consuming server memory
and holding the connection open indefinitely. Implementations should enforce:

- A **maximum ClientHello size** — Reject connections where the ClientHello
  exceeds a reasonable threshold (typical ClientHello messages are under 1 KB,
  but extensions such as ECH or post-quantum key shares can increase this).
- A **read timeout** — Close connections that do not deliver a complete
  ClientHello within a bounded time, measured from the moment the connection is
  accepted rather than from its first byte.
- A **maximum record count** — A ClientHello cut into many tiny TLS records
  can cost significant CPU while staying under the byte limit.

### Connection exhaustion

The public-facing port is exposed to the internet and subject to abuse.
Implementations should protect against connection exhaustion through:

- **Connection rate limiting** — Limit the rate of new TCP connections and the
  number of concurrent connections from a single source address, for example
  with a firewall in front of the server. Clients and end users connect to the
  same port, and carrier-grade NAT puts many of both behind one public
  address, so size such limits for the largest legitimate group behind one
  address.
- **Total connection limits** — Bound the total number of concurrent pending
  connections (those that have connected but not yet completed SNI routing).
- **Timeouts at every stage** — Apply timeouts to the ClientHello read, the
  channel open, and the initial data exchange.
