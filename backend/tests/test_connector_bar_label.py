"""Regression test for the connector's live/catch_up bar label (SYNTHETIC check sequences, real recorded timings).

The EA's decision lives in connector/mql5/SessionLedgerBarLabel.mqh, written to compile as both MQL5 and C++. This
test compiles that exact file with clang++ twice: with -DBL_LEGACY_V020 (the v0.2.0-b2 rule that was deployed) and
without (the v0.2.1 fix), and replays the sequence recorded in the live reconnect test of 24 Nov 2026.
"""
import shutil
import subprocess
from datetime import datetime, timezone
from pathlib import Path

import pytest

HERE = Path(__file__).parent
LIVE, STARTUP, RECONNECT, GAP = 0, 1, 2, 3
NAME = {0: "live", 1: "catch_up/startup", 2: "catch_up/reconnect", 3: "catch_up/gap"}

pytestmark = pytest.mark.skipif(shutil.which("clang++") is None, reason="clang++ not available")


def S(hms: str) -> int:
    """Broker server-clock time on 24 Nov 2026 as seconds (the server clock treated as if UTC, like MQL datetime)."""
    h, m, s = (int(x) for x in hms.split(":"))
    return int(datetime(2026, 11, 24, h, m, s, tzinfo=timezone.utc).timestamp())


def HM(t: int) -> str:
    return datetime.fromtimestamp(t, timezone.utc).strftime("%H:%M")


@pytest.fixture(scope="module")
def builds(tmp_path_factory):
    from sessionledger.tools.diag_replay import build_harness
    try:
        return build_harness(tmp_path_factory.mktemp("bl"))
    except RuntimeError as e:
        pytest.skip(str(e))


def harness_lines(checks):
    """(connected, now, cur0, completed) -> harness input; every check runs to BL_EndCheck (end=1)."""
    return [" ".join(str(x) for x in [i, int(connected), now, cur0, 1, len(completed), *completed])
            for i, (connected, now, cur0, completed) in enumerate(checks, 1)]


def run(exe, checks, lag=60, mode="replay"):
    res = subprocess.run([str(exe), str(lag), mode], input="\n".join(harness_lines(checks)) + "\n",
                         capture_output=True, text=True, check=True)
    if mode == "emit":
        return res.stdout
    return {HM(int(r[2])): int(r[3]) for r in (ln.split() for ln in res.stdout.splitlines()) if r and r[0] == "P"}


def bars_before(cur0, k=12):
    return [cur0 - 300 * i for i in range(k, 0, -1)]


def recorded_reconnect_sequence():
    """Session 6b059ce6-c83 as journalled on 24 Nov 2026 (broker clock). Checks at each bar transition, plus the
    disconnect period (MT5 flagged terminal_connected=false 16:47:04-16:53:34) and the reconnect at 16:53:35, where a
    check ran BEFORE the first fresh tick (bar 0 still 16:45) and the next check saw the 16:50 bar."""
    c = [(True, S("16:19:18"), S("16:15:00"), bars_before(S("16:15:00")))]                    # EA restarted mid-bar
    for hm in ("16:20", "16:25", "16:30", "16:35", "16:40", "16:45"):
        t = S(hm + ":00")
        c.append((True, t, t, bars_before(t)))                                                   # transition seen promptly
    c.append((True, S("16:46:30"), S("16:45:00"), bars_before(S("16:45:00"))))
    for sec in range(S("16:47:04"), S("16:53:35"), 2):
        c.append((False, sec, 0, []))                                                            # MT5 reports disconnected
    c.append((True, S("16:53:35"), S("16:45:00"), bars_before(S("16:45:00"))))                # reconnect check, no new tick yet
    c.append((True, S("16:53:35"), S("16:50:00"), bars_before(S("16:50:00"))))                # first fresh tick: 16:50 bar seen
    c.append((True, S("16:55:00"), S("16:55:00"), bars_before(S("16:55:00"))))
    c.append((True, S("17:00:00"), S("17:00:00"), bars_before(S("17:00:00"))))
    return c


def test_legacy_logic_reproduces_the_recorded_failure(builds):
    got = run(builds["legacy"], recorded_reconnect_sequence())
    # exactly what the journal shows for 6b059ce6-c83:3424 / :3595 / :4141
    assert (NAME[got["16:45"]], NAME[got["16:50"]], NAME[got["16:55"]]) == ("catch_up/reconnect", "live", "live")


def test_fix_labels_the_recorded_sequence_correctly(builds):
    got = run(builds["fixed"], recorded_reconnect_sequence())
    assert (NAME[got["16:45"]], NAME[got["16:50"]], NAME[got["16:55"]]) == \
        ("catch_up/reconnect", "catch_up/reconnect", "live")
    assert NAME[got["16:15"]] == "catch_up/startup"                     # bar forming when the EA started
    assert all(got[h] == LIVE for h in ("16:20", "16:25", "16:30", "16:35", "16:40"))   # unchanged where it was right


def test_fix_and_legacy_agree_when_there_is_no_outage(builds):
    seq = [(True, S("10:02:10"), S("10:00:00"), bars_before(S("10:00:00")))]
    seq += [(True, S(f"10:{m:02d}:00"), S(f"10:{m:02d}:00"), bars_before(S(f"10:{m:02d}:00"))) for m in range(5, 60, 5)]
    assert run(builds["legacy"], seq) == run(builds["fixed"], seq)


def test_disconnect_not_yet_flagged_by_mt5_is_still_not_live(builds):
    # Wi-Fi drops at 16:49:30; MT5 has not flagged it yet when the 16:50 bar opens; no ticks arrive until 16:53:35.
    seq = [(True, S("16:40:30"), S("16:40:00"), bars_before(S("16:40:00"))),
           (True, S("16:45:00"), S("16:45:00"), bars_before(S("16:45:00"))),
           (True, S("16:50:10"), S("16:45:00"), bars_before(S("16:45:00"))),      # connected flag still true, no tick
           (True, S("16:53:35"), S("16:50:00"), bars_before(S("16:50:00"))),      # first 16:50 tick 215 s after open
           (True, S("16:55:00"), S("16:55:00"), bars_before(S("16:55:00"))),
           (True, S("17:00:00"), S("17:00:00"), bars_before(S("17:00:00")))]
    got = run(builds["fixed"], seq)
    assert NAME[got["16:50"]] == "catch_up/gap" and got["16:55"] == LIVE
    assert run(builds["legacy"], seq)["16:50"] == LIVE                           # old rule would have certified it


def test_quiet_market_first_tick_within_the_limit_stays_live(builds):
    seq = [(True, S("09:01:00"), S("09:00:00"), bars_before(S("09:00:00"))),
           (True, S("09:05:00"), S("09:05:00"), bars_before(S("09:05:00"))),
           (True, S("09:10:45"), S("09:10:00"), bars_before(S("09:10:00"))),      # first tick 45 s after open
           (True, S("09:15:00"), S("09:15:00"), bars_before(S("09:15:00")))]
    assert run(builds["fixed"], seq)["09:10"] == LIVE
    assert run(builds["fixed"], seq, lag=30)["09:10"] == GAP                    # the limit is an input


def test_outage_spanning_several_closes_never_yields_live(builds):
    seq = [(True, S("11:00:30"), S("11:00:00"), bars_before(S("11:00:00"))),
           (True, S("11:05:00"), S("11:05:00"), bars_before(S("11:05:00")))]
    seq += [(False, t, 0, []) for t in range(S("11:06:30"), S("11:21:00"), 2)]
    seq += [(True, S("11:21:05"), S("11:05:00"), bars_before(S("11:05:00"))),
            (True, S("11:21:06"), S("11:20:00"), bars_before(S("11:20:00"))),
            (True, S("11:25:00"), S("11:25:00"), bars_before(S("11:25:00"))),
            (True, S("11:30:00"), S("11:30:00"), bars_before(S("11:30:00")))]
    got = run(builds["fixed"], seq)
    assert [NAME[got[h]] for h in ("11:05", "11:10", "11:15", "11:20")] == ["catch_up/reconnect"] * 4
    assert got["11:25"] == LIVE


def test_bar_opening_during_disconnect_stays_reconnect_even_if_first_tick_is_prompt(builds):
    # Pre-deployment check 1 (owner, 24 Nov): disconnect recorded from 16:47:04; the 16:50 bar opens while offline;
    # a CONNECTED check runs at 16:50:30 before any fresh tick (bar 0 still 16:45); the first fresh tick arrives at
    # 16:50:40, i.e. within the 60 s pilot limit of the bar's open. It must still be catch_up/reconnect.
    seq = [(True, S("16:40:30"), S("16:40:00"), bars_before(S("16:40:00"))),
           (True, S("16:45:00"), S("16:45:00"), bars_before(S("16:45:00")))]
    seq += [(False, t, 0, []) for t in range(S("16:47:04"), S("16:50:30"), 2)]
    seq += [(True, S("16:50:30"), S("16:45:00"), bars_before(S("16:45:00"))),     # reconnect check, no new tick yet
            (True, S("16:50:40"), S("16:50:00"), bars_before(S("16:50:00"))),     # first fresh tick: 40 s after open
            (True, S("16:55:00"), S("16:55:00"), bars_before(S("16:55:00"))),
            (True, S("17:00:00"), S("17:00:00"), bars_before(S("17:00:00")))]
    got = run(builds["fixed"], seq, lag=60)
    assert [NAME[got[h]] for h in ("16:45", "16:50", "16:55")] == ["catch_up/reconnect", "catch_up/reconnect", "live"]
    assert run(builds["legacy"], seq)["16:50"] == LIVE                           # the old rule fails this case too
