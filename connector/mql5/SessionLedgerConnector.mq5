//+------------------------------------------------------------------+
//| SessionLedgerConnector.mq5                                       |
//| Session Ledger B2 — READ-ONLY observation connector (+ M5 bars). |
//|                                                                  |
//| v0.2.1-b2+diag: optional SLDIAG trace of the bar-label inputs (InpDiagLog, default OFF).     |
//| v0.2.1-b2: live/catch_up decision moved to SessionLedgerBarLabel.mqh (reconnect-label fix).|
//| v0.2.0-b2 adds BAR_RECORD ('bar' events): one envelope per       |
//| COMPLETED M5 bar (bid OHLC). Rollback: rollback/b1-20261124/.    |
//| A bar is 'live' only if this connector watched it from its open  |
//| to completion while connected; otherwise 'catch_up' + reason.    |
//|                                                                  |
//| Hard rules (architecture p.3, plan p.8):                         |
//|  * Observation only. This file must never reference CTrade,      |
//|    OrderSend, OrderSendAsync, PositionClose or any trade call.   |
//|  * Publishes only while the account is a DEMO account.           |
//|  * Raw account login never leaves the terminal: only a masked    |
//|    login and sha256(server|login) fingerprint are exported.      |
//|  * Envelopes are written to a temp file, then renamed, so the    |
//|    Mac service never reads a half-written message.               |
//+------------------------------------------------------------------+
#property copyright "Session Ledger"
#property version   "0.210"
#property strict

input string InpSymbol            = "";              // exact broker symbol; blank = auto-detect EURUSD*
input int    InpHeartbeatSec      = 2;               // heartbeat period
input int    InpQuoteMinIntervalMs= 500;             // throttle: at most one quote envelope per interval
input int    InpMaxOutboxFiles    = 5000;            // stop publishing quotes if the Mac isn't draining
input string InpMailboxDir        = "SessionLedger"; // under MQL5\Files
input int    InpLiveMaxOpenLagSec = 60;              // a bar is live only if its first tick is seen within this many s of its open
input int    InpBarCatchUpMax     = 12;
input bool   InpDiagLog           = false;           // TEMPORARY: print SLDIAG lines (bar-label inputs) to the Experts log              // on startup/reconnect, (re)send up to this many recent completed M5 bars

#define CONNECTOR_VERSION "0.2.1-b2+diag"
#include "SessionLedgerBarLabel.mqh"
#include "SessionLedgerBarDiag.mqh"

string   g_out_dir, g_ack_path;
string   g_session = "";
ulong    g_seq = 0;
string   g_symbol = "";
string   g_fp = "", g_mask = "", g_server = "", g_broker = "", g_ccy = "", g_trade_mode = "", g_margin_mode = "";
long     g_login = 0;
bool     g_is_demo = false;
double   g_last_bid = 0.0, g_last_ask = 0.0;
ulong    g_last_quote_ms = 0;
bool     g_quote_pending = false;
datetime g_last_hb = 0;
datetime g_last_outbox_check = 0;
bool     g_outbox_full = false;
string   g_last_ack_text = "";
// ---- completed-bar state: see SessionLedgerBarLabel.mqh ----
BarLabelState g_bl;
BarDiagState  g_diag;
datetime g_last_bar_ok_open = 0;   // for the chart comment

//------------------------------------------------------------------
string JsonEscape(const string s)
  {
   string r = s;
   StringReplace(r, "\\", "\\\\");
   StringReplace(r, "\"", "\\\"");
   StringReplace(r, "\n", " ");
   StringReplace(r, "\r", " ");
   StringReplace(r, "\t", " ");
   return r;
  }

string IsoUtc(const datetime t)
  {
   string s = TimeToString(t, TIME_DATE | TIME_SECONDS);   // "2026.11.23 13:45:01"
   StringReplace(s, ".", "-");
   StringReplace(s, " ", "T");
   return s + "Z";
  }

string Sha256Hex32(const string text)
  {
   uchar data[], key[], out[];
   int n = StringToCharArray(text, data, 0, StringLen(text), CP_UTF8);   // no terminating zero
   ArrayResize(data, n);
   if(CryptEncode(CRYPT_HASH_SHA256, data, key, out) <= 0)
      return "";
   string hex = "";
   for(int i = 0; i < 16; i++)                                            // 16 bytes = 32 hex chars
      hex += StringFormat("%02x", out[i]);
   return hex;
  }

string TradeModeName(const long m)
  {
   if(m == ACCOUNT_TRADE_MODE_DEMO)    return "DEMO";
   if(m == ACCOUNT_TRADE_MODE_CONTEST) return "CONTEST";
   if(m == ACCOUNT_TRADE_MODE_REAL)    return "REAL";
   return "UNKNOWN";
  }

string MarginModeName(const long m)
  {
   if(m == ACCOUNT_MARGIN_MODE_RETAIL_NETTING) return "NETTING";
   if(m == ACCOUNT_MARGIN_MODE_RETAIL_HEDGING) return "HEDGING";
   if(m == ACCOUNT_MARGIN_MODE_EXCHANGE)       return "EXCHANGE";
   return "UNKNOWN";
  }

string NewSessionId()
  {
   MathSrand((int)(GetTickCount64() & 0x7FFFFFFF));
   return StringFormat("%I64x-%x", (ulong)TimeGMT(), MathRand());
  }

//------------------------------------------------------------------
// Account identity. Returns false when no account is logged in.
bool ReadAccount()
  {
   long login = AccountInfoInteger(ACCOUNT_LOGIN);
   if(login <= 0)
     {
      g_login = 0; g_fp = ""; g_is_demo = false;
      return false;
     }
   g_login       = login;
   g_server      = AccountInfoString(ACCOUNT_SERVER);
   g_broker      = AccountInfoString(ACCOUNT_COMPANY);
   g_ccy         = AccountInfoString(ACCOUNT_CURRENCY);
   g_trade_mode  = TradeModeName(AccountInfoInteger(ACCOUNT_TRADE_MODE));
   g_margin_mode = MarginModeName(AccountInfoInteger(ACCOUNT_MARGIN_MODE));
   string lg = IntegerToString(login);
   string srv = g_server;
   StringToLower(srv);
   g_fp   = Sha256Hex32(srv + "|" + lg);
   g_mask = "***" + StringSubstr(lg, StringLen(lg) - 3);
   g_is_demo = (g_trade_mode == "DEMO");
   return true;
  }

string AccountJson()
  {
   if(g_login <= 0)
      return "null";
   return StringFormat("{\"fingerprint\":\"%s\",\"login_mask\":\"%s\",\"server\":\"%s\",\"broker\":\"%s\","
                       "\"currency\":\"%s\",\"trade_mode\":\"%s\",\"margin_mode\":\"%s\"}",
                       g_fp, g_mask, JsonEscape(g_server), JsonEscape(g_broker), JsonEscape(g_ccy),
                       g_trade_mode, g_margin_mode);
  }

//------------------------------------------------------------------
bool EnsureFolders()
  {
   FolderCreate(InpMailboxDir);                  // each level separately; ignore "already exists"
   FolderCreate(InpMailboxDir + "\\outbox");
   return true;
  }

// Write envelope: temp file -> rename. Returns true when the final file exists.
bool Publish(const string event_type, const string payload_json, const bool with_account = true)
  {
   g_seq++;
   string eid = g_session + ":" + (string)g_seq;
   string env = StringFormat("{\"schema_version\":1,\"event_id\":\"%s\",\"event_type\":\"%s\","
                             "\"source\":\"mt5-connector\",\"terminal_session\":\"%s\",\"seq\":%I64u,"
                             "\"sent_at_utc\":\"%s\",\"correlation_id\":\"%s\",\"account\":%s,\"payload\":%s}",
                             eid, event_type, g_session, g_seq, IsoUtc(TimeGMT()), g_session,
                             with_account ? AccountJson() : "null", payload_json);
   string name  = StringFormat("%012I64u-%s.json", g_seq, g_session);
   string tmp   = InpMailboxDir + "\\outbox\\" + name + ".tmp";
   string destinationPath = InpMailboxDir + "\\outbox\\" + name;   // 'final' is a reserved word in MQL5
   uchar bytes[];
   int n = StringToCharArray(env, bytes, 0, StringLen(env), CP_UTF8);
   ArrayResize(bytes, n);
   int h = FileOpen(tmp, FILE_WRITE | FILE_BIN);
   if(h == INVALID_HANDLE)
     {
      PrintFormat("SessionLedger: cannot open %s (err %d)", tmp, GetLastError());
      return false;
     }
   FileWriteArray(h, bytes, 0, n);
   FileClose(h);
   // FileMove(src_name, src_common_flag, dst_name, mode_flags): 0 = this terminal's MQL5\Files, FILE_REWRITE = overwrite
   if(!FileMove(tmp, 0, destinationPath, FILE_REWRITE))
     {
      PrintFormat("SessionLedger: rename failed %s -> %s (err %d)", tmp, destinationPath, GetLastError());
      return false;
     }
   return true;
  }

//------------------------------------------------------------------
string ResolveSymbol()
  {
   if(InpSymbol != "")
      return InpSymbol;
   if(SymbolSelect("EURUSD", true))
      return "EURUSD";
   int total = SymbolsTotal(false);
   for(int i = 0; i < total; i++)
     {
      string nm = SymbolName(i, false);
      if(StringFind(nm, "EURUSD") == 0)
         return nm;
     }
   return "";
  }

string DecStr(const double v, const int digits)
  {
   return DoubleToString(v, digits);
  }

void PublishSymbolSnapshot()
  {
   if(g_symbol == "" || !g_is_demo)
      return;
   int d = (int)SymbolInfoInteger(g_symbol, SYMBOL_DIGITS);
   string p = StringFormat("{\"symbol\":\"%s\",\"digits\":%d,\"volume_min\":\"%s\",\"volume_max\":\"%s\","
                           "\"volume_step\":\"%s\",\"contract_size\":\"%s\",\"currency_base\":\"%s\","
                           "\"currency_profit\":\"%s\",\"currency_margin\":\"%s\",\"trade_mode\":\"%s\"}",
                           JsonEscape(g_symbol), d,
                           DoubleToString(SymbolInfoDouble(g_symbol, SYMBOL_VOLUME_MIN), 8),
                           DoubleToString(SymbolInfoDouble(g_symbol, SYMBOL_VOLUME_MAX), 8),
                           DoubleToString(SymbolInfoDouble(g_symbol, SYMBOL_VOLUME_STEP), 8),
                           DoubleToString(SymbolInfoDouble(g_symbol, SYMBOL_TRADE_CONTRACT_SIZE), 2),
                           JsonEscape(SymbolInfoString(g_symbol, SYMBOL_CURRENCY_BASE)),
                           JsonEscape(SymbolInfoString(g_symbol, SYMBOL_CURRENCY_PROFIT)),
                           JsonEscape(SymbolInfoString(g_symbol, SYMBOL_CURRENCY_MARGIN)),
                           IntegerToString(SymbolInfoInteger(g_symbol, SYMBOL_TRADE_MODE)));
   Publish("symbol_snapshot", p);
  }

void PublishQuote()
  {
   g_quote_pending = false;
   if(g_symbol == "" || !g_is_demo || g_outbox_full)
      return;
   MqlTick t;
   if(!SymbolInfoTick(g_symbol, t) || t.bid <= 0.0 || t.ask <= 0.0)
      return;
   int d = (int)SymbolInfoInteger(g_symbol, SYMBOL_DIGITS);
   // Broker tick time is in SERVER time. Export the raw value plus our best estimate of the server's UTC
   // offset (rounded to 15 min); the service derives UTC and keeps the raw value for audit.
   long off = (long)MathRound((double)(TimeTradeServer() - TimeGMT()) / 900.0) * 900;
   string p = StringFormat("{\"symbol\":\"%s\",\"bid\":\"%s\",\"ask\":\"%s\",\"digits\":%d,"
                           "\"broker_time_msc\":%I64d,\"server_utc_offset_s\":%I64d}",
                           JsonEscape(g_symbol), DecStr(t.bid, d), DecStr(t.ask, d), d, t.time_msc, off);
   if(Publish("quote", p))
     {
      g_last_bid = t.bid; g_last_ask = t.ask;
      g_last_quote_ms = GetTickCount64();
     }
  }

void PublishHeartbeat()
  {
   g_last_hb = TimeLocal();
   bool connected = (bool)TerminalInfoInteger(TERMINAL_CONNECTED);
   bool allowed   = (bool)TerminalInfoInteger(TERMINAL_TRADE_ALLOWED);
   double ping_ms = (double)TerminalInfoInteger(TERMINAL_PING_LAST) / 1000.0;
   string p = StringFormat("{\"mode\":\"observe\",\"terminal_connected\":%s,\"trade_allowed\":%s,"
                           "\"ping_ms\":%.1f,\"terminal_build\":%d,\"connector_version\":\"%s\","
                           "\"publishing_quotes\":%s}",
                           connected ? "true" : "false", allowed ? "true" : "false", ping_ms,
                           (int)TerminalInfoInteger(TERMINAL_BUILD), CONNECTOR_VERSION,
                           (g_is_demo && !g_outbox_full) ? "true" : "false");
   Publish("heartbeat", p);
  }

//------------------------------------------------------------------
long ServerOffsetS()
  {
   return (long)MathRound((double)(TimeTradeServer() - TimeGMT()) / 900.0) * 900;
  }

// ---- TEMPORARY diagnostics (0.2.1-b2+diag). Printing only; never changes a decision. ----
string BLStateStr()
  {
   return StringFormat("bar0=%I64d,live=%d,reason=%d,last=%I64d,gap=%d,prev=%d,sv=%d,since=%I64d",
                       g_bl.bar0_open, (int)g_bl.bar0_live, g_bl.bar0_reason, g_bl.last_sent, g_bl.gap_reason,
                       (int)g_bl.prev_connected, (int)g_bl.since_valid, g_bl.connected_since);
  }

void Diag(const string body)
  {
   if(!InpDiagLog)
      return;
   long ln = BLD_NextLine(g_diag);
   PrintFormat("SLDIAG v1 ln=%I64d sess=%s %s", ln, g_session, body);
  }

long LastTickMsc()
  {
   MqlTick t;
   if(g_symbol != "" && SymbolInfoTick(g_symbol, t))
      return (long)t.time_msc;
   return 0;
  }

string ReasonName(const int code)
  {
   if(code == BL_STARTUP)   return "startup";
   if(code == BL_RECONNECT) return "reconnect";
   return "gap";
  }

bool PublishBar(const MqlRates &r, const int label)
  {
   bool live = (label == BL_LIVE);
   string reason = live ? "" : ReasonName(label);
   int d = (int)SymbolInfoInteger(g_symbol, SYMBOL_DIGITS);
   string p = StringFormat("{\"symbol\":\"%s\",\"timeframe\":\"M5\",\"server\":\"%s\",\"bar_open_server_s\":%I64d,"
                           "\"server_utc_offset_s\":%I64d,\"digits\":%d,\"open\":\"%s\",\"high\":\"%s\",\"low\":\"%s\","
                           "\"close\":\"%s\",\"tick_volume\":%I64d,\"spread_points\":%d,\"delivery\":\"%s\",\"catch_up_reason\":%s}",
                           JsonEscape(g_symbol), JsonEscape(g_server), (long)r.time, ServerOffsetS(), d,
                           DecStr(r.open, d), DecStr(r.high, d), DecStr(r.low, d), DecStr(r.close, d),
                           (long)r.tick_volume, (int)r.spread, live ? "live" : "catch_up",
                           live ? "null" : "\"" + reason + "\"");
   return Publish("bar", p);
  }

// Publish every COMPLETED M5 bar not yet sent in this session. A bar is complete once a newer bar exists
// (bar index >= 1). Read-only: CopyRates/iTime only.
void CheckBars()
  {
   if(g_symbol == "" || !g_is_demo || g_outbox_full)
      return;
   bool connected = (bool)TerminalInfoInteger(TERMINAL_CONNECTED);
   long now_srv = (long)TimeTradeServer();
   long cur0 = connected ? (long)iTime(g_symbol, PERIOD_M5, 0) : 0;
   long chk = BLD_NextCheck(g_diag);
   bool proceed = BL_BeginCheck(g_bl, connected, now_srv, cur0);
   if(BLD_ShouldLog(g_diag, connected, cur0, proceed))
      Diag(StringFormat("chk n=%I64d conn=%d srv=%I64d cur0=%I64d proceed=%d tick_ms=%I64u last_tick_msc=%I64d post=%s",
                        chk, (int)connected, now_srv, cur0, (int)proceed, GetTickCount64(), LastTickMsc(), BLStateStr()));
   if(!proceed)
      return;
   MqlRates r[];
   int n = CopyRates(g_symbol, PERIOD_M5, 1, InpBarCatchUpMax, r);   // oldest first; last = bar index 1
   if(n <= 0)
     {
      Diag(StringFormat("fail n=%I64d what=copyrates", chk));
      return;                                         // retry; state unchanged
     }
   for(int i = 0; i < n; i++)
     {
      long t = (long)r[i].time;
      if(t >= cur0 || t <= g_bl.last_sent)
         continue;
      int label = BL_LabelForCompleted(g_bl, t);
      if(!PublishBar(r[i], label))
        {
         Diag(StringFormat("fail n=%I64d what=publish open=%I64d", chk, t));
         return;                                      // retry from here next tick
        }
      Diag(StringFormat("pub n=%I64d open=%I64d label=%d event=%s:%I64u", chk, t, label, g_session, g_seq));
      g_bl.last_sent = t;
      g_last_bar_ok_open = r[i].time;
     }
   BL_EndCheck(g_bl, cur0, now_srv, InpLiveMaxOpenLagSec);
   Diag(StringFormat("end n=%I64d post=%s", chk, BLStateStr()));
  }

//------------------------------------------------------------------
void StartNewSession(const string why)
  {
   g_session = NewSessionId();
   g_seq = 0;
   ReadAccount();
   g_symbol = ResolveSymbol();
   if(g_symbol != "")
      SymbolSelect(g_symbol, true);
   PrintFormat("SessionLedger: new session %s (%s) account=%s demo=%s symbol=%s",
               g_session, why, g_login > 0 ? g_mask : "none", g_is_demo ? "yes" : "NO", g_symbol);
   BL_Init(g_bl);
   BLD_Init(g_diag);
   Diag(StringFormat("start ver=%s lag=%d catchup=%d post=%s", CONNECTOR_VERSION, InpLiveMaxOpenLagSec,
                     InpBarCatchUpMax, BLStateStr()));
   PublishSymbolSnapshot();
   PublishHeartbeat();
  }

void CheckOutbox()
  {
   g_last_outbox_check = TimeLocal();
   string fname;
   long h = FileFindFirst(InpMailboxDir + "\\outbox\\*.json", fname);
   int n = 0;
   if(h != INVALID_HANDLE)
     {
      do { n++; } while(FileFindNext(h, fname) && n <= InpMaxOutboxFiles);
      FileFindClose(h);
     }
   bool full = (n > InpMaxOutboxFiles);
   if(full != g_outbox_full)
      PrintFormat("SessionLedger: outbox %s (%d files)", full ? "FULL - pausing quotes" : "drained - resuming", n);
   g_outbox_full = full;
  }

void ReadAck()
  {
   int h = FileOpen(InpMailboxDir + "\\ack.json", FILE_READ | FILE_TXT | FILE_ANSI | FILE_SHARE_READ | FILE_SHARE_WRITE);
   if(h == INVALID_HANDLE)
      return;
   string text = "";
   while(!FileIsEnding(h))
      text += FileReadString(h);
   FileClose(h);
   if(text != g_last_ack_text)
     {
      g_last_ack_text = text;
      PrintFormat("SessionLedger: ack from service: %s", text);
     }
  }

//------------------------------------------------------------------
int OnInit()
  {
   EnsureFolders();
   EventSetMillisecondTimer(250);
   StartNewSession("init");
   return INIT_SUCCEEDED;
  }

void OnDeinit(const int reason)
  {
   EventKillTimer();
   Comment("");
  }

void OnTick()
  {
   g_quote_pending = true;
   if(GetTickCount64() - g_last_quote_ms >= (ulong)InpQuoteMinIntervalMs)
      PublishQuote();
   CheckBars();
  }

void OnTimer()
  {
   // Account changed under us (re-login, different server)? Invalidate: new session, new snapshot.
   long login = AccountInfoInteger(ACCOUNT_LOGIN);
   string srv = AccountInfoString(ACCOUNT_SERVER);
   if(login != g_login || (login > 0 && srv != g_server))
      StartNewSession("account changed");

   if(g_quote_pending && GetTickCount64() - g_last_quote_ms >= (ulong)InpQuoteMinIntervalMs)
      PublishQuote();

   CheckBars();

   if(TimeLocal() - g_last_hb >= InpHeartbeatSec)
     {
      PublishHeartbeat();
      ReadAck();
     }
   if(TimeLocal() - g_last_outbox_check >= 30)
      CheckOutbox();

   Comment("Session Ledger connector ", CONNECTOR_VERSION, " (READ-ONLY)\n",
           "Account: ", g_login > 0 ? g_mask : "none", "  ", g_trade_mode, "\n",
           "Symbol: ", g_symbol, "   seq: ", (string)g_seq, "\n",
           "Last M5 bar sent (server open): ", g_last_bar_ok_open > 0 ? TimeToString(g_last_bar_ok_open) : "none", "\n",
           g_is_demo ? "Publishing: yes" : "Publishing: NO (not a demo account)");
  }
