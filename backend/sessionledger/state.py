"""Build the /api/state document purely from the journal (+ in-memory ingest counters).

Nothing here is cached state: refreshing the browser reconstructs the view from the journal.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal

from .config import Config

UTC = timezone.utc


def iso(dt: datetime | None) -> str | None:
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z" if dt else None


def _age(now: datetime, t: datetime | None) -> float | None:
    return round((now - t).total_seconds(), 3) if t else None


def _public_binding(b: dict) -> dict:
    return {
        "id": b["id"], "status": b["status"], "login_mask": b["login_mask"], "server": b["server"],
        "broker": b["broker"], "currency": b["currency"], "trade_mode": b["trade_mode"],
        "margin_mode": b["margin_mode"], "demo": b["trade_mode"] == "DEMO",
        "bound_at_utc": iso(b["bound_at_utc"]), "last_event_sent_at_utc": iso(b["last_event_sent_at_utc"]),
        "invalidated_at_utc": iso(b["invalidated_at_utc"]), "invalidated_reason": b["invalidated_reason"],
        "superseded_by": b["superseded_by"],
    }


def build_state(conn, cfg: Config, ingest_stats: dict | None, now: datetime) -> dict:
    out: dict = {
        "service": {
            "mode": cfg.mode, "origin": cfg.origin, "now_utc": iso(now),
            "thresholds": {"quote_stale_s": cfg.quote_stale_s, "heartbeat_timeout_s": cfg.heartbeat_timeout_s},
            "mailbox": str(cfg.mailbox) if cfg.mailbox else None,
            "discovery_notes": cfg.discovery_notes,
        },
        "alerts": [],
    }
    if ingest_stats:
        out["ingest"] = {k: (iso(v) if isinstance(v, datetime) else v) for k, v in ingest_stats.items()}

    binding = conn.execute("SELECT * FROM account_bindings WHERE status='active'").fetchone()
    history = conn.execute(
        "SELECT * FROM account_bindings WHERE status='invalidated' ORDER BY id DESC LIMIT 3").fetchall()
    out["binding"] = _public_binding(binding) if binding else None
    out["previous_bindings"] = [_public_binding(b) for b in history]

    counts = conn.execute(
        "SELECT event_type, count(*) AS n, coalesce(sum(duplicate_count),0)::int AS dups FROM events GROUP BY 1"
    ).fetchall()
    out["counts"] = {
        "events": sum(c["n"] for c in counts),
        "by_type": {c["event_type"]: c["n"] for c in counts},
        "duplicates_dropped": sum(c["dups"] for c in counts),
        "rejections": conn.execute("SELECT count(*) AS n FROM ingest_rejections").fetchone()["n"],
    }

    quote = hb = snap = None
    if binding:
        bid = binding["id"]
        row = lambda t, extra="": conn.execute(  # noqa: E731
            "SELECT envelope, sent_at_utc, received_at_utc, id FROM events WHERE event_type=%s AND "
            f"(binding_id=%s{extra}) ORDER BY sent_at_utc DESC, id DESC LIMIT 1", (t, bid)).fetchone()
        quote, snap = row("quote"), row("symbol_snapshot")
        hb = row("heartbeat", " OR binding_id IS NULL")

    # ---- quote -------------------------------------------------------------------------------
    q_out = None
    quote_stale_reasons: list[str] = []
    if quote:
        p, env = quote["envelope"]["payload"], quote["envelope"]
        broker_server_ms = p["broker_time_msc"]
        broker_utc = datetime.fromtimestamp(broker_server_ms / 1000 - p["server_utc_offset_s"], UTC)
        sent, recv = quote["sent_at_utc"], quote["received_at_utc"]
        age_broker = _age(now, broker_utc)
        # Conservative age: a backlog replayed late must not look fresh just because we received it now.
        age_conservative = _age(now, min(sent, recv))
        bid, ask = Decimal(p["bid"]), Decimal(p["ask"])
        q_out = {
            "event_id": env["event_id"], "symbol": p["symbol"], "bid": p["bid"], "ask": p["ask"],
            "digits": p["digits"],
            "spread_points": str(((ask - bid) * (Decimal(10) ** p["digits"])).quantize(Decimal("0.1"))),
            "crossed": ask < bid,
            "broker_time_server_clock": datetime.fromtimestamp(broker_server_ms / 1000, UTC)
                .strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3],   # server-local wall clock, NOT UTC
            "server_utc_offset_s": p["server_utc_offset_s"],
            "broker_time_utc": iso(broker_utc),           # derived: server clock - offset
            "connector_sent_at_utc": iso(sent),
            "service_received_at_utc": iso(recv),
            "receipt_lag_s": round((recv - broker_utc).total_seconds(), 3),
            "age_since_broker_s": age_broker,
            "age_since_receipt_s": _age(now, recv),
            "age_effective_s": age_conservative,
        }
        T = cfg.quote_stale_s
        if age_conservative is not None and age_conservative > T:
            quote_stale_reasons.append(f"last quote was received/sent {age_conservative:.0f}s ago (limit {T:.0f}s)")
        if age_broker is not None and age_broker > T:
            quote_stale_reasons.append(f"broker's own quote time is {age_broker:.0f}s old (limit {T:.0f}s)")
        if q_out["crossed"]:
            out["alerts"].append({"level": "warn", "code": "CROSSED_QUOTE", "message": "Ask is below bid."})
    out["quote"] = q_out

    if snap:
        sp = snap["envelope"]["payload"]
        out["symbol"] = {k: sp.get(k) for k in (
            "symbol", "digits", "volume_min", "volume_max", "volume_step", "contract_size",
            "currency_base", "currency_profit", "currency_margin", "trade_mode")}
        out["symbol"]["observed_at_utc"] = iso(snap["sent_at_utc"])
    else:
        out["symbol"] = None

    # ---- heartbeat / connection ---------------------------------------------------------------
    hb_out = None
    if hb:
        hp = hb["envelope"]["payload"]
        hb_out = {
            "sent_at_utc": iso(hb["sent_at_utc"]), "received_at_utc": iso(hb["received_at_utc"]),
            "age_s": _age(now, min(hb["sent_at_utc"], hb["received_at_utc"])),
            "terminal_connected": hp["terminal_connected"], "trade_allowed": hp["trade_allowed"],
            "ping_ms": hp.get("ping_ms"), "terminal_build": hp.get("terminal_build"),
            "connector_version": hp["connector_version"], "publishing_quotes": hp.get("publishing_quotes"),
            "account_present": hb["envelope"].get("account") is not None,
            "event_id": hb["envelope"]["event_id"],
        }
    out["heartbeat"] = hb_out

    # ---- health verdict -----------------------------------------------------------------------
    H = cfg.heartbeat_timeout_s
    if not binding and not hb:
        status, label = "no_data", "No data yet. Waiting for the first message from MT5."
    elif hb_out is None or hb_out["age_s"] > H:
        status = "connector_silent"
        label = ("MT5 connector is silent" +
                 (f" — last heartbeat {hb_out['age_s']:.0f}s ago" if hb_out else " — no heartbeat ever received"))
    elif not hb_out["terminal_connected"]:
        status, label = "terminal_disconnected", "MT5 reports it is disconnected from the broker."
    elif hb_out["publishing_quotes"] is False:
        status, label = "quotes_withheld", "Connector is withholding quotes (account is not a demo account)."
    elif not q_out:
        status, label = "awaiting_quote", "Connector alive, but no quote received yet."
    elif quote_stale_reasons:
        status, label = "quote_stale", "Quote is stale: " + "; ".join(quote_stale_reasons)
    else:
        status, label = "fresh", "Quote is fresh and the connector is alive."
    quote_is_stale = bool(q_out) and status != "fresh"
    if q_out:
        q_out["stale"] = quote_is_stale
    out["health"] = {"status": status, "label": label, "quote_stale": quote_is_stale}

    # ---- coverage / sequence gaps -------------------------------------------------------------
    gaps = {"latest_session": None, "sequence_gaps": 0, "heartbeat_gaps_24h": []}
    if binding:
        s = conn.execute(
            "SELECT terminal_session FROM events WHERE binding_id=%s ORDER BY sent_at_utc DESC, id DESC LIMIT 1",
            (binding["id"],)).fetchone()
        if s:
            r = conn.execute("SELECT count(*) AS n, min(seq) AS lo, max(seq) AS hi FROM events "
                             "WHERE terminal_session=%s", (s["terminal_session"],)).fetchone()
            gaps["latest_session"] = s["terminal_session"]
            gaps["sequence_gaps"] = (r["hi"] - r["lo"] + 1) - r["n"] if r["n"] else 0
        rows = conn.execute(
            "SELECT prev, sent_at_utc, extract(epoch FROM sent_at_utc - prev) AS gap FROM ("
            " SELECT sent_at_utc, lag(sent_at_utc) OVER (ORDER BY sent_at_utc) AS prev FROM events"
            " WHERE event_type='heartbeat' AND (binding_id=%s OR binding_id IS NULL) AND sent_at_utc > %s) t"
            " WHERE sent_at_utc - prev > make_interval(secs => %s) ORDER BY sent_at_utc DESC LIMIT 5",
            (binding["id"], now - timedelta(hours=24), H)).fetchall()
        gaps["heartbeat_gaps_24h"] = [
            {"from_utc": iso(r["prev"]), "to_utc": iso(r["sent_at_utc"]), "seconds": round(float(r["gap"]), 1)}
            for r in rows]
    out["coverage"] = gaps

    # ---- alerts -------------------------------------------------------------------------------
    A = out["alerts"]
    if binding and not out["binding"]["demo"]:
        A.append({"level": "error", "code": "NOT_DEMO",
                  "message": f"Bound account is {binding['trade_mode']}, not DEMO. Quotes are refused."})
    if history and binding and history[0]["superseded_by"] == binding["id"]:
        h = history[0]
        A.append({"level": "warn", "code": "ACCOUNT_CHANGED",
                  "message": (f"MT5 account changed: binding #{h['id']} ({h['login_mask']} @ {h['server']}) was "
                              f"invalidated; binding #{binding['id']} ({binding['login_mask']} @ {binding['server']}) "
                              f"is active and has NOT been approved by the owner. Prior authorizations do not carry over.")})
    if hb_out and not hb_out["account_present"] and status != "connector_silent":
        A.append({"level": "warn", "code": "NO_ACCOUNT", "message": "MT5 has no account logged in."})
    if out.get("ingest") and out["ingest"].get("last_error"):
        A.append({"level": "error", "code": "INGEST_ERROR", "message": out["ingest"]["last_error"]})
    if cfg.mode == "live" and not (out.get("ingest") or {}).get("mailbox_present"):
        A.append({"level": "warn", "code": "MAILBOX_MISSING",
                  "message": "MT5 mailbox folder not found: " + (str(cfg.mailbox) if cfg.mailbox else
                             "no MT5 data folder discovered") + ". Install MT5 and attach the connector."})
    return out
