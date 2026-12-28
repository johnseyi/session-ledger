# Session Ledger

A local, read-only workspace that records EUR/USD quotes from a MetaTrader 5 demo account, shows how fresh they are, and replays saved sessions with deterministic rules.

It never places an order. The connector contains no trade calls, and every decision record has `action = NONE`.

![A live quote being crossed out when the connection drops](docs/images/demo.gif)

![Today page with a fresh synthetic quote and connection details](docs/images/today.png)

*Screenshots use the built-in synthetic feed.*

## What it does

- **Records quotes, heartbeats and completed five-minute bars** from a connector running inside MetaTrader 5.
- **Shows whether data can be trusted.** The Today page separates a fresh quote, a stale quote, a disconnected broker and a silent connector. Old prices are struck through and marked as not current.
- **Tracks quality.** It counts sequence gaps, heartbeat gaps, duplicates and rejected messages.
- **Binds to one account at a time.** Switching accounts closes the old binding. The full login number never leaves the terminal. Only a masked version and a fingerprint are stored.
- **Replays history.** Saved bars produce the same decisions and the same bytes on every run, with simulated accounting kept apart from the classification rules.
- **Reviews sessions.** The Session Review page explains each decision candle by candle, including when each result could first have been known.

![Disconnected state with the last price struck through](docs/images/disconnected.png)

## How it works

```mermaid
flowchart LR
  A[MQL5 connector] -->|temp file, then rename| B[File mailbox]
  B --> C[Python ingest service]
  C -->|one transaction per message| D[(PostgreSQL 17 journal)]
  C -.->|remove file after commit| B
  D --> E[JSON API on 127.0.0.1]
  E --> F[React interface]
  G[Saved bar export] --> H[Replay engine]
  D -->|saved snapshot| H
```

### Engineering decisions

- **No lost or repeated messages.** A file leaves the mailbox only after its database transaction commits. If the service stops in between, the file is read again and a unique key turns the repeat into a no-op.
- **No half-written messages.** The connector writes a temporary file and renames it.
- **The database enforces the important rules.** A partial unique index allows only one active account binding.
- **Real and synthetic data cannot mix.** Live and fixture modes use separate databases, ports and accepted sources.
- **No looking ahead.** Replay decides at each candle's close, using only evidence received by then.
- **Local only.** The web service listens on `127.0.0.1`, and PostgreSQL uses a Unix socket with no TCP port.
- **Few dependencies.** The backend uses the Python standard library and `psycopg`.

## Tech stack

MQL5, Python 3.12, PostgreSQL 17, React 18, TypeScript, Vite, pytest.

## Run it

You need macOS, Python 3.12, Node.js, pnpm and PostgreSQL 17. MetaTrader 5 is not needed for the synthetic feed.

```bash
scripts/start.sh fixture          # synthetic data, http://127.0.0.1:8788
```

The first run creates the database, the Python environment and the interface build. If PostgreSQL is not in the Homebrew location, set `PGBIN` to its `bin` folder.

In a second terminal you can trigger faults and watch the page respond:

```bash
scripts/fixture.sh disconnect     # also: outage, duplicate, account-change, real-account, silent
```

To read a real terminal, compile `connector/mql5/SessionLedgerConnector.mq5` in MetaEditor, attach it to a EURUSD chart on a **demo** account, and run `scripts/start.sh live` (http://127.0.0.1:8787). The connector stops publishing if the account is not a demo account.

## Tests

```bash
scripts/db.sh start
backend/.venv/bin/python -m pytest -c backend/pytest.ini backend
```

The suite has 187 tests covering message validation, ingestion, account changes, freshness, bar labelling, replay and accounting. In this repository 129 run and 58 are skipped with a stated reason, because they need a recorded broker price export that is not redistributed here. With that export present, all 187 pass.

## What is not included

The recorded price export, the replay results built from it and the research notes are left out. The Session Review page therefore reports "review data unavailable" in a fresh copy. Comments that cite `docs/smc-v1-…` refer to those notes.

## Project layout

```
connector/mql5/          MetaTrader 5 connector and bar export script
backend/migrations/      journal schema
backend/sessionledger/   ingest, state, API, review and replay
backend/tests/           pytest suite
frontend/src/            React interface
scripts/                 start, database, synthetic feed and screenshots
```

## Limits

This is a research tool for one user on one machine. Simulated results are checks of the rules, not evidence of trading performance, and nothing here is financial advice.

## Licence

Copyright © 2026 John Oluwaseyi. All rights reserved. The source is published for viewing and evaluation.
