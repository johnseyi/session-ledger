"""Acceptance tests for SMC v1 B2 simulated accounting (spec rev C). Synthetic bars unless a test names a dev session.
Simulated paper accounting only: no orders, no fills."""
import copy
import hashlib
import json
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from pathlib import Path

import pytest

from sessionledger.replay import accounting as A
from sessionledger.replay.bars import Candle, ServerClock

ROOT = Path(__file__).resolve().parents[2]
FROZEN = ROOT / "replay/outputs/smc-v1-historical-r3a-run1.json"
BARS = ROOT / "replay/inputs/eurusd-m5-bars.csv"
SIGNALS_PY = ROOT / "backend/sessionledger/replay/signals.py"
DAY = date(2026, 12, 1)                     # a Tuesday; London = UTC in December
UTC = timezone.utc
D = Decimal
LONG = dict(direction="long", stop=D("1.09500"), target=D("1.09700"), neutral=D("1.09600"))
SHORT = dict(direction="short", stop=D("1.10300"), target=D("1.10100"), neutral=D("1.10200"))


def t(hm: str) -> datetime:
    return datetime.combine(DAY, time(int(hm[:2]), int(hm[3:])), UTC)


def book(lv: dict, over: dict | None = None, entry="10:00", missing=(), dup=()):
    """Neutral candles from the entry through 12:00, with overrides {"HH:MM": (o, h, l, c)}."""
    by = {}
    x = t(entry)
    while x <= t("12:00"):
        hm = x.strftime("%H:%M")
        n = lv["neutral"]
        o, h, l, c = (over or {}).get(hm, (n, n, n, n))
        o, h, l, c = (D(str(v)) for v in (o, h, l, c))
        if hm not in missing:
            cd = Candle(x, o, h, l, c, 100, 0)
            by[x] = [cd, cd] if hm in dup else [cd]
        x += timedelta(minutes=5)
    return by


def sim(lv, over=None, spread="0.4", **kw):
    return A.apply_slippage(A.simulate(lv["direction"], lv["stop"], lv["target"], t(kw.pop("entry", "10:00")),
                                       t("12:00"), book(lv, over, **kw), D(spread)))


def scen(lv, over=None, **kw):
    return {s: sim(lv, over, spread=s, **kw) for s in A.PARAMS["spread_scenarios_pips"]}


def all_keys(o):
    if isinstance(o, dict):
        for k, v in o.items():
            yield k
            yield from all_keys(v)
    elif isinstance(o, list):
        for v in o:
            yield from all_keys(v)


@pytest.fixture(scope="module")
def real():
    return A.run_b2(FROZEN.read_bytes(), BARS.read_bytes(), ServerClock())


# ---- missing data ---------------------------------------------------------------------------------------------------
def test_a1_entry_candle_missing():
    r = sim(LONG, missing=("10:00",))
    assert r["status"] == r["entry_status"] == "ENTRY_EXPIRED_NO_ENTRY_BAR" and "by_slippage" not in r


def test_a2_missing_candle_before_exit():
    r = sim(LONG, missing=("10:10",))
    assert r["status"] == "OUTCOME_UNEVALUABLE_GAP" and r["gap"] == {"candle_open_london": "10:10", "reason": "MISSING_CANDLE"}
    assert "gross_pips" not in r


def test_a3_missing_candle_after_exit():
    r = sim(LONG, {"10:05": (1.09600, 1.09710, 1.09600, 1.09650)}, missing=("10:30",))
    assert r["status"] == "RESOLVED" and r["exit"]["kind"] == "TARGET"


def test_a4_noon_candle_missing():
    r = sim(LONG, missing=("12:00",))
    assert r["status"] == "OUTCOME_UNPRICED" and "gross_pips" not in r


def test_a33_duplicated_candle_in_walk_and_entry():
    assert sim(LONG, dup=("10:20",))["gap"]["reason"] == "DUPLICATE_CANDLE"
    assert sim(LONG, dup=("10:00",))["status"] == "ENTRY_UNEVALUABLE_DUPLICATE_BAR"


# ---- ambiguous exits ------------------------------------------------------------------------------------------------
def test_a7_both_levels_later_candle_unresolved():
    r = sim(SHORT, {"10:15": (1.10200, 1.10300, 1.10090, 1.10200)})
    assert r["status"] == "OUTCOME_UNRESOLVED_INTRABAR" and "exit" in r and r["exit"] is None
    ps = r["paper_scenarios"]
    assert ps["hypothetical"] and ps["excluded_from_resolved_totals"]
    assert ps["PAPER_STOP_FIRST"]["gross_pips"] == "-10.0" and ps["PAPER_TARGET_FIRST"]["gross_pips"] == "10.0"


def test_a8_both_levels_entry_candle():
    r = sim(LONG, {"10:00": (1.09600, 1.09700, 1.09500, 1.09600)})
    assert r["status"] == "ENTRY_BAR_UNRESOLVED"


def test_a9_gap_through_stop_at_open():
    r = sim(SHORT, {"10:10": (1.10310, 1.10310, 1.10310, 1.10310)})
    assert (r["exit"]["kind"], r["exit"]["price"], r["exit"]["at_open"]) == ("STOP", "1.10314", True)
    assert "GAPPED_THROUGH_AT_OPEN" in r["flags"]


def test_a10_gap_through_target_at_open():
    r = sim(LONG, {"10:10": (1.09720, 1.09720, 1.09720, 1.09720)})
    assert (r["exit"]["kind"], r["exit"]["price"]) == ("TARGET", "1.09700") and "GAPPED_THROUGH_AT_OPEN" in r["flags"]


def test_a23_opening_exit_then_opposite_touch_is_not_ambiguous():
    r = sim(LONG, {"10:10": (1.09495, 1.09705, 1.09495, 1.09600)})
    assert r["status"] == "RESOLVED" and (r["exit"]["kind"], r["exit"]["price"]) == ("STOP", "1.09495")
    assert "GAPPED_THROUGH_AT_OPEN" in r["flags"]


def test_a23b_opening_exit_created_only_by_proxy():
    s = scen(SHORT, {"10:10": (1.10298, 1.10305, 1.10090, 1.10200)})
    assert (s["0.4"]["exit"]["kind"], s["0.4"]["exit"]["price"]) == ("STOP", "1.10302")
    assert s["0.0"]["status"] == "OUTCOME_UNRESOLVED_INTRABAR"
    assert "PROXY_SENSITIVE_EXIT" in A.sensitivity_flags(s)


# ---- entry validity -------------------------------------------------------------------------------------------------
def test_a11_invalid_stop_side():
    r = sim(LONG, {"10:00": (1.09500, 1.09500, 1.09500, 1.09500)})
    assert r["status"] == "INVALID_AT_ENTRY" and r["invalid_reasons"] == ["EXIT_SIDE_AT_OR_BEYOND_STOP"]


def test_a21_long_entry_price_at_target_bid_below():
    s = scen(LONG, {"10:00": (1.09696, 1.09696, 1.09696, 1.09696)})
    assert s["0.4"]["invalid_reasons"] == ["ENTRY_PRICE_AT_OR_BEYOND_TARGET"]
    assert s["0.8"]["invalid_reasons"] == ["ENTRY_PRICE_AT_OR_BEYOND_TARGET"]
    assert s["0.0"]["entry_status"] == "ENTERED"
    assert "PROXY_SENSITIVE_VALIDITY" in A.sensitivity_flags(s)


def test_a22_short_entry_price_beyond_target():
    s = scen(SHORT, {"10:00": (1.10095, 1.10095, 1.10095, 1.10095)})
    both = ["EXIT_SIDE_AT_OR_BEYOND_TARGET", "ENTRY_PRICE_AT_OR_BEYOND_TARGET"]
    assert s["0.0"]["invalid_reasons"] == both and s["0.4"]["invalid_reasons"] == both
    assert s["0.8"]["invalid_reasons"] == ["ENTRY_PRICE_AT_OR_BEYOND_TARGET"]
    assert "PROXY_SENSITIVE_VALIDITY" not in A.sensitivity_flags(s)


def test_a22b_short_bid_at_target_ask_above():
    r = sim(SHORT, {"10:00": (1.10100, 1.10100, 1.10100, 1.10100)})
    assert r["invalid_reasons"] == ["ENTRY_PRICE_AT_OR_BEYOND_TARGET"]


# ---- noon open ------------------------------------------------------------------------------------------------------
def test_a24_noon_open_through_stop_is_stop_with_slippage():
    r = sim(LONG, {"12:00": (1.09490, 1.09490, 1.09490, 1.09490)})
    assert (r["exit"]["kind"], r["exit"]["price"]) == ("STOP", "1.09490") and "NOON_OPEN_THROUGH_LEVEL" in r["flags"]
    assert r["by_slippage"]["0.2"]["slippage_pips"] == "0.4"                       # A15: entry + stop exit


def test_a24b_noon_open_through_target_is_target_at_level():
    r = sim(LONG, {"12:00": (1.09712, 1.09712, 1.09712, 1.09712)})
    assert (r["exit"]["kind"], r["exit"]["price"]) == ("TARGET", "1.09700") and "NOON_OPEN_THROUGH_LEVEL" in r["flags"]
    assert r["by_slippage"]["0.2"]["slippage_pips"] == "0.2"                       # A15: entry only


def test_a24c_noon_open_inside_is_time_exit():
    r = sim(LONG)
    assert (r["exit"]["kind"], r["exit"]["price"], r["exit"]["candle_open_london"]) == ("TIME", "1.09600", "12:00")


# ---- costs, spread, R -----------------------------------------------------------------------------------------------
def test_a25_spread_changes_pnl_not_exit():
    s = scen(LONG, {"12:00": (1.09650, 1.09650, 1.09650, 1.09650)})
    assert [s[k]["gross_pips"] for k in ("0.0", "0.4", "0.8")] == ["5.0", "4.6", "4.2"]
    assert {s[k]["exit"]["kind"] for k in s} == {"TIME"}
    assert A.sensitivity_flags(s) == ["PROXY_AFFECTS_PRICE"]


def test_a12_a27_spread_embedded_no_attribution(real):
    keys = set(all_keys(real))
    assert not any("attribution" in k or "of_which" in k or k.startswith("net_pips") or k == "net_usd" for k in keys)
    p16 = next(r for r in real["records"] if r["london_date"] == "2026-11-16")["position"]
    assert {sc["gross_pips"] for sc in p16["spread_scenarios"].values()} == {"5.7"}
    assert "PROXY_AFFECTS_PRICE" not in p16["flags"]


def test_a28_slippage_can_make_target_exit_flat_or_negative_validity_on_base_price():
    r = sim(LONG, {"10:00": (1.09694, 1.09694, 1.09694, 1.09694), "10:05": (1.09694, 1.09705, 1.09690, 1.09700)})
    assert r["entry_status"] == "ENTERED" and r["entry"]["price"] == "1.09698"      # A28b: base ask below target
    assert (r["exit"]["kind"], r["gross_pips"], r["risk_pips"]) == ("TARGET", "0.2", "19.8")
    assert r["by_slippage"]["0.2"]["pips_after_slippage_before_commission"] == "0.0"
    assert r["by_slippage"]["0.5"]["pips_after_slippage_before_commission"] == "-0.3"
    assert r["by_slippage"]["0.5"]["r_after_slippage_before_commission"] == "-0.02"  # denominator: base risk 19.8


def test_a13_commission_unknown_everywhere(real):
    assert {r["net_pnl_status"] for r in real["records"]} == {"NET_EXCLUDES_COMMISSION_UNKNOWN"}
    assert A.PARAMS["commission"] == "UNKNOWN"


# ---- totals and counts ----------------------------------------------------------------------------------------------
def _rec(day, s):
    return {"london_date": day, "position": {"spread_scenarios": s}}


def test_a29_a19_counts_sum_to_signals(real):
    for s, v in real["totals"]["per_spread_scenario"].items():
        assert sum(v["counts"].values()) == v["signals"] == 2


def test_a30_different_resolved_sets_omit_band():
    resolved = scen(LONG, {"10:05": (1.09600, 1.09710, 1.09600, 1.09650)})
    flaky = scen(SHORT, {"10:10": (1.10298, 1.10305, 1.10090, 1.10200)})          # unresolved at 0.0 only
    out = A.totals([_rec("2026-12-01", resolved), _rec("2026-12-02", flaky)])
    assert out["band"] is None and out["band_omitted_reason"]
    ll = out["like_for_like_common_resolved_set"]
    assert ll["sessions"] == ["2026-12-01"]
    assert {s: v["gross_pips"] for s, v in ll["per_spread_scenario"].items()} == {"0.0": "10.0", "0.4": "9.6", "0.8": "9.2"}
    assert out["per_spread_scenario"]["0.0"]["counts"]["unresolved"] == 1
    assert out["per_spread_scenario"]["0.4"]["counts"]["resolved"] == 2


def test_a30b_same_sets_show_band(real):
    tot = real["totals"]
    assert tot["resolved_sets_identical"] and tot["band"]["0.0"] == {"min": "0.0", "max": "0.8"}


def test_a31_unresolved_outside_resolved_totals():
    resolved = scen(LONG, {"10:05": (1.09600, 1.09710, 1.09600, 1.09650)})
    unres = scen(SHORT, {"10:15": (1.10200, 1.10305, 1.10090, 1.10200)})
    out = A.totals([_rec("2026-12-01", resolved), _rec("2026-12-02", unres)])
    for s, v in out["per_spread_scenario"].items():
        assert v["resolved_totals"]["gross_pips"] == resolved[s]["gross_pips"]
        assert v["counts"] == {"resolved": 1, "unresolved": 1, "skipped": 0, "unevaluable": 0}
        ex = v["unresolved_paper_scenarios_excluded_from_resolved"]
        assert ex["PAPER_STOP_FIRST"]["gross_pips"] == "-10.0" and ex["PAPER_TARGET_FIRST"]["gross_pips"] == "10.0"


# ---- run on the frozen inputs ---------------------------------------------------------------------------------------
def test_a20_worked_examples(real):
    pos = {r["london_date"]: r["position"] for r in real["records"] if r["position"]}
    assert set(pos) == {"2026-11-16", "2026-11-20"}
    a = pos["2026-11-16"]
    assert (a["direction"], a["stop"], a["target"], a["entry_candle_open_london"]) == ("short", "1.10316", "1.10193", "09:10")
    r = a["spread_scenarios"]["0.4"]
    assert (r["entry"]["price"], r["exit"]["kind"], r["exit"]["candle_open_london"], r["exit"]["price"]) == ("1.10250", "TARGET", "09:25", "1.10193")
    assert (r["gross_pips"], r["risk_pips"]) == ("5.7", "6.6")
    assert {k: (v["pips_after_slippage_before_commission"], v["r_after_slippage_before_commission"]) for k, v in r["by_slippage"].items()} == \
        {"0.0": ("5.7", "0.86"), "0.2": ("5.5", "0.83"), "0.5": ("5.2", "0.79")}
    assert r["by_slippage"]["0.0"]["usd_after_slippage_before_commission_per_lot"] == "57.00"
    b = pos["2026-11-20"]
    assert (b["direction"], b["stop"], b["target"], b["entry_candle_open_london"]) == ("long", "1.09557", "1.09750", "10:35")
    r = b["spread_scenarios"]["0.4"]
    assert (r["entry"]["price"], r["exit"]["kind"], r["exit"]["price"], r["gross_pips"], r["risk_pips"]) == ("1.09634", "TIME", "1.09581", "-5.3", "7.7")
    assert {k: (v["pips_after_slippage_before_commission"], v["r_after_slippage_before_commission"]) for k, v in r["by_slippage"].items()} == \
        {"0.0": ("-5.3", "-0.69"), "0.2": ("-5.7", "-0.74"), "0.5": ("-6.3", "-0.82")}
    assert r["by_slippage"]["0.0"]["usd_after_slippage_before_commission_per_lot"] == "-53.00"
    assert [b["spread_scenarios"][k]["gross_pips"] for k in ("0.0", "0.4", "0.8")] == ["-4.9", "-5.3", "-5.7"]
    assert "PROXY_AFFECTS_PRICE" in b["flags"]


def test_a26_a32_boundaries_on_every_record(real):
    for r in real["records"]:
        assert r["action"] == "NONE" and r["fill_status"] == "NO_FILL_EVIDENCE"
        assert set(r["evidence"]) == {"historical", "live"}
    for r in real["records"]:
        if r["position"]:
            assert r["evidence"]["historical"] == {"evidence_source": "RETROSPECTIVE_EXPORT"}
            assert r["evidence"]["live"] == {"live_confirmation": "INDETERMINATE_EVIDENCE_NOT_RECORDED",
                                             "live_entry": "ENTRY_NOT_EVALUABLE_LIVE"}
    assert real["inputs"]["journal_read"] is False and real["inputs"]["evaluation_run"] is False


def test_a5_a6_non_qualifying_and_reserve_not_simulated():
    frozen = json.loads(FROZEN.read_bytes())
    extra = copy.deepcopy(next(s for s in frozen["sessions"] if s["london_date"] == "2026-11-16"))
    extra.update({"london_date": "2026-11-25", "session_class": "EVALUATION_RESERVE", "decision_id": "reserve-test"})
    frozen["sessions"].append(extra)                                  # a reserve record that even carries a signal
    doc = A.run_b2(json.dumps(frozen).encode(), BARS.read_bytes(), ServerClock(), expected_frozen_sha256=None)
    by = {r["london_date"]: r for r in doc["records"]}
    assert by["2026-11-25"]["b2_status"] == "RESERVED_NOT_EVALUATED" and by["2026-11-25"]["position"] is None
    assert by["2026-11-17"]["b2_status"] == "NO_SIGNAL" and by["2026-11-17"]["position"] is None


def test_refuses_altered_frozen_output_or_evaluation_run():
    raw = FROZEN.read_bytes()
    with pytest.raises(ValueError, match="hash"):
        A.run_b2(raw + b" ", BARS.read_bytes(), ServerClock())
    ev = json.loads(raw); ev["evaluation_run"] = True
    with pytest.raises(ValueError, match="evaluation run"):
        A.run_b2(json.dumps(ev).encode(), BARS.read_bytes(), ServerClock(), expected_frozen_sha256=None)


def test_a18_determinism_and_frozen_inputs_unchanged(tmp_path):
    before = {p: hashlib.sha256(p.read_bytes()).hexdigest() for p in (FROZEN, BARS, SIGNALS_PY)}
    h1 = A.write_output(A.run_b2(FROZEN.read_bytes(), BARS.read_bytes(), ServerClock()), str(tmp_path / "a.json"))
    h2 = A.write_output(A.run_b2(FROZEN.read_bytes(), BARS.read_bytes(), ServerClock()), str(tmp_path / "b.json"))
    assert h1 == h2 and (tmp_path / "a.json").read_bytes() == (tmp_path / "b.json").read_bytes()
    after = {p: hashlib.sha256(p.read_bytes()).hexdigest() for p in before}
    assert before == after
    assert before[FROZEN] == A.FROZEN_OUTPUT_SHA256
    assert before[SIGNALS_PY].startswith("4c27eefb")
    assert before[BARS].startswith("9da5336e")
