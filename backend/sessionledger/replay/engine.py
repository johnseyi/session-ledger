"""Deterministic observe-only replay over SAVED inputs.

Inputs : an MT5 bar export (candles) + a journal snapshot (what the connector observed). Nothing else is read:
         no database, no wall clock, no randomness, so the same inputs always give byte-identical output.
Output : one decision record per COMPLETED five-minute candle at its close, using only evidence RECEIVED by then.
No SMC rules are frozen, so every decision is action=NONE / NO_STRATEGY_FROZEN. No entries, exits, sizing or P&L.
"""
from __future__ import annotations

import hashlib
import json
from bisect import bisect_left
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from zoneinfo import ZoneInfo

from .bars import CANDLE_SECONDS, PRICE_BASIS, Candle, ServerClock, parse_bars

STRATEGY_VERSION = "v0-observe-only"
ENGINE_REVISION = 2       # r2: gaps classified CONNECTOR_SILENT when heartbeats stop (e.g. Mac asleep); r1 labelled them by quotes only
QUOTE_GAP_S = 10          # provisional, same as the service's quote-age limit (owner sign-off still owed)
HEARTBEAT_GAP_S = 15      # provisional heartbeat limit
COVERAGE_TOLERANCE_S = 5  # coverage is measured from event times (~2 s apart); allow ~2 heartbeat periods at the edges
LONDON = ZoneInfo("Europe/London")
UTC = timezone.utc


def sha256_hex(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def canonical(obj) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def iso_ms(ms: int) -> str:
    return datetime.fromtimestamp(ms // 1000, UTC).strftime("%Y-%m-%dT%H:%M:%S") + f".{ms % 1000:03d}Z"


def iso(dt: datetime) -> str:
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso_ms(s: str) -> int:
    dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    return int(dt.timestamp()) * 1000 + dt.microsecond // 1000


def epoch_ms(dt: datetime) -> int:
    return int(dt.timestamp()) * 1000


def _load_journal(raw: bytes):
    doc = json.loads(raw)
    if doc.get("kind") != "journal-observation-snapshot":
        raise ValueError("not a journal-observation-snapshot")
    quotes, beats = [], []
    for e in doc["events"]:
        if e["type"] == "quote":
            quotes.append({"id": e["event_id"], "session": e["session"], "seq": e["seq"], "bid": Decimal(e["bid"]),
                           "broker_ms": e["broker_time_msc"] - e["server_utc_offset_s"] * 1000,
                           "received_ms": parse_iso_ms(e["received_at_utc"]), "sent_ms": parse_iso_ms(e["sent_at_utc"])})
        else:
            beats.append({"session": e["session"], "seq": e["seq"], "sent_ms": parse_iso_ms(e["sent_at_utc"]),
                          "connected": e["terminal_connected"]})
    quotes.sort(key=lambda q: (q["session"], q["seq"]))
    beats.sort(key=lambda b: (b["session"], b["seq"]))
    return doc, quotes, beats


def _coverage(quotes, beats):
    """Per connector session: [first, last] event time. Where the connector was running AT ALL."""
    spans: dict[str, list[int]] = {}
    for e in list(quotes) + list(beats):
        s = spans.setdefault(e["session"], [e["sent_ms"], e["sent_ms"]])
        s[0], s[1] = min(s[0], e["sent_ms"]), max(s[1], e["sent_ms"])
    return sorted(spans.items(), key=lambda kv: kv[1][0])


def _observation_gaps(quotes, beats, coverage):
    gaps = []
    by_session: dict[str, list[dict]] = {}
    for q in quotes:
        by_session.setdefault(q["session"], []).append(q)
    false_beats = [b["sent_ms"] for b in beats if not b["connected"]]
    beat_times = sorted(b["sent_ms"] for b in beats)
    for session, qs in sorted(by_session.items()):
        for a, b in zip(qs, qs[1:]):
            if b["broker_ms"] - a["broker_ms"] > QUOTE_GAP_S * 1000:
                s, e = a["broker_ms"], b["broker_ms"]
                n_false = sum(1 for t in false_beats if s <= t <= e)
                inside = [t for t in beat_times if s <= t <= e]
                pts = [s] + inside + [e]
                longest_hb = max(y - x for x, y in zip(pts, pts[1:]))
                # Precedence: heartbeats stopped => the connector itself was not running (Mac asleep, MT5 suspended...).
                if longest_hb > HEARTBEAT_GAP_S * 1000:
                    kind = "CONNECTOR_SILENT"
                elif n_false:
                    kind = "TERMINAL_DISCONNECTED_SEEN"
                else:
                    kind = "QUOTE_SILENCE"
                gaps.append({"kind": kind, "session": session, "start_ms": s, "end_ms": e,
                             "last_quote_before": a["id"], "first_quote_after": b["id"],
                             "disconnected_heartbeats_inside": n_false, "heartbeats_inside": len(inside),
                             "longest_heartbeat_silence_s": round(longest_hb / 1000, 3)})
    for (sa, (a0, a1)), (sb, (b0, b1)) in zip(coverage, coverage[1:]):
        if b0 - a1 > HEARTBEAT_GAP_S * 1000:
            gaps.append({"kind": "CONNECTOR_NOT_RUNNING", "session": f"{sa}->{sb}", "start_ms": a1, "end_ms": b0,
                         "last_quote_before": None, "first_quote_after": None, "disconnected_heartbeats_inside": 0,
                         "heartbeats_inside": 0, "longest_heartbeat_silence_s": round((b0 - a1) / 1000, 3)})
    gaps.sort(key=lambda g: (g["start_ms"], g["end_ms"], g["kind"]))
    for g in gaps:
        g["duration_s"] = round((g["end_ms"] - g["start_ms"]) / 1000, 3)
        g["start_utc"], g["end_utc"] = iso_ms(g["start_ms"]), iso_ms(g["end_ms"])
    return gaps


def _bar_gaps(candles: list[Candle]):
    out = []
    for a, b in zip(candles, candles[1:]):
        delta = int((b.open_utc - a.close_utc).total_seconds())
        if delta > 0:
            out.append({"after_close_utc": iso(a.close_utc), "until_open_utc": iso(b.open_utc),
                        "missing_bars": delta // CANDLE_SECONDS,
                        "kind": "WEEKEND_OR_LONG_BREAK" if delta >= 40 * 3600 else "MISSING_BARS"})
    return out


def run_replay(bars_raw: bytes, journal_raw: bytes, as_of_utc: datetime, clock: ServerClock) -> dict:
    bars_sha, journal_sha = sha256_hex(bars_raw), sha256_hex(journal_raw)
    candles = parse_bars(bars_raw, clock)
    jdoc, quotes, beats = _load_journal(journal_raw)
    as_of_ms = epoch_ms(as_of_utc)
    params = {"candle_seconds": CANDLE_SECONDS, "coverage_tolerance_s": COVERAGE_TOLERANCE_S, "heartbeat_gap_s": HEARTBEAT_GAP_S, "price_basis": PRICE_BASIS,
              "engine_revision": ENGINE_REVISION, "quote_gap_s": QUOTE_GAP_S, "server_offset_s": clock.offset_s, "strategy_version": STRATEGY_VERSION}
    params_sha = sha256_hex(canonical(params).encode())

    complete = [c for c in candles if epoch_ms(c.close_utc) <= as_of_ms]
    open_excluded = [iso(c.open_utc) for c in candles if epoch_ms(c.close_utc) > as_of_ms]
    coverage = _coverage(quotes, beats)
    gaps = _observation_gaps(quotes, beats, coverage)
    bar_gaps = _bar_gaps(candles)          # a fact about the file, including a gap before a still-open candle
    gap_before = {g["until_open_utc"]: g for g in bar_gaps}

    open_ms = [epoch_ms(c.open_utc) for c in candles]
    quotes_by_candle: dict[int, list[dict]] = {}
    no_candle = 0
    within = outside = 0
    for q in quotes:
        i = bisect_left(open_ms, q["broker_ms"] - CANDLE_SECONDS * 1000 + 1)   # candle containing broker_ms, if any
        c = candles[i] if i < len(candles) else None
        if c is None or not (open_ms[i] <= q["broker_ms"] < open_ms[i] + CANDLE_SECONDS * 1000):
            no_candle += 1
            continue
        quotes_by_candle.setdefault(open_ms[i], []).append(q)
        if c.low <= q["bid"] <= c.high:
            within += 1
        else:
            outside += 1

    decisions = []
    status_counts: dict[str, int] = {}
    for c in complete:
        o_ms, c_ms = epoch_ms(c.open_utc), epoch_ms(c.close_utc)
        qs = quotes_by_candle.get(o_ms, [])
        eligible = sorted((q for q in qs if q["received_ms"] <= c_ms), key=lambda q: (q["session"], q["seq"]))
        late = len(qs) - len(eligible)
        covered = sum(max(0, min(c_ms, hi) - max(o_ms, lo)) for _, (lo, hi) in coverage)
        # A gap only taints a candle for the part where quotes were already older than the limit (start + 10 s).
        overlap = [g for g in gaps if g["start_ms"] + QUOTE_GAP_S * 1000 < c_ms and g["end_ms"] > o_ms]
        if covered <= 0:
            status = "NOT_OBSERVED"
        elif covered < (CANDLE_SECONDS - COVERAGE_TOLERANCE_S) * 1000:
            status = "PARTIAL_COVERAGE"
        elif overlap:
            status = "OBSERVATION_GAP"
        else:
            status = "OBSERVED"
        status_counts[status] = status_counts.get(status, 0) + 1
        gb = gap_before.get(iso(c.open_utc))
        reasons = ["NO_STRATEGY_FROZEN"]
        if gb:
            reasons.append("GAP_BEFORE_CANDLE")
        if status != "OBSERVED":
            reasons.append("CONNECTOR_" + status)
        ids = [q["id"] for q in eligible]
        decisions.append({
            "decision_id": sha256_hex(f"{STRATEGY_VERSION}|{params_sha}|{bars_sha}|{journal_sha}|{iso(c.open_utc)}".encode())[:16],
            "decision_time_utc": iso(c.close_utc), "strategy_version": STRATEGY_VERSION, "action": "NONE",
            "reason_codes": reasons,
            "candle": {"open_utc": iso(c.open_utc), "open": str(c.open), "high": str(c.high), "low": str(c.low),
                       "close": str(c.close), "tick_volume": c.tick_volume, "spread_points": c.spread_points,
                       "london_local": c.open_utc.astimezone(LONDON).strftime("%Y-%m-%dT%H:%M:%S%z"),
                       "london_utc_offset_s": int(c.open_utc.astimezone(LONDON).utcoffset().total_seconds())},
            "data_quality": {"connector_status": status, "connector_covered_s": round(covered / 1000, 3),
                             "gap_before_missing_bars": gb["missing_bars"] if gb else 0,
                             "observation_gaps": [{"kind": g["kind"], "start_utc": g["start_utc"], "end_utc": g["end_utc"]} for g in overlap]},
            "evidence": {"quotes_eligible": len(ids), "quotes_received_after_decision": late,
                         "first_event_id": ids[0] if ids else None, "last_event_id": ids[-1] if ids else None,
                         "event_ids_sha256": sha256_hex("\n".join(ids).encode())},
        })
    return {
        "kind": "replay-output", "version": 1, "strategy_version": STRATEGY_VERSION, "strategy_rules": "none-frozen",
        "price_basis": PRICE_BASIS, "candle_seconds": CANDLE_SECONDS, "params": params, "params_sha256": params_sha,
        "inputs": {"bars_sha256": bars_sha, "journal_sha256": journal_sha, "as_of_utc": iso(as_of_utc),
                   "journal_window_utc": jdoc["window_utc"], "journal_bindings": jdoc["bindings"],
                   "bars_first_open_utc": iso(candles[0].open_utc), "bars_last_open_utc": iso(candles[-1].open_utc),
                   "server_clock_valid_window_utc": [iso(clock.valid_from_utc), iso(clock.valid_to_utc)]},
        "summary": {"bars_in_file": len(candles), "decisions": len(decisions), "open_candles_excluded": len(open_excluded),
                    "connector_status_counts": dict(sorted(status_counts.items())),
                    "bar_gaps": len(bar_gaps), "observation_gaps": len(gaps),
                    "journal_quotes": len(quotes), "journal_quotes_without_candle": no_candle},
        "offset_crosscheck": {"basis": "journal bid must lie within [low, high] of the bar containing its UTC time",
                              "checked": within + outside, "within": within, "outside": outside},
        "excluded_open_candles": open_excluded, "bar_gaps": bar_gaps,
        "observation_gaps": [{k: v for k, v in g.items() if k not in ("start_ms", "end_ms")} for g in gaps],
        "decisions": decisions,
    }


def write_output(doc: dict, path: str) -> str:
    data = (canonical(doc) + "\n").encode()
    with open(path, "wb") as f:
        f.write(data)
    return sha256_hex(data)


def compare_outputs(path_a: str, path_b: str) -> dict:
    a, b = open(path_a, "rb").read(), open(path_b, "rb").read()
    da, db_ = json.loads(a)["decisions"], json.loads(b)["decisions"]
    ids_a, ids_b = [d["decision_id"] for d in da], [d["decision_id"] for d in db_]
    return {"bytes_identical": a == b, "sha256_a": sha256_hex(a), "sha256_b": sha256_hex(b),
            "decisions_a": len(da), "decisions_b": len(db_), "decision_ids_identical": ids_a == ids_b,
            "decision_records_identical": da == db_}
