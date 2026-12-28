export interface Binding {
  id: number; status: string; login_mask: string; server: string; broker: string; currency: string;
  trade_mode: string; margin_mode: string | null; demo: boolean; bound_at_utc: string;
  last_event_sent_at_utc: string; invalidated_at_utc: string | null; invalidated_reason: string | null;
  superseded_by: number | null;
}
export interface Quote {
  event_id: string; symbol: string; bid: string; ask: string; digits: number; spread_points: string;
  crossed: boolean; stale: boolean;
  broker_time_server_clock: string; server_utc_offset_s: number; broker_time_utc: string;
  connector_sent_at_utc: string; service_received_at_utc: string; receipt_lag_s: number;
  age_since_broker_s: number; age_since_receipt_s: number; age_effective_s: number;
}
export interface Heartbeat {
  sent_at_utc: string; received_at_utc: string; age_s: number; terminal_connected: boolean;
  trade_allowed: boolean; ping_ms: number | null; terminal_build: number | null;
  connector_version: string; publishing_quotes: boolean | null; account_present: boolean;
}
export interface Alert { level: "info" | "warn" | "error"; code: string; message: string }
export interface Ingest {
  last_scan_at_utc: string | null; last_ingest_at_utc: string | null; last_error: string | null;
  inserted_this_run: number; duplicates_this_run: number; rejected_this_run: number;
  pending_files: number; mailbox_present: boolean;
}
export interface State {
  service: {
    mode: "live" | "fixture"; origin: "mt5" | "fixture"; now_utc: string; version?: string;
    thresholds: { quote_stale_s: number; heartbeat_timeout_s: number };
    mailbox: string | null; discovery_notes: string[];
  };
  alerts: Alert[];
  ingest?: Ingest;
  binding: Binding | null;
  previous_bindings: Binding[];
  counts: { events: number; by_type: Record<string, number>; duplicates_dropped: number; rejections: number };
  quote: Quote | null;
  symbol: Record<string, string | number | null> | null;
  heartbeat: Heartbeat | null;
  health: { status: string; label: string; quote_stale: boolean };
  coverage: { latest_session: string | null; sequence_gaps: number;
              heartbeat_gaps_24h: { from_utc: string; to_utc: string; seconds: number }[] };
}
