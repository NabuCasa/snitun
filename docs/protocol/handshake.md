# Handshake

When a client connects to the server it must complete a two-phase handshake
before traffic can flow. The phases are:

1. **Token exchange** — the client sends a Fernet-encrypted authentication
   token.
2. **Challenge/response** — the server verifies the client possesses the AES
   key embedded in the token.

If either phase fails the server closes the TCP connection.

## Sequence diagram

```mermaid
sequenceDiagram
    participant C as Client
    participant S as Server

    Note over C,S: Phase 1 — Token Exchange
    C->>S: TCP connect
    C->>S: Send Fernet token (raw bytes)
    S->>S: Decrypt Fernet token
    S->>S: Parse JSON payload
    S->>S: Validate expiration timestamp
    alt Token invalid or expired
        S--xC: Close connection
    end

    Note over C,S: Phase 2 — Challenge/Response
    S->>S: Generate 32-byte random challenge
    S->>C: Send AES-CBC encrypt(challenge)
    C->>C: Decrypt → recover challenge
    C->>C: answer = SHA-256(challenge)
    C->>S: Send AES-CBC encrypt(answer)
    S->>S: Decrypt → recover answer
    S->>S: Verify answer == SHA-256(challenge)
    alt Challenge failed
        S--xC: Close connection
    end

    Note over C,S: Handshake complete
```

## Phase 1 — Token exchange

### Token generation

Tokens are created ahead of time by a **session master**, an external trusted
service that authenticates the client. The client sends its AES key and IV to
the session master over a trusted connection and receives the token in return.
The session master and the server share one or more Fernet keys, so the server
can decrypt tokens it has never seen before.

The server does not perform any user authentication itself: holding a valid
token is what authorizes a client.

### Token payload

The token payload is a JSON object encrypted with Fernet:

```json
{
  "valid": 1735689600,
  "hostname": "my-device.ui.nabu.casa",
  "aes_key": "hex-encoded 32-byte AES-256 key",
  "aes_iv": "hex-encoded 16-byte initialization vector",
  "protocol_version": 1,
  "alias": ["home.example.org"]
}
```

| Field              | Type     | Description                                                                                                                                    |
| ------------------ | -------- | ---------------------------------------------------------------------------------------------------------------------------------------------- |
| `valid`            | number   | Unix timestamp (UTC), in seconds, after which the token is expired. Integer or float: an issuer that derives it from a datetime sends a float. |
| `hostname`         | string   | The primary public hostname (matched against the TLS SNI) that routes TLS connections to this client.                                          |
| `aes_key`          | string   | 32-byte AES-256 key, hex-encoded (64 hex characters).                                                                                          |
| `aes_iv`           | string   | 16-byte CBC initialization vector, hex-encoded (32 hex characters).                                                                            |
| `protocol_version` | integer  | Optional. Protocol version, `0` or `1`. The server assumes `0` when absent.                                                                    |
| `alias`            | string[] | Optional. Additional hostnames that route to this same client.                                                                                 |
| `cipher`           | string   | Optional. Multiplexer cipher. Only `aes-cbc`, the default when absent, is defined here.                                                        |

### Fernet encryption

The JSON payload is serialized to bytes and encrypted using
[Fernet](https://github.com/fernet/spec/blob/master/Spec.md). When multiple
keys are configured the token is encrypted with the first key. During
decryption the server tries each key in order until one succeeds, enabling
seamless key rotation.

Fernet provides **authenticated encryption**: it uses AES-128-CBC for
confidentiality and HMAC-SHA256 for integrity. A tampered or forged token will
fail decryption.

### Token transmission

The client sends the Fernet token as raw bytes immediately after the TCP
connection is established. There is no framing around the token — no length
prefix and no delimiter. The client sends nothing after its token until the
challenge arrives.

Without a length or a delimiter, the only proof that a token is complete is a
decryption that succeeds. A server can use the token's shape to decide when an
attempt is worth making: a token is base64url text with `=` padding, and
decodes to `57 + 16k` bytes for some `k ≥ 1` — a version byte, an 8-byte
timestamp, a 16-byte IV, a ciphertext of whole AES blocks and a 32-byte HMAC.
A server should bound how many bytes it reads while waiting for a complete
token.

### Token validation

On the server side, validation proceeds as follows:

1. **Decrypt** — Try each configured Fernet key in order. If none succeeds
   (wrong key, corrupted data, or HMAC mismatch) the token is rejected.
2. **Parse** — Parse the decrypted bytes as JSON. If parsing fails the token
   is rejected.
3. **Check expiration** — Compare the `valid` timestamp against the current
   UTC time. If the token has expired it is rejected.
4. **Extract credentials** — Read `hostname`, `aes_key` (decoded from hex to
   32 raw bytes), `aes_iv` (decoded from hex to 16 raw bytes),
   `protocol_version` (defaults to `0` when absent), and `alias` (defaults to
   an empty list when absent).

A rejected token causes the connection to be closed.

## Phase 2 — Challenge/response

The challenge/response proves that the client possesses the same AES key and
IV that the server extracted from the token, without transmitting the key
itself. Both sides use **AES-256 in CBC mode** with the key and IV from the
token payload.

### AES-CBC encryption context

Before the challenge begins both sides initialize an AES-256-CBC cipher with
the key and IV from the token. Each side maintains separate encryption and
decryption states.

These states are **carried for the lifetime of the connection**. CBC mode
chains each block's ciphertext into the next operation, so the IV from the
token is only used for the very first block. After that, the running CBC state
serves as the evolving IV. Neither side resets or re-initializes the cipher
after the handshake.

### Server sends the challenge

1. Generate a **32-byte cryptographically random challenge**.
2. Encrypt `challenge` with AES-CBC → **32 bytes of ciphertext** (exactly two
   AES blocks, no padding needed).
3. Send the 32 bytes of ciphertext to the client.

### Client responds

1. Read exactly **32 bytes** from the server.
2. Decrypt with AES-CBC → recover `challenge`.
3. Compute `answer = SHA-256(challenge)` → **32 bytes**.
4. Encrypt `answer` with AES-CBC → **32 bytes of ciphertext**.
5. Send the 32 bytes of ciphertext to the server.

### Server verifies

1. Read exactly **32 bytes** from the client.
2. Decrypt with AES-CBC → recover `answer`.
3. Compute `SHA-256(challenge)` using the `challenge` retained from the
   earlier step.
4. Compare `answer` with the result. If they match the handshake succeeds. If
   not the connection is closed.

### Why this works

- **Key possession** — Only a party with the correct AES key and IV can
  decrypt the challenge and produce the correct answer. The key is never sent
  over the wire during the handshake; it was delivered inside the Fernet token,
  which was itself encrypted.
- **Liveness** — The random challenge ensures every handshake is unique, so a
  recorded handshake cannot be replayed.

### Data sizes

All values exchanged during the challenge/response are exactly **32 bytes** —
the output size of SHA-256 and exactly two AES blocks. No PKCS#7 padding is
involved.

## Timeouts

A server should bound how long an unauthenticated connection may stay open:
over the whole handshake, measured from the moment the connection is accepted,
and for each phase. A client that behaves sends its token as soon as it
connects and its answer as soon as the challenge arrives, so a healthy
handshake costs about two round trips.

## Expiry on a live connection

A connection outlives its handshake. A server may check `valid` again while
the connection is up and close it once `valid` has passed. Without such a
check, only a keepalive failure ends the connection, which a live client never
hits.

Either way, expiry is not revocation: nothing withdraws a token before its
`valid`.

## Security considerations

| Concern               | Mitigation                                                                                                                                                                                                                                                                                                                             |
| --------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Token forgery         | Fernet provides authenticated encryption (AES-128-CBC + HMAC-SHA256). Tampered tokens fail.                                                                                                                                                                                                                                            |
| Token replay          | A replayed token gets a fresh challenge, which only a holder of the AES key inside it can answer. Expiry bounds how long a token is worth replaying, not whether it can be: a token stays valid until `valid`.                                                                                                                         |
| Key rotation          | The server accepts a list of Fernet keys and tries each in order during decryption.                                                                                                                                                                                                                                                    |
| Fernet key exposure   | Anyone holding one of the Fernet keys can mint a token for any hostname and take over its connection, so the keys are the most valuable secret in the system. A leaked key is answered by rotation.                                                                                                                                    |
| Eavesdropping         | The AES key is delivered inside the Fernet token. Only the frame headers are AES-CBC encrypted; the payload travels as plaintext at this layer ([frame spec](frame.md)), and its confidentiality comes from the end user's own TLS session.                                                                                            |
| Replay attacks        | The server generates a fresh random challenge per handshake, so a recorded handshake cannot be replayed. Recorded frames can be: an attacker on the path can splice frames recorded under a token into a later connection made with the same token ([frame spec](frame.md#security-considerations)).                                   |
| Man-in-the-middle     | None at this layer. An attacker without the AES key cannot answer the challenge itself, but an on-path relay needs no key: it forwards the genuine client's bytes both ways. Frames carry no MAC, so it can also rewrite header fields, drop, reorder or splice in frames undetected ([frame spec](frame.md#security-considerations)). |
| Connection exhaustion | A client that connects but stalls — never sending a token, or never completing the challenge — holds a socket open. The server should close any connection that does not complete both phases within a bounded time, measured from the moment the connection is accepted rather than from the first byte of the token.                 |
