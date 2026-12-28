-- Session Ledger journal, migration 001 (B1: read-only observation).
-- All timestamps are UTC (timestamptz). Display timezone is a UI concern.

CREATE TABLE account_bindings (
    id                      bigserial PRIMARY KEY,
    fingerprint             text        NOT NULL,   -- sha256(server|login)[:32]; raw login never leaves MT5
    login_mask              text        NOT NULL,
    server                  text        NOT NULL,
    broker                  text        NOT NULL,
    currency                text        NOT NULL,
    trade_mode              text        NOT NULL,
    margin_mode             text,
    status                  text        NOT NULL CHECK (status IN ('active','invalidated')),
    bound_at_utc            timestamptz NOT NULL,   -- sent_at of the first event that created it
    last_event_sent_at_utc  timestamptz NOT NULL,
    invalidated_at_utc      timestamptz,
    invalidated_reason      text,
    superseded_by           bigint REFERENCES account_bindings(id)
);
-- At most one active binding, ever.
CREATE UNIQUE INDEX one_active_binding ON account_bindings ((true)) WHERE status = 'active';

CREATE TABLE events (
    id                  bigserial PRIMARY KEY,
    source_key          text        NOT NULL UNIQUE,   -- = event_id = "<terminal_session>:<seq>"
    schema_version      integer     NOT NULL,
    event_type          text        NOT NULL CHECK (event_type IN ('quote','heartbeat','symbol_snapshot')),
    origin              text        NOT NULL CHECK (origin IN ('mt5','fixture')),
    terminal_session    text        NOT NULL,
    seq                 bigint      NOT NULL,
    sent_at_utc         timestamptz NOT NULL,          -- connector clock (UTC)
    received_at_utc     timestamptz NOT NULL,          -- this service's clock (UTC)
    account_fingerprint text,
    binding_id          bigint REFERENCES account_bindings(id),
    symbol              text,
    envelope            jsonb       NOT NULL,          -- full envelope as received
    envelope_sha256     text        NOT NULL,
    duplicate_count     integer     NOT NULL DEFAULT 0
);
CREATE INDEX events_type_sent   ON events (event_type, sent_at_utc DESC, id DESC);
CREATE INDEX events_binding     ON events (binding_id, event_type, sent_at_utc DESC);
CREATE INDEX events_session_seq ON events (terminal_session, seq);

CREATE TABLE ingest_rejections (
    id              bigserial PRIMARY KEY,
    received_at_utc timestamptz NOT NULL,
    filename        text,
    reason          text        NOT NULL,
    detail          text,
    raw             text
);
