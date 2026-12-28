"""Save a READ-ONLY extract of what the connector observed (quotes + heartbeats) as a hashed JSON input."""
from __future__ import annotations

import json
from datetime import datetime

from .. import db


def export_window(dsn: str, start_utc: datetime, end_utc: datetime, out_path: str) -> dict:
    """Events RECEIVED by the service in [start, end] (end = the export cutoff, so nothing the strategy could not
    yet have known is included). One read-only transaction; nothing is modified."""
    with db.connect(dsn) as conn:
        conn.read_only = True
        rows = conn.execute(
            "SELECT e.source_key, e.event_type, e.terminal_session, e.seq, e.sent_at_utc, e.received_at_utc, "
            "       e.binding_id, e.envelope->'payload' AS payload "
            "FROM events e WHERE e.event_type IN ('quote','heartbeat') AND e.origin = 'mt5' "
            "  AND e.received_at_utc >= %s AND e.received_at_utc <= %s "
            "ORDER BY e.terminal_session, e.seq", (start_utc, end_utc)).fetchall()
        bindings = conn.execute("SELECT id, status, login_mask, trade_mode FROM account_bindings ORDER BY id").fetchall()
    events = []
    for r in rows:
        p = r["payload"]
        ev = {"event_id": r["source_key"], "type": r["event_type"], "session": r["terminal_session"],
              "seq": r["seq"], "sent_at_utc": r["sent_at_utc"].isoformat(),
              "received_at_utc": r["received_at_utc"].isoformat(), "binding_id": r["binding_id"]}
        if r["event_type"] == "quote":
            ev.update(symbol=p["symbol"], bid=p["bid"], ask=p["ask"], broker_time_msc=p["broker_time_msc"],
                      server_utc_offset_s=p["server_utc_offset_s"])
        else:
            ev.update(terminal_connected=bool(p.get("terminal_connected")),
                      publishing_quotes=bool(p.get("publishing_quotes")))
        events.append(ev)
    doc = {"kind": "journal-observation-snapshot", "version": 1, "window_utc": [start_utc.isoformat(), end_utc.isoformat()],
           "bindings": [{"id": b["id"], "status": b["status"], "login_mask": b["login_mask"],
                         "trade_mode": b["trade_mode"]} for b in bindings],
           "events": events}
    with open(out_path, "w") as f:
        f.write(json.dumps(doc, sort_keys=True, separators=(",", ":")) + "\n")
    return {"events": len(events), "quotes": sum(e["type"] == "quote" for e in events)}
