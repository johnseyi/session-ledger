"""End-to-end check of the awkward cases, against a REAL service process. SYNTHETIC data only.
Run:  backend/.venv/bin/python scripts/e2e_awkward.py   (writes evidence/e2e-trace.txt + screenshots)
"""
import json, os, shutil, subprocess, sys, tempfile, time, urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))
import psycopg
from sessionledger.tools.fixture_publisher import Publisher

PORT, DB = 8790, "session_ledger_e2e"
PG = f"host={ROOT}/.data/pgsock port=55433 user=sessionledger"
CHROME = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
mb = Path(tempfile.mkdtemp(prefix="sl-e2e-"))
trace, results = [], []


def log(m):
    print(m, flush=True); trace.append(m)


def state():
    return json.load(urllib.request.urlopen(f"http://127.0.0.1:{PORT}/api/state", timeout=5))


def check(name, ok, detail=""):
    results.append(ok); log(f"{'PASS' if ok else 'FAIL'}  {name}  {detail}")


def wait(pred, timeout=10, step=0.2):
    t = time.time()
    while time.time() - t < timeout:
        try:
            if pred(state()): return True
        except Exception: pass
        time.sleep(step)
    return False


def shot(name, w=1100, h=1000):
    subprocess.run([CHROME, "--headless=new", "--disable-gpu", "--hide-scrollbars", f"--window-size={w},{h}",
                    "--virtual-time-budget=3000", f"--screenshot={ROOT}/evidence/{name}.png",
                    f"http://127.0.0.1:{PORT}/"], capture_output=True)


def start():
    env = dict(os.environ, SL_DBNAME=DB, SL_MAILBOX=str(mb))
    return subprocess.Popen([str(ROOT / "backend/.venv/bin/python"), "-m", "sessionledger", "--mode", "fixture",
                             "--port", str(PORT)], cwd=ROOT / "backend", env=env,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


with psycopg.connect(PG + " dbname=postgres", autocommit=True) as c:
    c.execute(f"DROP DATABASE IF EXISTS {DB} WITH (FORCE)"); c.execute(f"CREATE DATABASE {DB}")
svc = start()
try:
    assert wait(lambda s: True, 10), "service did not start"
    log(f"E2E (SYNTHETIC fixture data) mailbox={mb} db={DB} port={PORT}")
    p = Publisher(mb, "A", session="e2eA")
    def burst(n=6, hb=True):
        p.write(p.symbol_snapshot()) if p.seq == 0 else None
        for _ in range(n):
            p.write(p.quote()); time.sleep(0.2)
        if hb: p.write(p.heartbeat())

    # 1. fresh
    burst(); wait(lambda s: s["health"]["status"] == "fresh")
    s1 = state(); check("1 fresh quote shown", s1["health"]["status"] == "fresh", f"bid={s1['quote']['bid']}")
    shot("fixture-wide-fresh")

    # 2. browser closed (no client connected at all) while ingestion continues
    n_before = state()["counts"]["by_type"]["quote"]
    burst(10)                      # nobody is looking: no browser process exists
    newest = p.seq - 1             # last quote written (heartbeat is p.seq)
    wait(lambda s: s["counts"]["by_type"]["heartbeat"] >= 2 and s["ingest"]["pending_files"] == 0)
    s2 = state(); n_after = s2["counts"]["by_type"]["quote"]
    check("2 ingestion continues with no browser open", n_after == n_before + 10, f"quotes {n_before}->{n_after}")
    # reopen = brand-new page load -> brand-new request: the newest quote written meanwhile is what it gets
    check("2b reopened page sees newest quote", s2["quote"]["event_id"] == f"e2eA:{newest}", s2["quote"]["event_id"])
    shot("fixture-reopened-after-gap")

    # 3. duplicate delivery
    p.write(p.quote()); wait(lambda s: s["counts"]["by_type"]["quote"] == n_after + 1)
    dup = json.loads(next(iter((mb / "outbox").glob("*"))).read_text()) if list((mb / "outbox").glob("*")) else None
    last = p.quote(); p.write(last); wait(lambda s: s["quote"]["event_id"] == last["event_id"])
    before = state()["counts"]
    for i in range(3): p.write(last, filename=f"redeliver-{i}.json")
    wait(lambda s: s["counts"]["duplicates_dropped"] >= before["duplicates_dropped"] + 3)
    after = state()["counts"]
    check("3 same event x3 redelivered -> still one record", after["events"] == before["events"]
          and after["duplicates_dropped"] == before["duplicates_dropped"] + 3, f"events {before['events']}->{after['events']}, dups {after['duplicates_dropped']}")
    check("3b account identity unchanged by duplicates", state()["binding"]["id"] == 1)

    # 4. terminal loses broker connection
    p.write(p.heartbeat(connected=False))
    wait(lambda s: s["health"]["status"] == "terminal_disconnected")
    s4 = state(); check("4 terminal disconnect marks quote stale immediately",
                        s4["quote"]["stale"] and s4["health"]["status"] == "terminal_disconnected",
                        f"quote age {s4['quote']['age_effective_s']}s")
    shot("fixture-terminal-disconnected")

    # 5. MT5 quits: heartbeats stop
    p.write(p.heartbeat(connected=True)); time.sleep(0.5)
    t0 = time.time()
    ok = wait(lambda s: s["health"]["status"] == "connector_silent", timeout=25)
    s5 = state(); check("5 silent connector -> stale, last quote kept with its timestamps", ok and s5["quote"]["stale"]
                        and s5["quote"]["bid"] and s5["quote"]["service_received_at_utc"], f"after {time.time()-t0:.0f}s: {s5['health']['label']}")
    shot("fixture-connector-silent")
    last_quote = s5["quote"]

    # 6. service restart: state reconstructed from the journal
    svc.terminate(); svc.wait(); svc = start(); wait(lambda s: True, 10)
    s6 = state()
    check("6 restart recovers latest observation from journal", s6["quote"]["event_id"] == last_quote["event_id"]
          and s6["quote"]["bid"] == last_quote["bid"] and s6["binding"]["id"] == 1, s6["quote"]["event_id"])

    # 7. MT5 comes back (new EA session after restart), outbox backlog written while service was down is drained
    svc.terminate(); svc.wait()
    p2 = Publisher(mb, "A", session="e2eA2")           # EA restarted => new session id
    for _ in range(3): p2.write(p2.quote())
    p2.write(p2.heartbeat())
    svc = start(); ok = wait(lambda s: s["health"]["status"] == "fresh", timeout=10)
    s7 = state(); check("7 backlog written while service down is ingested on restart; account identity preserved",
                        ok and s7["binding"]["id"] == 1 and s7["coverage"]["latest_session"] == "e2eA2",
                        f"events={s7['counts']['events']}")

    # 8. account change
    pb = Publisher(mb, "B", session="e2eB")
    pb.write(pb.symbol_snapshot()); pb.write(pb.heartbeat())
    wait(lambda s: s["binding"] and s["binding"]["id"] == 2)
    s8 = state()
    check("8 account change invalidates old binding + visible warning",
          s8["binding"]["login_mask"] == "***002" and s8["previous_bindings"][0]["status"] == "invalidated"
          and any(a["code"] == "ACCOUNT_CHANGED" for a in s8["alerts"]) and s8["quote"] is None,
          f"old={s8['previous_bindings'][0]['login_mask']} new={s8['binding']['login_mask']}")
    shot("fixture-account-changed")
    shot("fixture-narrow-account-changed", 390, 1800)

    # 9. non-demo / wrong-source refusals
    pr = Publisher(mb, "REAL", session="e2eR"); pr.write(pr.quote())
    live_style = Publisher(mb, "A", session="e2eX", source="mt5-connector"); live_style.write(live_style.quote())
    wait(lambda s: s["counts"]["rejections"] >= 2)
    s9 = state(); check("9 real-account quote and mt5-sourced envelope are refused in fixture mode",
                        s9["counts"]["rejections"] == 2, f"rejections={s9['counts']['rejections']}")
finally:
    svc.terminate()
    with psycopg.connect(PG + f" dbname={DB}", autocommit=True) as c:   # evidence of raw login absence
        raw = c.execute("SELECT count(*) n FROM events WHERE envelope::text ~ '9000000[0-9]'").fetchone()[0]
    log(f"raw-login digits found in journal rows: {raw}"); results.append(raw == 0)
    (ROOT / "evidence/e2e-trace.txt").write_text("\n".join(trace) + "\n")
    shutil.rmtree(mb, ignore_errors=True)
print("ALL PASS" if all(results) else "FAILURES"); sys.exit(0 if all(results) else 1)
