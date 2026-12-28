"""SLDIAG trace + replay (0.2.1-b2+diag). SYNTHETIC check streams; the harness compiles the EA's own label and
diagnostic .mqh files, applies the EA's logging rule, and prints SLDIAG lines in the EA's format."""
import subprocess

import pytest

from sessionledger.tools import diag_replay as R
from test_connector_bar_label import S, HM, bars_before, builds, harness_lines, run   # noqa: F401  (fixture reuse)

A, B, C = S("19:40:00"), S("19:45:00"), S("19:50:00")


def stream(start, stop, disconnected=(), first_ticks=()):
    """Every 250 ms check from start to stop (server seconds; 4 checks per second, like the EA's timer).
    disconnected: [(from, to)) intervals where TERMINAL_CONNECTED is false.
    first_ticks: {bar_open: server second of the first tick the terminal delivers for that bar}."""
    ticks = dict(first_ticks)
    out = []
    for sec in range(start, stop):
        for _ in range(4):
            conn = not any(a <= sec < b for a, b in disconnected)
            seen = [o for o, t in ticks.items() if t <= sec]
            cur0 = max(seen) if conn and seen else 0
            out.append((conn, sec, cur0, bars_before(cur0) if cur0 else []))
    return out


def late_reconnect():
    """Run #3 design: Wi-Fi off in A, MT5 flags it at 19:41:33; reconnect at 19:48:20 (late in B); B's first fresh tick
    at 19:48:22 so connected checks still see A as forming; C opens normally."""
    return stream(S("19:30:05"), S("19:55:05"), disconnected=[(S("19:41:33"), S("19:48:20"))],
                  first_ticks={S("19:30:00"): S("19:30:05"), S("19:35:00"): S("19:35:00"), A: A, B: S("19:48:22"),
                               C: C, S("19:55:00"): S("19:55:00")})


def emit(builds, checks):
    return run(builds["fixed"], checks, mode="emit")


def test_logged_checks_replay_to_the_same_labels_and_state_as_every_check(builds):
    full = late_reconnect()
    text = emit(builds, full)
    assert sum(" chk " in ln for ln in text.splitlines()) < len(full) / 50      # only changes + proceeding checks
    rep = R.replay(text, "harness", B, builds, "catch_up/reconnect")
    assert rep["verdict"] == "PASS", rep            # includes: candidate replay reproduced every logged state
    for v in ("legacy", "fixed"):
        everything = run(builds[v], full)            # every 250 ms check, nothing skipped
        from_trace = {k[11:16]: lab for k, lab in rep["all_labels"][v].items()}
        assert {h: R.NAMES[l] for h, l in everything.items()} == from_trace
    assert R.NAMES[run(builds["legacy"], full)[HM(B)]] == "live"
    assert R.NAMES[run(builds["fixed"], full)[HM(B)]] == "catch_up/reconnect"


def test_decisive_sequence_is_preserved_in_the_trace(builds):
    rep = R.replay(emit(builds, late_reconnect()), "harness", B, builds, "catch_up/reconnect")
    f = rep["facts"]
    assert f["connected_check_saw_old_forming_bar_before_target"] is True
    assert f["first_connected_check_after"]["forming_bar_seen"].startswith("2026-11-24 19:40:00")
    assert f["first_connected_check_after"]["check"] < f["first_seen_new_bar"]["check"]
    assert f["first_seen_new_bar"]["broker_time"].startswith("2026-11-24 19:48:22")
    assert f["further_disconnects_seen"] == [] and f["first_tick_lag_s"] == 202
    assert rep["labels"] == {"old_replay": "live", "candidate_replay": "catch_up/reconnect",
                             "connector_printed": "catch_up/reconnect", "journal": "catch_up/reconnect",
                             "event": rep["labels"]["event"]}
    assert rep["verdict"] == "PASS"


def test_no_connected_check_before_the_new_bar_is_not_discriminating(builds):
    full = stream(S("19:30:05"), S("19:55:05"), disconnected=[(S("19:41:33"), S("19:48:20"))],
                  first_ticks={S("19:30:00"): S("19:30:05"), S("19:35:00"): S("19:35:00"), A: A,
                               B: S("19:48:20"), C: C, S("19:55:00"): S("19:55:00")})   # tick already there at reconnect
    rep = R.replay(emit(builds, full), "harness", B, builds, "catch_up/reconnect")
    assert rep["verdict"] == "NOT_DISCRIMINATING"
    assert rep["facts"]["connected_check_saw_old_forming_bar_before_target"] is False


def test_further_disconnect_inside_the_target_bar_is_reported_and_not_discriminating(builds):
    # test #2 shape: reconnect 19:45:34, first tick 19:45:36, access-point switch 19:47:46-19:47:48 inside B
    full = stream(S("19:30:05"), S("19:55:05"), disconnected=[(S("19:41:33"), S("19:45:34")), (S("19:47:46"), S("19:47:48"))],
                  first_ticks={S("19:30:00"): S("19:30:05"), S("19:35:00"): S("19:35:00"), A: A,
                               B: S("19:45:36"), C: C, S("19:55:00"): S("19:55:00")})
    rep = R.replay(emit(builds, full), "harness", B, builds, "catch_up/reconnect")
    assert rep["verdict"] == "NOT_DISCRIMINATING"
    d = rep["facts"]["further_disconnects_seen"]
    assert d and d[0]["broker_time"].startswith("2026-11-24 19:47:46") and d[0]["before_bar_close"] is True


def test_journal_disagreeing_with_the_candidate_fails(builds):
    rep = R.replay(emit(builds, late_reconnect()), "harness", B, builds, "live")
    assert rep["verdict"] == "FAIL"


@pytest.mark.parametrize("damage", ["lose_line", "no_start", "tamper_state", "reorder"])
def test_untrustworthy_trace_is_insufficient_evidence(builds, damage):
    lines = emit(builds, late_reconnect()).splitlines()
    chk_idx = [i for i, ln in enumerate(lines) if " chk " in ln]
    if damage == "lose_line":
        del lines[chk_idx[len(chk_idx) // 2]]
    elif damage == "no_start":
        lines = [ln for ln in lines if " start " not in ln]
    elif damage == "tamper_state":
        i = chk_idx[len(chk_idx) // 2]
        lines[i] = lines[i].replace("prev=1", "prev=0") if "prev=1" in lines[i] else lines[i].replace("prev=0", "prev=1")
    elif damage == "reorder":
        a, b = chk_idx[3], chk_idx[4]
        la, lb = lines[a], lines[b]
        lines[a] = la.split(" chk ")[0] + " chk " + lb.split(" chk ")[1]
        lines[b] = lb.split(" chk ")[0] + " chk " + la.split(" chk ")[1]
    rep = R.replay("\n".join(lines), "harness", B, builds, "catch_up/reconnect")
    assert rep["verdict"] == "INSUFFICIENT_EVIDENCE", rep


def test_parses_experts_log_format_utf16(builds, tmp_path):
    text = emit(builds, late_reconnect())
    ea = "\r\n".join(f"KF\t0\t19:45:35.{i % 1000:03d}\tSessionLedgerConnector (EURUSD,H1)\t{ln}" for i, ln in enumerate(text.splitlines()))
    f = tmp_path / "20261124.log"
    f.write_bytes(ea.encode("utf-16"))
    rep = R.replay(R.read_text(f), "harness", B, builds, "catch_up/reconnect")
    assert rep["verdict"] == "PASS" and rep["facts"]["first_seen_new_bar"]["log_time_local"] is not None


def test_terminal_access_point_switch_is_timed_against_the_bar_close():
    log = ("NK\t1\t20:47:46.424\tNetwork\t'123456': connection to MetaQuotes-Demo lost\n"
           "KO\t0\t20:47:47.450\tNetwork\t'123456': authorized on MetaQuotes-Demo through Access Point AF 1\n")
    ev = R.terminal_events(log, B, local_minus_server_s=3600)          # Kampala = broker + 1 h
    assert [round(e["seconds_relative_to_bar_close"], 3) for e in ev] == [-133.576, -132.55]
