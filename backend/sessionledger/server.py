"""Loopback-only HTTP server: read-only JSON API + static React build. No state-changing endpoints in B1."""
from __future__ import annotations

import json
import mimetypes
import threading
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

from . import __version__, db, review
from .config import Config
from .ingest import IngestStats, utcnow
from .state import build_state, iso

CSP = ("default-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
       "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'")


def make_handler(cfg: Config, stats: IngestStats, clock=utcnow):
    allowed_hosts = {f"127.0.0.1:{cfg.port}", f"localhost:{cfg.port}"}

    class Handler(BaseHTTPRequestHandler):
        server_version = "SessionLedger/" + __version__
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *args):  # quiet; the journal is the record
            pass

        def _send(self, code: int, body: bytes, ctype: str, extra: dict | None = None):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Security-Policy", CSP)
            self.send_header("Referrer-Policy", "no-referrer")
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def _json(self, code: int, obj):
            self._send(code, json.dumps(obj).encode(), "application/json", {"Cache-Control": "no-store"})

        def _guard(self) -> bool:
            # DNS-rebinding defence: only answer for our own loopback host names.
            if self.headers.get("Host", "") not in allowed_hosts:
                self._json(421, {"error": "unexpected Host header"})
                return False
            return True

        def do_GET(self):  # noqa: N802
            if not self._guard():
                return
            path = urlparse(self.path).path
            if path == "/api/state":
                try:
                    with db.connect(cfg.dsn, autocommit=True) as conn:
                        conn.execute("SET statement_timeout = 3000")
                        doc = build_state(conn, cfg, stats.snapshot(), clock())
                    doc["service"]["version"] = __version__
                    return self._json(200, doc)
                except Exception as e:
                    return self._json(503, {"error": "journal unavailable", "detail": f"{type(e).__name__}",
                                            "now_utc": iso(clock())})
            if path == "/api/review/sessions" or path.startswith("/api/review/session/"):
                try:
                    if path == "/api/review/sessions":
                        return self._json(200, review.list_sessions())
                    return self._json(200, review.session_detail(path.rsplit("/", 1)[1]))
                except review.ReviewError as e:
                    return self._json(e.code, {"error": e.message, "detail": e.detail})
                except Exception as e:  # missing/unreadable replay files: say so, never guess
                    return self._json(503, {"error": "review data unavailable", "detail": type(e).__name__})
            if path == "/api/health":
                return self._json(200, {"ok": True, "mode": cfg.mode, "version": __version__,
                                        "now_utc": iso(clock())})
            return self._static(path)

        def _static(self, path: str):
            root = cfg.frontend_dist.resolve()
            rel = path.lstrip("/") or "index.html"
            target = (root / rel).resolve()
            if root not in target.parents and target != root:
                return self._json(404, {"error": "not found"})
            if not target.is_file():
                if "." in Path(rel).name:
                    return self._json(404, {"error": "not found"})
                target = root / "index.html"
            if not target.is_file():
                return self._send(503, b"Frontend not built. Run: scripts/start.sh", "text/plain")
            ctype = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
            cache = "no-store" if target.name == "index.html" else "public, max-age=3600"
            self._send(200, target.read_bytes(), ctype, {"Cache-Control": cache})

        def _deny(self):
            self._json(405, {"error": "read-only service: no state-changing endpoints in B1"})

        do_POST = do_PUT = do_PATCH = do_DELETE = _deny  # noqa: N815

    return Handler


def serve(cfg: Config, stats: IngestStats) -> ThreadingHTTPServer:
    httpd = ThreadingHTTPServer((cfg.host, cfg.port), make_handler(cfg, stats))
    httpd.daemon_threads = True
    return httpd
