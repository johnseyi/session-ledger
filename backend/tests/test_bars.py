"""Completed-bar evidence (BAR_RECORD). All data SYNTHETIC (fixture publisher); tests code, not the market."""
import json
from datetime import datetime, timedelta, timezone

from conftest import feed

UTC = timezone.utc
B0 = datetime(2026, 11, 23, 11, 55, tzinfo=UTC)          # the clock fixture starts at 12:00Z = this bar's close


def bars(conn):
    return conn.execute("SELECT * FROM bars ORDER BY bar_open_utc").fetchall()


def test_completed_bar_is_recorded_with_all_fields(conn, pub, clock):
    clock.advance(0.8)
    r = feed(conn, pub.bar(B0, "1.08500", "1.08530", "1.08490", "1.08520"), clock)
    assert r.status == "inserted" and r.bar_status == "new"
    b = bars(conn)[0]
    assert (b["server"], b["symbol"], b["timeframe"]) == ("Fixture-Demo", "EURUSD.synthetic", "M5")
    assert b["bar_open_utc"] == B0 and b["bar_close_utc"] == B0 + timedelta(minutes=5)
    assert b["bar_open_server"] == "2026-11-23T13:55:00" and b["server_utc_offset_s"] == 7200
    assert [str(b[k]) for k in ("open", "high", "low", "close")] == ["1.08500", "1.08530", "1.08490", "1.08520"]
    assert b["first_delivery"] == "live" and b["first_catch_up_reason"] is None
    assert b["first_received_at_utc"] == clock() and b["first_recorded_at_utc"] >= b["first_received_at_utc"] - timedelta(days=1)
    assert b["first_source_key"] == "sessA:1" and b["deliveries"] == 1 and b["live_deliveries"] == 1


def test_same_envelope_twice_is_one_event_and_one_bar(conn, pub, clock):
    env = pub.bar(B0, "1.08500", "1.08530", "1.08490", "1.08520")
    assert feed(conn, env, clock).status == "inserted"
    clock.advance(3)
    assert feed(conn, env, clock).status == "duplicate"
    assert conn.execute("SELECT count(*) n FROM events WHERE event_type='bar'").fetchone()["n"] == 1
    b = bars(conn)
    assert len(b) == 1 and b[0]["deliveries"] == 1


def test_same_bar_from_a_new_session_is_one_logical_bar_and_keeps_first_knowledge(conn, pub, clock):
    feed(conn, pub.bar(B0, "1.08500", "1.08530", "1.08490", "1.08520"), clock)
    first_known = clock()
    clock.advance(600)                                        # connector restarted 10 min later and re-sent it
    pub.set_account("A", session="sessA2")
    r = feed(conn, pub.bar(B0, "1.08500", "1.08530", "1.08490", "1.08520", delivery="catch_up", catch_up_reason="startup"), clock)
    assert r.status == "inserted" and r.bar_status == "repeat"
    b = bars(conn)
    assert len(b) == 1
    assert b[0]["deliveries"] == 2 and b[0]["live_deliveries"] == 1 and b[0]["conflicting_deliveries"] == 0
    assert b[0]["first_received_at_utc"] == first_known and b[0]["first_delivery"] == "live"
    assert b[0]["last_received_at_utc"] == clock()


def test_bar_first_seen_as_catch_up_stays_catch_up_and_known_at_arrival(conn, pub, clock):
    # interruption: connector offline across 12:00-12:10 closes; on reconnect it fetches the missed bars
    clock.advance(20 * 60)                                    # arrives at 12:20Z
    for i in range(3):
        feed(conn, pub.bar(B0 + timedelta(minutes=5 * i), "1.08500", "1.08530", "1.08490", "1.08520",
                           delivery="catch_up", catch_up_reason="reconnect"), clock)
    b = bars(conn)
    assert [x["first_delivery"] for x in b] == ["catch_up"] * 3
    assert all(x["first_catch_up_reason"] == "reconnect" for x in b)
    # the workspace learned these at 12:20, never at their closes
    assert all(x["first_received_at_utc"] == clock() for x in b)
    assert [(x["first_received_at_utc"] - x["bar_close_utc"]).total_seconds() for x in b] == [1200, 900, 600]
    # a later "live" copy (should not happen, but if it does) never upgrades the first knowledge
    pub.set_account("A", session="sessA3")
    clock.advance(5)
    feed(conn, pub.bar(B0, "1.08500", "1.08530", "1.08490", "1.08520"), clock)
    first = bars(conn)[0]
    assert first["first_delivery"] == "catch_up" and first["live_deliveries"] == 1


def test_different_values_for_the_same_bar_are_kept_as_a_conflict(conn, pub, clock):
    feed(conn, pub.bar(B0, "1.08500", "1.08530", "1.08490", "1.08520"), clock)
    pub.set_account("A", session="sessA2")
    clock.advance(60)
    r = feed(conn, pub.bar(B0, "1.08500", "1.08535", "1.08490", "1.08520", delivery="catch_up", catch_up_reason="startup"), clock)
    assert r.bar_status == "conflict"
    b = bars(conn)[0]
    assert str(b["high"]) == "1.08530" and b["conflicting_deliveries"] == 1        # first values kept
    c = conn.execute("SELECT values_json FROM bar_conflicts").fetchone()["values_json"]
    assert c["high"] == "1.08535" and c["delivery"] == "catch_up"


def test_incomplete_bar_is_rejected(conn, pub, clock):
    open_now = B0 + timedelta(minutes=5)                      # 12:00 bar, clock is 12:00: still open
    r = feed(conn, pub.bar(open_now, "1.08500", "1.08530", "1.08490", "1.08520"), clock)
    assert r.status == "rejected" and r.reason == "BAR_NOT_COMPLETE"
    assert bars(conn) == []


def test_bad_bars_are_rejected_not_repaired(conn, pub, clock):
    cases = [
        (dict(o="1.08500", h="1.08480", l="1.08490", c="1.08520"), "BAR_OHLC"),
        (dict(o="1.08500", h="1.08530", l="1.08490", c="1.08520", delivery="live", catch_up_reason="startup"), "BAR_DELIVERY"),
        (dict(o="1.08500", h="1.08530", l="1.08490", c="1.08520", delivery="catch_up"), "BAR_DELIVERY"),
        (dict(o="1.08500", h="1.08530", l="1.08490", c="1.08520", server="Other-Server"), "BAR_SERVER"),
        (dict(o="1.08500", h="1.08530", l="1.08490", c="1.08520", timeframe="M1"), "BAR_TIMEFRAME"),
    ]
    for kw, reason in cases:
        o, h, l, c = kw.pop("o"), kw.pop("h"), kw.pop("l"), kw.pop("c")
        r = feed(conn, pub.bar(B0, o, h, l, c, **kw), clock)
        assert (r.status, r.reason) == ("rejected", reason)
    env = pub.bar(B0, "1.08500", "1.08530", "1.08490", "1.08520")
    env["payload"]["bar_open_server_s"] += 60
    assert feed(conn, env, clock).reason == "BAR_ALIGNMENT"
    assert bars(conn) == []


def test_real_account_bars_never_reach_the_journal(conn, pub, clock):
    pub.set_account("REAL")
    r = feed(conn, pub.bar(B0, "1.08500", "1.08530", "1.08490", "1.08520"), clock)
    assert (r.status, r.reason) == ("rejected", "NOT_DEMO")


def test_watcher_redelivered_bar_file_is_one_logical_bar(conn, cfg, pub, clock):
    import os, time
    from sessionledger.ingest import IngestStats, MailboxWatcher
    env = pub.bar(B0, "1.08500", "1.08530", "1.08490", "1.08520")
    w = MailboxWatcher(cfg.mailbox, cfg.dsn, "fixture-publisher", IngestStats(), clock=clock)
    for name in (None, "redelivery-bar.json"):
        f = pub.write(env, filename=name)
        os.utime(f, (time.time() - 5, time.time() - 5))
        w.scan_once()
        assert not f.exists()
    assert len(bars(conn)) == 1 and bars(conn)[0]["deliveries"] == 1
    assert conn.execute("SELECT duplicate_count FROM events WHERE event_type='bar'").fetchone()["duplicate_count"] == 1


def test_quotes_and_heartbeats_unchanged_alongside_bars(conn, cfg, pub, clock):
    from sessionledger.state import build_state
    from sessionledger.ingest import IngestStats
    feed(conn, pub.heartbeat(), clock)
    feed(conn, pub.quote(), clock)
    feed(conn, pub.bar(B0, "1.08500", "1.08530", "1.08490", "1.08520"), clock)
    feed(conn, pub.quote(), clock)
    s = build_state(conn, cfg, IngestStats().snapshot(), clock())
    assert s["health"]["status"] == "fresh" and s["quote"]["event_id"] == "sessA:4"
    assert s["counts"]["by_type"] == {"heartbeat": 1, "quote": 2, "bar": 1}
    assert s["coverage"]["sequence_gaps"] == 0


def test_journal_snapshot_for_replay_excludes_bars(conn, pub, clock, test_dsn, tmp_path):
    from sessionledger.replay.journal_snapshot import export_window
    conn.execute("UPDATE events SET origin='mt5'")             # export_window reads mt5 rows only
    feed(conn, pub.quote(), clock)
    feed(conn, pub.bar(B0, "1.08500", "1.08530", "1.08490", "1.08520"), clock)
    conn.execute("UPDATE events SET origin='mt5'")
    out = tmp_path / "snap.json"
    export_window(test_dsn, clock() - timedelta(hours=1), clock() + timedelta(hours=1), str(out))
    assert {e["type"] for e in json.loads(out.read_text())["events"]} == {"quote"}


def test_catch_up_gap_bar_passes_validation_and_keeps_its_reason(conn, pub, clock):
    # Pre-deployment check 2: the v0.2.1 connector can emit delivery=catch_up, catch_up_reason=gap.
    clock.advance(90)
    env = pub.bar(B0, "1.08500", "1.08530", "1.08490", "1.08520", delivery="catch_up", catch_up_reason="gap")
    r = feed(conn, env, clock)
    assert (r.status, r.bar_status) == ("inserted", "new")
    b = bars(conn)[0]
    assert (b["first_delivery"], b["first_catch_up_reason"], b["live_deliveries"]) == ("catch_up", "gap", 0)
    p = conn.execute("SELECT envelope->'payload' AS p FROM events WHERE event_type='bar'").fetchone()["p"]
    assert (p["delivery"], p["catch_up_reason"]) == ("catch_up", "gap")
