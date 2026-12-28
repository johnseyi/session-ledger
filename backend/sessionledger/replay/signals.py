"""SMC v1 HISTORICAL signal classification (FROZEN scope; see docs/smc-v1-historical-frozen.md).

Read-only and deterministic: it reads one saved MT5 bar export and nothing else (no journal, no database, no clock,
no randomness). It classifies whether a London session produced a historical setup. It does NOT price entries or
exits, compute fills or P&L, place orders or touch the connector. `action` is always "NONE": a signal can qualify
while the action stays NONE.
"""
from __future__ import annotations

import hashlib
import json
from collections import Counter
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from zoneinfo import ZoneInfo

from .bars import CANDLE_SECONDS, Candle, ServerClock, parse_bars

LONDON = ZoneInfo("Europe/London")
UTC = timezone.utc
STRATEGY_VERSION = "smc-v1-historical-r3a"
FREEZE_UTC = datetime(2026, 11, 24, 13, 29, 42, tzinfo=UTC)
DEVELOPMENT_SESSIONS = ("2026-11-16", "2026-11-17", "2026-11-18", "2026-11-19", "2026-11-20", "2026-11-23", "2026-11-24")

PARAMS = {
    "price_basis": "bid", "pip": "0.00010", "sweep_threshold_pips": "1.0", "confirm_candles": 3,
    "timezone": "Europe/London", "weekdays": [0, 1, 2, 3, 4],
    "range_window_london": ["00:00", "07:00"], "watch_window_london": ["08:00", "11:00"],
    "confirmation_bounds": "L < close < H", "double_sweep": "void_before_confirmation",
    "evidence_source": "RETROSPECTIVE_EXPORT", "freeze_utc": "2026-11-24T13:29:42Z",
    "development_sessions": list(DEVELOPMENT_SESSIONS),
}
PIP = Decimal(PARAMS["pip"])
THRESHOLD = PIP * Decimal(PARAMS["sweep_threshold_pips"])
PARAMS_SHA256 = hashlib.sha256(json.dumps(PARAMS, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _slots(day: date, start: time, end: time) -> list[datetime]:
    t = datetime.combine(day, start, tzinfo=LONDON).astimezone(UTC)
    stop = datetime.combine(day, end, tzinfo=LONDON).astimezone(UTC)
    out = []
    while t < stop:
        out.append(t)
        t += timedelta(seconds=CANDLE_SECONDS)
    return out


def _hm(t: datetime) -> str:
    return t.astimezone(LONDON).strftime("%H:%M")


def _iso(t: datetime) -> str:
    return t.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _pips(x: Decimal) -> str:
    return format(x / PIP, "f")


def session_class(day: date) -> str:
    if day.isoformat() in DEVELOPMENT_SESSIONS:
        return "DEVELOPMENT"
    start = datetime.combine(day, time(0, 0), tzinfo=LONDON).astimezone(UTC)
    return "EVALUATION_RESERVE" if start > FREEZE_UTC else "PRE_FREEZE_NOT_LABELLED"


def evaluate_session(day: date, by_open: dict[datetime, list[Candle]], data_end_utc: datetime) -> dict:
    """Classify one London session from candles keyed by UTC open time. Pure function of its arguments."""
    rec: dict = {"london_date": day.isoformat(), "status": None, "reasons": [], "events": [], "range": None,
                 "signal": None, "action": "NONE"}
    on_slots = _slots(day, time(0, 0), time(7, 0))
    bad = [t for t in on_slots if len(by_open.get(t, [])) != 1]
    rec["range"] = {"expected_candles": len(on_slots), "present_once": len(on_slots) - len(bad)}
    if bad:
        rec["status"] = "RANGE_UNEVALUABLE"
        rec["reasons"] = [f"OVERNIGHT_CANDLES_MISSING_OR_DUPLICATED:{len(bad)}", f"first:{_hm(bad[0])}"]
        return rec
    cs = [by_open[t][0] for t in on_slots]
    H, L = max(c.high for c in cs), min(c.low for c in cs)
    rec["range"].update({"H": str(H), "L": str(L), "width_pips": _pips(H - L)})

    ev = rec["events"]
    watch = _slots(day, time(8, 0), time(11, 0))
    pending = None            # {"side", "idx", "open"}
    signal = None
    void = False
    status = None
    for idx, t in enumerate(watch):
        if t >= data_end_utc:
            if signal is None:
                status = "PENDING_DATA_AS_OF_CUTOFF"
            break
        cl = by_open.get(t, [])
        if len(cl) != 1:
            if signal is None:
                status = "SIGNAL_INDETERMINATE_WATCH_GAP"
                rec["reasons"] = [f"WATCH_CANDLE_{'MISSING' if not cl else 'DUPLICATED'}:{_hm(t)}"]
                break
            continue
        c = cl[0]
        inside = L <= c.open <= H
        up = c.high >= H + THRESHOLD
        dn = c.low <= L - THRESHOLD
        if signal is not None:                       # H8: later candidates are journalled, never taken
            if inside and (up or dn):
                ev.append({"candle_open_london": _hm(t), "kind": "LATER_SWEEP_NOT_TAKEN_ATTEMPT_USED",
                           "side": "both" if up and dn else ("up" if up else "down")})
            continue
        if inside and up and dn:                     # H7, checked first on this candle
            ev.append({"candle_open_london": _hm(t), "kind": "SESSION_VOID_DOUBLE_SWEEP"})
            void = True
            break
        if inside:                                   # H5 touches (H <= high < H+1pip, L-1pip < low <= L)
            if H <= c.high < H + THRESHOLD:
                ev.append({"candle_open_london": _hm(t), "kind": "TOUCH", "side": "up",
                           "excursion_pips": _pips(c.high - H)})
            if L - THRESHOLD < c.low <= L:
                ev.append({"candle_open_london": _hm(t), "kind": "TOUCH", "side": "down",
                           "excursion_pips": _pips(L - c.low)})
        side = ("up" if up else "down") if inside and (up or dn) else None
        if side:
            exc = _pips(c.high - H) if side == "up" else _pips(L - c.low)
            if pending is None:
                pending = {"side": side, "idx": idx, "open": t}
                ev.append({"candle_open_london": _hm(t), "kind": "SWEEP", "side": side, "excursion_pips": exc})
            else:
                ev.append({"candle_open_london": _hm(t), "kind": "SWEEP_IGNORED_WHILE_PENDING", "side": side,
                           "excursion_pips": exc})
        if pending is not None:
            if L < c.close < H:                      # H6
                direction = "short" if pending["side"] == "up" else "long"
                known = t + timedelta(seconds=CANDLE_SECONDS)
                signal = {"direction": direction, "sweep_side": pending["side"],
                          "sweep_candle_open_london": _hm(pending["open"]),
                          "sweep_candle_open_utc": _iso(pending["open"]),
                          "confirming_candle_open_london": _hm(t), "confirming_candle_open_utc": _iso(t),
                          "confirming_close": str(c.close), "known_at_london": _hm(known), "known_at_utc": _iso(known),
                          "confirmed_on_sweep_candle": pending["idx"] == idx}
                ev.append({"candle_open_london": _hm(t), "kind": "CONFIRMED", "direction": direction,
                           "close": str(c.close)})
                pending = None
            elif idx - pending["idx"] >= CANDLE_COUNT - 1:
                ev.append({"candle_open_london": _hm(t), "kind": "SWEEP_EXPIRED", "side": pending["side"]})
                pending = None
    else:
        if pending is not None and signal is None and status is None:
            ev.append({"candle_open_london": _hm(pending["open"]), "kind": "SWEEP_EXPIRED_AT_WINDOW_END",
                       "side": pending["side"]})
    if signal is not None:
        rec["status"], rec["signal"] = "QUALIFIES", signal
    elif void:
        rec["status"] = "SESSION_VOID_DOUBLE_SWEEP"
    else:
        rec["status"] = status or "NO_SETUP"
    return rec


CANDLE_COUNT = PARAMS["confirm_candles"]


def _finish(rec: dict, bars_sha: str, cls: str, extra: dict | None = None) -> dict:
    rec["session_class"] = cls
    rec["evidence_source"] = "RETROSPECTIVE_EXPORT"
    rec["live_confirmation"] = "INDETERMINATE_EVIDENCE_NOT_RECORDED"
    rec["live_entry"] = "ENTRY_NOT_EVALUABLE_LIVE"
    rec["action"] = "NONE"
    rec["decision_id"] = hashlib.sha256(
        f"{STRATEGY_VERSION}|{PARAMS_SHA256}|{bars_sha}|{rec['london_date']}".encode()).hexdigest()[:16]
    if extra:
        rec.update(extra)
    return rec


def run_historical(bars_raw: bytes, clock: ServerClock, evaluation_run: bool = False) -> dict:
    candles = parse_bars(bars_raw, clock)
    bars_sha = hashlib.sha256(bars_raw).hexdigest()
    by_open: dict[datetime, list[Candle]] = {}
    for c in candles:
        by_open.setdefault(c.open_utc, []).append(c)
    data_end = candles[-1].close_utc
    first_day = candles[0].open_utc.astimezone(LONDON).date()
    last_day = candles[-1].open_utc.astimezone(LONDON).date()
    sessions = []
    day = first_day
    while day <= last_day:
        if day.weekday() >= 5:
            rec = {"london_date": day.isoformat(), "status": "NOT_A_SESSION_WEEKEND", "reasons": [], "events": [],
                   "range": None, "signal": None}
            sessions.append(_finish(rec, bars_sha, "n/a"))
        else:
            cls = session_class(day)
            if cls == "EVALUATION_RESERVE" and not evaluation_run:
                rec = {"london_date": day.isoformat(), "status": "RESERVED_NOT_EVALUATED", "reasons": [],
                       "events": [], "range": None, "signal": None}
            elif cls == "PRE_FREEZE_NOT_LABELLED":
                rec = {"london_date": day.isoformat(), "status": "PRE_FREEZE_NOT_LABELLED", "reasons": [],
                       "events": [], "range": None, "signal": None}
            else:
                rec = evaluate_session(day, by_open, data_end)
            sessions.append(_finish(rec, bars_sha, cls))
        day += timedelta(days=1)
    by_status = Counter(s["status"] for s in sessions)
    by_class = Counter(s["session_class"] for s in sessions)
    dirs = Counter(s["signal"]["direction"] for s in sessions if s["signal"])
    return {
        "kind": "smc-v1-historical-signal-replay", "strategy_version": STRATEGY_VERSION, "params": PARAMS,
        "params_sha256": PARAMS_SHA256, "evaluation_run": evaluation_run,
        "inputs": {"bars_sha256": bars_sha, "bars_candles": len(candles),
                   "first_open_utc": _iso(candles[0].open_utc), "last_close_utc": _iso(data_end),
                   "journal_read": False},
        "sessions": sessions,
        "summary": {"sessions_listed": len(sessions), "by_status": dict(sorted(by_status.items())),
                    "by_session_class": dict(sorted(by_class.items())), "signals_by_direction": dict(sorted(dirs.items())),
                    "actions": dict(Counter(s["action"] for s in sessions)),
                    "decision_ids_unique": len({s["decision_id"] for s in sessions}) == len(sessions)},
    }


def write_output(doc: dict, path: str) -> str:
    data = (json.dumps(doc, sort_keys=True, indent=1, ensure_ascii=True) + "\n").encode()
    with open(path, "wb") as f:
        f.write(data)
    return hashlib.sha256(data).hexdigest()


def compare_outputs(a: str, b: str) -> dict:
    ra, rb = open(a, "rb").read(), open(b, "rb").read()
    ia = [s["decision_id"] for s in json.loads(ra)["sessions"]]
    ib = [s["decision_id"] for s in json.loads(rb)["sessions"]]
    return {"bytes_identical": ra == rb, "sha256_a": hashlib.sha256(ra).hexdigest(),
            "sha256_b": hashlib.sha256(rb).hexdigest(), "decision_ids_identical": ia == ib, "decisions": len(ia)}


# ---- regression on the date-masked blind-review case files --------------------------------------------------------
PLACEHOLDER_DAY = date(2026, 1, 5)    # a Monday in winter; the real dates are masked in the case files


def load_case(path: str) -> dict[datetime, list[Candle]]:
    import csv
    rows = list(csv.reader(open(path, newline="")))[1:]
    out: dict[datetime, list[Candle]] = {}
    for r in rows:
        h, m = (int(x) for x in r[0].split(":"))
        t = datetime.combine(PLACEHOLDER_DAY, time(h, m), tzinfo=LONDON).astimezone(UTC)
        o, hi, lo, cl = (Decimal(x) for x in r[1:5])
        out.setdefault(t, []).append(Candle(t, o, hi, lo, cl, 0, None))
    return out


def regress_blind(cases_dir: str, expected: dict, dated: dict | None = None) -> dict:
    """Compare the evaluator with the reviewed answers. On a mismatch report the first differing field and the
    evidence; never adjust a threshold."""
    results, ok_all = {}, True
    for lab in sorted(expected):
        by_open = load_case(f"{cases_dir}/case-{lab}-bars.csv")
        end = max(by_open) + timedelta(seconds=CANDLE_SECONDS)
        rec = evaluate_session(PLACEHOLDER_DAY, by_open, end)
        exp, diffs = expected[lab], []
        sig = rec["signal"] or {}
        actual = {"status": rec["status"], "direction": sig.get("direction"),
                  "confirming_candle_open_london": sig.get("confirming_candle_open_london"),
                  "signal_known_at_london": sig.get("known_at_london")}
        for k in ("status", "direction", "confirming_candle_open_london", "signal_known_at_london"):
            if k in exp and exp[k] != actual[k]:
                diffs.append({"field": k, "expected": exp[k], "actual": actual[k]})
        res = {"expected": exp, "actual": actual, "match": not diffs, "range": rec["range"], "events": rec["events"]}
        if diffs:
            res["first_difference"] = diffs[0]
            ok_all = False
        if dated and lab in dated["map"]:
            d = next((s for s in dated["sessions"] if s["london_date"] == dated["map"][lab]), None)
            dsig = (d or {}).get("signal") or {}
            dact = {"status": (d or {}).get("status"), "direction": dsig.get("direction"),
                    "confirming_candle_open_london": dsig.get("confirming_candle_open_london"),
                    "signal_known_at_london": dsig.get("known_at_london")}
            res["dated_session"] = {"london_date": dated["map"][lab], "actual": dact, "same_as_case_file": dact == actual,
                                    "decision_id": (d or {}).get("decision_id")}
            ok_all = ok_all and dact == actual
        results[lab] = res
    return {"kind": "smc-v1-blind-regression", "strategy_version": STRATEGY_VERSION, "all_match": ok_all,
            "cases": results}
