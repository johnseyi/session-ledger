import { useEffect, useMemo, useRef, useState } from "react";

// ---- data contract: GET /api/review/sessions, GET /api/review/session/<date> (backend/sessionledger/review.py) ----
interface Cv { open_london: string; open_utc: string; knowable_london: string; knowable_utc: string; o: string; h: string; l: string; c: string }
interface WinRow { slot: number; open_london: string; knowable_london: string; close: string; inside: boolean }
interface Ev {
  kind: string; title: string; rule: string; side?: string | null; candle: Cv; deciding_candle: Cv | null;
  candle_open_london: string; result_knowable_london: string; result_knowable_utc: string;
  classifier_field_meaning: string; evidence: string[]; window: WinRow[] | null; sweep_candle_open_london?: string;
}
interface Row extends Partial<Cv> {
  open_london: string; missing?: boolean; inside_open?: boolean; above_H_pips?: string; below_L_pips?: string;
  close_inside?: boolean; sweep_pending?: boolean; roles?: string[]; note?: string | null;
  state_code?: string; state_at_close?: string; decisive?: boolean; rule?: string; summary?: string | null;
}
interface Check { name: string; ok: boolean; detail: string }
interface Detail {
  london_date: string; weekday: string; session_class: string; status: string; decision_id: string; action: string;
  range: { H: string; L: string; width_pips: string; candles: number; window: string; H_set_by_open_london: string;
    L_set_by_open_london: string; sweep_level_up: string; sweep_level_down: string } | null;
  signal: { direction: string; known_at_london: string; known_at_utc: string; confirming_candle_open_london: string;
    sweep_candle_open_london: string } | null;
  events: Ev[]; candles: Row[]; explanation: string[]; watch_window: string;
  time_labels: { open: string; knowable: string };
  frozen_historical: { status: string; evidence_source: string; meaning: string };
  live: { live_confirmation: string; live_entry: string; why: string };
  verification: { ok: boolean; checks: Check[]; integrity: { ok: boolean; checks: Check[] } };
  source: { strategy_version: string; params_sha256: string; replay_output: string; replay_output_sha256: string;
    bars_sha256: string; journal_read: boolean };
}
interface ListItem { london_date: string; weekday: string; status: string; direction: string | null; known_at_london: string | null }
interface Listing { sessions: ListItem[]; withheld: { evaluation_reserve: number; weekend_days_not_sessions: number }; classifier: string }

const LETTER: Record<string, string> = { TOUCH: "T", SWEEP: "S", CONFIRMED: "C", SWEEP_EXPIRED: "X", SWEEP_EXPIRED_AT_WINDOW_END: "X",
  SESSION_VOID_DOUBLE_SWEEP: "V", SWEEP_IGNORED_WHILE_PENDING: "i", LATER_SWEEP_NOT_TAKEN_ATTEMPT_USED: "L" };
const AT_RE = /^\d{2}:\d{2}$/;

function readAt(): string | null {
  const q = window.location.hash.split("?")[1] ?? "";
  const at = new URLSearchParams(q).get("at");
  return at && AT_RE.test(at) ? at : null;
}

function verdict(d: Detail): { head: string; when: string } {
  const ev = d.events;
  if (d.status === "QUALIFIES" && d.signal) {
    return { head: `Historical ${d.signal.direction} confirmed`,
      when: `Confirming candle opened ${d.signal.confirming_candle_open_london} · result knowable ${d.signal.known_at_london} London` };
  }
  const exp = [...ev].reverse().find((e) => e.kind === "SWEEP_EXPIRED" || e.kind === "SWEEP_EXPIRED_AT_WINDOW_END");
  if (d.status === "NO_SETUP" && exp) {
    const last = (exp.deciding_candle ?? exp.candle).open_london;
    return { head: "No historical setup", when: `Final confirmation candle opened ${last} · expiry knowable ${exp.result_knowable_london} London` };
  }
  if (d.status === "NO_SETUP") return { head: "No historical setup", when: "No sweep in the watch window (08:00–10:55 London)" };
  if (d.status === "SESSION_VOID_DOUBLE_SWEEP") return { head: "Session void", when: "One candle swept both sides of the range" };
  return { head: d.status.replace(/_/g, " ").toLowerCase(), when: "" };
}

function Chart({ d, at }: { d: Detail; at: string | null }) {
  // Draw at the container's own CSS width so labels stay ~11 px instead of shrinking with the SVG.
  const box = useRef<HTMLDivElement>(null);
  const [W, setW] = useState(720);
  useEffect(() => {
    if (!box.current) return;
    const ro = new ResizeObserver(([e]) => setW(Math.max(300, Math.round(e.contentRect.width))));
    ro.observe(box.current);
    return () => ro.disconnect();
  }, []);
  const rows = d.candles.filter((r) => !r.missing && r.h);
  if (!d.range || rows.length === 0) return null;
  const H = Number(d.range.H), L = Number(d.range.L), up = Number(d.range.sweep_level_up), dn = Number(d.range.sweep_level_down);
  const lo = Math.min(dn, ...rows.map((r) => Number(r.l))) - 0.00008, hi = Math.max(up, ...rows.map((r) => Number(r.h))) + 0.00008;
  const Ht = W < 480 ? 230 : 280, ml = 6, mr = W < 480 ? 96 : 112, mt = 18, mb = 24, cw = (W - ml - mr) / rows.length;
  const y = (p: number) => mt + ((hi - p) / (hi - lo)) * (Ht - mt - mb);
  const x = (i: number) => ml + (i + 0.5) * cw;
  const line = (p: number, label: string, cls: string, dy: number) => (
    <g key={label}>
      <line x1={ml} x2={W - mr} y1={y(p)} y2={y(p)} className={cls} />
      <text x={W - mr + 5} y={y(p) + dy} className="ch-lbl">{label}</text>
    </g>
  );
  const sel = d.candles.find((r) => r.open_london === at);
  return (
    <div ref={box}>
    <svg viewBox={`0 0 ${W} ${Ht}`} width={W} height={Ht} className="chart" role="img"
      aria-label={`Five-minute bid candles 08:00 to 10:55 London on ${d.london_date}, overnight range ${d.range.L} to ${d.range.H}.`
        + (sel && sel.o ? ` Selected candle ${sel.open_london}: open ${sel.o}, high ${sel.h}, low ${sel.l}, close ${sel.c}.` : "")
        + " The tables list every value."}>
      {rows.map((r, i) => (r.open_london === at || r.sweep_pending) ? (
        <rect key={`b${i}`} x={ml + i * cw} y={mt} width={cw} height={Ht - mt - mb} className={r.open_london === at ? "ch-sel" : "ch-pend"} />) : null)}
      {line(H, `H ${d.range.H}`, "ch-range", 12)}
      {line(L, `L ${d.range.L}`, "ch-range", -4)}
      {line(up, W < 480 ? `+1 pip ${d.range.sweep_level_up}` : `H+1 pip ${d.range.sweep_level_up}`, "ch-thr", -4)}
      {line(dn, W < 480 ? `−1 pip ${d.range.sweep_level_down}` : `L−1 pip ${d.range.sweep_level_down}`, "ch-thr", 12)}
      {rows.map((r, i) => {
        const o = Number(r.o), c = Number(r.c), h = Number(r.h), l = Number(r.l);
        const top = y(Math.max(o, c)), bot = y(Math.min(o, c));
        return (
          <g key={r.open_london} className={`cd ${c >= o ? "up" : "dn"} ${r.open_london === at ? "sel" : ""}`}>
            <line x1={x(i)} x2={x(i)} y1={y(h)} y2={y(l)} />
            <rect x={x(i) - cw * 0.3} y={top} width={cw * 0.6} height={Math.max(1.5, bot - top)} />
            {r.roles && r.roles.length > 0 && <text x={x(i)} y={mt - 5} textAnchor="middle" className="ch-role">{LETTER[r.roles[0]] ?? "?"}</text>}
            {i % (W < 480 ? 12 : 6) === 0 && <text x={x(i)} y={Ht - 7} textAnchor="middle" className="ch-lbl">{r.open_london}</text>}
          </g>
        );
      })}
    </svg>
    </div>
  );
}

export default function Review({ date }: { date?: string }) {
  const [list, setList] = useState<Listing | null>(null);
  const [detail, setDetail] = useState<Detail | null>(null);
  const [err, setErr] = useState<string | null>(null);
  const [at, setAt] = useState<string | null>(readAt());
  const announce = useRef<HTMLDivElement>(null);

  useEffect(() => {
    document.title = "Session Ledger — Session Review";
    fetch("/api/review/sessions", { cache: "no-store" })
      .then(async (r) => { const j = await r.json(); if (!r.ok) throw new Error(j.error ?? String(r.status)); return j as Listing; })
      .then(setList).catch((e) => setErr(String(e.message ?? e)));
  }, []);

  const selected = date ?? list?.sessions.find((s) => s.london_date === "2026-11-20")?.london_date ?? list?.sessions[0]?.london_date;

  useEffect(() => {
    if (!selected) return;
    setDetail(null);
    fetch(`/api/review/session/${selected}`, { cache: "no-store" })
      .then(async (r) => { const j = await r.json(); if (!r.ok) throw new Error(j.error ?? String(r.status)); return j as Detail; })
      .then((j) => { setDetail(j); setErr(null); }).catch((e) => setErr(String(e.message ?? e)));
  }, [selected]);

  // A service started before the State-at-close fields existed returns rows without them: fall back to the recorded
  // roles / confirmation windows for the decisive list, and say the column is unavailable rather than guessing.
  const hasState = !!detail?.candles.some((r) => r.state_at_close !== undefined);
  const decisive = useMemo(() => detail?.candles.filter((r) => r.decisive ?? ((r.roles?.length ?? 0) > 0 || !!r.sweep_pending)) ?? [], [detail]);

  // Resolve the selected candle: URL ?at= if it exists in this session, else the first decisive candle, else 08:00.
  useEffect(() => {
    if (!detail) return;
    const want = readAt();
    const valid = (v: string | null) => !!v && detail.candles.some((r) => r.open_london === v && !r.missing);
    const pick = valid(want) ? want! : (decisive[0]?.open_london ?? detail.candles.find((r) => !r.missing)?.open_london ?? null);
    setAt(pick);
    if (pick && pick !== want) history.replaceState(null, "", `#/review/${detail.london_date}?at=${pick}`);
  }, [detail, decisive]);

  const choose = (v: string) => {
    if (!detail) return;
    setAt(v);
    history.replaceState(null, "", `#/review/${detail.london_date}?at=${v}`);
    const r = detail.candles.find((c) => c.open_london === v);
    if (announce.current && r) announce.current.textContent = `${v} candle selected. State at close: ${r.state_at_close}. ${r.summary ?? ""}`;
  };

  const row = detail?.candles.find((r) => r.open_london === at);
  const rowEvents = detail?.events.filter((e) => (e.deciding_candle ?? e.candle).open_london === at) ?? [];
  const v = detail ? verdict(detail) : null;

  return (
    <main className="shell" id="content" tabIndex={-1}>
      <div className="meta">
        <span>MetaQuotes-Demo &nbsp;/&nbsp; EURUSD · M5 bid · MT5 history export</span>
        <span className="tag">DEVELOPMENT DATA · HISTORICAL · ACTION NONE</span>
      </div>
      <div className="title">
        <h1>Session Review</h1>
        <label className="inline">Development session
          <select value={selected ?? ""} onChange={(e) => { window.location.hash = `#/review/${e.target.value}`; }}>
            {list?.sessions.map((s) => (
              <option key={s.london_date} value={s.london_date}>
                {s.weekday} {s.london_date} — {s.status === "QUALIFIES" ? `${s.direction}, knowable ${s.known_at_london}` : s.status.replace(/_/g, " ").toLowerCase()}
              </option>
            ))}
          </select>
        </label>
      </div>
      {err && <div className="alert error" role="alert"><strong>Review unavailable:</strong> {err}</div>}
      {list && <p className="fine">The {list.sessions.length} development sessions are listed. {list.withheld.evaluation_reserve} evaluation-reserve sessions are withheld.</p>}

      {detail && v && (
        <>
          <div className="summary" aria-label="Historical verdict">
            <strong>{v.head}</strong><span>{v.when}</span>
          </div>
          {!hasState && <div className="alert warn" role="note">This service was started before the <b>State at close</b> column existed;
            restart it to see that column. Everything else on this page comes from the same frozen output.</div>}
          <p className="fine">Two times, never mixed: <b>Candle opened</b> is when the five-minute candle started. <b>Result knowable</b> is when
            it completed (open + 5 min); nothing decided from its close was known earlier. London time is the rule clock.</p>

          <div className="grid">
            <section className="module" aria-labelledby="led-h">
              <div className="bar"><h2 id="led-h">Decisive candles</h2><span className="fine">London time · M5</span></div>
              <p className="sub">Select an opening time to inspect the decision and its prices.</p>
              {decisive.length === 0 ? (
                <div className="empty">No touch, sweep or confirmation in the watch window. Any candle can still be inspected from the full table below.</div>
              ) : (
                <table className="ledger">
                  <thead><tr><th scope="col">Opened</th><th scope="col">Knowable</th><th scope="col">State at close</th><th scope="col" className="col-rule">Rule</th></tr></thead>
                  <tbody>
                    {decisive.map((r) => (
                      <tr key={r.open_london} className={r.open_london === at ? "selected" : ""}>
                        <td><button type="button" aria-pressed={r.open_london === at} aria-label={`Inspect ${r.open_london} London candle`}
                          onClick={() => choose(r.open_london)}>{r.open_london}</button></td>
                        <td className="num">{r.knowable_london}</td>
                        <td>{r.state_at_close}</td>
                        <td className="rule col-rule">{r.rule}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              )}

              {row && !row.missing && (
                <div className="detail" aria-labelledby="sel-h">
                  <span className="smallcap">{row.open_london} candle · London</span>
                  <h3 id="sel-h">{rowEvents.length ? rowEvents.map((e) => e.title).join(" · ") : row.state_at_close}</h3>
                  <div className="times">
                    <div><small>Candle opened</small><b>{row.open_london}</b><i>{row.open_utc?.slice(11, 16)}Z</i></div>
                    <div className="known"><small>Result knowable</small><b>{row.knowable_london}</b><i>{row.knowable_utc?.slice(11, 16)}Z</i></div>
                  </div>
                  <p><b>State at close:</b> {row.state_at_close}{row.rule ? <span className="rule"> · rule {row.rule}</span> : null}</p>
                  {row.summary && <p>{row.summary}</p>}
                  {rowEvents.map((e) => (
                    <div key={e.kind}>
                      {rowEvents.length > 1 && <p className="smallcap">{e.title}</p>}
                      <ul>{e.evidence.map((t, j) => <li key={j}>{t}</li>)}</ul>
                      {e.deciding_candle && <p className="fine">The classifier names this event by the sweep candle (opened {e.candle_open_london}); the window ended with this candle.</p>}
                      {e.window && (
                        <table className="ledger">
                          <caption className="fine">Confirmation window (sweep candle = 1)</caption>
                          <thead><tr><th scope="col">#</th><th scope="col">Opened</th><th scope="col">Knowable</th><th scope="col">Close</th><th scope="col">Strictly inside?</th></tr></thead>
                          <tbody>{e.window.map((w) => (
                            <tr key={w.slot}><td>{w.slot}</td><td className="num">{w.open_london}</td><td className="num">{w.knowable_london}</td>
                              <td className="num">{w.close}</td><td>{w.inside ? "yes → confirms" : "no"}</td></tr>))}</tbody>
                        </table>
                      )}
                    </div>
                  ))}
                  {!rowEvents.length && !row.summary && (
                    <ul>
                      <li>Opens inside the range: {row.inside_open ? "yes" : "no"}{row.inside_open ? "" : " (it cannot be a sweep, H4)"}.</li>
                      <li>Beyond H: {Number(row.above_H_pips) > 0 ? `${row.above_H_pips} pip` : "no"} · beyond L: {Number(row.below_L_pips) > 0 ? `${row.below_L_pips} pip` : "no"}.</li>
                      <li>Close strictly inside: {row.close_inside ? "yes" : "no"}.</li>
                    </ul>
                  )}
                  <div className="ohlc" aria-label="Selected candle bid prices">
                    {(["o", "h", "l", "c"] as const).map((k) => (
                      <div key={k}><small>{{ o: "Open", h: "High", l: "Low", c: "Close" }[k]}</small><b>{row[k]}</b></div>))}
                  </div>
                </div>
              )}
            </section>

            <section className="module" aria-labelledby="price-h">
              <div className="bar"><h2 id="price-h">Price record</h2><span className="fine">MT5 history · bid</span></div>
              <p className="sub">Watch window 08:00–10:55 London; selected candle highlighted.</p>
              <div className="chartbox"><Chart d={detail} at={at} /></div>
              <p className="fine">Solid lines: overnight H and L. Dashed: the 1.0-pip sweep levels. Letters: T touch · S sweep · C confirmation · X expiry · L later sweep not taken.</p>

              <div className="livebox">
                <strong>Live confirmation: not available</strong>
                <p className="sub">{detail.live.why}</p>
                <p><span className="badge bad">{detail.live.live_confirmation}</span> <span className="badge bad">{detail.live.live_entry}</span></p>
                <p className="fine">The historical verdict above comes from the retrospective MT5 export ({detail.frozen_historical.evidence_source}) and is unchanged by this.</p>
              </div>

              <details className="more">
                <summary>Historical evidence</summary>
                {detail.range && (
                  <dl className="facts">
                    <div><dt>Overnight low / high</dt><dd className="mono">{detail.range.L} / {detail.range.H} · {detail.range.width_pips} pips</dd></div>
                    <div><dt>Set by candles opening</dt><dd className="mono">L {detail.range.L_set_by_open_london} · H {detail.range.H_set_by_open_london}</dd></div>
                    <div><dt>Range window</dt><dd>{detail.range.window}</dd></div>
                    <div><dt>Sweep levels</dt><dd className="mono">≥ {detail.range.sweep_level_up} · ≤ {detail.range.sweep_level_down}</dd></div>
                    <div><dt>Historical verdict</dt><dd>{detail.status.replace(/_/g, " ")} · action <b>{detail.action}</b></dd></div>
                    <div><dt>Decision ID</dt><dd className="mono">{detail.decision_id}</dd></div>
                    <div><dt>Data class</dt><dd>{detail.session_class}</dd></div>
                    <div><dt>Classifier</dt><dd className="mono">{detail.source.strategy_version} · params {detail.source.params_sha256.slice(0, 12)}</dd></div>
                  </dl>
                )}
              </details>
              <details className="more">
                <summary>Verification · {detail.verification.ok && detail.verification.integrity.ok ? "all checks passed" : "CHECK FAILED"}</summary>
                <ul className="checks">{[...detail.verification.integrity.checks, ...detail.verification.checks].map((c, i) => (
                  <li key={i}><span className={c.ok ? "ok-text" : "bad-text"}>{c.ok ? "✓" : "✗"}</span> {c.name} <span className="muted">{c.detail}</span></li>))}</ul>
                <p className="fine mono">replay output {detail.source.replay_output} ({detail.source.replay_output_sha256.slice(0, 12)}) · bars {detail.source.bars_sha256.slice(0, 12)} · journal read: {String(detail.source.journal_read)}</p>
              </details>
            </section>
          </div>

          <section className="wide-section module" aria-labelledby="all-h">
            <div className="bar"><h2 id="all-h">Every watch-window candle</h2><span className="fine">36 candles · scroll inside the table</span></div>
            <div className="tablewrap" role="region" aria-labelledby="all-h" tabIndex={0}>
              <table className="candles">
                <thead><tr><th scope="col">Opened</th><th scope="col">Knowable</th><th scope="col">State at close</th><th scope="col">Open</th><th scope="col">High</th>
                  <th scope="col">Low</th><th scope="col">Close</th><th scope="col">Opens inside?</th><th scope="col">Beyond H</th><th scope="col">Beyond L</th><th scope="col">Closes inside?</th></tr></thead>
                <tbody>
                  {detail.candles.map((r) => r.missing ? (
                    <tr key={r.open_london}><td className="num">{r.open_london}</td><td colSpan={10}>candle missing</td></tr>
                  ) : (
                    <tr key={r.open_london} className={`${r.decisive ? "decisive" : ""} ${r.open_london === at ? "selected" : ""}`}>
                      <td><button type="button" aria-pressed={r.open_london === at} aria-label={`Inspect ${r.open_london} London candle`} onClick={() => choose(r.open_london)}>{r.open_london}</button></td>
                      <td className="num">{r.knowable_london}</td>
                      <td className="state">{r.state_at_close}</td>
                      <td className="num">{r.o}</td><td className="num">{r.h}</td><td className="num">{r.l}</td><td className="num">{r.c}</td>
                      <td>{r.inside_open ? "yes" : "no"}</td>
                      <td className="num">{Number(r.above_H_pips) > 0 ? `${r.above_H_pips} pip` : ""}</td>
                      <td className="num">{Number(r.below_L_pips) > 0 ? `${r.below_L_pips} pip` : ""}</td>
                      <td>{r.close_inside ? "yes" : "no"}</td>
                    </tr>))}
                </tbody>
              </table>
            </div>
          </section>

          <section className="wide-section module" aria-labelledby="pl-h">
            <h2 id="pl-h">In plain language</h2>
            <ol className="plainlang">{detail.explanation.map((t, i) => <li key={i}>{t}</li>)}</ol>
          </section>
        </>
      )}
      {!detail && !err && <p role="status">Loading…</p>}
      <div className="sr-only" role="status" ref={announce} />
      <footer className="foot"><span>Session Ledger · read-only review of frozen historical classifications</span><span>No entry, exit, fill or profit is computed or implied.</span></footer>
    </main>
  );
}
