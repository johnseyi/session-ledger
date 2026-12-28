"""READ-ONLY acceptance tooling for BAR_RECORD evidence.

capture  copy every 'bar' envelope file that appears in the live mailbox outbox to an evidence folder (read only:
         the service still ingests and deletes the original). Lets us show the file MT5 wrote.
trace    for one bar (by bar open, UTC): mailbox copy -> journal event(s) -> logical bar row, the timings, and an optional
         comparison with an MT5 history export CSV. Never writes to the database.

    python -m sessionledger.tools.bar_trace capture --out ../evidence/bar-mailbox --seconds 900
    python -m sessionledger.tools.bar_trace trace --open-utc 2026-11-24T14:10:00Z [--mt5-csv FILE] [--mailbox-copies DIR]
"""
from __future__ import annotations

import argparse
import json
import shutil
import sys
import time
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

from .. import db
from ..config import from_env
from ..envelope import canonical_sha256
from ..replay.bars import ServerClock, parse_bars

UTC = timezone.utc


def capture(out: Path, seconds: float) -> int:
    cfg = from_env("live")
    outbox = cfg.mailbox / "outbox"
    out.mkdir(parents=True, exist_ok=True)
    seen, t0, n = set(), time.monotonic(), 0
    while time.monotonic() - t0 < seconds:
        try:
            names = [p for p in outbox.iterdir() if p.suffix == ".json" and p.name not in seen]
        except FileNotFoundError:
            names = []
        for p in names:
            seen.add(p.name)
            try:
                raw = p.read_bytes()
            except FileNotFoundError:
                continue
            if b'"event_type":"bar"' in raw:
                (out / p.name).write_bytes(raw)
                n += 1
                print(f"[capture] {datetime.now(UTC).isoformat()} copied {p.name}", flush=True)
        time.sleep(0.04)
    return n


def _z(t: datetime) -> str:
    """Render an instant as UTC with a Z suffix (the DB session may use another offset)."""
    return t.astimezone(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _mt5_row(csv_path: Path, open_utc: datetime):
    for c in parse_bars(csv_path.read_bytes(), ServerClock()):
        if c.open_utc == open_utc:
            return c
    return None


def trace(open_utc: datetime, mt5_csv: Path | None, copies: Path | None) -> dict:
    cfg = from_env("live")
    with db.connect(cfg.dsn) as conn:
        conn.read_only = True
        bar = conn.execute("SELECT * FROM bars WHERE bar_open_utc=%s AND timeframe='M5'", (open_utc,)).fetchone()
        evs = conn.execute(
            "SELECT id, source_key, terminal_session, seq, sent_at_utc, received_at_utc, envelope, envelope_sha256, duplicate_count "
            "FROM events WHERE event_type='bar' AND (envelope->'payload'->>'bar_open_server_s')::bigint "
            "  - (envelope->'payload'->>'server_utc_offset_s')::bigint = %s ORDER BY id",
            (int(open_utc.timestamp()),)).fetchall()
        n_rows = conn.execute("SELECT count(*) AS n FROM bars WHERE bar_open_utc=%s AND timeframe='M5'", (open_utc,)).fetchone()["n"]
        commit_probe = conn.execute("SELECT now() AS t").fetchone()["t"]
    if bar is None:
        return {"found": False, "open_utc": open_utc.isoformat()}
    close = bar["bar_close_utc"]
    deliveries = []
    for e in evs:
        p = e["envelope"]["payload"]
        d = {"event_row_id": e["id"], "event_id": e["source_key"], "delivery": p["delivery"],
             "catch_up_reason": p.get("catch_up_reason"), "connector_sent_at_utc": _z(e["sent_at_utc"]),
             "service_received_at_utc": _z(e["received_at_utc"]),
             "close_to_sent_s": round((e["sent_at_utc"] - close).total_seconds(), 3),
             "close_to_received_s": round((e["received_at_utc"] - close).total_seconds(), 3),
             "file_redeliveries_ignored": e["duplicate_count"],
             "prices": {k: p[k] for k in ("open", "high", "low", "close")}}
        if copies:
            name = f"{e['seq']:012d}-{e['terminal_session']}.json"
            f = copies / name
            if f.exists():
                raw = json.loads(f.read_bytes())
                d["mailbox_copy"] = {"file": str(f), "canonical_sha256": canonical_sha256(raw),
                                     "equals_journal_envelope": canonical_sha256(raw) == e["envelope_sha256"]}
            else:
                d["mailbox_copy"] = {"file": None, "note": "no copy captured for this delivery"}
        deliveries.append(d)
    res = {"found": True, "bar": {
        "server": bar["server"], "symbol": bar["symbol"], "timeframe": bar["timeframe"],
        "bar_open_utc": _z(bar["bar_open_utc"]), "bar_close_utc": _z(close),
        "bar_open_server_clock": bar["bar_open_server"], "server_utc_offset_s": bar["server_utc_offset_s"],
        "bid_ohlc": [str(bar[k]) for k in ("open", "high", "low", "close")], "tick_volume": bar["tick_volume"],
        "first_delivery": bar["first_delivery"], "first_catch_up_reason": bar["first_catch_up_reason"],
        "first_source_key": bar["first_source_key"], "first_received_at_utc": _z(bar["first_received_at_utc"]),
        "first_recorded_at_utc": _z(bar["first_recorded_at_utc"]),
        "close_to_first_received_s": round((bar["first_received_at_utc"] - close).total_seconds(), 3),
        "received_to_recorded_s": round((bar["first_recorded_at_utc"] - bar["first_received_at_utc"]).total_seconds(), 6),
        "deliveries": bar["deliveries"], "live_deliveries": bar["live_deliveries"],
        "conflicting_deliveries": bar["conflicting_deliveries"]},
        "journal_deliveries": deliveries, "logical_rows_for_this_bar": n_rows, "trace_read_at_utc": _z(commit_probe)}
    if mt5_csv:
        c = _mt5_row(mt5_csv, open_utc)
        if c is None:
            res["mt5_history"] = {"file": str(mt5_csv), "found": False}
        else:
            mt5 = [str(c.open), str(c.high), str(c.low), str(c.close)]
            res["mt5_history"] = {"file": str(mt5_csv), "found": True, "open_utc": c.open_utc.isoformat(), "bid_ohlc": mt5,
                                  "open_time_matches": c.open_utc == bar["bar_open_utc"],
                                  "all_four_prices_match": [Decimal(x) for x in mt5] == [bar[k] for k in ("open", "high", "low", "close")],
                                  "tick_volume_mt5": c.tick_volume}
    return res


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="bar_trace")
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("capture")
    c.add_argument("--out", required=True)
    c.add_argument("--seconds", type=float, default=900)
    t = sub.add_parser("trace")
    t.add_argument("--open-utc", required=True)
    t.add_argument("--mt5-csv")
    t.add_argument("--mailbox-copies")
    a = ap.parse_args(argv)
    if a.cmd == "capture":
        print(json.dumps({"copied": capture(Path(a.out), a.seconds)}))
        return 0
    ou = datetime.fromisoformat(a.open_utc.replace("Z", "+00:00")).astimezone(UTC)
    print(json.dumps(trace(ou, Path(a.mt5_csv) if a.mt5_csv else None, Path(a.mailbox_copies) if a.mailbox_copies else None),
                     indent=2, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())
