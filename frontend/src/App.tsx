import { useEffect, useRef, useState } from "react";
import type { ReactNode } from "react";
import type { Alert, State } from "./types";
import { fmtAge, kampalaTime, utcTime } from "./time";
import Review from "./Review";

const POLL_MS = 1000;

interface Snapshot { state: State; fetchedAtMono: number; fetchedAtUtc: string }

function useLedger() {
  const [snap, setSnap] = useState<Snapshot | null>(null);
  const [unreachableSince, setUnreachableSince] = useState<number | null>(null);
  const [, setTick] = useState(0);
  const inflight = useRef<AbortController | null>(null);

  useEffect(() => {
    let alive = true;
    const poll = async () => {
      inflight.current?.abort();
      const ctl = new AbortController();
      inflight.current = ctl;
      const timeout = setTimeout(() => ctl.abort(), 4000);
      try {
        const r = await fetch("/api/state", { cache: "no-store", signal: ctl.signal });
        if (!r.ok) throw new Error(String(r.status));
        const state = (await r.json()) as State;
        if (alive) {
          setSnap({ state, fetchedAtMono: performance.now(), fetchedAtUtc: state.service.now_utc });
          setUnreachableSince(null);
        }
      } catch {
        if (alive) setUnreachableSince((s) => s ?? Date.now());
      } finally {
        clearTimeout(timeout);
      }
    };
    poll();
    const p = setInterval(poll, POLL_MS);
    const t = setInterval(() => setTick((n) => n + 1), 250); // age counters move between polls
    return () => { alive = false; clearInterval(p); clearInterval(t); inflight.current?.abort(); };
  }, []);

  return { snap, unreachableSince };
}

function Row({ label, children, hint }: { label: string; children: ReactNode; hint?: string }) {
  return (
    <div>
      <dt>{label}{hint && <small>{hint}</small>}</dt>
      <dd>{children}</dd>
    </div>
  );
}

function Stamp({ iso }: { iso: string | null | undefined }) {
  return (
    <span className="stamp">
      <span>{kampalaTime(iso)} <small>Kampala</small></span>
      <small>{utcTime(iso)}</small>
    </span>
  );
}

function AlertList({ alerts }: { alerts: Alert[] }) {
  if (!alerts.length) return null;
  return (
    <ul className="alerts" aria-label="Warnings">
      {alerts.map((a) => (
        <li key={a.code} className={`alert ${a.level}`}>
          <strong>{a.level === "error" ? "Problem" : "Warning"}:</strong> {a.message}
        </li>
      ))}
    </ul>
  );
}

/** What we can say about MT5's broker connection right now. The connector's report is only current while its
 *  heartbeat is within the pilot limit; after that the state is unknown, and the last report is shown as history. */
function connectionView(hb: State["heartbeat"], hbAge: number | null, limit: number): { label: string; value: ReactNode } {
  if (!hb) return { label: "Connection", value: <span className="warn-text">Awaiting first heartbeat</span> };
  const reported = hb.terminal_connected ? "Connected" : "Disconnected";
  if (hbAge !== null && hbAge <= limit) {
    return { label: "MT5 reports", value: (
      <><span className={hb.terminal_connected ? "ok-text" : "bad-text"}>{reported}</span>
        {" · heartbeat "}<span className="mono">{fmtAge(hbAge)}</span> ago</>) };
  }
  return { label: "Connection", value: (
    <>
      <span className="warn-text">Unknown — connector silent</span>
      <span className="muted"> · no heartbeat for <span className="mono">{fmtAge(hbAge)}</span> (limit {limit} s)</span>
      <div className="last-report">Last reported: <b>{reported}</b> at <Stamp iso={hb.received_at_utc} /></div>
    </>) };
}

/** Why the quote is shown as stale, read only from the existing backend verdict and the heartbeat already on the page.
 *  The freshness rule itself is unchanged: `stale` arrives already decided; this only names the cause when the
 *  available fields establish it, and otherwise falls back to the generic label. */
function freshnessCause(stale: boolean, status: string, hb: State["heartbeat"], quoteAgeOver: boolean): string {
  if (!stale) return "Fresh";
  if (status === "connector_silent") return hb ? "Stale — connector silent" : "Awaiting first heartbeat";
  if (status === "quote_stale" || (status === "fresh" && quoteAgeOver)) return "Stale — quote age exceeded";
  return "Stale";
}

const STATUS_TEXT: Record<string, string> = {
  fresh: "Fresh quote", quote_stale: "Stale quote", connector_silent: "MT5 silent", terminal_disconnected: "MT5 disconnected",
  awaiting_quote: "Waiting for a quote", no_data: "No data", quotes_withheld: "Quotes withheld",
  service_unreachable: "Service unreachable",
};

function Today() {
  const { snap, unreachableSince } = useLedger();
  useEffect(() => { document.title = "Session Ledger — Today"; }, []);

  if (!snap) {
    return (
      <main className="shell" id="content" tabIndex={-1}>
        <div className="title"><h1>Today</h1></div>
        <p role="status">{unreachableSince ? "Cannot reach the local service at 127.0.0.1. Is it running?" : "Loading…"}</p>
      </main>
    );
  }

  const { state: s } = snap;
  const sinceFetch = (performance.now() - snap.fetchedAtMono) / 1000;
  const unreachable = unreachableSince !== null;
  const q = s.quote;
  const th = s.service.thresholds;
  const effAge = q ? q.age_effective_s + sinceFetch : null;
  const brokerAge = q ? q.age_since_broker_s + sinceFetch : null;
  const hb = s.heartbeat;
  const hbAge = hb ? hb.age_s + sinceFetch : null;
  // Staleness is monotonic between polls: a quote can only get older, never un-stale itself.
  const stale = !!q && (unreachable || q.stale || (effAge ?? 0) > th.quote_stale_s || (brokerAge ?? 0) > th.quote_stale_s);
  const status = unreachable ? "service_unreachable" : s.health.status;
  const isFixture = s.service.origin === "fixture";
  const b = s.binding;
  const summaryClass = status === "fresh" && !stale ? "" : ["terminal_disconnected", "connector_silent", "service_unreachable"].includes(status) ? "bad" : "warning";
  const headline = stale && status === "fresh" ? "Stale quote" : STATUS_TEXT[status] ?? status;
  const symbol = q?.symbol ?? (s.symbol ? String(s.symbol.symbol) : "EURUSD");
  const conn = connectionView(hb, hbAge, th.heartbeat_timeout_s);
  const quoteAgeOver = (effAge ?? 0) > th.quote_stale_s || (brokerAge ?? 0) > th.quote_stale_s;
  const freshness = freshnessCause(stale, status, hb, quoteAgeOver);

  return (
    <main className={`shell ${unreachable ? "is-unreachable" : ""}`} id="content" tabIndex={-1}>
      <div className="meta">
        <span>{b ? b.server : "No account observed"} &nbsp;/&nbsp; {symbol}</span>
        <span className={`tag ${isFixture ? "fixture" : ""}`}>{isFixture ? "FIXTURE · SYNTHETIC" : "MT5 DEMO TERMINAL · LIVE"}</span>
      </div>
      <div className="title"><h1>Today</h1><span className="fine">Read-only observation · times in Kampala (UTC+3), UTC below</span></div>

      {isFixture && (
        <div className="fixture-banner" role="note">
          <strong>Synthetic data.</strong> Nothing on this page came from your MT5 terminal or broker.
        </div>
      )}
      {unreachable && (
        <div className="alert error" role="alert">
          <strong>Local service unreachable</strong> since {kampalaTime(new Date(unreachableSince!).toISOString())} Kampala.
          Showing the last snapshot taken {kampalaTime(snap.fetchedAtUtc)}; everything below is treated as stale.
        </div>
      )}

      <div className={`summary ${summaryClass}`} role="status" aria-live="polite">
        <strong>{headline}</strong>
        <span>{unreachable ? "The page can't reach the service." : s.health.label}</span>
      </div>
      <AlertList alerts={s.alerts} />

      <div className="grid">
        <section className={`module ${stale ? "old" : ""}`} aria-labelledby="quote-h">
          <div className="bar">
            <h2 id="quote-h">{stale ? "Last-known quote" : "Latest quote"}</h2>
            <span className="fine">{symbol} · {b?.demo ? "DEMO" : b?.trade_mode ?? "—"}</span>
          </div>
          {q ? (
            <>
              <div className="quote" aria-label={`${stale ? "Last-known" : "Latest"} bid ${q.bid}, ask ${q.ask}`}>
                <div><small>Bid</small><b>{q.bid}</b></div>
                <div><small>Ask</small><b>{q.ask}</b></div>
              </div>
              {stale && <p className="asof">These prices are <strong>not current</strong>. They are the quote recorded at its broker time below.</p>}
              <dl className="facts">
                <Row label="Freshness" hint={`limit ${th.quote_stale_s} s (pilot)`}>
                  {stale ? (
                    <>
                      <span className={`fresh-line ${freshness === "Awaiting first heartbeat" ? "warn-text" : "bad-text"}`}>{freshness}</span>
                      <div className="quote-age">Quote age: <span className="mono">{fmtAge(effAge)}</span></div>
                    </>
                  ) : (
                    <><span className="fresh-line ok-text">Fresh</span>{" · "}<span className="mono">{fmtAge(effAge)}</span> old</>
                  )}
                </Row>
                <Row label="Last quote time" hint="broker's tick time"><Stamp iso={q.broker_time_utc} /></Row>
                <Row label="Received by this Mac" hint="journalled"><Stamp iso={q.service_received_at_utc} /></Row>
                <Row label={conn.label} hint={`heartbeat limit ${th.heartbeat_timeout_s} s (pilot)`}>{conn.value}</Row>
                <Row label="Journal event" hint="changes with every new quote"><span className="mono">{q.event_id}</span></Row>
                <Row label="Spread"><span className="mono">{q.spread_points} pts</span>{q.crossed && <span className="bad-text"> · ask below bid: suspect</span>}</Row>
              </dl>
            </>
          ) : <p className="muted">No quote received yet.</p>}
        </section>

        <section className="module" aria-labelledby="conn-h">
          <div className="bar"><h2 id="conn-h">Connection</h2><span className="fine">connector {hb ? `v${hb.connector_version}` : "—"}</span></div>
          <dl className="facts">
            <Row label={conn.label === "MT5 reports" ? "MT5 reports" : "MT5 ↔ broker"}>{conn.value}</Row>
            <Row label="Heartbeat age" hint={`limit ${th.heartbeat_timeout_s} s`}><span className="mono">{fmtAge(hbAge)}</span></Row>
            <Row label="Ping">{hb?.ping_ms != null ? `${hb.ping_ms} ms` : "—"}</Row>
            <Row label="Sequence gaps" hint="latest session"><span className={s.coverage.sequence_gaps ? "bad-text" : ""}>{s.coverage.sequence_gaps}</span></Row>
            <Row label="Heartbeat gaps (24 h)" hint={`> ${th.heartbeat_timeout_s} s`}>
              {s.coverage.heartbeat_gaps_24h.length === 0 ? "none" :
                s.coverage.heartbeat_gaps_24h.map((g) => <div key={g.to_utc} className="mono">{fmtAge(g.seconds)} ending {kampalaTime(g.to_utc)}</div>)}
            </Row>
            <Row label="Last journalled"><Stamp iso={s.ingest?.last_ingest_at_utc} /></Row>
          </dl>

          <details className="more">
            <summary>Account and binding</summary>
            {b ? (
              <dl className="facts">
                <Row label="Account (masked)"><span className="mono">{b.login_mask}</span></Row>
                <Row label="Mode"><span className={`badge ${b.demo ? "ok" : "bad"}`}>{b.demo ? "DEMO" : b.trade_mode}</span></Row>
                <Row label="Broker">{b.broker}</Row>
                <Row label="Server"><span className="mono">{b.server}</span></Row>
                <Row label="Currency">{b.currency}{b.margin_mode ? ` · ${b.margin_mode.toLowerCase()}` : ""}</Row>
                <Row label="Binding" hint="observation only; not an approval">#{b.id} · since <Stamp iso={b.bound_at_utc} /></Row>
                {s.previous_bindings.map((p) => (
                  <Row key={p.id} label={`Invalidated #${p.id}`}><span className="mono">{p.login_mask}</span> @ {p.server} · {kampalaTime(p.invalidated_at_utc)} ({p.invalidated_reason})</Row>
                ))}
              </dl>
            ) : <p className="muted">No account observed yet.</p>}
          </details>

          <details className="more">
            <summary>Source clocks</summary>
            {q ? (
              <dl className="facts">
                <Row label="Broker quote time" hint="converted to UTC"><Stamp iso={q.broker_time_utc} /></Row>
                <Row label="As the broker's server clock" hint={`UTC${q.server_utc_offset_s >= 0 ? "+" : ""}${q.server_utc_offset_s / 3600} h`}>
                  <span className="mono">{q.broker_time_server_clock.replace("T", " ")}</span></Row>
                <Row label="Connector sent" hint="MT5 EA, its UTC clock"><Stamp iso={q.connector_sent_at_utc} /></Row>
                <Row label="Service received" hint="this Mac, journalled"><Stamp iso={q.service_received_at_utc} /></Row>
                <Row label="Receipt lag" hint="received − broker time"><span className="mono">{q.receipt_lag_s.toFixed(3)} s</span></Row>
                <Row label="Age by broker clock"><span className="mono">{fmtAge(brokerAge)}</span></Row>
                <Row label="Age by our receipt"><span className="mono">{fmtAge(q.age_since_receipt_s + sinceFetch)}</span></Row>
              </dl>
            ) : <p className="muted">—</p>}
          </details>

          <details className="more">
            <summary>Journal and ingestion</summary>
            <dl className="facts">
              <Row label="Journal">{s.counts.events} events · {s.counts.by_type.quote ?? 0} quotes · {s.counts.by_type.heartbeat ?? 0} heartbeats · {s.counts.by_type.bar ?? 0} bars</Row>
              <Row label="Duplicates dropped">{s.counts.duplicates_dropped}</Row>
              <Row label="Rejected messages">{s.counts.rejections}</Row>
              <Row label="Ingest backlog">{s.ingest?.pending_files ?? "—"} files{s.ingest && !s.ingest.mailbox_present && <span className="bad-text"> · mailbox folder missing</span>}</Row>
              <Row label="Symbol metadata">{s.symbol ? <span className="mono">{String(s.symbol.symbol)} · {String(s.symbol.digits)} digits · min {String(s.symbol.volume_min)} · step {String(s.symbol.volume_step)}</span> : "—"}</Row>
            </dl>
          </details>
        </section>
      </div>

      <footer className="foot">
        <span>Page updated {kampalaTime(snap.fetchedAtUtc)} Kampala · polling every {POLL_MS / 1000} s</span>
        <span>Service v{s.service.version} · mode {s.service.mode} · closing this page does not stop ingestion</span>
      </footer>
    </main>
  );
}

export default function App() {
  const [hash, setHash] = useState(window.location.hash);
  useEffect(() => {
    const f = () => setHash(window.location.hash);
    window.addEventListener("hashchange", f);
    return () => window.removeEventListener("hashchange", f);
  }, []);
  const review = hash.startsWith("#/review");
  const path = hash.split("?")[0];
  const date = review ? path.split("/")[2] || undefined : undefined;
  return (
    <>
      <a className="skip" href="#content" onClick={(e) => { e.preventDefault(); document.getElementById("content")?.focus(); }}>Skip to content</a>
      <header className="site-header">
        <div className="shell">
          <span className="wordmark"><span className="mark" aria-hidden="true"><i /><i /><i /></span>Session Ledger</span>
          <nav className="site-nav" aria-label="Pages">
            <a href="#/" aria-current={review ? undefined : "page"}>Today</a>
            <a href="#/review" aria-current={review ? "page" : undefined}>Session Review</a>
          </nav>
          <small>Read-only · no orders</small>
        </div>
      </header>
      {review ? <Review date={date} /> : <Today />}
    </>
  );
}
