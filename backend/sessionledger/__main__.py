from __future__ import annotations

import argparse
import signal
import sys
import threading

from . import __version__, db
from .config import from_env
from .ingest import IngestStats, MailboxWatcher
from .server import serve


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="sessionledger")
    ap.add_argument("--mode", choices=["live", "fixture"], required=True)
    ap.add_argument("--port", type=int, default=None)
    args = ap.parse_args(argv)
    cfg = from_env(args.mode, args.port)
    applied = db.migrate(cfg.dsn)
    stats = IngestStats()
    watcher = MailboxWatcher(cfg.mailbox, cfg.dsn, cfg.expected_source, stats, cfg.scan_interval_s)
    watcher.start()
    httpd = serve(cfg, stats)
    banner = {"live": "LIVE (MT5 mailbox)", "fixture": "FIXTURE (synthetic data only)"}[cfg.mode]
    print(f"Session Ledger {__version__} — mode: {banner}")
    print(f"  database : {cfg.dbname}  (migrations applied now: {applied or 'none'})")
    print(f"  mailbox  : {cfg.mailbox}  {'' if cfg.mailbox and cfg.mailbox.is_dir() else '(not present yet)'}")
    for n in cfg.discovery_notes:
        print(f"  note     : {n}")
    print(f"  open     : http://127.0.0.1:{cfg.port}/   (loopback only, read-only)", flush=True)
    signal.signal(signal.SIGTERM, lambda *_: threading.Thread(target=httpd.shutdown).start())
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        watcher.stop()
        httpd.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
