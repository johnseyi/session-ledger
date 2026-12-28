import json
from datetime import timedelta

from conftest import T0, feed
from sessionledger.ingest import IngestStats, MailboxWatcher, ingest
from sessionledger.state import build_state
from sessionledger.tools.fixture_publisher import Publisher


def count(conn, where="true"):
    return conn.execute(f"SELECT count(*) AS n FROM events WHERE {where}").fetchone()["n"]


def state(conn, cfg, clock, stats=None):
    return build_state(conn, cfg, stats, clock())


# ---- duplicates --------------------------------------------------------------------------------
def test_same_event_twice_leaves_one_record(conn, pub, clock):
    env = pub.quote()
    assert feed(conn, env, clock).status == "inserted"
    assert feed(conn, env, clock).status == "duplicate"
    assert feed(conn, env, clock).status == "duplicate"
    assert count(conn) == 1
    assert conn.execute("SELECT duplicate_count d FROM events").fetchone()["d"] == 2
    assert conn.execute("SELECT count(*) n FROM account_bindings").fetchone()["n"] == 1


def test_same_id_different_content_is_a_conflict_not_an_overwrite(conn, pub, clock):
    env = pub.quote()
    feed(conn, env, clock)
    tampered = json.loads(json.dumps(env)); tampered["payload"]["bid"] = "9.99999"
    r = feed(conn, tampered, clock)
    assert (r.status, r.reason) == ("rejected", "ID_CONFLICT")
    assert count(conn) == 1
    assert conn.execute("SELECT envelope->'payload'->>'bid' b FROM events").fetchone()["b"] == env["payload"]["bid"]


# ---- fixture / live separation -------------------------------------------------------------------
def test_live_mode_refuses_fixture_envelopes(conn, pub, clock):
    r = feed(conn, pub.quote(), clock, source="mt5-connector")      # service expects mt5-connector
    assert (r.status, r.reason) == ("rejected", "WRONG_SOURCE_FOR_MODE")
    assert count(conn) == 0 and conn.execute("SELECT count(*) n FROM account_bindings").fetchone()["n"] == 0


def test_real_account_quotes_never_reach_the_journal(conn, pub, clock):
    pub.set_account("REAL", "sessR")
    assert feed(conn, pub.quote(), clock).reason == "NOT_DEMO"
    assert count(conn, "event_type='quote'") == 0


def test_raw_login_is_never_stored(conn, pub, clock):
    feed(conn, pub.quote(), clock); feed(conn, pub.heartbeat(), clock)
    dump = json.dumps(conn.execute("SELECT envelope FROM events").fetchall(), default=str)
    assert "90000001" not in dump and "***001" in dump


# ---- account change ----------------------------------------------------------------------------
def test_account_change_invalidates_old_binding(conn, cfg, pub, clock):
    feed(conn, pub.symbol_snapshot(), clock); feed(conn, pub.heartbeat(), clock); feed(conn, pub.quote(), clock)
    s = state(conn, cfg, clock)
    assert s["binding"]["id"] == 1 and s["quote"]["symbol"] == "EURUSD.synthetic"
    assert not any(a["code"] == "ACCOUNT_CHANGED" for a in s["alerts"])

    clock.advance(5)
    pub.set_account("B", "sessB")
    feed(conn, pub.heartbeat(), clock)
    s = state(conn, cfg, clock)
    assert s["binding"]["id"] == 2 and s["binding"]["login_mask"] == "***002"
    old = conn.execute("SELECT * FROM account_bindings WHERE id=1").fetchone()
    assert old["status"] == "invalidated" and old["invalidated_reason"] == "ACCOUNT_CHANGED" and old["superseded_by"] == 2
    assert s["quote"] is None, "old account's quote must not be shown under the new binding"
    assert s["symbol"] is None
    assert any(a["code"] == "ACCOUNT_CHANGED" for a in s["alerts"])
    assert conn.execute("SELECT count(*) n FROM account_bindings WHERE status='active'").fetchone()["n"] == 1


def test_switching_back_does_not_resurrect_old_binding(conn, pub, clock):
    feed(conn, pub.heartbeat(), clock); clock.advance(2)
    pub.set_account("B", "sB"); feed(conn, pub.heartbeat(), clock); clock.advance(2)
    pub.set_account("A", "sA2"); feed(conn, pub.heartbeat(), clock)
    rows = conn.execute("SELECT id, status FROM account_bindings ORDER BY id").fetchall()
    assert [(r["id"], r["status"]) for r in rows] == [(1, "invalidated"), (2, "invalidated"), (3, "active")]


def test_late_delivery_from_old_account_does_not_rebind(conn, cfg, pub, clock):
    feed(conn, pub.heartbeat(), clock)
    late = pub.quote()                     # sent while still account A ...
    clock.advance(10)
    pub.set_account("B", "sB"); feed(conn, pub.heartbeat(), clock)   # ... then the account changes
    feed(conn, late, clock)                                          # ... and the old message arrives late
    assert conn.execute("SELECT count(*) n FROM account_bindings WHERE status='active'").fetchone()["n"] == 1
    assert state(conn, cfg, clock)["binding"]["login_mask"] == "***002"
    assert state(conn, cfg, clock)["quote"] is None


# ---- health / staleness ----------------------------------------------------------------------------
def prime(conn, pub, clock):
    feed(conn, pub.symbol_snapshot(), clock); feed(conn, pub.heartbeat(), clock); feed(conn, pub.quote(), clock)


def test_health_fresh_then_stale_then_silent(conn, cfg, pub, clock):
    prime(conn, pub, clock)
    s = state(conn, cfg, clock)
    assert s["health"]["status"] == "fresh" and not s["quote"]["stale"]
    clock.advance(5); feed(conn, pub.heartbeat(), clock)             # connector alive, no new quote
    clock.advance(6); feed(conn, pub.heartbeat(), clock)
    s = state(conn, cfg, clock)                                       # quote now 11 s old > 10 s limit
    assert s["health"]["status"] == "quote_stale" and s["quote"]["stale"]
    assert s["quote"]["bid"] and s["quote"]["service_received_at_utc"]   # last-known values retained
    clock.advance(20)                                                 # heartbeats stop (MT5 quit)
    s = state(conn, cfg, clock)
    assert s["health"]["status"] == "connector_silent" and s["quote"]["stale"]
    assert s["quote"]["bid"], "last observation keeps its value and timestamp"


def test_terminal_disconnect_marks_quote_stale_immediately(conn, cfg, pub, clock):
    prime(conn, pub, clock)
    clock.advance(1)
    feed(conn, pub.heartbeat(connected=False), clock)
    s = state(conn, cfg, clock)
    assert s["quote"]["age_effective_s"] < 3          # quote is young, yet it must still be stale
    assert s["health"]["status"] == "terminal_disconnected" and s["quote"]["stale"]


def test_backlog_replayed_late_does_not_look_fresh(conn, cfg, pub, clock):
    prime(conn, pub, clock)                           # sent at T0
    clock.advance(3600)                               # service was down for an hour; now ingests the backlog
    feed(conn, pub.heartbeat(), clock)
    s = state(conn, cfg, clock)
    assert s["quote"]["age_effective_s"] >= 3600 and s["quote"]["stale"]
    assert s["health"]["status"] == "quote_stale"


def test_broker_time_and_receipt_time_are_distinct(conn, cfg, pub, clock):
    env = pub.quote()
    clock.advance(1.5)
    feed(conn, env, clock)
    q = state(conn, cfg, clock)["quote"]
    assert q["broker_time_utc"] == "2026-11-23T12:00:00.000Z"
    assert q["service_received_at_utc"] == "2026-11-23T12:00:01.500Z"
    assert q["receipt_lag_s"] == 1.5
    assert q["broker_time_server_clock"] == "2026-11-23T14:00:00.000"   # server wall clock is UTC+2, not UTC


def test_market_closed_old_broker_time_is_stale_even_if_just_sent(conn, cfg, pub, clock):
    env = pub.quote()
    env["payload"]["broker_time_msc"] -= 2 * 86400 * 1000     # connector restarted Sunday; last tick Friday
    feed(conn, pub.heartbeat(), clock); feed(conn, env, clock)
    s = state(conn, cfg, clock)
    assert s["health"]["status"] == "quote_stale" and "broker" in s["health"]["label"]


def test_sequence_gap_is_counted(conn, cfg, pub, clock):
    feed(conn, pub.heartbeat(), clock)      # seq 1
    feed(conn, pub.quote(), clock)          # seq 2
    pub.seq += 1                            # seq 3 never arrives
    feed(conn, pub.quote(), clock)          # seq 4
    assert state(conn, cfg, clock)["coverage"]["sequence_gaps"] == 1


def test_heartbeat_gap_is_reported_as_uncovered_interval(conn, cfg, pub, clock):
    feed(conn, pub.heartbeat(), clock); clock.advance(60); feed(conn, pub.heartbeat(), clock)
    g = state(conn, cfg, clock)["coverage"]["heartbeat_gaps_24h"]
    assert len(g) == 1 and g[0]["seconds"] == 60.0


# ---- mailbox watcher -------------------------------------------------------------------------------
def make_watcher(cfg, clock, source="fixture-publisher"):
    w = MailboxWatcher(cfg.mailbox, cfg.dsn, source, IngestStats(), clock=clock)
    w.MIN_AGE_S = 0
    return w


def test_watcher_acks_only_after_commit_and_deletes_file(conn, cfg, pub, clock):
    pub.write(pub.heartbeat()); pub.write(pub.quote())
    (cfg.mailbox / "outbox" / "000000000009-half.json.tmp").write_text("{not json yet")   # in-flight file
    w = make_watcher(cfg, clock)
    assert w.scan_once() == 2
    assert count(conn) == 2
    assert sorted(p.name for p in (cfg.mailbox / "outbox").iterdir()) == ["000000000009-half.json.tmp"]
    ack = json.loads((cfg.mailbox / "ack.json").read_text())
    assert ack["last_acked_seq"] == 2 and ack["terminal_session"] == "sessA"


def test_watcher_redelivered_file_is_one_record(conn, cfg, pub, clock):
    env = pub.quote()
    w = make_watcher(cfg, clock)
    pub.write(env); w.scan_once()
    pub.write(env, filename="again.json"); w.scan_once()
    assert count(conn) == 1
    assert w.stats.snapshot()["duplicates_this_run"] == 1
    assert list((cfg.mailbox / "outbox").iterdir()) == []


def test_watcher_keeps_file_if_database_is_down(cfg, pub, clock):
    pub.write(pub.heartbeat())
    w = MailboxWatcher(cfg.mailbox, "host=/nonexistent port=1 user=x dbname=x", "fixture-publisher",
                       IngestStats(), clock=clock)
    w.MIN_AGE_S = 0
    try:
        w.scan_once()
        raised = False
    except Exception:
        raised = True
    assert raised and len(list((cfg.mailbox / "outbox").iterdir())) == 1, "nothing may be acked unless committed"


def test_watcher_quarantines_garbage_and_journals_the_rejection(conn, cfg, pub, clock):
    (cfg.mailbox / "outbox").mkdir(parents=True, exist_ok=True)
    (cfg.mailbox / "outbox" / "bad.json").write_text("{oops")
    make_watcher(cfg, clock).scan_once()
    assert (cfg.mailbox / "rejected" / "bad.json").exists()
    assert conn.execute("SELECT reason FROM ingest_rejections").fetchone()["reason"] == "BAD_JSON"


def test_state_is_reconstructed_from_journal_by_a_fresh_connection(conn, cfg, pub, clock, test_dsn):
    """'Refresh' = brand new connection, no in-memory state: identical latest observation."""
    prime(conn, pub, clock)
    a = state(conn, cfg, clock)
    from sessionledger import db
    with db.connect(test_dsn, autocommit=True) as fresh:
        b = build_state(fresh, cfg, None, clock())
    for k in ("quote", "binding", "heartbeat", "symbol", "health"):
        assert a[k] == b[k]
