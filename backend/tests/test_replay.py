"""B2 replay tests. All data here is SYNTHETIC (built in-memory); it exercises the code, not the market."""
import json
from datetime import datetime, timedelta, timezone

import pytest

from sessionledger.replay import engine
from sessionledger.replay.bars import ServerClock, parse_bars

UTC = timezone.utc
T0 = datetime(2026, 11, 24, 8, 0, 0, tzinfo=UTC)          # 10:00 on the broker server clock (UTC+2)
HEADER = "<DATE>\t<TIME>\t<OPEN>\t<HIGH>\t<LOW>\t<CLOSE>\t<TICKVOL>\t<VOL>\t<SPREAD>\n"


def bars_file(offsets_min, lo="1.09900", hi="1.10100", mid="1.10000"):
    rows = []
    for m in offsets_min:
        t = (T0 + timedelta(minutes=m) + timedelta(hours=2))
        rows.append(f"{t:%Y.%m.%d}\t{t:%H:%M:%S}\t{mid}\t{hi}\t{lo}\t{mid}\t100\t0\t3\n")
    return (HEADER + "".join(rows)).encode()


def ev_quote(session, seq, t, bid="1.10000", received_lag_ms=300):
    ms = int(t.timestamp() * 1000)
    return {"event_id": f"{session}:{seq}", "type": "quote", "session": session, "seq": seq,
            "sent_at_utc": t.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "received_at_utc": (t + timedelta(milliseconds=received_lag_ms)).isoformat().replace("+00:00", "Z"),
            "binding_id": 1, "symbol": "EURUSD", "bid": bid, "ask": "1.10003",
            "broker_time_msc": ms + 7_200_000, "server_utc_offset_s": 7200}


def ev_beat(session, seq, t, connected=True):
    return {"event_id": f"{session}:{seq}", "type": "heartbeat", "session": session, "seq": seq,
            "sent_at_utc": t.strftime("%Y-%m-%dT%H:%M:%SZ"), "received_at_utc": t.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "binding_id": 1, "terminal_connected": connected, "publishing_quotes": True}


def journal(events):
    return (json.dumps({"kind": "journal-observation-snapshot", "version": 1, "window_utc": ["a", "b"],
                        "bindings": [{"id": 1, "status": "active", "login_mask": "***000", "trade_mode": "DEMO"}],
                        "events": events}, sort_keys=True, separators=(",", ":")) + "\n").encode()


def scenario():
    ev, seq = [], 0
    for sec in list(range(0, 300, 2)) + list(range(630, 900, 2)):      # quotes 08:00-08:05, 08:10:30-08:15
        seq += 1
        ev.append(ev_quote("S1", seq, T0 + timedelta(seconds=sec)))
    for sec in range(1, 900, 2):                                        # heartbeats; one says disconnected at 08:08:01
        seq += 1
        ev.append(ev_beat("S1", seq, T0 + timedelta(seconds=sec), connected=(sec != 481)))
    return ev


BARS = bars_file([0, 5, 10, 15, 25])                                    # 08:20 bar missing; 08:25 bar is still open at as-of
AS_OF = T0 + timedelta(minutes=27)
CLOCK = ServerClock()


def run(bars=BARS, ev=None):
    return engine.run_replay(bars, journal(ev if ev is not None else scenario()), AS_OF, CLOCK)


def test_parse_converts_server_time_to_utc():
    c = parse_bars(bars_file([0]), CLOCK)[0]
    assert c.open_utc == T0 and c.close_utc == T0 + timedelta(minutes=5)


def test_parse_rejects_misaligned_and_out_of_window():
    bad = HEADER + "2026.11.24\t10:03:00\t1\t2\t0.5\t1.5\t1\t0\t3\n"
    with pytest.raises(ValueError, match="5-minute"):
        parse_bars(bad.encode(), CLOCK)
    summer = HEADER + "2026.07.01\t10:00:00\t1\t2\t0.5\t1.5\t1\t0\t3\n"
    with pytest.raises(ValueError, match="fixed-offset window"):
        parse_bars(summer.encode(), CLOCK)


def test_two_runs_are_byte_identical(tmp_path):
    a, b = tmp_path / "a.json", tmp_path / "b.json"
    engine.write_output(run(), str(a))
    engine.write_output(run(), str(b))
    res = engine.compare_outputs(str(a), str(b))
    assert res["bytes_identical"] and res["decision_ids_identical"] and res["decision_records_identical"]


def test_decision_ids_depend_on_inputs():
    assert run()["decisions"][0]["decision_id"] != run(ev=scenario()[:-1])["decisions"][0]["decision_id"]


def test_open_candle_excluded_and_bar_gap_flagged():
    out = run()
    assert out["excluded_open_candles"] == ["2026-11-24T08:25:00Z"]
    assert [d["candle"]["open_utc"] for d in out["decisions"]][-1] == "2026-11-24T08:15:00Z"
    gap = out["bar_gaps"][0]
    assert gap["missing_bars"] == 1 and gap["after_close_utc"] == "2026-11-24T08:20:00Z"


def test_no_entries_or_exits_only_observe_records():
    for d in run()["decisions"]:
        assert d["action"] == "NONE" and "NO_STRATEGY_FROZEN" in d["reason_codes"]


def test_outage_marked_with_disconnected_heartbeat():
    out = run()
    g = [x for x in out["observation_gaps"] if x["kind"] == "TERMINAL_DISCONNECTED_SEEN"]
    assert len(g) == 1 and g[0]["disconnected_heartbeats_inside"] == 1 and g[0]["duration_s"] > 300
    by_open = {d["candle"]["open_utc"]: d["data_quality"]["connector_status"] for d in out["decisions"]}
    assert by_open["2026-11-24T08:00:00Z"] == "OBSERVED"
    assert by_open["2026-11-24T08:05:00Z"] == "OBSERVATION_GAP"
    assert by_open["2026-11-24T08:10:00Z"] == "OBSERVATION_GAP"       # gap ends 08:10:30 inside this candle
    assert by_open["2026-11-24T08:15:00Z"] == "NOT_OBSERVED"          # connector events end at 08:15:00


def test_quiet_gap_without_disconnect_is_quote_silence():
    ev = [e for e in scenario() if not (e["type"] == "heartbeat" and not e["terminal_connected"])]
    kinds = {g["kind"] for g in run(ev=ev)["observation_gaps"]}
    assert kinds == {"QUOTE_SILENCE"}


def test_evidence_received_after_decision_time_is_not_eligible():
    ev = scenario()
    ev[149]["received_at_utc"] = (T0 + timedelta(minutes=5, seconds=2)).isoformat().replace("+00:00", "Z")  # last quote of candle 0
    d0 = run(ev=ev)["decisions"][0]
    assert d0["evidence"]["quotes_received_after_decision"] == 1
    assert d0["evidence"]["quotes_eligible"] == 149


def test_offset_crosscheck_flags_wrong_offset():
    ok = run()["offset_crosscheck"]
    assert ok["outside"] == 0 and ok["within"] > 0
    bad = run(bars=bars_file([0, 5, 10, 15, 25], lo="1.19900", hi="1.20100", mid="1.20000"))["offset_crosscheck"]
    assert bad["within"] == 0 and bad["outside"] > 0


def test_check_export_accepts_matching_meta_and_flags_open_candle():
    from sessionledger.replay.export_check import check_export
    csv = bars_file([0, 5, 10])
    meta = {"kind": "mt5-bars-export", "complete": True, "issues": "", "server_utc_offset_s": 7200, "bars": 3,
            "cutoff_utc": "2026-11-24T08:15:30Z", "first_bar_open_server": "2026.11.24 10:00:00",
            "last_bar_open_server": "2026.11.24 10:10:00"}
    assert check_export(json.dumps(meta).encode(), csv)["ok"]
    meta["cutoff_utc"] = "2026-11-24T08:12:00Z"                        # last bar closes 08:15 > cutoff -> still open
    res = check_export(json.dumps(meta).encode(), csv)
    assert not res["ok"] and any("still open" in p for p in res["problems"])


def test_check_export_reads_meta_with_unescaped_backslash_and_says_so():
    from sessionledger.replay.export_check import check_export
    csv = bars_file([0, 5, 10])
    meta = ('{"kind": "mt5-bars-export", "complete": true, "issues": "", "server_utc_offset_s": 7200, "bars": 3, '
            '"cutoff_utc": "2026-11-24T08:15:30Z", "first_bar_open_server": "2026.11.24 10:00:00", '
            '"last_bar_open_server": "2026.11.24 10:10:00", "csv_file": "SessionLedgerExport\\eurusd-m5-bars.csv"}')
    res = check_export(meta.encode(), csv)
    assert res["ok"] and res["meta_repaired_on_read"] is True


def test_gap_with_stopped_heartbeats_is_connector_silent_not_terminal_disconnected():
    kept = []
    for e in scenario():
        t = datetime.strptime(e["sent_at_utc"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
        sec = int((t - T0).total_seconds())
        if e["type"] == "heartbeat" and 301 <= sec <= 629 and sec != 481:   # Mac "asleep": one stray false heartbeat only
            continue
        kept.append(e)
    gap = [g for g in run(ev=kept)["observation_gaps"] if g["duration_s"] > 300][0]
    assert gap["kind"] == "CONNECTOR_SILENT" and gap["longest_heartbeat_silence_s"] > 15 and gap["disconnected_heartbeats_inside"] == 1
