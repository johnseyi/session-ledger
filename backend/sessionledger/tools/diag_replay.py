"""READ-ONLY replay of the connector's SLDIAG trace (0.2.1-b2+diag) through the old (v0.2.0) and candidate (v0.2.1)
bar-label rules, on the same captured inputs.

The trace supplies the inputs (check number, connected, forming-bar open, broker time used by the rule) and the
starting state. Labels are RECOMPUTED by compiling connector/mql5/SessionLedgerBarLabel.mqh twice; the label the
connector printed is used only to check the replay, and the journal label is compared at the end.

Verdicts for the target bar B:
  PASS                   old = live, candidate = catch_up/reconnect, journal = catch_up/reconnect (same inputs)
  NOT_DISCRIMINATING     old and candidate give the same label on these inputs (e.g. no connected check saw the old
                         forming bar before B's first tick, or a further disconnect hit B)
  FAIL                   the rules discriminate but the candidate/journal/connector disagree with the criterion
  INSUFFICIENT_EVIDENCE  the trace cannot be trusted to contain the decisive sequence (no start line, lost lines,
                         non-increasing check numbers, or the replay does not reproduce the logged state)

    python -m sessionledger.tools.diag_replay --experts-log FILE --session SID --bar-open-server "2026-11-24 19:45:00"
           [--terminal-log FILE] [--journal]
"""
from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

from ..config import ROOT

HARNESS = ROOT / "backend/tests/connector/bar_label_harness.cpp"
INIT_STATE = "bar0=0,live=0,reason=1,last=0,gap=1,prev=0,sv=0,since=0"
NAMES = {0: "live", 1: "catch_up/startup", 2: "catch_up/reconnect", 3: "catch_up/gap"}
LIVE, RECONNECT = 0, 2
_TIME = re.compile(r"\b(\d{2}:\d{2}:\d{2}\.\d{3})\b")


# ---------------------------------------------------------------------------------------------------- harness build
def _sysroots():
    yield []
    sdks = Path("/Library/Developer/CommandLineTools/SDKs")
    for s in sorted(sdks.glob("MacOSX*.*.sdk"), reverse=True) + sorted(sdks.glob("MacOSX[0-9]*.sdk"), reverse=True):
        yield ["-isysroot", str(s)]


def build_harness(out_dir: Path) -> dict[str, Path]:
    """Compile the harness as 'legacy' (-DBL_LEGACY_V020) and 'fixed'. Raises RuntimeError if no toolchain links."""
    if shutil.which("clang++") is None:
        raise RuntimeError("clang++ not available")
    errors = []
    for root in _sysroots():
        out = {}
        for name, flags in (("legacy", ["-DBL_LEGACY_V020"]), ("fixed", [])):
            exe = out_dir / name
            r = subprocess.run(["clang++", "-std=c++17", "-Wall", "-Werror", *root, *flags, str(HARNESS), "-o", str(exe)],
                               capture_output=True, text=True)
            if r.returncode:
                errors.append(f"{root or 'default'}: {(r.stderr.strip().splitlines() or ['?'])[-1]}")
                break
            out[name] = exe
        if len(out) == 2:
            return out
    raise RuntimeError("cannot build harness: " + " | ".join(errors))


# ---------------------------------------------------------------------------------------------------------- parsing
def read_text(path: Path) -> str:
    raw = path.read_bytes()
    if raw[:2] in (b"\xff\xfe", b"\xfe\xff") or b"\x00" in raw[:200]:
        return raw.decode("utf-16")
    return raw.decode("utf-8", errors="replace")


def parse(text: str) -> list[dict]:
    recs = []
    for line in text.splitlines():
        i = line.find("SLDIAG v1 ")
        if i < 0:
            continue
        m = _TIME.search(line[:i])
        toks = line[i + len("SLDIAG v1 "):].split()
        rec = {"log_time": m.group(1) if m else None, "kind": None}
        for tok in toks:
            if "=" in tok:
                k, v = tok.split("=", 1)
                rec[k] = v
            elif rec["kind"] is None:
                rec["kind"] = tok
        for k in ("ln", "n", "conn", "srv", "cur0", "proceed", "open", "label", "tick_ms", "last_tick_msc"):
            if k in rec:
                rec[k] = int(rec[k])
        recs.append(rec)
    return recs


def _run(exe: Path, lines: list[str], lag: int) -> list[list[str]]:
    r = subprocess.run([str(exe), str(lag)], input="\n".join(lines) + "\n", capture_output=True, text=True, check=True)
    return [ln.split() for ln in r.stdout.splitlines() if ln.strip()]


def _fmt(t: int) -> str:
    return datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%d %H:%M:%S") + " (server)"


# ----------------------------------------------------------------------------------------------------------- replay
def replay(text: str, session: str, bar_open: int, builds: dict[str, Path], journal_label: str | None = None) -> dict:
    allrec = [r for r in parse(text) if r.get("sess") == session]
    rep: dict = {"session": session, "target_bar_open": _fmt(bar_open), "verdict": None, "reasons": []}

    def insufficient(why):
        rep["verdict"] = "INSUFFICIENT_EVIDENCE"
        rep["reasons"].append(why)
        return rep

    starts = [r for r in allrec if r["kind"] == "start"]
    if not starts:
        return insufficient("no 'start' line for this session: the starting state is unknown")
    if len(starts) > 1:
        return insufficient("more than one 'start' line for this session id")
    start = starts[0]
    if start.get("post") != INIT_STATE:
        return insufficient(f"start state {start.get('post')} is not the initial state")
    lag = int(start.get("lag", 60))
    recs = allrec[allrec.index(start):]
    lns = [r["ln"] for r in recs]
    if lns != list(range(1, len(lns) + 1)):
        missing = sorted(set(range(1, max(lns) + 1)) - set(lns))
        return insufficient(f"diagnostic lines lost (ln gaps: {missing[:10]})")

    checks, by_n = [], {}
    for r in recs:
        k = r["kind"]
        if k == "chk":
            if checks and r["n"] <= checks[-1]["n"]:
                return insufficient(f"check numbers not increasing at n={r['n']}")
            c = {**r, "opens": [], "pubs": [], "end": False, "end_post": None}
            checks.append(c)
            by_n[r["n"]] = c
        elif k in ("pub", "end", "fail"):
            c = by_n.get(r["n"])
            if c is None:
                return insufficient(f"'{k}' line for check {r['n']} without its 'chk' line")
            if k == "pub":
                c["opens"].append(r["open"])
                c["pubs"].append(r)
            elif k == "end":
                c["end"], c["end_post"] = True, r["post"]
    rep["checks_logged"] = len(checks)
    rep["check_numbers_spanned"] = [checks[0]["n"], checks[-1]["n"]] if checks else None

    lines = [f"{c['n']} {c['conn']} {c['srv']} {c['cur0']} {1 if c['end'] else 0} {len(c['opens'])} "
             + " ".join(str(o) for o in c["opens"]) for c in checks]
    out = {v: _run(builds[v], lines, lag) for v in ("legacy", "fixed")}

    # the candidate replay must reproduce every logged state (proves the trace is complete for the decision)
    for row in out["fixed"]:
        if row[0] == "C":
            c = by_n[int(row[1])]
            if int(row[2]) != c["proceed"] or row[3] != c["post"]:
                return insufficient(f"replay does not reproduce the logged state after check {c['n']}")
        elif row[0] == "E":
            c = by_n[int(row[1])]
            if row[2] != c["end_post"]:
                return insufficient(f"replay does not reproduce the logged end state of check {c['n']}")
    labels = {v: {int(r[2]): int(r[3]) for r in out[v] if r[0] == "P"} for v in out}
    rep["all_labels"] = {v: {_fmt(o): NAMES[l] for o, l in sorted(labels[v].items())} for v in labels}
    pub = next((p for c in checks for p in c["pubs"] if p["open"] == bar_open), None)
    if pub is None:
        return insufficient("the target bar was not published in this trace")
    old, cand, printed = labels["legacy"].get(bar_open), labels["fixed"].get(bar_open), pub["label"]

    # decisive facts
    first_seen = next((c for c in checks if c["conn"] == 1 and c["cur0"] == bar_open), None)
    if first_seen is None:
        return insufficient("no check saw the target bar as the forming bar")
    disc_before = [c for c in checks if c["n"] < first_seen["n"] and c["conn"] == 0]
    facts: dict = {"first_seen_new_bar": {"check": first_seen["n"], "broker_time": _fmt(first_seen["srv"]),
                                          "log_time_local": first_seen["log_time"], "tick_ms": first_seen.get("tick_ms")}}
    if disc_before:
        last_d = disc_before[-1]
        reconn = next(c for c in checks if c["n"] > last_d["n"] and c["conn"] == 1)
        pre = [c for c in checks if reconn["n"] <= c["n"] < first_seen["n"] and c["conn"] == 1 and c["cur0"] != bar_open]
        facts["last_disconnected_check"] = {"check": last_d["n"], "broker_time": _fmt(last_d["srv"]), "log_time_local": last_d["log_time"]}
        facts["first_connected_check_after"] = {"check": reconn["n"], "broker_time": _fmt(reconn["srv"]),
                                                "forming_bar_seen": _fmt(reconn["cur0"]) if reconn["cur0"] > 0 else "none",
                                                "log_time_local": reconn["log_time"]}
        facts["connected_check_saw_old_forming_bar_before_target"] = bool(pre)
        if pre:
            facts["old_forming_bar"] = _fmt(pre[0]["cur0"])
    else:
        facts["last_disconnected_check"] = None
        facts["connected_check_saw_old_forming_bar_before_target"] = False
    pub_check = pub["n"]
    later = [c for c in checks if first_seen["n"] < c["n"] <= pub_check and c["conn"] == 0]
    facts["further_disconnects_seen"] = [{"check": c["n"], "broker_time": _fmt(c["srv"]),
                                          "before_bar_close": c["srv"] < bar_open + 300} for c in later]
    facts["first_tick_lag_s"] = first_seen["srv"] - bar_open
    if first_seen.get("last_tick_msc"):
        facts["first_tick_lag_from_tick_time_s"] = round(first_seen["last_tick_msc"] / 1000 - bar_open, 3)
    rep["facts"] = facts
    rep["labels"] = {"old_replay": NAMES.get(old), "candidate_replay": NAMES.get(cand),
                     "connector_printed": NAMES.get(printed), "journal": journal_label, "event": pub.get("event")}

    if printed != cand:
        rep["verdict"] = "FAIL"
        rep["reasons"].append("the connector's printed label differs from the candidate replay")
    elif old == cand:
        rep["verdict"] = "NOT_DISCRIMINATING"
        rep["reasons"].append("old and candidate rules give the same label on these inputs")
    elif old == LIVE and cand == RECONNECT and journal_label == "catch_up/reconnect":
        rep["verdict"] = "PASS"
    else:
        rep["verdict"] = "FAIL"
        rep["reasons"].append("criterion not met: need old=live, candidate=catch_up/reconnect, journal=catch_up/reconnect")
    return rep


# --------------------------------------------------------------------------------------------- terminal-log events
def terminal_events(text: str, bar_open: int, local_minus_server_s: int = 3600) -> list[dict]:
    """MT5 terminal 'connection lost' / 'authorized' / access-point lines, timed relative to the target bar's close."""
    out = []
    for line in text.splitlines():
        if not any(k in line for k in ("connection to", "authorized on", "better access point", "scanning network")):
            continue
        m = _TIME.search(line)
        if not m:
            continue
        h, mi, s = m.group(1).split(":")
        day = datetime.fromtimestamp(bar_open, timezone.utc).replace(hour=0, minute=0, second=0)
        t_srv = day.timestamp() + int(h) * 3600 + int(mi) * 60 + float(s) - local_minus_server_s
        what = line[line.find("'", line.find("Network")) if "Network" in line else 0:].split(": ", 1)[-1].strip()
        out.append({"local_time": m.group(1), "event": re.sub(r"\d{6,}", "[n]", what),
                    "seconds_relative_to_bar_close": round(t_srv - (bar_open + 300), 3)})
    return out


def _journal_label(event_id: str) -> str | None:
    from .. import db
    from ..config import from_env
    with db.connect(from_env("live").dsn) as conn:
        conn.read_only = True
        r = conn.execute("SELECT envelope->'payload' AS p FROM events WHERE source_key=%s AND event_type='bar'", (event_id,)).fetchone()
    if not r:
        return None
    p = r["p"]
    return "live" if p["delivery"] == "live" else f"catch_up/{p['catch_up_reason']}"


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="diag_replay")
    ap.add_argument("--experts-log", required=True, action="append")
    ap.add_argument("--session", required=True)
    ap.add_argument("--bar-open-server", required=True, help='e.g. "2026-11-24 19:45:00" (broker server clock)')
    ap.add_argument("--terminal-log")
    ap.add_argument("--journal", action="store_true", help="look up the published event's label in the live journal (read-only)")
    a = ap.parse_args(argv)
    bar_open = int(datetime.strptime(a.bar_open_server, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc).timestamp())
    text = "\n".join(read_text(Path(p)) for p in a.experts_log)
    with tempfile.TemporaryDirectory() as d:
        builds = build_harness(Path(d))
        rep = replay(text, a.session, bar_open, builds)
        if a.journal and rep.get("labels", {}).get("event"):
            rep = replay(text, a.session, bar_open, builds, _journal_label(rep["labels"]["event"]))
    if a.terminal_log:
        rep["terminal_log_events"] = terminal_events(read_text(Path(a.terminal_log)), bar_open)
    print(json.dumps(rep, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
