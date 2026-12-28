"""SMC v1 B2 — evaluation gate for the reserve sample (protocol: docs/smc-v1-evaluation-protocol.md, P7).

Input checks only. The accounting is rev C's (`accounting.py`), called unchanged with its own params. This module refuses
to run unless the owner-approved protocol, the fixed close and the closing export all check out. Simulated paper
accounting only: action NONE, fill_status NO_FILL_EVIDENCE, commission UNKNOWN.
"""
from __future__ import annotations

import hashlib
import json
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

from . import accounting as A
from .bars import Candle, ServerClock, parse_bars

UTC = timezone.utc
VERSION = "smc-v1-b2-accounting-revC-eval"
FROZEN_PARAMS_SHA256 = "b281a17a98b2f90dfd738200068efc2bf723bcb1518e03986d1473285a3ce709"
REVC_DEV_OUTPUT_SHA256 = "9530132926b5e2167889ed0cba45672c63273a1e76dbbb7b4bceaab58c5a7b30"
APPROVAL_KIND = "smc-v1-evaluation-protocol-approval"

# Protocol values (P1, P2, P3). The approval record must carry exactly these.
SAMPLE = {"first": "2026-11-25", "last": "2027-02-18", "excluded": ["2026-12-25", "2027-01-01"], "sessions": 60,
          "data_cutoff_utc": "2027-02-18T12:05:00Z"}
SCENARIOS = {"spread_pips": A.PARAMS["spread_scenarios_pips"], "slippage_pips": A.PARAMS["slippage_scenarios_pips"],
             "primary": {"spread_pips": "0.4", "slippage_pips": "0.0"}, "commission": "UNKNOWN"}
DEV_FIELDS = ("status", "range", "signal", "session_class", "evidence_source", "live_confirmation", "live_entry", "action")
MIN_RESOLVED_SHARE = Decimal("0.70")


class GateError(ValueError):
    """The evaluation gate refused to run."""


def _sha(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def _utc(s: str) -> datetime:
    return datetime.fromisoformat(s.replace("Z", "+00:00")).astimezone(UTC)


def sample_dates(sample: dict) -> list[str]:
    d, last = date.fromisoformat(sample["first"]), date.fromisoformat(sample["last"])
    out = []
    while d <= last:
        if d.weekday() < 5 and d.isoformat() not in sample["excluded"]:
            out.append(d.isoformat())
        d += timedelta(days=1)
    if len(out) != sample["sessions"]:
        raise GateError(f"sample calendar gives {len(out)} sessions, protocol says {sample['sessions']}")
    return out


def check_gate(*, protocol_raw: bytes, approval_raw: bytes | None, closing_raw: bytes | None, classifier_raw: bytes,
               bars_raw: bytes, frozen_raw: bytes, revc_dev_raw: bytes, now_utc: datetime,
               expected_sample: dict = SAMPLE, expected_scenarios: dict = SCENARIOS) -> dict:
    """P7 checks 1–5 (check 6 needs the bars and runs in run_eval). Returns the parsed inputs."""
    if approval_raw is None:
        raise GateError("no protocol approval record: E9 has not been approved")
    appr = json.loads(approval_raw)
    proto_sha = _sha(protocol_raw)
    if appr.get("kind") != APPROVAL_KIND or appr.get("protocol_sha256") != proto_sha:
        raise GateError(f"protocol SHA-256 {proto_sha} is not the approved one ({appr.get('protocol_sha256')})")
    if appr.get("sample") != expected_sample or appr.get("scenarios") != expected_scenarios:
        raise GateError("approval record's sample or scenarios differ from the gate's protocol values")
    cutoff = _utc(expected_sample["data_cutoff_utc"])
    if now_utc < cutoff:
        raise GateError(f"the sample has not closed: data cutoff {expected_sample['data_cutoff_utc']} is in the future")
    if closing_raw is None:
        raise GateError("no closing record")
    closing = json.loads(closing_raw)
    bars_sha = _sha(bars_raw)
    if closing.get("protocol_sha256") != proto_sha:
        raise GateError("closing record names a different protocol")
    if closing.get("data_cutoff_utc") != expected_sample["data_cutoff_utc"]:
        raise GateError("closing record's data cutoff differs from the protocol")
    if closing.get("final_export_sha256") != bars_sha:
        raise GateError(f"bar file SHA-256 {bars_sha} is not the closing record's final export")
    clf = json.loads(classifier_raw)
    if (clf.get("strategy_version"), clf.get("params_sha256")) != (A.FROZEN_STRATEGY_VERSION, FROZEN_PARAMS_SHA256):
        raise GateError("classifier output is not from the frozen classifier")
    if clf.get("evaluation_run") is not True:
        raise GateError("classifier output is not an --evaluation-run output")
    if clf["inputs"]["bars_sha256"] != bars_sha:
        raise GateError("classifier output was computed on a different export")
    if _sha(frozen_raw) != A.FROZEN_OUTPUT_SHA256:
        raise GateError("frozen DEVELOPMENT output hash mismatch")
    if _sha(revc_dev_raw) != REVC_DEV_OUTPUT_SHA256:
        raise GateError("rev C DEVELOPMENT output hash mismatch")
    return {"approval": appr, "closing": closing, "classifier": clf, "frozen": json.loads(frozen_raw),
            "revc_dev": json.loads(revc_dev_raw), "protocol_sha256": proto_sha, "bars_sha256": bars_sha, "cutoff": cutoff}


def resolved_share(resolved: int, signals: int) -> dict:
    if signals == 0:
        return {"resolved_over_signals": "N/A", "below_representative_share": None}
    return {"resolved_over_signals": f"{resolved}/{signals}",
            "below_representative_share": Decimal(resolved) / Decimal(signals) < MIN_RESOLVED_SHARE}


def run_eval(*, clock: ServerClock = ServerClock(), **kw) -> dict:
    g = check_gate(**kw)
    sample = kw.get("expected_sample", SAMPLE)
    cutoff = g["cutoff"]
    by_open: dict[datetime, list[Candle]] = {}
    for c in parse_bars(kw["bars_raw"], clock):
        if c.open_utc >= cutoff:
            raise GateError(f"closing export holds a candle at {c.open_utc:%Y-%m-%dT%H:%MZ}, at or after the data cutoff")
        by_open.setdefault(c.open_utc, []).append(c)

    clf_by_date = {s["london_date"]: s for s in g["classifier"]["sessions"]}
    # P7 check 6: DEVELOPMENT cross-check against the frozen output and rev C
    revc_pos = {r["london_date"]: r["position"] for r in g["revc_dev"]["records"]}
    for fz in g["frozen"]["sessions"]:
        if fz["session_class"] != "DEVELOPMENT":
            continue
        d = fz["london_date"]
        now = clf_by_date.get(d)
        if now is None or any(now.get(k) != fz.get(k) for k in DEV_FIELDS):
            raise GateError(f"DEVELOPMENT session {d} classifies differently on the closing export")
        pos = (A.position_record(now["signal"], now["range"], date.fromisoformat(d), by_open)
               if now["status"] == "QUALIFIES" else None)
        if json.loads(json.dumps(pos)) != revc_pos[d]:
            raise GateError(f"DEVELOPMENT session {d} accounting differs from rev C")

    dates = sample_dates(sample)
    missing = [d for d in dates if d not in clf_by_date]
    if missing:
        raise GateError(f"classifier output lacks sample sessions {missing}")
    records = []
    for d in dates:
        s = clf_by_date[d]
        rec = {"london_date": d, "session_class": s["session_class"], "historical_status": s["status"],
               "historical_signal": s.get("signal"), "range": s.get("range"), "classifier_decision_id": s["decision_id"],
               "evidence": {"historical": {"evidence_source": s.get("evidence_source")},
                            "live": {"live_confirmation": s.get("live_confirmation"), "live_entry": s.get("live_entry")}},
               "action": "NONE", "fill_status": "NO_FILL_EVIDENCE", "net_pnl_status": "NET_EXCLUDES_COMMISSION_UNKNOWN",
               "paper_entry_assumption": A.PARAMS["paper_entry_assumption"], "position": None}
        if s["session_class"] != "EVALUATION_RESERVE":
            raise GateError(f"sample session {d} is classed {s['session_class']}, not EVALUATION_RESERVE")
        if s["status"] == "QUALIFIES":
            rec["b2_status"] = "SIMULATED"
            rec["position"] = A.position_record(s["signal"], s["range"], date.fromisoformat(d), by_open)
        else:
            rec["b2_status"] = "NO_SIGNAL"
        records.append(rec)

    tot = A.totals(records)
    per = {}
    for sp, v in tot["per_spread_scenario"].items():
        per[sp] = {**resolved_share(v["counts"]["resolved"], v["signals"]), "counts": v["counts"], "signals": v["signals"]}
    session_status = dict(sorted(Counter(r["historical_status"] for r in records).items()))
    deviations = []
    if session_status.get("PENDING_DATA_AS_OF_CUTOFF"):
        deviations.append("PENDING_DATA_AS_OF_CUTOFF in the sample")
    prim = SCENARIOS["primary"]
    return {"kind": "smc-v1-b2-evaluation", "version": VERSION, "accounting_version": A.VERSION,
            "accounting_params_sha256": A.PARAMS_SHA256,
            "scope": "SIMULATED paper accounting on the pre-registered reserve sample; descriptive, no profitability claim",
            "inputs": {"protocol_sha256": g["protocol_sha256"], "approved_at_utc": g["approval"].get("approved_at_utc"),
                       "final_export_sha256": g["bars_sha256"], "data_cutoff_utc": sample["data_cutoff_utc"],
                       "classifier_output_sha256": _sha(kw["classifier_raw"]), "journal_read": False},
            "sample": {**sample, "dates": dates}, "session_status_counts": session_status,
            "development_cross_check": "PASSED", "deviations": deviations,
            "primary": {**prim, "resolved_total": tot["per_spread_scenario"][prim["spread_pips"]]["resolved_totals"][prim["slippage_pips"]],
                        **per[prim["spread_pips"]]},
            "per_spread_scenario": per, "totals": tot, "records": records}
