"""Session Review view. Uses the SAVED replay output and bars in the repo (read-only) and checks the view against them."""
import json
import threading
from http.client import HTTPConnection

import pytest

from sessionledger import review
from sessionledger.config import Config
from sessionledger.ingest import IngestStats
from sessionledger.server import make_handler
from http.server import ThreadingHTTPServer


@pytest.fixture(scope="module")
def saved():
    return json.loads(review.OUTPUT_PATH.read_text())


def ev(d, kind):
    return [e for e in d["events"] if e["kind"] == kind]


def test_listing_shows_only_the_seven_development_sessions(saved):
    l = review.list_sessions()
    assert [s["london_date"] for s in l["sessions"]] == ["2026-11-16", "2026-11-17", "2026-11-18", "2026-11-19", "2026-11-20", "2026-11-23", "2026-11-24"]
    assert l["data_class"] == "DEVELOPMENT" and l["withheld"]["evaluation_reserve"] == 0
    by = {s["london_date"]: s for s in saved["sessions"]}
    for s in l["sessions"]:                                      # the list is the classifier's verdicts, unchanged
        assert s["status"] == by[s["london_date"]]["status"]


def test_every_session_view_agrees_with_the_replay_output_and_verifies(saved):
    for rec in saved["sessions"]:
        if rec["session_class"] != "DEVELOPMENT":
            continue
        d = review.session_detail(rec["london_date"])
        assert d["verification"]["ok"] and d["verification"]["integrity"]["ok"], d["verification"]
        assert d["status"] == rec["status"] and d["decision_id"] == rec["decision_id"] and d["action"] == "NONE"
        assert [e["classifier"] for e in d["events"]] == rec["events"]          # nothing added, dropped or reordered
        assert d["live"]["live_confirmation"] == "INDETERMINATE_EVIDENCE_NOT_RECORDED"
        assert d["live"]["live_entry"] == "ENTRY_NOT_EVALUABLE_LIVE"
        if rec["signal"]:
            assert d["signal"] == rec["signal"]


def test_20_nov_acceptance_case():
    d = review.session_detail("2026-11-20")
    assert d["status"] == "QUALIFIES" and d["signal"]["direction"] == "long"
    touch, sweep, conf = ev(d, "TOUCH")[0], ev(d, "SWEEP")[0], ev(d, "CONFIRMED")[0]
    # why the 10:15 poke failed: 0.5 pip below L=1.09612 (low 1.09607), under the 1.0 pip threshold
    assert (touch["candle_open_london"], touch["candle"]["l"], touch["classifier"]["excursion_pips"]) == ("10:15", "1.09607", "0.5")
    assert touch["rule"] == "H5" and any("less than 1.0 pip" in t for t in touch["evidence"])
    assert touch["result_knowable_london"] == "10:20"
    # why the 10:25 sweep qualified: opens inside and goes 4.5 pip below L
    assert (sweep["candle_open_london"], sweep["classifier"]["excursion_pips"], sweep["candle"]["o"]) == ("10:25", "4.5", "1.09615")
    assert sweep["result_knowable_london"] == "10:30"
    # confirmation: candle OPENED 10:30, KNOWABLE 10:35
    assert (conf["candle_open_london"], conf["result_knowable_london"], conf["candle"]["c"]) == ("10:30", "10:35", "1.09630")
    assert d["signal"]["known_at_london"] == "10:35" and conf["window"][-1]["slot"] == 2
    # the 10:20 re-entry candle (opens outside, closes inside) confirmed nothing
    r1020 = next(r for r in d["candles"] if r["open_london"] == "10:20")
    assert r1020["close_inside"] and not r1020["inside_open"] and not r1020["sweep_pending"] and "nothing to confirm" in r1020["note"]


def test_23_nov_expiry_open_versus_knowable():
    d = review.session_detail("2026-11-23")
    assert d["status"] == "NO_SETUP" and d["signal"] is None
    exp = ev(d, "SWEEP_EXPIRED")[0]
    assert exp["classifier"] == {"candle_open_london": "10:25", "kind": "SWEEP_EXPIRED", "side": "down"}
    assert exp["candle_open_london"] == "10:25"                         # the FINAL confirmation candle opened at 10:25
    assert exp["result_knowable_london"] == "10:30"                     # and the expiry is knowable when it completes
    assert [w["open_london"] for w in exp["window"]] == ["10:15", "10:20", "10:25"] and not any(w["inside"] for w in exp["window"])
    assert ev(d, "SWEEP")[0]["candle_open_london"] == "10:15"           # the sweep candle opened earlier
    assert "exactly on the boundary" in " ".join(d["explanation"])      # the 10:10 touch (0 pip beyond)


def test_field_meaning_table_records_what_each_expiry_open_time_means():
    # No saved session ends with a window-end expiry, so only the documented meaning is checked here (see replay/signals.py:143,147).
    assert "SWEEP candle" in review.FIELD_MEANING["SWEEP_EXPIRED_AT_WINDOW_END"]
    assert "LAST" in review.FIELD_MEANING["SWEEP_EXPIRED"]


def test_no_setup_sessions_explain_why():
    assert "opened already outside the range" in " ".join(review.session_detail("2026-11-18")["explanation"])
    assert "none of the" in " ".join(review.session_detail("2026-11-17")["explanation"])


def test_bad_or_withheld_dates_are_refused():
    for bad in ("2026-11-21", "2026-11-25", "x", "../etc/passwd"):
        with pytest.raises(review.ReviewError) as e:
            review.session_detail(bad)
        assert e.value.code in (403, 404)


def test_tampered_replay_output_is_refused(tmp_path, monkeypatch, saved):
    out = json.loads(json.dumps(saved))
    out["sessions"][1]["status"] = "NO_SETUP" if out["sessions"][1]["status"] != "NO_SETUP" else "QUALIFIES"
    p = tmp_path / "out.json"
    p.write_text(json.dumps(out))
    monkeypatch.setattr(review, "OUTPUT_PATH", p)
    with pytest.raises(review.ReviewError) as e:
        review.list_sessions()
    assert e.value.code == 409 and not e.value.detail["ok"]


def test_http_routes_are_get_only_and_hostguarded():
    cfg = Config(mode="fixture", port=0)
    srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(cfg, IngestStats()))
    port = srv.server_address[1]
    cfg.port = port
    srv.RequestHandlerClass = make_handler(cfg, IngestStats())
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        def get(path, method="GET", host=None):
            c = HTTPConnection("127.0.0.1", port, timeout=5)
            c.request(method, path, headers={"Host": host or f"127.0.0.1:{port}"})
            r = c.getresponse()
            return r.status, json.loads(r.read() or b"{}")
        s, j = get("/api/review/session/2026-11-20")
        assert s == 200 and j["status"] == "QUALIFIES"
        assert get("/api/review/session/2026-11-21")[0] in (403, 404)
        assert get("/api/review/sessions", method="POST")[0] == 405
        assert get("/api/review/sessions", host="evil.example:1")[0] == 421
    finally:
        srv.shutdown()


def _window_end_case(tmp_path, monkeypatch):
    """SYNTHETIC: a development date rebuilt with flat bars; sweep candle opens 10:50 London, the 10:55 candle is present,
    neither closes inside. The frozen classifier produces the output; the view is pointed at these temp files only."""
    from datetime import date, time, timedelta
    from sessionledger.replay import signals
    from sessionledger.replay.bars import ServerClock
    day = date(2026, 11, 17)
    rows = []
    for t in signals._slots(day, time(0, 0), time(11, 0)):
        hm = t.astimezone(signals.LONDON).strftime("%H:%M")
        o, h, l, c = "1.10100", "1.10110", "1.10090", "1.10100"
        if hm == "03:00":
            o, h, l, c = "1.10100", "1.10200", "1.10000", "1.10100"            # H = 1.10200, L = 1.10000
        elif hm == "10:50":
            o, h, l, c = "1.10190", "1.10215", "1.10185", "1.10230"            # opens inside, high 1.5 pip above H, closes outside
            h = "1.10235"
        elif hm == "10:55":
            o, h, l, c = "1.10230", "1.10240", "1.10205", "1.10225"            # present, closes outside -> no confirmation
        b = t + timedelta(hours=2)
        rows.append(f"{b:%Y.%m.%d}\t{b:%H:%M:%S}\t{o}\t{h}\t{l}\t{c}\t10\t0\t3\n")
    raw = ("<DATE>\t<TIME>\t<OPEN>\t<HIGH>\t<LOW>\t<CLOSE>\t<TICKVOL>\t<VOL>\t<SPREAD>\n" + "".join(rows)).encode()
    bars, out = tmp_path / "bars.csv", tmp_path / "out.json"
    bars.write_bytes(raw)
    signals.write_output(signals.run_historical(raw, ServerClock()), str(out))
    monkeypatch.setattr(review, "BARS_PATH", bars)
    monkeypatch.setattr(review, "OUTPUT_PATH", out)
    return json.loads(out.read_text())


def test_window_end_expiry_shows_sweep_open_1050_and_knowable_1100(tmp_path, monkeypatch):
    out = _window_end_case(tmp_path, monkeypatch)
    rec = out["sessions"][0]
    assert rec["status"] == "NO_SETUP" and rec["action"] == "NONE"
    assert rec["events"][-1] == {"candle_open_london": "10:50", "kind": "SWEEP_EXPIRED_AT_WINDOW_END", "side": "up"}
    d = review.session_detail("2026-11-17")
    assert d["verification"]["ok"] and d["verification"]["integrity"]["ok"]
    e = [x for x in d["events"] if x["kind"] == "SWEEP_EXPIRED_AT_WINDOW_END"][0]
    assert e["candle_open_london"] == "10:50"                              # the sweep candle opened at 10:50
    assert e["deciding_candle"]["open_london"] == "10:55"                  # final permitted confirmation candle
    assert e["result_knowable_london"] == "11:00"                          # expiry knowable when 10:55 closes, not 10:55
    assert [(w["open_london"], w["knowable_london"], w["inside"]) for w in e["window"]] == [("10:50", "10:55", False), ("10:55", "11:00", False)]
    assert "10:50" in " ".join(d["explanation"]) and "11:00" in " ".join(d["explanation"])
    r = {x["open_london"]: x for x in d["candles"]}
    assert "SWEEP" in r["10:50"]["roles"] and "SWEEP_EXPIRED_AT_WINDOW_END" in r["10:55"]["roles"]


def _states(day):
    return {r["open_london"]: r["state_at_close"] for r in review.session_detail(day)["candles"]}


def test_state_at_close_20_nov_matches_the_owner_walkthrough():
    s = _states("2026-11-20")
    assert (s["10:15"], s["10:20"], s["10:25"], s["10:30"]) == (
        "No sweep pending", "No sweep pending", "Sweep pending · candle 1 of 3", "Confirmed · long")
    assert s["10:35"] == s["10:55"] == "Signal recorded · attempt used" and s["08:00"] == "No sweep pending"


def test_state_at_close_23_nov_expires_on_the_10_25_candle():
    d = review.session_detail("2026-11-23")
    s = {r["open_london"]: r for r in d["candles"]}
    assert [s[h]["state_at_close"] for h in ("10:10", "10:15", "10:20", "10:25", "10:30")] == [
        "No sweep pending", "Sweep pending · candle 1 of 3", "Sweep pending · candle 2 of 3", "Expired · no confirmation", "No sweep pending"]
    assert (s["10:25"]["open_london"], s["10:25"]["knowable_london"]) == ("10:25", "10:30")
    assert [r["open_london"] for r in d["candles"] if r["decisive"]] == ["10:10", "10:15", "10:20", "10:25"]


def test_state_at_close_is_derived_only_from_recorded_events():
    hms = [f"{h:02d}:{m:02d}" for h in (8, 9, 10) for m in range(0, 60, 5)]
    # window-end expiry: classifier names the event by the SWEEP candle; the expiry belongs to the last candle
    s = review.state_at_close(hms, [{"candle_open_london": "10:50", "kind": "SWEEP", "side": "up"},
                                    {"candle_open_london": "10:50", "kind": "SWEEP_EXPIRED_AT_WINDOW_END", "side": "up"}])
    assert (s["10:50"], s["10:55"]) == (("PENDING", "Sweep pending · candle 1 of 3"), ("EXPIRED", "Expired · window ended"))
    v = review.state_at_close(hms, [{"candle_open_london": "09:00", "kind": "SESSION_VOID_DOUBLE_SWEEP"}])
    assert v["08:55"][0] == "IDLE" and v["09:00"][0] == "VOID" and v["10:55"] == ("VOID", "Session void")
    same = review.state_at_close(hms, [{"candle_open_london": "09:00", "kind": "SWEEP", "side": "down"},
                                       {"candle_open_london": "09:00", "kind": "CONFIRMED", "direction": "long"}])
    assert same["09:00"] == ("CONFIRMED", "Confirmed · long") and same["09:05"][0] == "SIGNAL_RECORDED"
    ign = review.state_at_close(hms, [{"candle_open_london": "09:00", "kind": "SWEEP", "side": "up"},
                                      {"candle_open_london": "09:05", "kind": "SWEEP_IGNORED_WHILE_PENDING", "side": "down"},
                                      {"candle_open_london": "09:10", "kind": "SWEEP_EXPIRED", "side": "up"}])
    assert [ign[h][1] for h in ("09:00", "09:05", "09:10", "09:15")] == [
        "Sweep pending · candle 1 of 3", "Sweep pending · candle 2 of 3", "Expired · no confirmation", "No sweep pending"]


def test_every_development_session_has_a_state_for_every_candle_and_still_verifies(saved):
    for rec in saved["sessions"]:
        if rec["session_class"] != "DEVELOPMENT":
            continue
        d = review.session_detail(rec["london_date"])
        assert d["verification"]["ok"]
        assert all(r.get("state_at_close") for r in d["candles"] if not r.get("missing"))
