"""E7 coverage check and the closing-record gate. DEVELOPMENT data and SYNTHETIC data only; no reserve data is read.
Reserve-dated rows are made-up prices in temp files, labelled synthetic."""
import hashlib
import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from conftest import feed
from test_b2_accounting_eval import synthetic_day

from sessionledger.replay import __main__ as cli
from sessionledger.replay import closing as C
from sessionledger.replay import coverage as V
from sessionledger.replay import signals
from sessionledger.replay.bars import ServerClock

ROOT = Path(__file__).resolve().parents[2]
BARS = ROOT / "replay/inputs/eurusd-m5-bars.csv"
FROZEN = ROOT / "replay/outputs/smc-v1-historical-r3a-run1.json"
PROTOCOL = ROOT / "docs/smc-v1-evaluation-protocol.md"
APPROVAL = ROOT / "replay/approvals/evaluation-protocol-approval.json"
UTC = timezone.utc
AFTER_CLOSE = datetime(2027, 2, 20, 9, 0, tzinfo=UTC)
PRICE = re.compile(r"\b1\.\d{4,5}\b")


# ---- E7: coverage ---------------------------------------------------------------------------------------------------
def test_dev_export_coverage_windows():
    doc = V.coverage_from_export(BARS.read_bytes(), list(V.DEVELOPMENT_DATES), V.PURPOSE_DEV)
    assert doc["access"] == "DEVELOPMENT" and doc["counts_as_closing_attempt"] is False
    by = {s["london_date"]: s for s in doc["sessions"]}
    for d in V.DEVELOPMENT_DATES[:-1]:
        assert by[d]["complete"], d
        assert {k: v["present_once"] for k, v in by[d]["windows"].items()} == \
            {"overnight": 84, "watch": 36, "outcome_walk": 47, "noon": 1}
    w24 = by["2026-11-24"]["windows"]                      # the saved export ends with the 11:30 candle
    assert w24["outcome_walk"]["missing"] == ["11:35", "11:40", "11:45", "11:50", "11:55"]
    assert w24["noon"] == {"expected": 1, "present_once": 0, "missing": ["12:00"], "duplicated": []}
    assert w24["overnight"]["present_once"] == 84 and w24["watch"]["present_once"] == 36


def test_export_coverage_never_parses_prices():
    raw = BARS.read_bytes().decode()
    lines = raw.split("\r\n")
    blanked = "\r\n".join([lines[0]] + ["\t".join(ln.split("\t")[:2] + ["XXX"] * 7) if ln else ln for ln in lines[1:]])
    a = V.coverage_from_export(BARS.read_bytes(), list(V.DEVELOPMENT_DATES), V.PURPOSE_DEV)
    b = V.coverage_from_export(blanked.encode(), list(V.DEVELOPMENT_DATES), V.PURPOSE_DEV)
    a.pop("export_sha256"); b.pop("export_sha256")
    assert a == b
    assert not PRICE.search(json.dumps(a))


def test_reserve_coverage_needs_approval_and_sample_calendar():
    bars = synthetic_day(signal=True)
    with pytest.raises(V.AccessError, match="needs the E9 approval"):
        V.coverage_from_export(bars, ["2026-11-25"], V.PURPOSE_WEEKLY)
    with pytest.raises(V.AccessError, match="does not match the approved"):
        V.coverage_from_export(bars, ["2026-11-25"], V.PURPOSE_WEEKLY, approval_raw=APPROVAL.read_bytes(),
                               protocol_raw=PROTOCOL.read_bytes() + b" ")
    with pytest.raises(V.AccessError, match="not in the approved sample"):
        V.coverage_from_export(bars, ["2027-02-19"], V.PURPOSE_WEEKLY, approval_raw=APPROVAL.read_bytes(),
                               protocol_raw=PROTOCOL.read_bytes())
    with pytest.raises(V.AccessError, match="not in the approved sample"):
        V.coverage_from_export(bars, ["2026-12-25"], V.PURPOSE_WEEKLY, approval_raw=APPROVAL.read_bytes(),
                               protocol_raw=PROTOCOL.read_bytes())
    ok = dict(approval_raw=APPROVAL.read_bytes(), protocol_raw=PROTOCOL.read_bytes())
    with pytest.raises(V.AccessError, match="weekly checks use the journal"):
        V.coverage_from_export(bars, ["2026-11-25"], V.PURPOSE_WEEKLY, **ok)
    with pytest.raises(V.AccessError, match="only inside the retrieval window"):
        V.coverage_from_export(bars, ["2026-11-25"], V.PURPOSE_ATTEMPT, attempt=1,
                               now_utc=datetime(2026, 11, 26, tzinfo=UTC), **ok)
    doc = V.coverage_from_export(bars, ["2026-11-25"], V.PURPOSE_ATTEMPT, attempt=1, now_utc=AFTER_CLOSE, **ok)
    assert doc["access"] == "RESERVE_APPROVED" and doc["all_complete"] and doc["counts_as_closing_attempt"]
    assert not PRICE.search(json.dumps(doc))


def test_weekly_reserve_journal_check_with_approval(conn, pub, clock):
    day = datetime(2026, 11, 25, tzinfo=UTC)                          # reserve date; SYNTHETIC journal rows
    clock.t = day + timedelta(hours=12, minutes=10)
    feed(conn, pub.bar(day + timedelta(hours=12), "1.08500", "1.08530", "1.08490", "1.08520"), clock)
    with pytest.raises(V.AccessError, match="needs the E9 approval"):
        V.coverage_from_journal(conn, ["2026-11-25"], "Fixture-Demo", "EURUSD.synthetic")
    doc = V.coverage_from_journal(conn, ["2026-11-25"], "Fixture-Demo", "EURUSD.synthetic",
                                  APPROVAL.read_bytes(), PROTOCOL.read_bytes())
    assert doc["access"] == "RESERVE_APPROVED" and doc["purpose"] == V.PURPOSE_WEEKLY
    assert doc["counts_as_closing_attempt"] is False
    assert doc["sessions"][0]["windows"]["noon"]["present_once"] == 1
    assert not PRICE.search(json.dumps(doc, default=str))


def test_weekly_checks_are_not_closing_attempts():
    with pytest.raises(ValueError, match="attempt number"):
        V.coverage_from_export(BARS.read_bytes(), ["2026-11-16"], V.PURPOSE_ATTEMPT)
    a = V.coverage_from_export(BARS.read_bytes(), ["2026-11-16"], V.PURPOSE_ATTEMPT, attempt=1)
    assert a["counts_as_closing_attempt"] is True
    with pytest.raises(ValueError, match="never a closing-export attempt"):
        V.coverage_from_journal(None, ["2026-11-16"], "s", "x", purpose=V.PURPOSE_ATTEMPT)


def test_journal_coverage_timestamps_labels_and_heartbeat_gaps(conn, pub, clock):
    day = datetime(2026, 11, 23, tzinfo=UTC)                          # DEVELOPMENT date; SYNTHETIC journal rows
    clock.t = day + timedelta(hours=12, minutes=10)
    for hm, delivery, reason in (("00:00", "live", None), ("00:05", "live", None), ("08:00", "catch_up", "reconnect")):
        t = day + timedelta(hours=int(hm[:2]), minutes=int(hm[3:]))
        feed(conn, pub.bar(t, "1.08500", "1.08530", "1.08490", "1.08520", delivery=delivery, catch_up_reason=reason), clock)
    feed(conn, pub.bar(day, "1.08500", "1.08530", "1.08490", "1.08520"), clock)      # redelivery: still one bar
    for hms in ("10:00:00", "10:01:00", "10:01:10"):
        clock.t = day + timedelta(hours=int(hms[:2]), minutes=int(hms[3:5]), seconds=int(hms[6:]))
        feed(conn, pub.heartbeat(), clock)
    doc = V.coverage_from_journal(conn, ["2026-11-23"], "Fixture-Demo", "EURUSD.synthetic", purpose=V.PURPOSE_DEV)
    [s] = doc["sessions"]
    assert s["windows"]["overnight"]["present_once"] == 2 and len(s["windows"]["overnight"]["missing"]) == 82
    assert s["windows"]["watch"]["present_once"] == 1
    assert s["bar_records"] == {"count": 3, "delivery": {"catch_up": 1, "live": 2}, "catch_up_reasons": {"reconnect": 1}}
    assert [(g["seconds"], g["edge"]) for g in s["heartbeat_gaps_over_15s"]] == \
        [(36000.0, "SPAN_START_CLIPPED"), (60.0, None), (7430.0, "SPAN_END_CLIPPED")]
    assert not PRICE.search(json.dumps(doc, default=str))


# ---- closing-record gate --------------------------------------------------------------------------------------------
def make_closing(tmp_path, attempts=None, **over):
    bars = synthetic_day(signal=True)
    d = tmp_path / "closing"
    rows = []
    for i, spec in enumerate(attempts or [dict(at="2027-02-18T13:00:00Z", complete=True, missing=0)], 1):
        ad = d / f"attempt-{i}"
        ad.mkdir(parents=True)
        csv_b = spec.get("bytes", bars)
        meta_b = json.dumps({"complete": spec["complete"], "synthetic": True}).encode()
        (ad / "eurusd-m5.csv").write_bytes(csv_b)
        (ad / "eurusd-m5.meta.json").write_bytes(meta_b)
        rows.append({"attempt": i, "attempted_at_utc": spec["at"],
                     "csv_path": f"attempt-{i}/eurusd-m5.csv", "csv_sha256": hashlib.sha256(csv_b).hexdigest(),
                     "meta_path": f"attempt-{i}/eurusd-m5.meta.json", "meta_sha256": hashlib.sha256(meta_b).hexdigest(),
                     "coverage": {"counts_as_closing_attempt": spec.get("is_attempt", True), "meta_complete": spec["complete"],
                                  "missing": spec["missing"], "duplicated": 0}})
    ok = [r for r in rows if r["coverage"]["meta_complete"] and r["coverage"]["missing"] == 0]
    chosen = (ok[0] if ok else rows[-1])["attempt"]
    rec = {"kind": C.CLOSING_KIND, "protocol_sha256": hashlib.sha256(PROTOCOL.read_bytes()).hexdigest(),
           "data_cutoff_utc": "2027-02-18T12:05:00Z", "retrieval_window": C.RETRIEVAL, "attempts": rows,
           "chosen_attempt": chosen, "final_export_sha256": rows[chosen - 1]["csv_sha256"], "synthetic": True}
    rec.update(over)
    (d / "closing-record.json").write_text(json.dumps(rec))
    return d / "closing-record.json", (d / f"attempt-{chosen}" / "eurusd-m5.csv")


def verify(rec_path, bars_path, now=AFTER_CLOSE, **kw):
    return C.verify_closing(protocol_raw=kw.get("protocol", PROTOCOL.read_bytes()), approval_raw=APPROVAL.read_bytes(),
                            closing_raw=rec_path.read_bytes() if rec_path else None,
                            closing_dir=rec_path.parent if rec_path else None,
                            bars_raw=bars_path.read_bytes(), now_utc=now)


def test_valid_synthetic_closing_record_passes(tmp_path):
    rec, bars = make_closing(tmp_path)
    assert verify(rec, bars)["chosen_attempt"] == 1


@pytest.mark.parametrize("attempts, over, message", [
    (None, dict(protocol_sha256="0" * 64), "different protocol hash"),
    (None, dict(final_export_sha256="0" * 64), "not the chosen attempt's export"),
    (None, dict(data_cutoff_utc="2027-02-19T12:05:00Z"), "data cutoff differs"),
    (None, dict(retrieval_window={**C.RETRIEVAL, "max_attempts": 5}), "retrieval window differs"),
    ([dict(at="2027-02-18T12:20:00Z", complete=True, missing=0)], {}, "outside the retrieval window"),
    ([dict(at="2027-02-26T00:00:00Z", complete=True, missing=0)], {}, "outside the retrieval window"),
    ([dict(at=f"2027-02-19T0{i}:00:00Z", complete=False, missing=1) for i in range(4)], {}, "allows 1–3"),
    ([dict(at="2027-02-19T01:00:00Z", complete=True, missing=0), dict(at="2027-02-19T02:00:00Z", complete=True, missing=0)],
     dict(chosen_attempt=2), "breaks the coverage-only rule"),
    ([dict(at="2027-02-19T01:00:00Z", complete=True, missing=0, is_attempt=False)], {}, "weekly checks are not attempts"),
])
def test_mismatched_closing_record_is_refused(tmp_path, attempts, over, message):
    rec, bars = make_closing(tmp_path, attempts, **over)
    with pytest.raises(C.ClosingError, match=message):
        verify(rec, bars)


def test_residual_gaps_last_attempt_is_chosen(tmp_path):
    atts = [dict(at="2027-02-19T01:00:00Z", complete=False, missing=3), dict(at="2027-02-19T02:00:00Z", complete=True, missing=1)]
    rec, bars = make_closing(tmp_path, atts)
    assert verify(rec, bars)["chosen_attempt"] == 2


def test_altered_attempt_file_is_refused(tmp_path):
    rec, bars = make_closing(tmp_path)
    (rec.parent / "attempt-1" / "eurusd-m5.meta.json").write_text("{}")
    with pytest.raises(C.ClosingError, match="does not match its recorded hash"):
        verify(rec, bars)


def test_missing_closing_record_and_before_close_are_refused(tmp_path):
    with pytest.raises(C.ClosingError, match="no closing record"):
        verify(None, BARS)
    rec, bars = make_closing(tmp_path)
    with pytest.raises(C.ClosingError, match="has not closed"):
        verify(rec, bars, now=datetime(2027, 2, 18, 12, 4, tzinfo=UTC))
    with pytest.raises(C.ClosingError, match="not the approved one"):
        verify(rec, bars, protocol=PROTOCOL.read_bytes() + b" ")


# ---- the classifier CLI does not start without a valid closing record -----------------------------------------------
@pytest.fixture()
def classifier_spy(monkeypatch):
    calls = []
    monkeypatch.setattr(signals, "run_historical", lambda *a, **k: calls.append(a) or pytest.fail("classifier started"))
    monkeypatch.setattr(C, "_now", lambda: AFTER_CLOSE)
    return calls


def _cli(bars, out, rec=None):
    args = ["smc-historical", "--bars", str(bars), "--out", str(out), "--evaluation-run",
            "--protocol", str(PROTOCOL), "--approval", str(APPROVAL)]
    return cli.main(args + (["--closing-record", str(rec)] if rec else []))


def test_cli_missing_closing_record_prevents_classification(tmp_path, classifier_spy, capsys):
    rc = _cli(BARS, tmp_path / "out.json")
    assert rc == 2 and classifier_spy == [] and not (tmp_path / "out.json").exists()
    assert '"classification_started": false' in capsys.readouterr().out


def test_cli_mismatched_closing_record_prevents_classification(tmp_path, classifier_spy):
    rec, bars = make_closing(tmp_path, final_export_sha256="0" * 64)
    assert _cli(bars, tmp_path / "out.json", rec) == 2 and classifier_spy == []
    rec2, _ = make_closing(tmp_path / "b")
    assert _cli(BARS, tmp_path / "out2.json", rec2) == 2 and classifier_spy == []      # export not the chosen one
    assert not (tmp_path / "out.json").exists() and not (tmp_path / "out2.json").exists()


def test_cli_valid_synthetic_closing_record_starts_classification(tmp_path, monkeypatch):
    monkeypatch.setattr(C, "_now", lambda: AFTER_CLOSE)
    rec, bars = make_closing(tmp_path)
    assert _cli(bars, tmp_path / "out.json", rec) == 0
    out = json.loads((tmp_path / "out.json").read_text())
    assert out["evaluation_run"] is True and out["inputs"]["bars_sha256"] == hashlib.sha256(bars.read_bytes()).hexdigest()


def test_cli_refuses_before_close_even_with_valid_record(tmp_path, monkeypatch):
    monkeypatch.setattr(C, "_now", lambda: datetime(2026, 11, 25, 12, tzinfo=UTC))
    monkeypatch.setattr(signals, "run_historical", lambda *a, **k: pytest.fail("classifier started"))
    rec, bars = make_closing(tmp_path)
    assert _cli(bars, tmp_path / "out.json", rec) == 2


def test_development_classifier_command_unchanged(tmp_path):
    out = tmp_path / "dev.json"
    assert cli.main(["smc-historical", "--bars", str(BARS), "--out", str(out)]) == 0
    assert out.read_bytes() == FROZEN.read_bytes()
