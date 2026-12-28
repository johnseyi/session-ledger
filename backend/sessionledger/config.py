from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

# Where MetaQuotes' macOS installer puts the Wine prefix. Verified only on a machine that has MT5.
MT5_PREFIX_CANDIDATES = [
    Path.home() / "Library/Application Support/net.metaquotes.wine.metatrader5",
    Path.home() / "Library/Application Support/MetaTrader 5",
]
MT5_FILES_SUBPATH = Path("drive_c/Program Files/MetaTrader 5/MQL5/Files")
MAILBOX_NAME = "SessionLedger"


def discover_mt5_mailbox() -> tuple[Path | None, list[str]]:
    """Return (mailbox dir or None, human-readable notes about what was checked)."""
    notes = []
    for prefix in MT5_PREFIX_CANDIDATES:
        files = prefix / MT5_FILES_SUBPATH
        if files.is_dir():
            notes.append(f"found MQL5/Files at {files}")
            return files / MAILBOX_NAME, notes
        notes.append(f"not found: {prefix}")
    return None, notes


@dataclass
class Config:
    mode: str = "live"                       # 'live' (MT5 mailbox) | 'fixture' (synthetic publisher)
    host: str = "127.0.0.1"
    port: int = 8787
    pg_socket: str = str(ROOT / ".data/pgsock")
    pg_port: int = 55433
    dbname: str = ""
    mailbox: Path | None = None
    quote_stale_s: float = 10.0              # provisional, configurable (plan p.8)
    heartbeat_timeout_s: float = 15.0
    scan_interval_s: float = 0.25
    frontend_dist: Path = ROOT / "frontend/dist"
    discovery_notes: list[str] = field(default_factory=list)

    def __post_init__(self):
        if self.mode not in ("live", "fixture"):
            raise ValueError("mode must be 'live' or 'fixture'")
        if not self.dbname:
            self.dbname = "session_ledger" if self.mode == "live" else "session_ledger_fixture"

    @property
    def dsn(self) -> str:
        return f"host={self.pg_socket} port={self.pg_port} user=sessionledger dbname={self.dbname}"

    @property
    def expected_source(self) -> str:
        return "mt5-connector" if self.mode == "live" else "fixture-publisher"

    @property
    def origin(self) -> str:
        return "mt5" if self.mode == "live" else "fixture"


def from_env(mode: str, port: int | None = None) -> Config:
    cfg = Config(mode=mode)
    if port:
        cfg.port = port
    env = os.environ
    cfg.quote_stale_s = float(env.get("SL_QUOTE_STALE_S", cfg.quote_stale_s))
    cfg.heartbeat_timeout_s = float(env.get("SL_HEARTBEAT_TIMEOUT_S", cfg.heartbeat_timeout_s))
    cfg.pg_port = int(env.get("SL_PGPORT", cfg.pg_port))
    if env.get("SL_FRONTEND_DIST"):                     # serve a separate build (e.g. a fixture-only preview)
        cfg.frontend_dist = Path(env["SL_FRONTEND_DIST"]).expanduser()
    if env.get("SL_DBNAME"):
        cfg.dbname = env["SL_DBNAME"]
    if env.get("SL_MAILBOX"):
        cfg.mailbox = Path(env["SL_MAILBOX"]).expanduser()
        cfg.discovery_notes.append(f"mailbox from SL_MAILBOX={cfg.mailbox}")
    elif mode == "live":
        cfg.mailbox, cfg.discovery_notes = discover_mt5_mailbox()
    else:
        cfg.mailbox = ROOT / ".run/fixture-mailbox"
        cfg.discovery_notes.append(f"fixture mailbox {cfg.mailbox}")
    return cfg
