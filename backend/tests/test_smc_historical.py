"""Frozen historical SMC v1 classifier. All data is SYNTHETIC (built in memory); it tests the code, not the market."""
import json
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal as D

import pytest

from sessionledger.replay import signals as S
from sessionledger.replay.bars import Candle, ServerClock

DAY = date(2026, 12, 7)                      # a Monday; London = UTC in winter
L0, H0 = D("1.10000"), D("1.10200")


def tl(day, h, m):
    return datetime.combine(day, time(h, m), tzinfo=S.LONDON).astimezone(timezone.utc)


def session(day=DAY, over=None, watch=None, drop=(), dup=(), end=None):
    """overnight: flat candles touching exactly L0/H0; watch: {"HH:MM": (o,h,l,c)} overrides; default = quiet mid candles."""
    by = {}
    def put(t, o, h, l, c):
        by.setdefault(t, []).append(Candle(t, D(o), D(h), D(l), D(c), 0, None))
    for t in S._slots(day, time(0, 0), time(7, 0)):
        put(t, "1.10100", "1.10100", "1.10100", "1.10100")
    put(S._slots(day, time(3, 0), time(7, 0))[0], "1.10100", "1.10200", "1.10000", "1.10100")   # sets H and L
    by[S._slots(day, time(3, 0), time(7, 0))[0]] = [Candle(S._slots(day, time(3, 0), time(7, 0))[0], D("1.10100"), D("1.10200"), D("1.10000"), D("1.10100"), 0, None)]
    for t in S._slots(day, time(8, 0), time(11, 0)):
        hm = t.astimezone(S.LONDON).strftime("%H:%M")
        o, h, l, c = (watch or {}).get(hm, ("1.10100", "1.10110", "1.10090", "1.10100"))
        put(t, o, h, l, c)
    for hm in drop:
        h, m = map(int, hm.split(":")); by.pop(tl(day, h, m), None)
    for hm in dup:
        h, m = map(int, hm.split(":")); t = tl(day, h, m); by[t].append(by[t][0])
    return by, (end or tl(day, 12, 0))


def run(**kw):
    by, end = session(**kw)
    return S.evaluate_session(kw.get("day", DAY), by, end)


Q = ("1.10100", "1.10110", "1.10090", "1.10100")


def test_range_and_defaults():
    r = run()
    assert r["status"] == "NO_SETUP" and r["range"]["H"] == "1.10200" and r["range"]["L"] == "1.10000"
    assert r["range"]["expected_candles"] == 84 and r["action"] == "NONE"


def test_sweep_and_confirm_on_the_same_candle_known_at_close():
    r = run(watch={"09:00": ("1.10190", "1.10215", "1.10150", "1.10180")})
    assert r["status"] == "QUALIFIES"
    s = r["signal"]
    assert (s["direction"], s["confirming_candle_open_london"], s["known_at_london"], s["confirmed_on_sweep_candle"]) == ("short", "09:00", "09:05", True)


def test_confirms_on_next_candle_and_may_open_outside():
    r = run(watch={"09:00": ("1.10190", "1.10215", "1.10190", "1.10230"), "09:05": ("1.10230", "1.10235", "1.10180", "1.10180")})
    assert r["signal"]["confirming_candle_open_london"] == "09:05" and r["signal"]["known_at_london"] == "09:10"


def test_downward_sweep_is_long_and_third_candle_confirms():
    r = run(watch={"09:00": ("1.10010", "1.10020", "1.09985", "1.09970"), "09:05": ("1.09970", "1.09975", "1.09960", "1.09965"),
                   "09:10": ("1.09965", "1.10030", "1.09960", "1.10020")})
    assert r["signal"]["direction"] == "long" and r["signal"]["confirming_candle_open_london"] == "09:10"


def test_fourth_candle_is_too_late_sweep_expires():
    w = {"09:00": ("1.10190", "1.10215", "1.10190", "1.10230"), "09:05": ("1.10230", "1.10240", "1.10225", "1.10235"),
         "09:10": ("1.10235", "1.10240", "1.10225", "1.10230"), "09:15": ("1.10230", "1.10235", "1.10150", "1.10150")}
    r = run(watch=w)
    assert r["status"] == "NO_SETUP" and any(e["kind"] == "SWEEP_EXPIRED" for e in r["events"])


def test_close_on_boundary_or_through_opposite_side_does_not_confirm():
    up_out = {"09:10": ("1.10230", "1.10240", "1.10225", "1.10235")}      # third candle also closes outside
    dn_out = {"09:10": ("1.09970", "1.09975", "1.09960", "1.09965")}
    sw_up = {"09:00": ("1.10190", "1.10215", "1.10190", "1.10230")}
    sw_dn = {"09:00": ("1.10010", "1.10020", "1.09985", "1.09970")}
    assert run(watch={**sw_up, **up_out, "09:05": ("1.10230", "1.10235", "1.10190", "1.10200")})["status"] == "NO_SETUP"      # = H
    assert run(watch={**sw_up, **up_out, "09:05": ("1.10230", "1.10235", "1.09990", "1.09995")})["status"] == "NO_SETUP"      # < L
    assert run(watch={**sw_dn, **dn_out, "09:05": ("1.09970", "1.10010", "1.09960", "1.10000")})["status"] == "NO_SETUP"      # = L
    assert run(watch={**sw_dn, **dn_out, "09:05": ("1.09970", "1.10210", "1.09960", "1.10205")})["status"] == "NO_SETUP"      # > H
    just = run(watch={**sw_up, **up_out, "09:05": ("1.10230", "1.10235", "1.10190", "1.10199")})                             # H - 0.1 pip
    assert just["status"] == "QUALIFIES"


def test_touch_and_sub_pip_poke_is_not_a_sweep():
    r = run(watch={"09:00": ("1.10190", "1.10200", "1.10150", "1.10150"), "09:05": ("1.10150", "1.10209", "1.10140", "1.10150")})
    assert r["status"] == "NO_SETUP"
    assert [e["kind"] for e in r["events"]] == ["TOUCH", "TOUCH"]
    exactly = run(watch={"09:00": ("1.10190", "1.10210", "1.10150", "1.10150")})     # exactly 1.0 pip is a sweep
    assert any(e["kind"] == "SWEEP" for e in exactly["events"])


def test_sweep_requires_open_inside():
    r = run(watch={"09:00": ("1.10250", "1.10300", "1.10150", "1.10150")})           # opens outside: no sweep, no signal
    assert r["status"] == "NO_SETUP" and r["events"] == []


def test_second_sweep_while_pending_is_ignored_and_earliest_wins():
    w = {"09:00": ("1.10190", "1.10215", "1.10190", "1.10230"), "09:05": ("1.10100", "1.10110", "1.09985", "1.10230"),
         "09:10": ("1.10230", "1.10235", "1.10100", "1.10100")}
    r = run(watch=w)
    kinds = [e["kind"] for e in r["events"]]
    assert "SWEEP_IGNORED_WHILE_PENDING" in kinds and r["signal"]["direction"] == "short"


def test_double_sweep_voids_before_confirmation_even_after_an_expired_sweep():
    both = ("1.10100", "1.10215", "1.09985", "1.10100")
    assert run(watch={"09:00": both})["status"] == "SESSION_VOID_DOUBLE_SWEEP"
    w = {"09:00": ("1.10190", "1.10215", "1.10190", "1.10230"), "09:05": ("1.10230", "1.10240", "1.10225", "1.10235"),
         "09:10": ("1.10235", "1.10240", "1.10225", "1.10230"), "09:30": both}
    assert run(watch=w)["status"] == "SESSION_VOID_DOUBLE_SWEEP"


def test_double_sweep_after_confirmed_signal_never_changes_it():
    r = run(watch={"09:00": ("1.10190", "1.10215", "1.10150", "1.10180"), "09:30": ("1.10100", "1.10215", "1.09985", "1.10100")})
    assert r["status"] == "QUALIFIES" and r["signal"]["confirming_candle_open_london"] == "09:00"
    assert r["events"][-1]["kind"] == "LATER_SWEEP_NOT_TAKEN_ATTEMPT_USED"


def test_sweep_pending_at_window_end_is_cut_off_not_extended():
    r = run(watch={"10:55": ("1.10190", "1.10215", "1.10190", "1.10230")})
    assert r["status"] == "NO_SETUP" and r["events"][-1]["kind"] == "SWEEP_EXPIRED_AT_WINDOW_END"


def test_sweep_before_watch_window_does_not_count():
    by, end = session()
    t = tl(DAY, 7, 30)
    by[t] = [Candle(t, D("1.10190"), D("1.10250"), D("1.10150"), D("1.10150"), 0, None)]
    assert S.evaluate_session(DAY, by, end)["status"] == "NO_SETUP"


def test_missing_or_duplicated_overnight_candle_is_unevaluable_no_tolerance():
    assert run(drop=("03:20",))["status"] == "RANGE_UNEVALUABLE"
    assert run(dup=("05:05",))["status"] == "RANGE_UNEVALUABLE"


def test_missing_watch_candle_before_signal_is_indeterminate_not_no_setup():
    assert run(drop=("08:30",))["status"] == "SIGNAL_INDETERMINATE_WATCH_GAP"


def test_signal_is_immutable_against_later_gaps():
    r = run(watch={"09:00": ("1.10190", "1.10215", "1.10150", "1.10180")}, drop=("10:00", "10:30"))
    assert r["status"] == "QUALIFIES"


def test_data_ending_early_is_pending_not_a_gap():
    r = run(end=tl(DAY, 9, 0))
    assert r["status"] == "PENDING_DATA_AS_OF_CUTOFF"


def test_summer_day_uses_london_clock_and_still_has_84_candles():
    d = date(2026, 6, 1)
    by, end = session(day=d)
    r = S.evaluate_session(d, by, end)
    assert r["range"]["expected_candles"] == 84 and r["status"] == "NO_SETUP"


def test_clock_change_day_expected_count_is_elapsed_time():
    assert len(S._slots(date(2026, 10, 26), time(0, 0), time(7, 0))) == 84
    assert len(S._slots(date(2026, 10, 25), time(0, 0), time(7, 0))) == 96      # autumn change: 8 elapsed hours
    assert len(S._slots(date(2027, 3, 28), time(0, 0), time(7, 0))) == 72      # spring change: 6 elapsed hours


def test_session_classes_and_reserve():
    assert S.session_class(date(2026, 11, 24)) == "DEVELOPMENT"
    assert S.session_class(date(2026, 11, 25)) == "EVALUATION_RESERVE"
    assert S.session_class(date(2026, 11, 10)) == "PRE_FREEZE_NOT_LABELLED"


def _bars_text(day, rows):
    head = "<DATE>\t<TIME>\t<OPEN>\t<HIGH>\t<LOW>\t<CLOSE>\t<TICKVOL>\t<VOL>\t<SPREAD>\n"
    out = []
    for t, (o, h, l, c) in rows:
        b = t + timedelta(hours=2)
        out.append(f"{b:%Y.%m.%d}\t{b:%H:%M:%S}\t{o}\t{h}\t{l}\t{c}\t10\t0\t3\n")
    return (head + "".join(out)).encode()


def test_reserved_session_is_withheld_unless_evaluation_run():
    day = date(2026, 11, 25)                                         # Wednesday, after the freeze
    by, _ = session(day=day)
    rows = [(t, (c[0].open, c[0].high, c[0].low, c[0].close)) for t, c in sorted(by.items())]
    raw = _bars_text(day, rows)
    doc = S.run_historical(raw, ServerClock())
    s = [x for x in doc["sessions"] if x["london_date"] == "2026-11-25"][0]
    assert s["status"] == "RESERVED_NOT_EVALUATED" and s["session_class"] == "EVALUATION_RESERVE" and s["action"] == "NONE"
    ev = S.run_historical(raw, ServerClock(), evaluation_run=True)
    assert [x for x in ev["sessions"] if x["london_date"] == "2026-11-25"][0]["status"] == "NO_SETUP"


def test_output_is_deterministic_and_all_actions_none(tmp_path):
    day = date(2026, 11, 25)
    by, _ = session(day=day)
    rows = [(t, (c[0].open, c[0].high, c[0].low, c[0].close)) for t, c in sorted(by.items())]
    raw = _bars_text(day, rows)
    a, b = tmp_path / "a.json", tmp_path / "b.json"
    h1 = S.write_output(S.run_historical(raw, ServerClock(), True), str(a))
    h2 = S.write_output(S.run_historical(raw, ServerClock(), True), str(b))
    assert h1 == h2 and S.compare_outputs(str(a), str(b))["bytes_identical"]
    doc = json.loads(a.read_text())
    assert all(s["action"] == "NONE" and s["live_entry"] == "ENTRY_NOT_EVALUABLE_LIVE" for s in doc["sessions"])
    assert doc["inputs"]["journal_read"] is False


def test_regression_reports_first_difference_instead_of_changing_a_threshold(tmp_path):
    import csv
    rows = [["london_open_time", "open", "high", "low", "close"]]
    for t in S._slots(S.PLACEHOLDER_DAY, time(0, 0), time(11, 0)):
        hm = t.astimezone(S.LONDON).strftime("%H:%M")
        rows.append([hm, "1.10100", "1.10200" if hm == "03:00" else "1.10110", "1.10000" if hm == "03:00" else "1.10090", "1.10100"])
    csv.writer(open(tmp_path / "case-A-bars.csv", "w", newline="")).writerows(rows)
    res = S.regress_blind(str(tmp_path), {"A": {"status": "QUALIFIES", "direction": "short"}})
    assert res["all_match"] is False and res["cases"]["A"]["first_difference"]["field"] == "status"
    ok = S.regress_blind(str(tmp_path), {"A": {"status": "NO_SETUP"}},
                         {"map": {"A": "2026-11-23"}, "sessions": [{"london_date": "2026-11-23", "status": "NO_SETUP", "signal": None, "decision_id": "x"}]})
    assert ok["all_match"] and ok["cases"]["A"]["dated_session"]["same_as_case_file"] is True
    bad = S.regress_blind(str(tmp_path), {"A": {"status": "NO_SETUP"}},
                          {"map": {"A": "2026-11-23"}, "sessions": [{"london_date": "2026-11-23", "status": "QUALIFIES", "signal": {"direction": "long"}, "decision_id": "x"}]})
    assert bad["all_match"] is False
