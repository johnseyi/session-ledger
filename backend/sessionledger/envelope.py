"""Envelope contract v1 validation. Strict by design: anything unexpected is rejected, not guessed."""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any

SCHEMA_VERSION = 1
EVENT_TYPES = {"quote", "heartbeat", "symbol_snapshot", "bar"}
BAR_SECONDS = 300
BAR_TIMEFRAMES = {"M5"}
BAR_DELIVERIES = {"live", "catch_up"}
CATCH_UP_REASONS = {"startup", "reconnect", "gap"}
SOURCES = {"mt5-connector": "mt5", "fixture-publisher": "fixture"}
TRADE_MODES = {"DEMO", "CONTEST", "REAL", "UNKNOWN"}


class EnvelopeError(ValueError):
    def __init__(self, code: str, detail: str):
        super().__init__(f"{code}: {detail}")
        self.code, self.detail = code, detail


def fingerprint(server: str, login: int | str) -> str:
    """Mirror of the MQL5 connector: sha256(lower(server) + '|' + login) -> first 32 hex chars."""
    return hashlib.sha256(f"{server.lower()}|{login}".encode()).hexdigest()[:32]


def mask_login(login: int | str) -> str:
    s = str(login)
    return "***" + s[-3:]


def canonical_sha256(env: dict) -> str:
    return hashlib.sha256(json.dumps(env, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def parse_utc(value: Any, field: str) -> datetime:
    if not isinstance(value, str):
        raise EnvelopeError("BAD_TIME", f"{field} must be an ISO-8601 string")
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise EnvelopeError("BAD_TIME", f"{field}={value!r} is not ISO-8601")
    if dt.tzinfo is None:
        raise EnvelopeError("BAD_TIME", f"{field} has no timezone; UTC must be explicit")
    return dt.astimezone(timezone.utc)


def _dec(value: Any, field: str, positive: bool = True) -> Decimal:
    if not isinstance(value, str):
        raise EnvelopeError("BAD_DECIMAL", f"{field} must be a decimal string, not {type(value).__name__}")
    try:
        d = Decimal(value)
    except InvalidOperation:
        raise EnvelopeError("BAD_DECIMAL", f"{field}={value!r}")
    if not d.is_finite() or (positive and d <= 0):
        raise EnvelopeError("BAD_DECIMAL", f"{field}={value!r} must be finite and > 0")
    return d


def _req(d: dict, key: str, typ, where: str):
    if key not in d:
        raise EnvelopeError("MISSING_FIELD", f"{where}.{key}")
    v = d[key]
    if typ is int and isinstance(v, bool):
        raise EnvelopeError("BAD_TYPE", f"{where}.{key} must be int")
    if not isinstance(v, typ):
        raise EnvelopeError("BAD_TYPE", f"{where}.{key} must be {typ.__name__}")
    return v


@dataclass
class Parsed:
    env: dict
    event_id: str
    event_type: str
    origin: str
    source: str
    terminal_session: str
    seq: int
    sent_at: datetime
    account: dict | None
    payload: dict
    symbol: str | None
    sha256: str
    bar: dict | None = None          # validated, derived bar fields (event_type == 'bar' only)


def validate(env: Any) -> Parsed:
    if not isinstance(env, dict):
        raise EnvelopeError("BAD_TYPE", "envelope must be a JSON object")
    if env.get("schema_version") != SCHEMA_VERSION or isinstance(env.get("schema_version"), bool):
        raise EnvelopeError("SCHEMA_VERSION", f"expected {SCHEMA_VERSION}, got {env.get('schema_version')!r}")
    event_id = _req(env, "event_id", str, "envelope")
    event_type = _req(env, "event_type", str, "envelope")
    source = _req(env, "source", str, "envelope")
    session = _req(env, "terminal_session", str, "envelope")
    seq = _req(env, "seq", int, "envelope")
    if event_type not in EVENT_TYPES:
        raise EnvelopeError("EVENT_TYPE", event_type)
    if source not in SOURCES:
        raise EnvelopeError("SOURCE", source)
    if seq < 1 or not session or len(session) > 64 or ":" in session:
        raise EnvelopeError("BAD_SEQUENCE", f"session={session!r} seq={seq}")
    if event_id != f"{session}:{seq}":
        raise EnvelopeError("EVENT_ID", f"event_id must equal '<terminal_session>:<seq>', got {event_id!r}")
    sent_at = parse_utc(env.get("sent_at_utc"), "sent_at_utc")
    payload = _req(env, "payload", dict, "envelope")

    account = env.get("account")
    if account is not None:
        if not isinstance(account, dict):
            raise EnvelopeError("BAD_TYPE", "account must be object or null")
        fp = _req(account, "fingerprint", str, "account")
        if not (16 <= len(fp) <= 64) or any(c not in "0123456789abcdef" for c in fp):
            raise EnvelopeError("BAD_FINGERPRINT", fp)
        for k in ("login_mask", "server", "broker", "currency", "trade_mode"):
            _req(account, k, str, "account")
        if account["trade_mode"] not in TRADE_MODES:
            raise EnvelopeError("BAD_TRADE_MODE", account["trade_mode"])
        if "margin_mode" in account and not isinstance(account["margin_mode"], str):
            raise EnvelopeError("BAD_TYPE", "account.margin_mode")
    elif event_type != "heartbeat":
        raise EnvelopeError("ACCOUNT_REQUIRED", f"{event_type} events must carry an account")

    symbol = None
    if event_type == "quote":
        symbol = _req(payload, "symbol", str, "payload")
        bid, ask = _dec(payload.get("bid"), "bid"), _dec(payload.get("ask"), "ask")
        _req(payload, "digits", int, "payload")
        _req(payload, "broker_time_msc", int, "payload")
        _req(payload, "server_utc_offset_s", int, "payload")
        if account["trade_mode"] != "DEMO":
            raise EnvelopeError("NOT_DEMO", f"quote from {account['trade_mode']} account refused")
        del bid, ask
    elif event_type == "bar":
        bar = _validate_bar(payload, account, sent_at)
        symbol = bar["symbol"]
    elif event_type == "symbol_snapshot":
        symbol = _req(payload, "symbol", str, "payload")
        _req(payload, "digits", int, "payload")
        for k in ("volume_min", "volume_max", "volume_step", "contract_size"):
            _dec(payload.get(k), k)
    else:  # heartbeat
        _req(payload, "terminal_connected", bool, "payload")
        _req(payload, "trade_allowed", bool, "payload")
        _req(payload, "connector_version", str, "payload")
        if payload.get("mode") != "observe":
            raise EnvelopeError("MODE", "connector must declare mode='observe' (read-only)")

    return Parsed(env, event_id, event_type, SOURCES[source], source, session, seq, sent_at,
                  account, payload, symbol, canonical_sha256(env), bar if event_type == "bar" else None)


def _validate_bar(payload: dict, account: dict, sent_at: datetime) -> dict:
    """BAR_RECORD: one COMPLETED bid bar. Rejected, never repaired, if anything is inconsistent."""
    from datetime import timedelta
    symbol = _req(payload, "symbol", str, "payload")
    tf = _req(payload, "timeframe", str, "payload")
    if tf not in BAR_TIMEFRAMES:
        raise EnvelopeError("BAR_TIMEFRAME", f"only M5 is recorded, got {tf!r}")
    server = _req(payload, "server", str, "payload")
    if not server or server != account["server"]:
        raise EnvelopeError("BAR_SERVER", f"payload.server {server!r} must equal account.server {account['server']!r}")
    if account["trade_mode"] != "DEMO":
        raise EnvelopeError("NOT_DEMO", f"bar from {account['trade_mode']} account refused")
    open_server_s = _req(payload, "bar_open_server_s", int, "payload")
    off = _req(payload, "server_utc_offset_s", int, "payload")
    if off % 900 or abs(off) > 14 * 3600:
        raise EnvelopeError("BAR_OFFSET", f"server_utc_offset_s={off} must be a multiple of 900 within ±14 h")
    if open_server_s % BAR_SECONDS:
        raise EnvelopeError("BAR_ALIGNMENT", f"bar_open_server_s={open_server_s} is not on a 5-minute boundary")
    digits = _req(payload, "digits", int, "payload")
    o, h, l, c = (_dec(payload.get(k), k) for k in ("open", "high", "low", "close"))
    if h < max(o, c) or l > min(o, c) or h < l:
        raise EnvelopeError("BAR_OHLC", f"inconsistent OHLC {o} {h} {l} {c}")
    tv = _req(payload, "tick_volume", int, "payload")
    sp = _req(payload, "spread_points", int, "payload")
    if tv < 0 or sp < 0:
        raise EnvelopeError("BAR_VOLUME", "tick_volume and spread_points must be >= 0")
    delivery = _req(payload, "delivery", str, "payload")
    if delivery not in BAR_DELIVERIES:
        raise EnvelopeError("BAR_DELIVERY", f"delivery must be live|catch_up, got {delivery!r}")
    reason = payload.get("catch_up_reason")
    if delivery == "live" and reason is not None:
        raise EnvelopeError("BAR_DELIVERY", "a live bar carries no catch_up_reason")
    if delivery == "catch_up" and reason not in CATCH_UP_REASONS:
        raise EnvelopeError("BAR_DELIVERY", f"catch_up_reason must be one of {sorted(CATCH_UP_REASONS)}, got {reason!r}")
    open_utc = datetime.fromtimestamp(open_server_s - off, timezone.utc)
    close_utc = open_utc + timedelta(seconds=BAR_SECONDS)
    if sent_at < close_utc:
        raise EnvelopeError("BAR_NOT_COMPLETE", f"sent {sent_at.isoformat()} before the bar closed {close_utc.isoformat()}")
    server_clock = datetime.fromtimestamp(open_server_s, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
    return {"symbol": symbol, "timeframe": tf, "server": server, "open_utc": open_utc, "close_utc": close_utc,
            "open_server": server_clock, "offset_s": off, "digits": digits, "open": o, "high": h, "low": l, "close": c,
            "tick_volume": tv, "spread_points": sp, "delivery": delivery, "catch_up_reason": reason}
