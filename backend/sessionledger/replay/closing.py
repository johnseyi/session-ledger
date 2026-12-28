"""Closing-record gate: checked BEFORE the frozen classifier may run on the reserve (protocol P2, P6, P7).

It verifies, against the recorded E9 approval: the approved protocol hash, that the data cutoff has passed, a valid
closing record for that protocol, every attempt inside the fixed retrieval window (at most 3), every attempt file's
hash, the chosen attempt by the coverage-only rule, and that the export handed to the classifier is the chosen one.
It reads export bytes only to hash them. It does not parse prices and does not change the classifier.
"""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path

UTC = timezone.utc
APPROVAL_KIND = "smc-v1-evaluation-protocol-approval"
CLOSING_KIND = "smc-v1-closing-record"
RETRIEVAL = {"start_utc": "2027-02-18T12:30:00Z", "end_utc": "2027-02-25T23:59:59Z", "max_attempts": 3}


class ClosingError(ValueError):
    """Classification on the reserve may not start."""


def _now() -> datetime:                    # patched in tests
    return datetime.now(UTC)


def _utc(s: str) -> datetime:
    return datetime.fromisoformat(s.replace("Z", "+00:00")).astimezone(UTC)


def _sha(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def verify_closing(*, protocol_raw: bytes | None, approval_raw: bytes | None, closing_raw: bytes | None,
                   closing_dir: Path | None, bars_raw: bytes, now_utc: datetime,
                   retrieval: dict = RETRIEVAL) -> dict:
    if approval_raw is None or protocol_raw is None:
        raise ClosingError("no E9 approval record or protocol file")
    appr = json.loads(approval_raw)
    psha = _sha(protocol_raw)
    if appr.get("kind") != APPROVAL_KIND or appr.get("protocol_sha256") != psha:
        raise ClosingError(f"protocol SHA-256 {psha} is not the approved one")
    cutoff = _utc(appr["sample"]["data_cutoff_utc"])
    if now_utc < cutoff:
        raise ClosingError(f"the sample has not closed (data cutoff {appr['sample']['data_cutoff_utc']})")
    if closing_raw is None or closing_dir is None:
        raise ClosingError("no closing record: classification on the reserve may not start")
    try:
        rec = json.loads(closing_raw)
    except json.JSONDecodeError as e:
        raise ClosingError(f"closing record is not valid JSON: {e}") from None
    if rec.get("kind") != CLOSING_KIND:
        raise ClosingError("closing record has the wrong kind")
    if rec.get("protocol_sha256") != psha:
        raise ClosingError("closing record names a different protocol hash")
    if rec.get("data_cutoff_utc") != appr["sample"]["data_cutoff_utc"]:
        raise ClosingError("closing record's data cutoff differs from the approved protocol")
    if rec.get("retrieval_window") != retrieval:
        raise ClosingError("closing record's retrieval window differs from the protocol")
    attempts = rec.get("attempts") or []
    if not 1 <= len(attempts) <= retrieval["max_attempts"]:
        raise ClosingError(f"{len(attempts)} closing-export attempts; the protocol allows 1–{retrieval['max_attempts']}")
    lo, hi = _utc(retrieval["start_utc"]), _utc(retrieval["end_utc"])
    prev = None
    for i, a in enumerate(attempts, 1):
        if a.get("attempt") != i:
            raise ClosingError("attempts must be numbered 1, 2, 3 in order")
        t = _utc(a["attempted_at_utc"])
        if not lo <= t <= hi:
            raise ClosingError(f"attempt {i} at {a['attempted_at_utc']} is outside the retrieval window")
        if prev and t <= prev:
            raise ClosingError("attempt times are not increasing")
        prev = t
        for key in ("csv", "meta"):
            p = closing_dir / a[f"{key}_path"]
            if not p.is_file() or _sha(p.read_bytes()) != a[f"{key}_sha256"]:
                raise ClosingError(f"attempt {i} {key} file is missing or does not match its recorded hash")
        if a.get("coverage", {}).get("counts_as_closing_attempt") is not True:
            raise ClosingError(f"attempt {i} coverage is not a closing-attempt check (weekly checks are not attempts)")
    ok = [a for a in attempts if a["coverage"]["meta_complete"] and a["coverage"]["missing"] == 0
          and a["coverage"]["duplicated"] == 0]
    rule_choice = ok[0] if ok else attempts[-1]
    if rec.get("chosen_attempt") != rule_choice["attempt"]:
        raise ClosingError(f"chosen attempt {rec.get('chosen_attempt')} breaks the coverage-only rule "
                           f"(rule gives {rule_choice['attempt']})")
    if rec.get("final_export_sha256") != rule_choice["csv_sha256"]:
        raise ClosingError("final_export_sha256 is not the chosen attempt's export")
    if _sha(bars_raw) != rec["final_export_sha256"]:
        raise ClosingError("the export given to the classifier is not the chosen closing export")
    return {"protocol_sha256": psha, "final_export_sha256": rec["final_export_sha256"],
            "chosen_attempt": rec["chosen_attempt"], "attempts": len(attempts)}
