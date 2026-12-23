# Local room protocol

## Protocol

Upgrade on `/rooms` with a single `X-Fixture-Identity` header and the matching
bearer in Authorization. Host must be the canonical IPv4 loopback port.
Browser Origin, external bind addresses and compression are not supported.
Alice may read/write General and Lab; Bob may read General only; Casey may
read/write Lab. These identities and their roles are fixture-scoped native rules.

A successful connection receives `{"type":"welcome","identity":"…","rooms":[…]}`.
The rooms list contains only currently authorized, durable memberships.
No old messages are replayed on reconnect. The restore watermark is taken at
connection admission after its welcome frame. A join watermark is taken in its
committed transaction. Only events after subscription activation are eligible.

The client may send a WebSocket text frame with one JSON object:

```json
{"type":"join","room":"general"}
{"type":"send","room":"general","id":"note-1","text":"A fixture message."}
{"type":"leave","room":"general"}
```

The three lines are separate messages. The message ID is 1–32 ASCII
letters, digits, underscores or hyphens. IDs are unique for a fixture **actor**
across rooms. Exact re-submission returns the existing sequence and never
adds a new event; changing payload or room while reusing an ID is refused.
Text is limited to 280 printable characters. Malformed JSON, unknown or extra
fields, duplicate keys and messages outside the user's room/role are refused.

A binary send is the two-byte unsigned network-order length of its JSON
header, followed by that header and 1–512 literal payload bytes. Its header
has exactly `type:send`, `room` and `id`. The transport frame cap is 2048 bytes.
A binary event uses the same length framing and server-owned JSON metadata.
Text events contain `type:event`, `room`, `actor`, `id`, `seq`, and `text`.
Binary data is sent as a real WebSocket binary message, not as base64 or JSON.

Application requests produce a `type:reply` envelope with a scoped HAP-1
receipt. Malformed wire data is rejected before a receipt may be formed.
Receipt hashes exclude fixture credentials. A publication receipt references
its committed SQLite event. Other receipts need not have a durable audit
reference; they are not signatures.

## Effect and delivery boundary

The Python host compares local credentials and constructs bounded facts;
Thirsty-Lang chooses the permitted operation and its reason. TARL allows only
stdin, stdout, and the standard JSON/collections imports. Any processing timeout
or unavailable guest produces a refusal rather than a host-policy bypass.
Fixture token variables are removed from guest subprocess environments.

Membership and message effects are checked again inside the SQLite transaction
against current identity revision and live membership as applicable. An explicit
local revoke removes memberships and marks the identity inactive in the
shared bus. Existing sockets are closed by the local poller; each delivery
also reruns the native authorization gate and checks membership/identity just
before host send. A send already admitted to the socket before revocation
cannot be recalled.

Each node reads the same ordered SQLite event sequence once. Within this live
fixture, each eligible subscribed connection receives a committed event at most
once. This is not a distributed exactly-once guarantee: there is no replay on
process crash, transport loss, subscription gap or reconnect. The fixture bus
holds a maximum of 512 committed events and then refuses new publications.
The database is explicitly supplied and trusted by the local operator.
Disconnected sockets are removed; persistent room memberships are intentional.

The listener bounds handshakes and active sockets, receive frame size, queued
frames, write time and heartbeat timeout. It closes sockets cleanly during
SIGTERM/SIGINT shutdown. Slow-reader saturation under production traffic,
Redis replication, external credential providers and other platforms have
separate unverified ledger entries.
