# Thirsty-Lang WebSocket Rooms

A ground-up **loopback WebSocket reference** for Thirsty-Lang 0.9.25. It uses
the standard `websockets` library for handshakes and frames. Native
Thirsty-Lang governs identity, each room operation, reconnect restoration,
the sender's message limits and each recipient's delivery. The host owns
sockets, local token comparison, the shared SQLite bus and terminal output.

## Run the actual two-instance demo

```sh
python -m venv .venv
. .venv/bin/activate
python -m pip install .
tl-ws demo
```

The demo starts two local service processes sharing a disposable SQLite
fixture. Two real clients join on different processes, receive a message across
the bus, reopen one client and confirm its permitted room was restored. Both
servers are then gracefully stopped. No network peer other than the two
loopback servers, external authentication service, Redis, or provider account
is required.

## Local fixture tools

Provide distinct synthetic base64url-safe credentials (24–96 characters each)
in `TL_WS_ALICE`, `TL_WS_BOB` and `TL_WS_CASEY`. Do not use production tokens.
Then run two processes with the same local database **and** credentials:

```sh
tl-ws serve --db ./rooms.sqlite3 --port 8765
tl-ws serve --db ./rooms.sqlite3 --port 8766
```

The endpoint is `ws://127.0.0.1:<port>/rooms`. Use the
[wire contract](contracts/rooms.md) for text and binary messages. Use
`tl-ws listen --identity bob --room general --port 8766` for a bounded
reconnecting local listener. `tl-ws registration` describes the HAP-1 host.
The local operator can revoke a fixture identity with
`tl-ws disable bob --db ./rooms.sqlite3`; this is a local file operation,
not a remotely exposed admin route.

This reference is plaintext loopback only. No external auth provider, JWT,
Redis, production multi-host deployment or browser/TLS claims are made.
See the [feature ledger](feature-ledger.json) for remaining scope.

Run the Linux integration suite with `python -m pip install ".[test]"` followed
by `WS_INSTALLED=1 python tests/verify.py`.

MIT. The published Thirsty-Lang runtime and WebSocket stack are separate
dependencies.
