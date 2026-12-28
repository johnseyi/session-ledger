-- Session Ledger journal, migration 002: completed-bar evidence (BAR_RECORD). Additive only.
-- Quote / heartbeat / symbol_snapshot rows and their meaning are unchanged.

ALTER TABLE events DROP CONSTRAINT events_event_type_check;
ALTER TABLE events ADD CONSTRAINT events_event_type_check
    CHECK (event_type IN ('quote','heartbeat','symbol_snapshot','bar'));

-- One row per LOGICAL bar (server, symbol, timeframe, bar open). Every delivery stays in `events`; this table records
-- what was known first and when. The FIRST delivery is authoritative for "when did the workspace know this bar":
-- a later or catch-up delivery never moves first_received_at_utc earlier and never upgrades a bar to 'live'.
CREATE TABLE bars (
    id                      bigserial PRIMARY KEY,
    server                  text        NOT NULL,           -- broker trade server (e.g. MetaQuotes-Demo)
    symbol                  text        NOT NULL,
    timeframe               text        NOT NULL CHECK (timeframe = 'M5'),
    bar_open_utc            timestamptz NOT NULL,
    bar_close_utc           timestamptz NOT NULL,           -- scheduled close = open + 5 min
    bar_open_server         text        NOT NULL,           -- as the broker's server clock showed it (audit)
    server_utc_offset_s     integer     NOT NULL,
    open                    numeric     NOT NULL,           -- bid prices
    high                    numeric     NOT NULL,
    low                     numeric     NOT NULL,
    close                   numeric     NOT NULL,
    tick_volume             bigint      NOT NULL,
    spread_points           integer     NOT NULL,
    digits                  integer     NOT NULL,
    first_event_id          bigint      NOT NULL REFERENCES events(id),
    first_source_key        text        NOT NULL,           -- "<terminal_session>:<seq>"
    first_terminal_session  text        NOT NULL,
    first_delivery          text        NOT NULL CHECK (first_delivery IN ('live','catch_up')),
    first_catch_up_reason   text,
    first_sent_at_utc       timestamptz NOT NULL,           -- connector clock (whole seconds)
    first_received_at_utc   timestamptz NOT NULL,           -- service clock when the file was read
    first_recorded_at_utc   timestamptz NOT NULL DEFAULT clock_timestamp(),  -- DB clock at insert, inside the committing transaction
    deliveries              integer     NOT NULL DEFAULT 1, -- distinct envelopes carrying this bar
    live_deliveries         integer     NOT NULL DEFAULT 0,
    last_received_at_utc    timestamptz NOT NULL,
    conflicting_deliveries  integer     NOT NULL DEFAULT 0, -- later deliveries whose OHLC/volume differed
    CHECK (bar_close_utc = bar_open_utc + interval '5 minutes'),
    CHECK (high >= greatest(open, close) AND low <= least(open, close)),
    CHECK ((first_delivery = 'live') = (first_catch_up_reason IS NULL)),
    UNIQUE (server, symbol, timeframe, bar_open_utc)
);
CREATE INDEX bars_open ON bars (symbol, timeframe, bar_open_utc DESC);

-- A later delivery of the same logical bar with different values is kept, never silently merged.
CREATE TABLE bar_conflicts (
    id              bigserial PRIMARY KEY,
    bar_id          bigint      NOT NULL REFERENCES bars(id),
    event_id        bigint      NOT NULL REFERENCES events(id),
    received_at_utc timestamptz NOT NULL,
    values_json     jsonb       NOT NULL
);
