-- ZCH1: first-party channels (cursor-based event feed + subscriptions).
-- channel_events is an agent-readable feed, separate from the `events` audit log
-- (which stays digest-only). Payloads are capped in core (8 KiB) and never carry
-- raw tool arguments for core-emitted topics.

CREATE TABLE channel_events (
    id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    principal_id UUID NOT NULL REFERENCES principals(id) ON DELETE CASCADE,
    space_id UUID NOT NULL REFERENCES spaces(id) ON DELETE CASCADE,
    topic TEXT NOT NULL,
    -- NULL = broadcast to the principal's owner-trust clients; set = only that client.
    audience_client_id UUID REFERENCES clients(id) ON DELETE CASCADE,
    -- NULL = emitted by core.
    source_client_id UUID REFERENCES clients(id) ON DELETE SET NULL,
    payload JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX channel_events_principal_cursor_idx ON channel_events (principal_id, id);

CREATE TABLE channel_subscriptions (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    principal_id UUID NOT NULL REFERENCES principals(id) ON DELETE CASCADE,
    space_id UUID NOT NULL REFERENCES spaces(id) ON DELETE CASCADE,
    client_id UUID NOT NULL REFERENCES clients(id) ON DELETE CASCADE,
    topic TEXT NOT NULL,
    target TEXT NOT NULL CHECK (target IN ('session', 'webhook')),
    url TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    deleted_at TIMESTAMPTZ,
    last_delivery_at TIMESTAMPTZ,
    last_error TEXT,
    CHECK ((target = 'webhook') = (url IS NOT NULL))
);

CREATE INDEX channel_subscriptions_active_idx
    ON channel_subscriptions (principal_id, client_id)
    WHERE deleted_at IS NULL;
