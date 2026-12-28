//+------------------------------------------------------------------+
//| SessionLedgerBarLabel.mqh                                        |
//| Pure label decision for completed M5 bars (no MT5 calls).        |
//| Written in the subset of syntax that is valid in BOTH MQL5 and   |
//| C++, so backend/tests compiles this exact file with clang++ and  |
//| replays recorded sequences against it.                           |
//|                                                                  |
//| A bar is LIVE only if the connector was connected continuously   |
//| from before the bar's open and saw the bar's first tick within   |
//| max_open_lag_s of its open. Otherwise it is catch_up + reason.   |
//| All times are broker SERVER-clock seconds (long).                |
//|                                                                  |
//| BL_LEGACY_V020 (tests only, never defined in the EA) restores    |
//| the v0.2.0-b2 rule that mislabelled 6b059ce6-c83:3595.           |
//+------------------------------------------------------------------+
#define BL_LIVE      0
#define BL_STARTUP   1
#define BL_RECONNECT 2
#define BL_GAP       3
#define BL_NONE      (-1)

struct BarLabelState
  {
   long bar0_open;        // open of the forming bar being watched (0 = none yet)
   bool bar0_live;        // watched from its open, connected throughout
   int  bar0_reason;      // reason code when not live
   long last_sent;        // open of the last completed bar published in this session
   int  gap_reason;       // reason for older bars still to (re)send, BL_NONE if none
   bool prev_connected;   // connection state at the previous check
   bool since_valid;      // connected_since holds the start of the current connected period
   long connected_since;  // server time when the current connected period was first seen
  };

void BL_Init(BarLabelState &s)
  {
   s.bar0_open = 0; s.bar0_live = false; s.bar0_reason = BL_STARTUP;
   s.last_sent = 0; s.gap_reason = BL_STARTUP; s.prev_connected = false;
   s.since_valid = false; s.connected_since = 0;
  }

// Step 1 of a check. Returns false when this check must stop (disconnected, or nothing new to do).
bool BL_BeginCheck(BarLabelState &s, const bool connected, const long now_server, const long cur0)
  {
   if(!connected)
     {
      if(s.prev_connected || s.bar0_live)
        {
         s.bar0_live = false;
         s.bar0_reason = BL_RECONNECT;
         s.gap_reason = BL_RECONNECT;
        }
      s.prev_connected = false;
      s.since_valid = false;                       // v0.2.1: a connected period ended
      return false;
     }
   if(!s.since_valid)                              // v0.2.1: remember when this connected period began
     {
      s.connected_since = now_server;
      s.since_valid = true;
     }
   if(cur0 <= 0)
      return false;                                // history not ready
   if(cur0 == s.bar0_open && s.gap_reason == BL_NONE)
     {
      s.prev_connected = true;
      return false;
     }
   return true;
  }

// Step 2: label for one completed bar (open < cur0, open > last_sent). Returns BL_LIVE or a reason code.
int BL_LabelForCompleted(const BarLabelState &s, const long bar_open)
  {
   if(bar_open == s.bar0_open)
      return s.bar0_live ? BL_LIVE : s.bar0_reason;
   return (s.gap_reason != BL_NONE) ? s.gap_reason : BL_RECONNECT;
  }

// Step 3: after publishing, start watching a new forming bar and close the check.
void BL_EndCheck(BarLabelState &s, const long cur0, const long now_server, const long max_open_lag_s)
  {
   if(cur0 != s.bar0_open)
     {
#ifdef BL_LEGACY_V020
      // v0.2.0-b2: "connected at the previous check" was taken to mean "watched from open".
      s.bar0_live = (s.bar0_open != 0 && s.prev_connected && s.gap_reason == BL_NONE);
      s.bar0_reason = s.bar0_live ? BL_NONE : (s.gap_reason != BL_NONE ? s.gap_reason : BL_STARTUP);
#else
      // v0.2.1: connected since before the bar opened, and its first tick seen promptly.
      bool from_open = (s.since_valid && s.connected_since <= cur0);
      bool prompt    = (now_server - cur0 <= max_open_lag_s);
      s.bar0_live = (s.bar0_open != 0 && from_open && prompt);
      if(s.bar0_live)
         s.bar0_reason = BL_NONE;
      else if(s.bar0_open == 0)
         s.bar0_reason = BL_STARTUP;
      else if(!from_open)
         s.bar0_reason = BL_RECONNECT;
      else
         s.bar0_reason = BL_GAP;
#endif
      s.bar0_open = cur0;
     }
   s.gap_reason = BL_NONE;
   s.prev_connected = true;
  }
//+------------------------------------------------------------------+
