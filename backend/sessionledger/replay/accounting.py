"""SMC v1 B2 — historical paper replay and SIMULATED accounting (spec: docs/smc-v1-b2-accounting-spec-draft.md, rev C).

Reads the FROZEN historical classifier output and the frozen bar export; never re-decides a signal and never imports
or edits the classifier's rules. Simulated paper accounting only: every record carries action = NONE and
fill_status = NO_FILL_EVIDENCE. Only DEVELOPMENT sessions are simulated; evaluation-reserve sessions are withheld and
their bars are not read. Figures from development data are interpretation checks, never results (H12).
"""
from __future__ import annotations

import hashlib
import json
from collections import Counter
from datetime import date, datetime, time, timedelta, timezone
from decimal import ROUND_CEILING, ROUND_FLOOR, ROUND_HALF_EVEN, Decimal
from zoneinfo import ZoneInfo

from .bars import Candle, ServerClock, parse_bars

LONDON = ZoneInfo("Europe/London")
UTC = timezone.utc
VERSION = "smc-v1-b2-accounting-revC"
FROZEN_OUTPUT_SHA256 = "a82ab95701833f88b9fbb7e6645de57c5a8c2a34778e8b13d9ea398530747fcd"
FROZEN_STRATEGY_VERSION = "smc-v1-historical-r3a"

PARAMS = {
    "pip": "0.00010",
    "price_quantum": "0.00001",
    "stop_buffer_pips": "1.0",
    "spread_scenarios_pips": ["0.0", "0.4", "0.8"],
    "reported_spread_pips": "0.4",
    "slippage_scenarios_pips": ["0.0", "0.2", "0.5"],
    "reported_slippage_pips": "0.0",
    "lots": "1.00",
    "usd_per_pip_per_lot": "10.00",
    "time_exit_london": "12:00",
    "commission": "UNKNOWN",
    "paper_entry_assumption": "HIST_PROXY_BAR_OPEN",
}
PARAMS_SHA256 = hashlib.sha256(json.dumps(PARAMS, sort_keys=True).encode()).hexdigest()
PIP = Decimal(PARAMS["pip"])
Q = Decimal(PARAMS["price_quantum"])
FIVE = timedelta(minutes=5)

RESOLVED, UNRESOLVED, SKIPPED, UNEVALUABLE = "resolved", "unresolved", "skipped", "unevaluable"
GROUP = {
    "RESOLVED": RESOLVED,
    "OUTCOME_UNRESOLVED_INTRABAR": UNRESOLVED, "ENTRY_BAR_UNRESOLVED": UNRESOLVED,
    "INVALID_AT_ENTRY": SKIPPED, "ENTRY_EXPIRED_NO_ENTRY_BAR": SKIPPED,
    "OUTCOME_UNEVALUABLE_GAP": UNEVALUABLE, "OUTCOME_UNPRICED": UNEVALUABLE, "ENTRY_UNEVALUABLE_DUPLICATE_BAR": UNEVALUABLE,
}


def _p(x: Decimal) -> str:
    return f"{x.quantize(Q)}"


def _pips(x: Decimal) -> str:
    return f"{x.quantize(Decimal('0.1'))}"


def _ratio(a: Decimal, b: Decimal) -> str:
    return f"{(a / b).quantize(Decimal('0.01'), rounding=ROUND_HALF_EVEN)}"


def _london(t: datetime) -> str:
    return t.astimezone(LONDON).strftime("%H:%M")


def levels(direction: str, H: Decimal, L: Decimal, span: list[Candle]) -> tuple[Decimal, Decimal]:
    """B3 stop (1.0 pip beyond the sweep-to-confirmation extreme) and B4 target (midpoint, half-point away from entry)."""
    buf = PIP * Decimal(PARAMS["stop_buffer_pips"])
    mid = (H + L) / 2
    if direction == "short":
        return max(c.high for c in span) + buf, mid.quantize(Q, rounding=ROUND_FLOOR)
    return min(c.low for c in span) - buf, mid.quantize(Q, rounding=ROUND_CEILING)


def simulate(direction: str, stop: Decimal, target: Decimal, entry_open_utc: datetime, noon_utc: datetime,
             by_open: dict[datetime, list[Candle]], spread_pips: Decimal) -> dict:
    """One spread scenario of one paper position (B1–B9). Prices only; slippage is applied afterwards (B12)."""
    p = spread_pips * PIP
    long = direction == "long"
    exit_side = (lambda bid: bid) if long else (lambda bid: bid + p)       # long closes at bid, short at ask
    res: dict = {"spread_pips": _pips(spread_pips), "stop": _p(stop), "target": _p(target),
                 "price_basis": "UNVALIDATED_SPREAD_PROXY" if spread_pips == Decimal(PARAMS["reported_spread_pips"])
                 else "SPREAD_SCENARIO", "invalid_reasons": [], "entry": None, "exit": None, "flags": []}
    got = by_open.get(entry_open_utc, [])
    if not got:
        return {**res, "status": "ENTRY_EXPIRED_NO_ENTRY_BAR"}
    if len(got) > 1:
        return {**res, "status": "ENTRY_UNEVALUABLE_DUPLICATE_BAR"}
    e = got[0]
    entry = e.open + p if long else e.open                                 # B2: long buys ask, short sells bid
    xo = exit_side(e.open)
    res["entry"] = {"candle_open_london": _london(entry_open_utc), "bid_open": _p(e.open), "price": _p(entry),
                    "side": "ask" if long else "bid"}
    res["risk_pips"] = _pips(abs(entry - stop) / PIP)
    reasons = []                                                           # B6, on the base modelled entry price
    if (xo <= stop) if long else (xo >= stop):
        reasons.append("EXIT_SIDE_AT_OR_BEYOND_STOP")
    if (xo >= target) if long else (xo <= target):
        reasons.append("EXIT_SIDE_AT_OR_BEYOND_TARGET")
    if (entry >= target) if long else (entry <= target):
        reasons.append("ENTRY_PRICE_AT_OR_BEYOND_TARGET")
    if reasons:
        return {**res, "status": "INVALID_AT_ENTRY", "invalid_reasons": reasons}

    def at_stop(x): return x <= stop if long else x >= stop
    def at_target(x): return x >= target if long else x <= target

    def done(kind: str, t: datetime, price: Decimal, at_open: bool, extra: list[str] = ()) -> dict:
        flags = (["GAPPED_THROUGH_AT_OPEN"] if at_open and kind != "TIME" and t != noon_utc else []) + list(extra)
        gross = (price - entry) if long else (entry - price)
        return {**res, "status": "RESOLVED", "flags": flags, "gross_pips": _pips(gross / PIP),
                "exit": {"kind": kind, "candle_open_london": _london(t), "price": _p(price),
                         "side": "bid" if long else "ask", "at_open": at_open}}

    t = entry_open_utc
    while t < noon_utc:                                                    # B7 walk, entry candle .. 11:55
        got = by_open.get(t, [])
        if len(got) != 1:
            return {**res, "status": "OUTCOME_UNEVALUABLE_GAP",
                    "gap": {"candle_open_london": _london(t), "reason": "MISSING_CANDLE" if not got else "DUPLICATE_CANDLE"}}
        c = got[0]
        o = exit_side(c.open)
        if t != entry_open_utc:                                            # step 1: open check (entry candle: B6 did it)
            if at_stop(o):
                return done("STOP", t, o, True)
            if at_target(o):
                return done("TARGET", t, target, True)
        lo, hi = exit_side(c.low), exit_side(c.high)
        hs = at_stop(lo) if long else at_stop(hi)
        ht = at_target(hi) if long else at_target(lo)
        if hs and ht:
            status = "ENTRY_BAR_UNRESOLVED" if t == entry_open_utc else "OUTCOME_UNRESOLVED_INTRABAR"
            sf = (stop - entry) if long else (entry - stop)
            tf = (target - entry) if long else (entry - target)
            return {**res, "status": status, "ambiguous_candle_open_london": _london(t),
                    "paper_scenarios": {"hypothetical": True, "excluded_from_resolved_totals": True,
                                        "PAPER_STOP_FIRST": {"kind": "STOP", "price": _p(stop), "gross_pips": _pips(sf / PIP)},
                                        "PAPER_TARGET_FIRST": {"kind": "TARGET", "price": _p(target), "gross_pips": _pips(tf / PIP)}}}
        if hs:
            return done("STOP", t, stop, False)
        if ht:
            return done("TARGET", t, target, False)
        t += FIVE
    got = by_open.get(noon_utc, [])                                        # B8: the 12:00 open
    if len(got) != 1:
        return {**res, "status": "OUTCOME_UNPRICED" if not got else "OUTCOME_UNEVALUABLE_GAP",
                **({} if not got else {"gap": {"candle_open_london": _london(noon_utc), "reason": "DUPLICATE_CANDLE"}})}
    o = exit_side(got[0].open)
    if at_stop(o):
        return done("STOP", noon_utc, o, True, ["NOON_OPEN_THROUGH_LEVEL"])
    if at_target(o):
        return done("TARGET", noon_utc, target, True, ["NOON_OPEN_THROUGH_LEVEL"])
    return done("TIME", noon_utc, o, True)


def apply_slippage(sc: dict) -> dict:
    """B12/B13: slippage is a P&L adjustment only; prices, validity, exit and risk_pips are untouched."""
    def figures(gross: Decimal, kind: str, risk: Decimal) -> dict:
        out = {}
        for s in PARAMS["slippage_scenarios_pips"]:
            slip = Decimal(s) * (1 + (kind in ("STOP", "TIME")))
            after = gross - slip
            out[s] = {"slippage_pips": _pips(slip), "pips_after_slippage_before_commission": _pips(after),
                      "usd_after_slippage_before_commission_per_lot": f"{(after * Decimal(PARAMS['usd_per_pip_per_lot'])).quantize(Decimal('0.01'))}",
                      "r_after_slippage_before_commission": _ratio(after, risk) if risk else None}
        return out
    sc = dict(sc)
    pre = ("INVALID_AT_ENTRY", "ENTRY_EXPIRED_NO_ENTRY_BAR", "ENTRY_UNEVALUABLE_DUPLICATE_BAR")
    sc["entry_status"] = sc["status"] if sc["status"] in pre else "ENTERED"
    sc["outcome_status"] = None if sc["status"] in pre else sc["status"]
    if sc["status"] == "RESOLVED":
        sc["by_slippage"] = figures(Decimal(sc["gross_pips"]), sc["exit"]["kind"], Decimal(sc["risk_pips"]))
    elif "paper_scenarios" in sc:
        ps = dict(sc["paper_scenarios"])
        for k in ("PAPER_STOP_FIRST", "PAPER_TARGET_FIRST"):
            ps[k] = {**ps[k], "by_slippage": figures(Decimal(ps[k]["gross_pips"]), ps[k]["kind"], Decimal(sc["risk_pips"]))}
        sc["paper_scenarios"] = ps
    return sc


def sensitivity_flags(scen: dict[str, dict]) -> list[str]:
    """B15: separate flags for validity, exit and price changes across spread scenarios."""
    vals = list(scen.values())
    flags = []
    if len({v["status"] == "INVALID_AT_ENTRY" for v in vals}) > 1:
        flags.append("PROXY_SENSITIVE_VALIDITY")
    exits = {(v["status"], (v["exit"] or {}).get("kind"), (v["exit"] or {}).get("candle_open_london")) for v in vals}
    if len(exits) > 1:
        flags.append("PROXY_SENSITIVE_EXIT")
    elif len({v.get("gross_pips") for v in vals}) > 1:
        flags.append("PROXY_AFFECTS_PRICE")
    return flags


def position_record(sig: dict, rng: dict, day: date, by_open: dict[datetime, list[Candle]]) -> dict:
    direction = sig["direction"]
    t_sweep = datetime.fromisoformat(sig["sweep_candle_open_utc"].replace("Z", "+00:00"))
    t_conf = datetime.fromisoformat(sig["confirming_candle_open_utc"].replace("Z", "+00:00"))
    span, t = [], t_sweep
    while t <= t_conf:
        span.extend(by_open[t])
        t += FIVE
    stop, target = levels(direction, Decimal(rng["H"]), Decimal(rng["L"]), span)
    entry_open = datetime.fromisoformat(sig["known_at_utc"].replace("Z", "+00:00"))
    noon = datetime.combine(day, time(12, 0), LONDON).astimezone(UTC)
    scen = {s: apply_slippage(simulate(direction, stop, target, entry_open, noon, by_open, Decimal(s)))
            for s in PARAMS["spread_scenarios_pips"]}
    return {"direction": direction, "stop": _p(stop), "target": _p(target), "entry_candle_open_london": _london(entry_open),
            "spread_scenarios": scen, "reported": PARAMS["reported_spread_pips"],
            "flags": ["DECISION_LATENCY_ZERO_ASSUMED"] + sensitivity_flags(scen)}


def totals(records: list[dict]) -> dict:
    """B16: per spread scenario counts, resolved totals, unresolved scenario sums, and the band rule."""
    pos = [r for r in records if r.get("position")]
    per, sets = {}, {}
    for s in PARAMS["spread_scenarios_pips"]:
        counts = Counter({RESOLVED: 0, UNRESOLVED: 0, SKIPPED: 0, UNEVALUABLE: 0})
        resolved, unres = [], []
        for r in pos:
            sc = r["position"]["spread_scenarios"][s]
            counts[GROUP[sc["status"]]] += 1
            if sc["status"] == "RESOLVED":
                resolved.append((r["london_date"], sc))
            elif "paper_scenarios" in sc:
                unres.append(sc)
        sets[s] = sorted(d for d, _ in resolved)
        per[s] = {"counts": dict(counts), "signals": len(pos), "resolved_sessions": sets[s],
                  "resolved_totals": _sum([sc for _, sc in resolved]),
                  "unresolved_paper_scenarios_excluded_from_resolved": {
                      "PAPER_STOP_FIRST": _sum([u["paper_scenarios"]["PAPER_STOP_FIRST"] for u in unres]),
                      "PAPER_TARGET_FIRST": _sum([u["paper_scenarios"]["PAPER_TARGET_FIRST"] for u in unres])}}
    same = len({tuple(v) for v in sets.values()}) == 1
    out = {"per_spread_scenario": per, "resolved_sets_identical": same}
    if same:
        out["band"] = {sl: {"min": min((per[s]["resolved_totals"][sl] for s in per), key=Decimal),
                            "max": max((per[s]["resolved_totals"][sl] for s in per), key=Decimal)}
                       for sl in ["gross_pips"] + PARAMS["slippage_scenarios_pips"]}
    else:
        common = sorted(set.intersection(*(set(v) for v in sets.values())))
        out["band"] = None
        out["band_omitted_reason"] = "spread scenarios resolve different sets of sessions"
        out["like_for_like_common_resolved_set"] = {
            "sessions": common,
            "per_spread_scenario": {s: _sum([r["position"]["spread_scenarios"][s] for r in pos if r["london_date"] in common])
                                    for s in PARAMS["spread_scenarios_pips"]}}
    return out


def _sum(items: list[dict]) -> dict:
    """Sum of pips_after_slippage_before_commission per slippage scenario (plus gross under key 'gross_pips')."""
    out = {"gross_pips": _pips(sum((Decimal(i["gross_pips"]) for i in items), Decimal(0)))}
    for sl in PARAMS["slippage_scenarios_pips"]:
        out[sl] = _pips(sum((Decimal(i["by_slippage"][sl]["pips_after_slippage_before_commission"]) for i in items), Decimal(0)))
    return out


def run_b2(frozen_raw: bytes, bars_raw: bytes, clock: ServerClock,
           expected_frozen_sha256: str | None = FROZEN_OUTPUT_SHA256) -> dict:
    frozen_sha = hashlib.sha256(frozen_raw).hexdigest()
    if expected_frozen_sha256 and frozen_sha != expected_frozen_sha256:
        raise ValueError(f"frozen classifier output hash {frozen_sha} != expected {expected_frozen_sha256}; refusing to run")
    frozen = json.loads(frozen_raw)
    if frozen.get("strategy_version") != FROZEN_STRATEGY_VERSION:
        raise ValueError(f"unexpected strategy version {frozen.get('strategy_version')}")
    if frozen.get("evaluation_run"):
        raise ValueError("the frozen output is an evaluation run; B2 rev C runs on DEVELOPMENT sessions only")
    bars_sha = hashlib.sha256(bars_raw).hexdigest()
    if bars_sha != frozen["inputs"]["bars_sha256"]:
        raise ValueError("bar export differs from the one the frozen output was computed on")
    by_open: dict[datetime, list[Candle]] = {}
    for c in parse_bars(bars_raw, clock):
        by_open.setdefault(c.open_utc, []).append(c)

    records = []
    for s in frozen["sessions"]:
        rec = {"london_date": s["london_date"], "session_class": s["session_class"],
               "frozen_decision_id": s["decision_id"], "historical_status": s["status"],
               "historical_signal": s.get("signal"), "range": s.get("range"),
               "evidence": {"historical": {"evidence_source": s.get("evidence_source")},
                            "live": {"live_confirmation": s.get("live_confirmation"), "live_entry": s.get("live_entry")}},
               "action": "NONE", "fill_status": "NO_FILL_EVIDENCE", "net_pnl_status": "NET_EXCLUDES_COMMISSION_UNKNOWN",
               "paper_entry_assumption": PARAMS["paper_entry_assumption"], "position": None, "b2_status": None}
        if s["session_class"] == "EVALUATION_RESERVE" or s["status"] == "RESERVED_NOT_EVALUATED":
            rec["b2_status"] = "RESERVED_NOT_EVALUATED"           # bars not read for this session
        elif s["session_class"] != "DEVELOPMENT":
            rec["b2_status"] = "NOT_SIMULATED_NOT_DEVELOPMENT"
        elif s["status"] != "QUALIFIES":
            rec["b2_status"] = "NO_SIGNAL"
        else:
            rec["b2_status"] = "SIMULATED"
            rec["position"] = position_record(s["signal"], s["range"], date.fromisoformat(s["london_date"]), by_open)
        rec["b2_record_id"] = hashlib.sha256(json.dumps([VERSION, PARAMS_SHA256, frozen_sha, rec], sort_keys=True).encode()).hexdigest()[:16]
        records.append(rec)
    return {"kind": "smc-v1-b2-simulated-accounting", "version": VERSION, "params": PARAMS, "params_sha256": PARAMS_SHA256,
            "scope": "SIMULATED paper accounting on historical bars, DEVELOPMENT sessions only; interpretation checks, not results",
            "inputs": {"frozen_output_sha256": frozen_sha, "frozen_strategy_version": frozen["strategy_version"],
                       "frozen_params_sha256": frozen["params_sha256"], "bars_sha256": bars_sha, "journal_read": False,
                       "evaluation_run": False},
            "records": records, "totals": totals(records),
            "summary": {"records": len(records), "b2_status": dict(sorted(Counter(r["b2_status"] for r in records).items())),
                        "actions": dict(Counter(r["action"] for r in records)),
                        "fill_status": dict(Counter(r["fill_status"] for r in records))}}


def write_output(doc: dict, path: str) -> str:
    data = (json.dumps(doc, sort_keys=True, indent=1, ensure_ascii=True) + "\n").encode()
    with open(path, "wb") as f:
        f.write(data)
    return hashlib.sha256(data).hexdigest()
