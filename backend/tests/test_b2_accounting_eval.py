"""Evaluation gate (protocol P7) on DEVELOPMENT data and SYNTHETIC bars only. No reserve data is read here:
the reserve-dated rows below are made-up prices written to a temp file, labelled synthetic."""
import hashlib
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from sessionledger.replay import __main__ as cli
from sessionledger.replay import accounting as A
from sessionledger.replay import accounting_eval as E
from sessionledger.replay import signals
from sessionledger.replay.bars import ServerClock

ROOT = Path(__file__).resolve().parents[2]
FROZEN = ROOT / "replay/outputs/smc-v1-historical-r3a-run1.json"
BARS = ROOT / "replay/inputs/eurusd-m5-bars.csv"
REVC = ROOT / "replay/outputs/smc-v1-b2-accounting-revC-run1.json"
UTC = timezone.utc
SYN_SAMPLE = {"first": "2026-11-25", "last": "2026-11-25", "excluded": [], "sessions": 1,
              "data_cutoff_utc": "2026-11-25T12:05:00Z"}
AFTER = datetime(2026, 11, 25, 12, 6, tzinfo=UTC)


def synthetic_day(signal: bool, extra_after_cutoff: bool = False) -> bytes:
    """SYNTHETIC 25 Nov 2026 bars (London = UTC; server = UTC+2): range H 1.10050 / L 1.09950; with `signal`, the 08:00
    candle sweeps down and closes inside (long, known 08:05) and the 08:05 candle reaches the 1.10000 target."""
    rows = []
    t = datetime(2026, 11, 25, 0, 0)
    end = datetime(2026, 11, 25, 12, 5 if extra_after_cutoff else 0)
    while t <= end:
        o = h = l = c = "1.10000"
        hm = t.strftime("%H:%M")
        if hm == "02:00": h = "1.10050"
        if hm == "04:00": l = "1.09950"
        if signal and hm == "08:00": h, l, c = "1.10000", "1.09930", "1.09990"
        if signal and hm == "08:05": o, h, l, c = "1.09990", "1.10010", "1.09985", "1.10000"
        srv = t + timedelta(hours=2)
        rows.append(f"{srv:%Y.%m.%d}\t{srv:%H:%M:%S}\t{o}\t{h}\t{l}\t{c}\t100\t0\t2\r\n")
        t += timedelta(minutes=5)
    return BARS.read_bytes() + "".join(rows).encode()


def env(tmp_path, signal=True, evaluation_run=True, extra_after_cutoff=False, **over):
    bars = synthetic_day(signal, extra_after_cutoff)
    clf = signals.run_historical(bars, ServerClock(), evaluation_run)
    clf_raw = (json.dumps(clf, sort_keys=True, indent=1) + "\n").encode()
    protocol = b"SYNTHETIC test protocol\n"
    psha = hashlib.sha256(protocol).hexdigest()
    approval = {"kind": E.APPROVAL_KIND, "protocol_sha256": psha, "approved_at_utc": "2026-11-25T00:00:00Z",
                "sample": SYN_SAMPLE, "scenarios": E.SCENARIOS}
    closing = {"protocol_sha256": psha, "data_cutoff_utc": SYN_SAMPLE["data_cutoff_utc"],
               "final_export_sha256": hashlib.sha256(bars).hexdigest()}
    kw = dict(protocol_raw=protocol, approval_raw=json.dumps(approval).encode(), closing_raw=json.dumps(closing).encode(),
              classifier_raw=clf_raw, bars_raw=bars, frozen_raw=FROZEN.read_bytes(), revc_dev_raw=REVC.read_bytes(),
              now_utc=AFTER, expected_sample=SYN_SAMPLE)
    kw.update(over)
    return kw


# ---- the development command is unchanged ---------------------------------------------------------------------------
def test_development_command_still_byte_identical(tmp_path):
    out = tmp_path / "dev.json"
    rc = cli.main(["b2-accounting", "--frozen-output", str(FROZEN), "--bars", str(BARS), "--out", str(out)])
    assert rc == 0 and out.read_bytes() == REVC.read_bytes()
    assert hashlib.sha256(out.read_bytes()).hexdigest() == E.REVC_DEV_OUTPUT_SHA256


# ---- the gate -------------------------------------------------------------------------------------------------------
def test_synthetic_happy_path(tmp_path):
    doc = E.run_eval(**env(tmp_path))
    assert doc["development_cross_check"] == "PASSED" and doc["deviations"] == []
    [rec] = doc["records"]
    assert rec["london_date"] == "2026-11-25" and rec["b2_status"] == "SIMULATED"
    assert rec["action"] == "NONE" and rec["fill_status"] == "NO_FILL_EVIDENCE"
    assert rec["net_pnl_status"] == "NET_EXCLUDES_COMMISSION_UNKNOWN"
    assert rec["evidence"]["live"] == {"live_confirmation": "INDETERMINATE_EVIDENCE_NOT_RECORDED",
                                       "live_entry": "ENTRY_NOT_EVALUABLE_LIVE"}
    sc = rec["position"]["spread_scenarios"]
    assert [sc[s]["gross_pips"] for s in ("0.0", "0.4", "0.8")] == ["1.0", "0.6", "0.2"]
    assert {s: v["resolved_over_signals"] for s, v in doc["per_spread_scenario"].items()} == {"0.0": "1/1", "0.4": "1/1", "0.8": "1/1"}
    assert doc["primary"]["spread_pips"] == "0.4" and doc["primary"]["resolved_total"] == "0.6"
    assert set(doc["totals"]["per_spread_scenario"]["0.4"]["resolved_totals"]) == {"gross_pips", "0.0", "0.2", "0.5"}


def test_zero_signals_reports_na(tmp_path):
    doc = E.run_eval(**env(tmp_path, signal=False))
    assert {v["resolved_over_signals"] for v in doc["per_spread_scenario"].values()} == {"N/A"}
    assert doc["session_status_counts"] == {"NO_SETUP": 1}


def test_resolved_share_rule():
    assert E.resolved_share(0, 0)["resolved_over_signals"] == "N/A"
    assert E.resolved_share(7, 11) == {"resolved_over_signals": "7/11", "below_representative_share": True}
    assert E.resolved_share(7, 10)["below_representative_share"] is False


@pytest.mark.parametrize("change, message", [
    (dict(approval_raw=None), "E9 has not been approved"),
    (dict(protocol_raw=b"SYNTHETIC test protocol, edited\n"), "not the approved one"),
    (dict(expected_sample=E.SAMPLE), "differ from the gate's protocol values"),
    (dict(now_utc=datetime(2026, 11, 25, 12, 4, tzinfo=UTC)), "has not closed"),
    (dict(closing_raw=None), "no closing record"),
])
def test_gate_refuses(tmp_path, change, message):
    with pytest.raises(E.GateError, match=message):
        E.run_eval(**env(tmp_path, **change))


def test_real_protocol_values_refuse_now(tmp_path):
    """With the real protocol values, the gate refuses before 2027-02-18 12:05Z even with every hash right."""
    kw = env(tmp_path)
    appr = json.loads(kw["approval_raw"]); appr["sample"] = E.SAMPLE
    kw.update(approval_raw=json.dumps(appr).encode(), expected_sample=E.SAMPLE, now_utc=datetime(2026, 11, 25, 13, tzinfo=UTC))
    with pytest.raises(E.GateError, match="has not closed"):
        E.run_eval(**kw)


def test_refuses_export_not_in_closing_record(tmp_path):
    kw = env(tmp_path)
    closing = json.loads(kw["closing_raw"]); closing["final_export_sha256"] = "0" * 64
    with pytest.raises(E.GateError, match="not the closing record's final export"):
        E.run_eval(**{**kw, "closing_raw": json.dumps(closing).encode()})


def test_refuses_closing_record_for_another_protocol(tmp_path):
    kw = env(tmp_path)
    closing = json.loads(kw["closing_raw"]); closing["protocol_sha256"] = "f" * 64
    with pytest.raises(E.GateError, match="different protocol"):
        E.run_eval(**{**kw, "closing_raw": json.dumps(closing).encode()})


def test_refuses_non_evaluation_classifier_output(tmp_path):
    with pytest.raises(E.GateError, match="evaluation-run"):
        E.run_eval(**env(tmp_path, evaluation_run=False))


def test_refuses_candle_at_or_after_cutoff(tmp_path):
    with pytest.raises(E.GateError, match="at or after the data cutoff"):
        E.run_eval(**env(tmp_path, extra_after_cutoff=True))


def test_refuses_when_development_classification_differs(tmp_path):
    kw = env(tmp_path)
    clf = json.loads(kw["classifier_raw"])
    next(s for s in clf["sessions"] if s["london_date"] == "2026-11-16")["status"] = "NO_SETUP"
    with pytest.raises(E.GateError, match="2026-11-16 classifies differently"):
        E.run_eval(**{**kw, "classifier_raw": json.dumps(clf).encode()})


def test_refuses_altered_revc_output(tmp_path):
    with pytest.raises(E.GateError, match="rev C DEVELOPMENT output hash"):
        E.run_eval(**env(tmp_path, revc_dev_raw=REVC.read_bytes() + b" "))


def test_cli_refuses_without_approval_record(tmp_path):
    p = tmp_path / "x"
    rc = cli.main(["b2-accounting-eval", "--protocol", str(ROOT / "docs/smc-v1-evaluation-protocol.md"),
                   "--approval", str(tmp_path / "no-approval.json"), "--closing-record", str(p),
                   "--classifier-output", str(FROZEN), "--bars", str(BARS), "--frozen-output", str(FROZEN),
                   "--revc-dev-output", str(REVC), "--out", str(tmp_path / "out.json")])
    assert rc == 2 and not (tmp_path / "out.json").exists()


def test_real_sample_calendar_is_60_sessions():
    d = E.sample_dates(E.SAMPLE)
    assert len(d) == 60 and d[0] == "2026-11-25" and d[-1] == "2027-02-18"
    assert "2026-12-25" not in d and "2027-01-01" not in d


def test_eval_gate_does_not_change_accounting_module():
    assert hashlib.sha256((ROOT / "backend/sessionledger/replay/accounting.py").read_bytes()).hexdigest().startswith("5006638f")
    assert E.SCENARIOS["spread_pips"] == A.PARAMS["spread_scenarios_pips"]
