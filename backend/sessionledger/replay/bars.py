"""Parse an MT5 "Export Bars" file (View > Symbols > Bars) into UTC candles.

MT5 bars are built from BID prices; the broker server clock is not UTC, so the offset is declared
explicitly and validated against a window in which it is known to be constant.
"""
from __future__ import annotations

import csv
import io
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation

CANDLE_SECONDS = 300  # five minutes
PRICE_BASIS = "bid"


@dataclass(frozen=True)
class ServerClock:
    """Broker server clock = UTC + offset_s, constant only inside [valid_from_utc, valid_to_utc).

    Default: MetaQuotes-Demo winter time (UTC+2, measured by the connector on 2026-11-24). The window starts after
    the 2026 EU (25 Oct) and US (1 Nov) clock changes and ends before the 2027 US (14 Mar) change.
    """
    offset_s: int = 7200
    valid_from_utc: datetime = datetime(2026, 11, 2, tzinfo=timezone.utc)
    valid_to_utc: datetime = datetime(2027, 3, 13, tzinfo=timezone.utc)

    def to_utc(self, naive_server: datetime) -> datetime:
        utc = naive_server.replace(tzinfo=timezone.utc) - timedelta(seconds=self.offset_s)
        if not (self.valid_from_utc <= utc < self.valid_to_utc):
            raise ValueError(f"{naive_server} (server clock) falls outside the validated fixed-offset window "
                             f"{self.valid_from_utc:%Y-%m-%d}..{self.valid_to_utc:%Y-%m-%d}; "
                             "a clock change may apply — declare a new ServerClock before using this data")
        return utc


@dataclass(frozen=True)
class Candle:
    open_utc: datetime
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    tick_volume: int
    spread_points: int | None

    @property
    def close_utc(self) -> datetime:
        return self.open_utc + timedelta(seconds=CANDLE_SECONDS)


def decode_text(raw: bytes) -> str:
    for enc in ("utf-8-sig", "utf-16"):
        try:
            text = raw.decode(enc)
            if "\x00" not in text:
                return text
        except UnicodeError:
            continue
    raise ValueError("bars file is neither UTF-8 nor UTF-16 text")


def _parse_dt(date_s: str, time_s: str) -> datetime:
    d = date_s.strip().replace("-", ".").replace("/", ".")
    fmt = "%Y.%m.%d %H:%M:%S" if time_s.count(":") == 2 else "%Y.%m.%d %H:%M"
    return datetime.strptime(f"{d} {time_s.strip()}", fmt)


def parse_bars(raw: bytes, clock: ServerClock) -> list[Candle]:
    text = decode_text(raw)
    lines = [ln for ln in text.splitlines() if ln.strip()]
    if not lines:
        raise ValueError("bars file is empty")
    delim = max(("\t", ";", ","), key=lambda c: lines[0].count(c))
    rows = list(csv.reader(io.StringIO("\n".join(lines)), delimiter=delim))
    if rows[0] and rows[0][0].strip().upper().startswith("<DATE"):
        rows = rows[1:]
    out: list[Candle] = []
    for n, r in enumerate(rows, 1):
        try:
            naive = _parse_dt(r[0], r[1])
            o, h, l, c = (Decimal(x.strip()) for x in r[2:6])
            tv = int(r[6]) if len(r) > 6 and r[6].strip() else 0
            sp = int(r[8]) if len(r) > 8 and r[8].strip() else None
        except (ValueError, IndexError, InvalidOperation) as e:
            raise ValueError(f"bars row {n}: cannot parse {r!r}: {e}") from None
        cd = Candle(clock.to_utc(naive), o, h, l, c, tv, sp)
        if int(cd.open_utc.timestamp()) % CANDLE_SECONDS:
            raise ValueError(f"bars row {n}: {naive} is not aligned to a 5-minute boundary")
        if cd.high < max(cd.open, cd.close) or cd.low > min(cd.open, cd.close) or cd.high < cd.low:
            raise ValueError(f"bars row {n}: inconsistent OHLC {r!r}")
        if out and cd.open_utc <= out[-1].open_utc:
            raise ValueError(f"bars row {n}: timestamps are not strictly increasing")
        out.append(cd)
    if not out:
        raise ValueError("bars file has a header but no rows")
    return out
