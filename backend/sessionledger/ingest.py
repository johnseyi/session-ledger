"""Idempotent ingestion + mailbox watcher.

Ack rule (architecture p.3): an envelope file is removed from the outbox only AFTER its journal
transaction has committed. A crash in between just re-delivers the file; the unique source key
turns the replay into a no-op.
"""
from __future__ import annotations

import json
import os
import shutil
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

import psycopg

from . import db
from .envelope import EnvelopeError, Parsed, validate

UTC = timezone.utc


def utcnow() -> datetime:
    return datetime.now(UTC)


@dataclass
class IngestResult:
    status: str                      # 'inserted' | 'duplicate' | 'rejected'
    event_id: str | None = None
    reason: str | None = None
    binding_id: int | None = None
    binding_event: str | None = None  # 'created' | 'invalidated+created' | None
    bar_status: str | None = None     # bar events: 'new' | 'repeat' | 'conflict'


def _reject(conn, now, filename, reason, detail, raw) -> IngestResult:
    conn.execute(
        "INSERT INTO ingest_rejections(received_at_utc, filename, reason, detail, raw) VALUES (%s,%s,%s,%s,%s)",
        (now, filename, reason, detail[:500] if detail else None, raw[:20000] if raw else None))
    return IngestResult("rejected", reason=reason)


def _resolve_binding(conn, p: Parsed) -> tuple[int | None, str | None]:
    """Bind the event to an account. Returns (binding_id, event_description)."""
    a = p.account
    if a is None:
        return None, None
    active = conn.execute("SELECT * FROM account_bindings WHERE status='active' FOR UPDATE").fetchone()
    if active and active["fingerprint"] == a["fingerprint"]:
        conn.execute(
            "UPDATE account_bindings SET last_event_sent_at_utc = greatest(last_event_sent_at_utc, %s),"
            " currency=%s, broker=%s, trade_mode=%s, margin_mode=%s WHERE id=%s",
            (p.sent_at, a["currency"], a["broker"], a["trade_mode"], a.get("margin_mode"), active["id"]))
        return active["id"], None
    if active and p.sent_at <= active["last_event_sent_at_utc"]:
        # Late delivery from an account we've already moved past: journal it, but never rebind to it.
        old = conn.execute(
            "SELECT id FROM account_bindings WHERE fingerprint=%s ORDER BY id DESC LIMIT 1",
            (a["fingerprint"],)).fetchone()
        return (old["id"] if old else None), None
    desc = "created"
    if active:
        conn.execute(
            "UPDATE account_bindings SET status='invalidated', invalidated_at_utc=%s,"
            " invalidated_reason='ACCOUNT_CHANGED' WHERE id=%s", (p.sent_at, active["id"]))
        desc = "invalidated+created"
    new = conn.execute(
        "INSERT INTO account_bindings(fingerprint, login_mask, server, broker, currency, trade_mode, margin_mode,"
        " status, bound_at_utc, last_event_sent_at_utc) VALUES (%s,%s,%s,%s,%s,%s,%s,'active',%s,%s) RETURNING id",
        (a["fingerprint"], a["login_mask"], a["server"], a["broker"], a["currency"], a["trade_mode"],
         a.get("margin_mode"), p.sent_at, p.sent_at)).fetchone()
    if active:
        conn.execute("UPDATE account_bindings SET superseded_by=%s WHERE id=%s", (new["id"], active["id"]))
    return new["id"], desc


def ingest(conn: psycopg.Connection, raw_text: str, expected_source: str, now: datetime,
           filename: str | None = None) -> IngestResult:
    """One envelope = one transaction. Caller commits implicitly via the context manager here."""
    with conn.transaction():
        try:
            env = json.loads(raw_text)
            p = validate(env)
        except json.JSONDecodeError as e:
            return _reject(conn, now, filename, "BAD_JSON", str(e), raw_text)
        except EnvelopeError as e:
            return _reject(conn, now, filename, e.code, e.detail, raw_text)
        if p.source != expected_source:
            # Fixture evidence must never land in the live journal (or vice versa).
            return _reject(conn, now, filename, "WRONG_SOURCE_FOR_MODE",
                           f"service accepts {expected_source!r}, got {p.source!r}", raw_text)
        existing = conn.execute("SELECT id, envelope_sha256 FROM events WHERE source_key=%s FOR UPDATE",
                                (p.event_id,)).fetchone()
        if existing:
            if existing["envelope_sha256"] == p.sha256:
                conn.execute("UPDATE events SET duplicate_count = duplicate_count + 1 WHERE id=%s",
                             (existing["id"],))
                return IngestResult("duplicate", event_id=p.event_id)
            return _reject(conn, now, filename, "ID_CONFLICT",
                           f"{p.event_id} already journalled with different content", raw_text)
        binding_id, bdesc = _resolve_binding(conn, p)
        row = conn.execute(
            "INSERT INTO events(source_key, schema_version, event_type, origin, terminal_session, seq, sent_at_utc,"
            " received_at_utc, account_fingerprint, binding_id, symbol, envelope, envelope_sha256)"
            " VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb,%s) RETURNING id",
            (p.event_id, 1, p.event_type, p.origin, p.terminal_session, p.seq, p.sent_at, now,
             p.account["fingerprint"] if p.account else None, binding_id, p.symbol,
             json.dumps(p.env), p.sha256)).fetchone()
        bar_status = _record_bar(conn, p, row["id"], now) if p.bar else None
        return IngestResult("inserted", event_id=p.event_id, binding_id=binding_id, binding_event=bdesc,
                            bar_status=bar_status)


def _record_bar(conn, p: Parsed, event_row_id: int, now: datetime) -> str:
    """Logical bar upsert, in the same transaction as the event. Returns 'new' | 'repeat' | 'conflict'.
    The first delivery stays authoritative for when the bar was known; repeats never move that time."""
    b = p.bar
    existing = conn.execute(
        "SELECT id, open, high, low, close, tick_volume FROM bars WHERE server=%s AND symbol=%s AND timeframe=%s"
        " AND bar_open_utc=%s FOR UPDATE", (b["server"], b["symbol"], b["timeframe"], b["open_utc"])).fetchone()
    live = 1 if b["delivery"] == "live" else 0
    if existing is None:
        conn.execute(
            "INSERT INTO bars(server, symbol, timeframe, bar_open_utc, bar_close_utc, bar_open_server, server_utc_offset_s,"
            " open, high, low, close, tick_volume, spread_points, digits, first_event_id, first_source_key,"
            " first_terminal_session, first_delivery, first_catch_up_reason, first_sent_at_utc, first_received_at_utc,"
            " live_deliveries, last_received_at_utc)"
            " VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
            (b["server"], b["symbol"], b["timeframe"], b["open_utc"], b["close_utc"], b["open_server"], b["offset_s"],
             b["open"], b["high"], b["low"], b["close"], b["tick_volume"], b["spread_points"], b["digits"], event_row_id,
             p.event_id, p.terminal_session, b["delivery"], b["catch_up_reason"], p.sent_at, now, live, now))
        return "new"
    same = (existing["open"], existing["high"], existing["low"], existing["close"], existing["tick_volume"]) == \
        (b["open"], b["high"], b["low"], b["close"], b["tick_volume"])
    conn.execute(
        "UPDATE bars SET deliveries = deliveries + 1, live_deliveries = live_deliveries + %s,"
        " last_received_at_utc = greatest(last_received_at_utc, %s), conflicting_deliveries = conflicting_deliveries + %s"
        " WHERE id=%s", (live, now, 0 if same else 1, existing["id"]))
    if not same:
        conn.execute(
            "INSERT INTO bar_conflicts(bar_id, event_id, received_at_utc, values_json) VALUES (%s,%s,%s,%s::jsonb)",
            (existing["id"], event_row_id, now, json.dumps({k: str(b[k]) for k in ("open", "high", "low", "close", "tick_volume")}
                                                          | {"delivery": b["delivery"]})))
        return "conflict"
    return "repeat"


@dataclass
class IngestStats:
    lock: threading.Lock = field(default_factory=threading.Lock)
    started_at: datetime = field(default_factory=utcnow)
    last_scan_at: datetime | None = None
    last_ingest_at: datetime | None = None
    last_error: str | None = None
    last_error_at: datetime | None = None
    inserted: int = 0
    duplicates: int = 0
    rejected: int = 0
    pending_files: int = 0
    mailbox_present: bool = False

    def snapshot(self) -> dict:
        with self.lock:
            return {
                "started_at_utc": self.started_at, "last_scan_at_utc": self.last_scan_at,
                "last_ingest_at_utc": self.last_ingest_at, "last_error": self.last_error,
                "last_error_at_utc": self.last_error_at, "inserted_this_run": self.inserted,
                "duplicates_this_run": self.duplicates, "rejected_this_run": self.rejected,
                "pending_files": self.pending_files, "mailbox_present": self.mailbox_present,
            }


class MailboxWatcher(threading.Thread):
    """Polls <mailbox>/outbox/*.json. Runs independently of any browser connection."""

    MIN_AGE_S = 0.15  # ignore files still being renamed into place (Wine rename semantics unverified)

    def __init__(self, mailbox: Path | None, dsn: str, expected_source: str, stats: IngestStats,
                 interval_s: float = 0.25, clock: Callable[[], datetime] = utcnow):
        super().__init__(name="mailbox-watcher", daemon=True)
        self.mailbox, self.dsn, self.expected_source = mailbox, dsn, expected_source
        self.stats, self.interval_s, self.clock = stats, interval_s, clock
        self._halt = threading.Event()
        self._conn: psycopg.Connection | None = None
        self._acked: dict[str, int] = {}

    def stop(self):
        self._halt.set()

    def _connection(self) -> psycopg.Connection:
        if self._conn is None or self._conn.closed:
            self._conn = db.connect(self.dsn, autocommit=True)
        return self._conn

    def scan_once(self) -> int:
        """Process every ready file once. Returns files handled. Public so tests can drive it."""
        now_wall = self.clock()
        with self.stats.lock:
            self.stats.last_scan_at = now_wall
        outbox = self.mailbox / "outbox" if self.mailbox else None
        present = bool(outbox and outbox.is_dir())
        with self.stats.lock:
            self.stats.mailbox_present = present
        if not present:
            return 0
        files = sorted(p for p in outbox.iterdir() if p.suffix == ".json")
        with self.stats.lock:
            self.stats.pending_files = len(files)
        handled = 0
        for f in files:
            try:
                if time.time() - f.stat().st_mtime < self.MIN_AGE_S:
                    continue
                raw = f.read_text(encoding="utf-8")
            except FileNotFoundError:
                continue
            res = ingest(self._connection(), raw, self.expected_source, self.clock(), f.name)
            # Commit has happened (ingest() exits its transaction block) -> now, and only now, acknowledge.
            self._ack(f, res)
            handled += 1
        return handled

    def _ack(self, f: Path, res: IngestResult):
        with self.stats.lock:
            if res.status == "inserted":
                self.stats.inserted += 1
                self.stats.last_ingest_at = self.clock()
            elif res.status == "duplicate":
                self.stats.duplicates += 1
            else:
                self.stats.rejected += 1
        if res.status == "rejected":
            rej = self.mailbox / "rejected"
            rej.mkdir(exist_ok=True)
            shutil.move(str(f), str(rej / f.name))
        else:
            f.unlink(missing_ok=True)
            sess, _, seq = (res.event_id or "").rpartition(":")
            if sess and seq.isdigit():
                self._acked[sess] = max(self._acked.get(sess, 0), int(seq))
                self._write_ack_file(sess)

    def _write_ack_file(self, session: str):
        tmp = self.mailbox / "ack.json.tmp"
        tmp.write_text(json.dumps({
            "terminal_session": session, "last_acked_seq": self._acked[session],
            "updated_at_utc": self.clock().strftime("%Y-%m-%dT%H:%M:%SZ")}))
        os.replace(tmp, self.mailbox / "ack.json")

    def run(self):
        backoff = 0.5
        while not self._halt.is_set():
            try:
                n = self.scan_once()
                backoff = 0.5
                if n:
                    continue
            except Exception as e:  # DB down, disk error... keep files, surface it, retry.
                with self.stats.lock:
                    self.stats.last_error = f"{type(e).__name__}: {e}"[:300]
                    self.stats.last_error_at = self.clock()
                self._conn = None
                self._halt.wait(backoff)
                backoff = min(backoff * 2, 10)
                continue
            self._halt.wait(self.interval_s)
