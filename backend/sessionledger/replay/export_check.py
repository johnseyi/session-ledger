"""Validate an MT5 bar export (CSV + .meta.json written by SessionLedgerExportBars.mq5) before replaying it."""
from __future__ import annotations

import json
import re
from datetime import datetime, timezone

from .bars import CANDLE_SECONDS, ServerClock, decode_text, parse_bars


def _server(s: str) -> datetime:
    return datetime.strptime(s, "%Y.%m.%d %H:%M:%S")


_LONE_BACKSLASH = re.compile(r'(?<!\\)\\(?!["\\/bfnrtu])')


def load_meta(meta_raw: bytes) -> tuple[dict, bool]:
    """Parse the .meta.json. Script v1.000 wrote the Windows path in `csv_file` with unescaped backslashes (invalid
    JSON). Read such a file by escaping only those lone backslashes, and report that we did so."""
    text = decode_text(meta_raw)
    try:
        return json.loads(text), False
    except json.JSONDecodeError:
        return json.loads(_LONE_BACKSLASH.sub(r"\\\\", text)), True


def check_export(meta_raw: bytes, csv_raw: bytes, clock: ServerClock | None = None) -> dict:
    clock = clock or ServerClock()
    meta, repaired = load_meta(meta_raw)
    candles = parse_bars(csv_raw, clock)
    cutoff = datetime.fromisoformat(meta["cutoff_utc"].replace("Z", "+00:00"))
    problems = []
    if repaired:
        pass
    if meta.get("kind") != "mt5-bars-export":
        problems.append("meta kind is not mt5-bars-export")
    if not meta.get("complete"):
        problems.append(f"script reported complete=false: {meta.get('issues')!r}")
    if meta.get("server_utc_offset_s") != clock.offset_s:
        problems.append(f"meta server offset {meta.get('server_utc_offset_s')} != declared {clock.offset_s}")
    if meta.get("bars") != len(candles):
        problems.append(f"meta says {meta.get('bars')} bars, CSV has {len(candles)}")
    if candles[0].open_utc != clock.to_utc(_server(meta["first_bar_open_server"])):
        problems.append("first bar differs from meta")
    if candles[-1].open_utc != clock.to_utc(_server(meta["last_bar_open_server"])):
        problems.append("last bar differs from meta")
    if candles[-1].close_utc > cutoff:
        problems.append("a candle still open at the cutoff is in the file")
    return {"ok": not problems, "problems": problems, "meta_repaired_on_read": repaired,
            "meta_notes": meta.get("notes"), "bars": len(candles), "cutoff_utc": meta["cutoff_utc"],
            "first_open_utc": candles[0].open_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "last_open_utc": candles[-1].open_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "last_close_utc": candles[-1].close_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "terminal_build": meta.get("terminal_build"), "series_synchronized": meta.get("series_synchronized")}
