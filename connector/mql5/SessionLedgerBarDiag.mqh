//+------------------------------------------------------------------+
//| SessionLedgerBarDiag.mqh                                         |
//| TEMPORARY diagnostic bookkeeping for the bar-label decision      |
//| (0.2.1-b2+diag). Pure, valid MQL5 and C++; included by the EA    |
//| and by the backend test harness. It does not touch the label     |
//| decision (SessionLedgerBarLabel.mqh).                            |
//|                                                                  |
//| Every CheckBars call that reaches the decision gets a session-   |
//| local, increasing check number. A check is LOGGED when it        |
//| proceeds to labelling or when its inputs (connected, forming-bar |
//| open) differ from the previous check. An unlogged check repeats  |
//| the previous inputs and does not proceed; for the label decision |
//| such a check leaves the state unchanged, so the logged checks    |
//| replay to the same result (proved in backend tests).             |
//+------------------------------------------------------------------+
struct BarDiagState
  {
   long check_no;     // last check number issued (0 = none yet)
   long line_no;      // last diagnostic line number printed (lets the replay detect lost lines)
   bool have_prev;    // a previous check exists
   bool prev_conn;    // inputs of the previous check
   long prev_cur0;
  };

void BLD_Init(BarDiagState &d)
  {
   d.check_no = 0; d.line_no = 0; d.have_prev = false; d.prev_conn = false; d.prev_cur0 = 0;
  }

long BLD_NextCheck(BarDiagState &d)
  {
   d.check_no++;
   return d.check_no;
  }

long BLD_NextLine(BarDiagState &d)
  {
   d.line_no++;
   return d.line_no;
  }

// Must be called for EVERY check (logging on or off) so the comparison base stays exact.
bool BLD_ShouldLog(BarDiagState &d, const bool connected, const long cur0, const bool proceed)
  {
   bool log_it = (proceed || !d.have_prev || connected != d.prev_conn || cur0 != d.prev_cur0);
   d.have_prev = true;
   d.prev_conn = connected;
   d.prev_cur0 = cur0;
   return log_it;
  }
//+------------------------------------------------------------------+
