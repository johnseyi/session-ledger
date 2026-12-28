"""E7 — timestamp-only data-coverage check (protocol docs/smc-v1-evaluation-protocol.md, P5).

Reads ONLY candle open timestamps (export date/time columns; journal BAR_RECORD open time, delivery label and catch-up
reason) and heartbeat send times. It never parses or selects open, high, low, close, volume or spread, never reads quote
prices, and never runs the classifier or the accounting. Reserve dates need the recorded E9 approval and must be in the
approved sample calendar. A weekly journal check is not a closing-export attempt and is never counted as one.
"""
from __future__ import annotations

import csv
import hashlib
import io
import json
from collections import Counter
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from .bars import ServerClock, _parse_dt, decode_text

LONDON = ZoneInfo("Europe/London")
UTC = timezone.utc
VERSION = "smc-v1-coverage-e7-r1"
DEVELOPMENT_DATES = ("2026-11-16", "2026-11-17", "2026-11-18", "2026-11-19", "2026-11-20", "2026-11-23", "2026-11-24")
RESERVE_FIRST = date(2026, 11, 25)
APPROVAL_KIND = "smc-v1-evaluation-protocol-approval"
HEARTBEAT_GAP_S = 15
# P5 windows, London local candle opens (inclusive first, inclusive last, step 5 min)
WINDOWS = (("overnight", time(0, 0), time(6, 55), 84), ("watch", time(8, 0), time(10, 55), 36),
           ("outcome_walk", time(8, 5), time(11, 55), 47), ("noon", time(12, 0), time(12, 0), 1))
SPAN_END = time(12, 5)                     # heartbeat gaps are reported where they overlap 00:00–12:05 London

PURPOSE_WEEKLY = "WEEKLY_JOURNAL_CHECK_NOT_A_CLOSING_ATTEMPT"
PURPOSE_ATTEMPT = "CLOSING_EXPORT_ATTEMPT"
PURPOSE_DEV = "DEVELOPMENT_OR_SYNTHETIC_TEST"


class AccessError(ValueError):
    """Reserve data access refused."""


def _london(day: date, t: time) -> datetime:
    return datetime.combine(day, t, LONDON).astimezone(UTC)


def window_opens(day: date) -> dict[str, list[datetime]]:
    out = {}
    for name, first, last, count in WINDOWS:
        t, end, opens = _london(day, first), _london(day, last), []
        while t <= end:
            opens.append(t)
            t += timedelta(minutes=5)
        if len(opens) != count:                          # a clock-change day would land here; none is in the sample
            raise ValueError(f"{day} {name}: {len(opens)} opens, expected {count}")
        out[name] = opens
    return out


def check_access(dates: list[str], approval_raw: bytes | None, protocol_raw: bytes | None) -> str:
    """DEVELOPMENT dates are always allowed. Reserve dates need the E9 approval record for this exact protocol and
    must be in its sample calendar. Anything else is refused."""
    from .accounting_eval import sample_dates
    reserve = [d for d in dates if date.fromisoformat(d) >= RESERVE_FIRST]
    other = [d for d in dates if d not in DEVELOPMENT_DATES and d not in reserve]
    if other:
        raise AccessError(f"dates outside the DEVELOPMENT set and the reserve: {other}")
    if not reserve:
        return "DEVELOPMENT"
    if approval_raw is None or protocol_raw is None:
        raise AccessError("reserve coverage needs the E9 approval record and the approved protocol file")
    appr = json.loads(approval_raw)
    if appr.get("kind") != APPROVAL_KIND or appr.get("protocol_sha256") != hashlib.sha256(protocol_raw).hexdigest():
        raise AccessError("protocol file does not match the approved SHA-256")
    allowed = set(sample_dates(appr["sample"]))
    outside = [d for d in reserve if d not in allowed]
    if outside:
        raise AccessError(f"reserve dates not in the approved sample calendar: {outside}")
    return "RESERVE_APPROVED"


def export_open_times(raw: bytes, clock: ServerClock) -> list[datetime]:
    """Open times from an MT5 export, reading only the date and time columns. Price columns are never parsed."""
    lines = [ln for ln in decode_text(raw).splitlines() if ln.strip()]
    delim = max(("\t", ";", ","), key=lambda c: lines[0].count(c))
    rows = list(csv.reader(io.StringIO("\n".join(lines)), delimiter=delim))
    if rows and rows[0] and rows[0][0].strip().upper().startswith("<DATE"):
        rows = rows[1:]
    return [clock.to_utc(_parse_dt(r[0], r[1])) for r in rows]


def journal_bar_opens(conn, server: str, symbol: str, start: datetime, end: datetime) -> list[dict]:
    """BAR_RECORD open times and delivery labels only (no price column is selected)."""
    return conn.execute(
        "SELECT bar_open_utc, first_delivery, first_catch_up_reason FROM bars "
        "WHERE server=%s AND symbol=%s AND timeframe='M5' AND bar_open_utc >= %s AND bar_open_utc < %s "
        "ORDER BY bar_open_utc", (server, symbol, start, end)).fetchall()


def journal_heartbeat_times(conn, start: datetime, end: datetime) -> list[datetime]:
    return [r["sent_at_utc"] for r in conn.execute(
        "SELECT sent_at_utc FROM events WHERE event_type='heartbeat' AND sent_at_utc >= %s AND sent_at_utc <= %s "
        "ORDER BY sent_at_utc", (start - timedelta(hours=6), end + timedelta(hours=6))).fetchall()]


def heartbeat_gaps(times: list[datetime], day: date) -> list[dict]:
    """Heartbeat silences over 15 s that overlap 00:00–12:05 London. Edges are clipped to the span and labelled."""
    lo, hi = _london(day, time(0, 0)), _london(day, SPAN_END)
    pts = sorted(times)
    gaps = []

    def add(a: datetime, b: datetime, edge: str | None = None):
        gaps.append({"from_utc": f"{a:%Y-%m-%dT%H:%M:%SZ}", "to_utc": f"{b:%Y-%m-%dT%H:%M:%SZ}",
                     "seconds": round((b - a).total_seconds(), 1), "edge": edge})
    if not pts:
        add(lo, hi, "NO_HEARTBEAT_IN_SPAN")
        return gaps
    if (pts[0] - lo).total_seconds() > HEARTBEAT_GAP_S:
        add(lo, pts[0], "SPAN_START_CLIPPED")
    for a, b in zip(pts, pts[1:]):
        if (b - a).total_seconds() > HEARTBEAT_GAP_S and a < hi and b > lo:
            add(a, b)
    if (hi - pts[-1]).total_seconds() > HEARTBEAT_GAP_S:
        add(pts[-1], hi, "SPAN_END_CLIPPED")
    return gaps


def session_windows(day: date, opens: list[datetime]) -> dict:
    n = Counter(opens)
    out = {}
    for name, ts in window_opens(day).items():
        miss = [t for t in ts if n[t] == 0]
        dup = [t for t in ts if n[t] > 1]
        out[name] = {"expected": len(ts), "present_once": sum(1 for t in ts if n[t] == 1),
                     "missing": [f"{t.astimezone(LONDON):%H:%M}" for t in miss],
                     "duplicated": [f"{t.astimezone(LONDON):%H:%M}" for t in dup]}
    return out


def _complete(w: dict) -> bool:
    return all(not v["missing"] and not v["duplicated"] for v in w.values())


def coverage_from_export(raw: bytes, dates: list[str], purpose: str, clock: ServerClock = ServerClock(),
                         approval_raw: bytes | None = None, protocol_raw: bytes | None = None,
                         attempt: int | None = None, now_utc: datetime | None = None) -> dict:
    access = check_access(dates, approval_raw, protocol_raw)
    if purpose == PURPOSE_ATTEMPT and attempt not in (1, 2, 3):
        raise ValueError("a closing-export attempt needs an attempt number 1–3")
    if access == "RESERVE_APPROVED":
        # P5/P6: during collection reserve coverage comes from the journal; an export is read only as a closing attempt
        # inside the fixed retrieval window.
        from .closing import RETRIEVAL, _now, _utc
        now = now_utc or _now()
        if purpose != PURPOSE_ATTEMPT:
            raise AccessError("reserve exports are checked only as closing-export attempts; weekly checks use the journal")
        if not _utc(RETRIEVAL["start_utc"]) <= now <= _utc(RETRIEVAL["end_utc"]):
            raise AccessError("a closing-export attempt is allowed only inside the retrieval window")
    opens = export_open_times(raw, clock)
    sessions = []
    for d in dates:
        w = session_windows(date.fromisoformat(d), opens)
        sessions.append({"london_date": d, "windows": w, "complete": _complete(w)})
    return _doc("export", purpose, access, sessions, {"export_sha256": hashlib.sha256(raw).hexdigest(), "attempt": attempt})


def coverage_from_journal(conn, dates: list[str], server: str, symbol: str,
                          approval_raw: bytes | None = None, protocol_raw: bytes | None = None,
                          purpose: str = PURPOSE_WEEKLY) -> dict:
    if purpose == PURPOSE_ATTEMPT:
        raise ValueError("a journal check is never a closing-export attempt")
    access = check_access(dates, approval_raw, protocol_raw)
    sessions = []
    for d in dates:
        day = date.fromisoformat(d)
        lo, hi = _london(day, time(0, 0)), _london(day, SPAN_END)
        rows = journal_bar_opens(conn, server, symbol, lo, hi)
        w = session_windows(day, [r["bar_open_utc"] for r in rows])
        sessions.append({"london_date": d, "windows": w, "complete": _complete(w),
                         "bar_records": {"count": len(rows),
                                         "delivery": dict(sorted(Counter(r["first_delivery"] for r in rows).items())),
                                         "catch_up_reasons": dict(sorted(Counter(r["first_catch_up_reason"] for r in rows
                                                                                 if r["first_catch_up_reason"]).items()))},
                         "heartbeat_gaps_over_15s": heartbeat_gaps(journal_heartbeat_times(conn, lo, hi), day)})
    return _doc("journal", purpose, access, sessions, {"server": server, "symbol": symbol})


def _doc(source: str, purpose: str, access: str, sessions: list[dict], extra: dict) -> dict:
    return {"kind": "smc-v1-coverage-check", "version": VERSION, "source": source, "purpose": purpose,
            "access": access, "reads": "candle open timestamps, delivery labels and heartbeat send times only; no prices",
            "counts_as_closing_attempt": purpose == PURPOSE_ATTEMPT, **extra,
            "sessions": sessions, "all_complete": all(s["complete"] for s in sessions),
            "summary": {"sessions": len(sessions), "complete": sum(s["complete"] for s in sessions),
                        "missing": sum(len(v["missing"]) for s in sessions for v in s["windows"].values()),
                        "duplicated": sum(len(v["duplicated"]) for s in sessions for v in s["windows"].values())}}
