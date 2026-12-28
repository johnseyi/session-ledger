"""CLI.  python -m sessionledger.replay snapshot|run|compare   (run from backend/)

snapshot  READ-ONLY extract of connector quotes/heartbeats from the live journal into a saved JSON input.
run       replay SAVED inputs only (bars file + journal snapshot) -> deterministic JSON output.
compare   check that two outputs are byte-identical and have the same decision IDs.
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone

from .. import config
from . import accounting, accounting_eval, closing, coverage, engine, export_check, journal_snapshot, signals
from .bars import ServerClock


def _utc(s: str) -> datetime:
    return datetime.fromisoformat(s.replace("Z", "+00:00")).astimezone(timezone.utc)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="sessionledger.replay")
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("snapshot")
    s.add_argument("--start", required=True, type=_utc)
    s.add_argument("--end", required=True, type=_utc)
    s.add_argument("--out", required=True)
    r = sub.add_parser("run")
    r.add_argument("--bars", required=True)
    r.add_argument("--journal", required=True)
    r.add_argument("--as-of", required=True, type=_utc, help="candles closing after this are excluded as still open")
    r.add_argument("--out", required=True)
    k = sub.add_parser("check-export")
    k.add_argument("--bars", required=True)
    k.add_argument("--meta", required=True)
    h = sub.add_parser("smc-historical", help="FROZEN historical SMC v1 signal classification (read-only; action NONE)")
    h.add_argument("--bars", required=True)
    h.add_argument("--out", required=True)
    h.add_argument("--evaluation-run", action="store_true",
                   help="also evaluate EVALUATION_RESERVE sessions (default: withheld). Requires the approved protocol, "
                        "its approval record and a valid closing record; refused before the fixed close.")
    h.add_argument("--protocol")
    h.add_argument("--approval")
    h.add_argument("--closing-record")
    cv = sub.add_parser("coverage", help="E7 timestamp-only coverage check (no prices; reserve dates need E9 approval)")
    cv.add_argument("--source", choices=["export", "journal"], required=True)
    cv.add_argument("--purpose", choices=["weekly", "attempt", "dev"], required=True)
    cv.add_argument("--bars", help="export file (source=export)")
    cv.add_argument("--attempt", type=int, help="closing-export attempt number 1-3 (purpose=attempt)")
    cv.add_argument("--dates", help="comma-separated London dates; default: DEVELOPMENT (dev) or the approved sample "
                                    "sessions already completed (weekly/attempt)")
    cv.add_argument("--protocol", default="../docs/smc-v1-evaluation-protocol.md")
    cv.add_argument("--approval", default="../replay/approvals/evaluation-protocol-approval.json")
    cv.add_argument("--server", default="MetaQuotes-Demo")
    cv.add_argument("--symbol", default="EURUSD")
    cv.add_argument("--out", required=True)
    g = sub.add_parser("smc-regress", help="check the evaluator against the reviewed blind-case answers")
    g.add_argument("--cases-dir", required=True)
    g.add_argument("--expected", required=True)
    g.add_argument("--historical-output", help="saved smc-historical output, to cross-check the dated sessions")
    g.add_argument("--out", required=True)
    b2 = sub.add_parser("b2-accounting", help="SIMULATED paper accounting from the FROZEN classifier output (dev sessions; action NONE)")
    b2.add_argument("--frozen-output", required=True)
    b2.add_argument("--bars", required=True)
    b2.add_argument("--out", required=True)
    ev = sub.add_parser("b2-accounting-eval", help="evaluation gate: rev C accounting on the reserve sample, ONLY after the "
                        "approved protocol's fixed close (refuses otherwise)")
    for name in ("protocol", "approval", "closing-record", "classifier-output", "bars", "frozen-output", "revc-dev-output", "out"):
        ev.add_argument(f"--{name}", required=True)
    sc = sub.add_parser("smc-compare")
    sc.add_argument("a")
    sc.add_argument("b")
    c = sub.add_parser("compare")
    c.add_argument("a")
    c.add_argument("b")
    a = ap.parse_args(argv)

    if a.cmd == "snapshot":
        print(json.dumps(journal_snapshot.export_window(config.from_env("live").dsn, a.start, a.end, a.out)))
    elif a.cmd == "run":
        doc = engine.run_replay(open(a.bars, "rb").read(), open(a.journal, "rb").read(), a.as_of, ServerClock())
        print(json.dumps({"output_sha256": engine.write_output(doc, a.out), "summary": doc["summary"],
                          "offset_crosscheck": doc["offset_crosscheck"]}, indent=2, sort_keys=True))
    elif a.cmd == "smc-historical":
        bars_raw = open(a.bars, "rb").read()
        if a.evaluation_run:
            import os
            from pathlib import Path
            rd = lambda p: open(p, "rb").read() if p and os.path.exists(p) else None  # noqa: E731
            try:
                closing.verify_closing(protocol_raw=rd(a.protocol), approval_raw=rd(a.approval),
                                       closing_raw=rd(a.closing_record),
                                       closing_dir=Path(a.closing_record).parent if a.closing_record else None,
                                       bars_raw=bars_raw, now_utc=closing._now())
            except closing.ClosingError as e:
                print(json.dumps({"refused": str(e), "classification_started": False}, indent=2))
                return 2
        doc = signals.run_historical(bars_raw, ServerClock(), a.evaluation_run)
        print(json.dumps({"output_sha256": signals.write_output(doc, a.out), "summary": doc["summary"],
                          "inputs": doc["inputs"], "params_sha256": doc["params_sha256"]}, indent=2, sort_keys=True))
    elif a.cmd == "b2-accounting":
        doc = accounting.run_b2(open(a.frozen_output, "rb").read(), open(a.bars, "rb").read(), ServerClock())
        print(json.dumps({"output_sha256": accounting.write_output(doc, a.out), "version": doc["version"],
                          "params_sha256": doc["params_sha256"], "inputs": doc["inputs"], "summary": doc["summary"]},
                         indent=2, sort_keys=True))
    elif a.cmd == "b2-accounting-eval":
        import os
        rd = lambda p: open(p, "rb").read() if os.path.exists(p) else None  # noqa: E731
        try:
            doc = accounting_eval.run_eval(
                protocol_raw=rd(a.protocol), approval_raw=rd(a.approval), closing_raw=rd(a.closing_record),
                classifier_raw=rd(a.classifier_output), bars_raw=rd(a.bars), frozen_raw=rd(a.frozen_output),
                revc_dev_raw=rd(a.revc_dev_output), now_utc=datetime.now(timezone.utc))
        except accounting_eval.GateError as e:
            print(json.dumps({"refused": str(e)}, indent=2))
            return 2
        print(json.dumps({"output_sha256": accounting.write_output(doc, a.out), "version": doc["version"],
                          "primary": doc["primary"], "inputs": doc["inputs"]}, indent=2, sort_keys=True))
    elif a.cmd == "coverage":
        import os
        rd = lambda p: open(p, "rb").read() if p and os.path.exists(p) else None  # noqa: E731
        appr_raw, proto_raw = rd(a.approval), rd(a.protocol)
        if a.dates:
            dates = a.dates.split(",")
        elif a.purpose == "dev":
            dates = list(coverage.DEVELOPMENT_DATES)
        else:
            if appr_raw is None:
                print(json.dumps({"refused": "no E9 approval record"})); return 2
            now = closing._now()
            dates = [d for d in accounting_eval.sample_dates(json.loads(appr_raw)["sample"])
                     if coverage._london(datetime.fromisoformat(d).date(), coverage.SPAN_END) <= now]
        purpose = {"weekly": coverage.PURPOSE_WEEKLY, "attempt": coverage.PURPOSE_ATTEMPT, "dev": coverage.PURPOSE_DEV}[a.purpose]
        try:
            if a.source == "export":
                doc = coverage.coverage_from_export(open(a.bars, "rb").read(), dates, purpose, ServerClock(),
                                                    appr_raw, proto_raw, a.attempt)
            else:
                with __import__("sessionledger.db", fromlist=["connect"]).connect(config.from_env("live").dsn) as conn:
                    doc = coverage.coverage_from_journal(conn, dates, a.server, a.symbol, appr_raw, proto_raw, purpose)
        except (coverage.AccessError, ValueError) as e:
            print(json.dumps({"refused": str(e)})); return 2
        data = (json.dumps(doc, sort_keys=True, indent=1) + "\n").encode()
        open(a.out, "wb").write(data)
        print(json.dumps({"out": a.out, "sha256": __import__("hashlib").sha256(data).hexdigest(), "access": doc["access"],
                          "counts_as_closing_attempt": doc["counts_as_closing_attempt"], "summary": doc["summary"]}, indent=2))
    elif a.cmd == "smc-regress":
        exp = json.load(open(a.expected))
        dated = None
        if a.historical_output:
            dated = json.load(open(a.historical_output))
            dated["map"] = exp["_dated_sessions"]
        res = signals.regress_blind(a.cases_dir, {k: v for k, v in exp.items() if not k.startswith("_")}, dated)
        signals.write_output(res, a.out)
        print(json.dumps({k: (v if k != "cases" else {c: {"match": x["match"], "actual": x["actual"],
                                                           "first_difference": x.get("first_difference")}
                                                       for c, x in v.items()}) for k, v in res.items()},
                         indent=2, sort_keys=True))
        return 0 if res["all_match"] else 1
    elif a.cmd == "smc-compare":
        res = signals.compare_outputs(a.a, a.b)
        print(json.dumps(res, indent=2, sort_keys=True))
        return 0 if res["bytes_identical"] and res["decision_ids_identical"] else 1
    elif a.cmd == "check-export":
        res = export_check.check_export(open(a.meta, "rb").read(), open(a.bars, "rb").read())
        print(json.dumps(res, indent=2, sort_keys=True))
        return 0 if res["ok"] else 1
    else:
        res = engine.compare_outputs(a.a, a.b)
        print(json.dumps(res, indent=2, sort_keys=True))
        return 0 if res["bytes_identical"] and res["decision_ids_identical"] else 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
