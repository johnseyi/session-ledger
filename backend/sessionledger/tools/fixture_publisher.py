"""SYNTHETIC publisher. Stands in for the MQL5 connector when MT5 is unavailable.

Everything it emits is labelled source='fixture-publisher' and uses a symbol/broker name that says
"synthetic". The service in live mode rejects these envelopes; fixture mode rejects real ones.
Writes with the same temp-file-then-rename protocol the EA uses.
"""
from __future__ import annotations

import argparse
import json
import os
import random
import secrets
import sys
import time
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

from sessionledger.envelope import fingerprint, mask_login

UTC = timezone.utc
SYMBOL = "EURUSD.synthetic"
SERVER_UTC_OFFSET_S = 7200  # pretend broker server runs UTC+2

ACCOUNTS = {
    "A": dict(login=90000001, server="Fixture-Demo", broker="Fixture Broker Ltd (synthetic)",
              currency="USD", trade_mode="DEMO", margin_mode="HEDGING"),
    "B": dict(login=90000002, server="Fixture-Demo2", broker="Fixture Broker Two (synthetic)",
              currency="EUR", trade_mode="DEMO", margin_mode="NETTING"),
    "REAL": dict(login=90000009, server="Fixture-Real", broker="Fixture Broker Ltd (synthetic)",
                 currency="USD", trade_mode="REAL", margin_mode="HEDGING"),
}


def fmt(dt: datetime) -> str:
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


class Publisher:
    def __init__(self, mailbox: Path, account: str = "A", session: str | None = None, start_seq: int = 1,
                 clock=lambda: datetime.now(UTC), seed: int | None = None, source: str = "fixture-publisher"):
        self.mailbox, self.clock, self.source = Path(mailbox), clock, source
        self.outbox = self.mailbox / "outbox"
        self.outbox.mkdir(parents=True, exist_ok=True)
        self.rng = random.Random(seed)
        self.mid = Decimal("1.08500")
        self.set_account(account, session, start_seq)

    def set_account(self, account: str, session: str | None = None, start_seq: int = 1):
        a = ACCOUNTS[account]
        self.account_key = account
        self.account = {
            "fingerprint": fingerprint(a["server"], a["login"]), "login_mask": mask_login(a["login"]),
            "server": a["server"], "broker": a["broker"], "currency": a["currency"],
            "trade_mode": a["trade_mode"], "margin_mode": a["margin_mode"],
        }
        self.session = session or "fx" + secrets.token_hex(4)   # a new connector start = a new session id
        self.seq = start_seq - 1

    # -- envelopes ---------------------------------------------------------------------------------
    def _env(self, kind: str, payload: dict, account="__self__") -> dict:
        self.seq += 1
        return {
            "schema_version": 1, "event_id": f"{self.session}:{self.seq}", "event_type": kind,
            "source": self.source, "terminal_session": self.session, "seq": self.seq,
            "sent_at_utc": fmt(self.clock()), "correlation_id": f"{self.session}",
            "account": self.account if account == "__self__" else account, "payload": payload,
        }

    def heartbeat(self, connected: bool = True, account="__self__", publishing_quotes: bool | None = None) -> dict:
        return self._env("heartbeat", {
            "mode": "observe", "terminal_connected": connected, "trade_allowed": True, "ping_ms": 38.5,
            "terminal_build": 0, "connector_version": "fixture-0.1",
            "publishing_quotes": (self.account["trade_mode"] == "DEMO") if publishing_quotes is None
            else publishing_quotes,
        }, account)

    def quote(self) -> dict:
        self.mid += Decimal(self.rng.choice([-2, -1, 0, 1, 2])) / Decimal(100000)
        half = Decimal("0.00006")
        now = self.clock()
        return self._env("quote", {
            "symbol": SYMBOL, "bid": f"{self.mid - half:.5f}", "ask": f"{self.mid + half:.5f}", "digits": 5,
            "broker_time_msc": int((now.timestamp() + SERVER_UTC_OFFSET_S) * 1000),
            "server_utc_offset_s": SERVER_UTC_OFFSET_S,
        })

    def bar(self, open_utc: datetime, o: str, h: str, l: str, c: str, delivery: str = "live",
            catch_up_reason: str | None = None, tick_volume: int = 120, spread_points: int = 3,
            server: str | None = None, timeframe: str = "M5") -> dict:
        """SYNTHETIC BAR_RECORD for a completed M5 bar opening at open_utc (bid prices)."""
        return self._env("bar", {
            "symbol": SYMBOL, "timeframe": timeframe, "server": server or self.account["server"],
            "bar_open_server_s": int(open_utc.timestamp()) + SERVER_UTC_OFFSET_S,
            "server_utc_offset_s": SERVER_UTC_OFFSET_S, "digits": 5,
            "open": o, "high": h, "low": l, "close": c, "tick_volume": tick_volume, "spread_points": spread_points,
            "delivery": delivery, "catch_up_reason": catch_up_reason,
        })

    def symbol_snapshot(self) -> dict:
        return self._env("symbol_snapshot", {
            "symbol": SYMBOL, "digits": 5, "volume_min": "0.01", "volume_max": "100", "volume_step": "0.01",
            "contract_size": "100000", "currency_base": "EUR", "currency_profit": "USD",
            "currency_margin": "EUR", "trade_mode": "FULL",
        })

    # -- transport (same protocol as the EA) -------------------------------------------------------
    def write(self, env: dict, filename: str | None = None) -> Path:
        name = filename or f"{env['seq']:012d}-{env['terminal_session']}.json"
        tmp, final = self.outbox / (name + ".tmp"), self.outbox / name
        tmp.write_text(json.dumps(env))
        os.replace(tmp, final)                 # atomic: the watcher never sees half a file
        return final


def run_steady(p: Publisher, seconds: float | None, quote_every=0.5, hb_every=2.0, connected_until=None,
               account_switch_at=None, switch_to="B"):
    t0 = time.monotonic()
    p.write(p.symbol_snapshot())
    p.write(p.heartbeat())
    last_hb = time.monotonic()
    snap_done = True
    while seconds is None or time.monotonic() - t0 < seconds:
        el = time.monotonic() - t0
        if account_switch_at is not None and el >= account_switch_at and p.account_key != switch_to:
            p.set_account(switch_to)
            print(f"[fixture] switched account -> {switch_to} (new session {p.session})", flush=True)
            p.write(p.symbol_snapshot())
        connected = connected_until is None or el < connected_until
        if connected:
            p.write(p.quote())
        if time.monotonic() - last_hb >= hb_every:
            p.write(p.heartbeat(connected=connected))
            last_hb = time.monotonic()
        time.sleep(quote_every)


def run_outage(p: Publisher, after: float, flag_delay: float, down: float, seconds: float | None,
               quote_every=0.5, hb_every=2.0):
    """SYNTHETIC outage in three phases, shaped like the B1 Wi-Fi test:
    fresh for `after` s -> quotes stop while heartbeats still report connected for `flag_delay` s (stale, connected)
    -> heartbeats report terminal_connected=false for `down` s -> quotes resume with NEW events (recovered)."""
    t0 = time.monotonic()
    p.write(p.symbol_snapshot())
    p.write(p.heartbeat())
    last_hb, phase = time.monotonic(), None

    def say(name):
        nonlocal phase
        if phase != name:
            phase = name
            print(f"[fixture] {datetime.now(UTC).strftime('%H:%M:%S')}Z phase={name} last_seq={p.seq}", flush=True)

    while seconds is None or time.monotonic() - t0 < seconds:
        el = time.monotonic() - t0
        if el < after:
            say("fresh"); connected, quoting = True, True
        elif el < after + flag_delay:
            say("quotes_stopped_terminal_still_connected"); connected, quoting = True, False
        elif el < after + flag_delay + down:
            say("terminal_disconnected"); connected, quoting = False, False
        else:
            say("recovered"); connected, quoting = True, True
        if quoting:
            p.write(p.quote())
        if time.monotonic() - last_hb >= hb_every:
            p.write(p.heartbeat(connected=connected))
            last_hb = time.monotonic()
        time.sleep(quote_every)


def main(argv=None):
    ap = argparse.ArgumentParser(description="SYNTHETIC fixture publisher (not real broker data)")
    ap.add_argument("scenario", choices=["steady", "disconnect", "outage", "duplicate", "account-change",
                                         "real-account", "silent"])
    ap.add_argument("--mailbox", required=True)
    ap.add_argument("--seconds", type=float, default=None)
    ap.add_argument("--after", type=float, default=8.0, help="seconds before the fault is injected")
    ap.add_argument("--flag-delay", type=float, default=20.0, help="outage: seconds quotes are stopped while MT5 still reports connected")
    ap.add_argument("--down", type=float, default=20.0, help="outage: seconds MT5 reports disconnected before recovery")
    a = ap.parse_args(argv)
    p = Publisher(Path(a.mailbox))
    print(f"[fixture] SYNTHETIC data, scenario={a.scenario}, session={p.session}, mailbox={a.mailbox}", flush=True)
    try:
        if a.scenario == "steady":
            run_steady(p, a.seconds)
        elif a.scenario == "disconnect":     # terminal stays alive but loses the broker connection
            run_steady(p, a.seconds, connected_until=a.after)
        elif a.scenario == "outage":         # stale while connected -> disconnected -> recovered (new quotes)
            run_outage(p, a.after, a.flag_delay, a.down, a.seconds)
        elif a.scenario == "account-change":
            run_steady(p, a.seconds, account_switch_at=a.after)
        elif a.scenario == "real-account":
            p.set_account("REAL")
            for _ in range(3):
                p.write(p.heartbeat()); p.write(p.quote()); time.sleep(0.3)
        elif a.scenario == "duplicate":
            envs = [p.symbol_snapshot(), p.heartbeat(), p.quote(), p.quote()]
            for e in envs:
                p.write(e)
            time.sleep(1.0)
            for i, e in enumerate(envs):       # redeliver the exact same envelopes under new filenames
                p.write(e, filename=f"redelivery-{i}-{e['seq']:012d}.json")
            print(f"[fixture] sent {len(envs)} envelopes, then re-delivered them", flush=True)
        elif a.scenario == "silent":           # MT5 quit: a few messages, then nothing
            run_steady(p, a.after)
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
