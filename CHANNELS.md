# ZOS Channels (ZCH1)

First-party way for agents connected to ZOS to **be talked to** (an event feed with
cursors and push hints) and **talk back** (publish to topics), plus approval decisions
delivered as events.

## Where it sits

Channels is a **core-owned provider behind the router**, not a back door (V0 seam
principle, `later/README.md`). `ChannelsProvider` (`src/zos/providers/channels.py`,
`kind = "core"`, namespace `channels`) is registered in the `ProviderRegistry` like any
other provider, so every `channels_*` call goes through visibility → allowance chain →
audit, and shows up on `/admin/policy`. It is not a container module because its state
(approvals, live MCP sessions, push) is control-plane state that core already owns. It holds
no domain content.

```
 agent (MCP) ──/mcp──► router ──► ChannelsProvider ──► ChannelService ──► channel_events
                                                          ▲      │          channel_subscriptions
          ApprovalManager.decide ── approval.decided ─────┘      ├─► session push (resources/updated hint)
                                                                 └─► webhook (HMAC-signed POST)
```

## Data model (`migrations/0012_zch1_channels.sql`)

- `channel_events(id, principal_id, space_id, topic, audience_client_id, source_client_id, payload, created_at)`
  - `id` is the cursor. Appends take `pg_advisory_xact_lock` so id order == commit order:
    a reader that has seen id N never later sees a new event with id < N.
  - `audience_client_id NULL` = broadcast to the principal's **owner-trust** clients;
    set = only that client. `source_client_id NULL` = emitted by core.
  - Payload: JSON object ≤ 8 KiB. Core-emitted topics never carry raw tool args.
  - Separate from the `events` audit log, which stays digest-only (Invariant 2).
- `channel_subscriptions(id, principal_id, space_id, client_id, topic, target, url, …, deleted_at)`
  - `target ∈ {session, webhook}`. Topic pattern: exact, `prefix.*`, or `*`. 50 per client.

## Tools

| Tool | Tier (core-pinned) | Purpose |
|---|---|---|
| `channels_poll(cursor?, topics?, limit?, wait_s?)` | read | Events after `cursor` visible to the caller; `next_cursor`, `has_more`. `wait_s ≤ 25` long-polls. |
| `channels_publish(topic, payload?)` | write | Broadcast an event. `approval.*`, `zos.*`, `core.*` are reserved for core. |
| `channels_subscribe(topic)` | write | Push hints to this client's live MCP sessions. |
| `channels_webhook_add(topic, url)` | **external** | https-only webhook. Needs approval and is hidden from untrusted clients. Returns the signing secret once. |
| `channels_subscriptions_list()` | read | This client's active subscriptions. |
| `channels_unsubscribe(id)` | write | Remove one of this client's subscriptions. |

Tiers come from `ProviderTool.tier`, which is honored only for `kind = "core"`. Owner
`tool_tiers` / per-client overrides still win.

**Scoping:** a client sees only its own subscriptions, its direct events, and (owner trust
only) broadcasts. Untrusted clients never receive broadcasts, so agent-published text can't
reach them as an injection vector, but they do receive events addressed to them (for example,
their own approval decisions).

## Delivery semantics

- **Poll is the source of truth.** Store `next_cursor` and resume from it after
  reconnecting. An empty page still advances the cursor to the head that existed when the
  query ran, so filtered polls don't rescan. The head is read before the page query, which
  makes this gap-free.
- **Session push** is a best-effort `notifications/resources/updated` with uri
  `zos://channels/events`, sent to the subscribing client's live connections. These connections
  are registered at `notifications/initialized` and keyed by the authenticated client. It's a
  hint to poll and never carries the payload. ZOS doesn't declare a resources capability, so
  clients that ignore it should long-poll.
- **Webhook**: POST of `{"subscription_id", "event"}`, with headers
  `X-ZOS-Signature: sha256=<hex HMAC(secret, body)>`, `X-ZOS-Event-Id`, and
  `X-ZOS-Subscription-Id`. Delivery is at most once. `last_delivery_at` and `last_error` are
  recorded on the subscription. The per-subscription secret is derived from `ZOS_SECRET_KEY`,
  so nothing secret is stored.

## Approvals → events

When the owner approves or denies on `/admin/approvals/<id>`, `ApprovalManager.decide`
appends `approval.decided` addressed to the requesting client:

```json
{"approval_id": "…", "tool": "demo_run", "outcome": "approved|denied",
 "args_digest": "<hex>", "expires_at": "…", "next": "retry the exact same 'demo_run' call…"}
```

The timeout message from the approval-link path now ends with a ready-to-use hint:
`channels_poll {"cursor": "<head at request time>", "topics": ["approval.decided"], "wait_s": 25}`.

**Exact retry, not core-executes-stored-call.** The agent re-issues the identical call,
which consumes the approval exactly once (existing M9c path). Core does not run the stored
call, for these reasons:
1. Encrypted args are purged on decision (the AEAD purge guarantee). Executing later would
   mean keeping plaintext-recoverable args around longer.
2. Agents run outside ZOS (V0). A core-initiated execution has no live session to return its
   result to, and it would need a result store, which would put raw outputs at rest.
3. Consume-once already gives no-double-execution. A core executor would add a second
   execution path to keep consistent with it.

## Out of this slice

Inbox as a delivery target (core would have to route a system call into the inbox module),
webhook retries/backoff, retention/pruning of `channel_events`, `approval.expired` events
from the sweeper, an owner UI/CLI for subscriptions, ingesting device-bridge notifications
(`providers/actuator.py`), directed publish to a named client, and an MCP resources
capability for proper `resources/subscribe`.
