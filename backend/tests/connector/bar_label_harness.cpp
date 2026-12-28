// Test/replay harness. Compiles connector/mql5/SessionLedgerBarLabel.mqh and SessionLedgerBarDiag.mqh (the EXACT
// files the EA includes) as C++. The per-check flow mirrors CheckBars() in SessionLedgerConnector.mq5.
// Build with -DBL_LEGACY_V020 to get the v0.2.0-b2 label rule.
//
// argv: <lag_s> [replay|emit]          (default replay)
// stdin, one check per line:  <check_no> <connected 0|1> <now_server_s> <cur0_server_s> <end 0|1> <k> <open_1> ... <open_k>
//   open_i = completed bar opens the check publishes (replay) / CopyRates offers (emit); end=0 means the EA stopped
//   before BL_EndCheck (CopyRates or publish failure).
// replay output:  C <n> <proceed> <state>      after BL_BeginCheck
//                 P <n> <open> <label>         each published bar
//                 E <n> <state>                after BL_EndCheck
// emit output:    SLDIAG v1 lines exactly as the EA prints them (logging rule from SessionLedgerBarDiag.mqh).
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include "../../../connector/mql5/SessionLedgerBarLabel.mqh"
#include "../../../connector/mql5/SessionLedgerBarDiag.mqh"

static void state(const BarLabelState &s, char *buf, size_t n) {
    snprintf(buf, n, "bar0=%ld,live=%d,reason=%d,last=%ld,gap=%d,prev=%d,sv=%d,since=%ld", s.bar0_open, (int)s.bar0_live,
             s.bar0_reason, s.last_sent, s.gap_reason, (int)s.prev_connected, (int)s.since_valid, s.connected_since);
}

int main(int argc, char **argv) {
    long lag = argc > 1 ? atol(argv[1]) : 60;
    bool emit = argc > 2 && strcmp(argv[2], "emit") == 0;
    BarLabelState s;
    BarDiagState d;
    BL_Init(s);
    BLD_Init(d);
    char st[256];
    const char *sess = "harness";
    if (emit) { state(s, st, sizeof st); printf("SLDIAG v1 ln=%ld sess=%s start ver=harness lag=%ld catchup=12 post=%s\n", BLD_NextLine(d), sess, lag, st); }
    long n_in; int connected, end; long now, cur0; int k;
    while (scanf("%ld %d %ld %ld %d %d", &n_in, &connected, &now, &cur0, &end, &k) == 6) {
        long opens[64];
        for (int i = 0; i < k; i++) scanf("%ld", &opens[i]);
        long chk = emit ? BLD_NextCheck(d) : n_in;
        long c0 = connected ? cur0 : 0;
        bool proceed = BL_BeginCheck(s, connected != 0, now, c0);
        state(s, st, sizeof st);
        if (emit) {
            if (BLD_ShouldLog(d, connected != 0, c0, proceed))
                printf("SLDIAG v1 ln=%ld sess=%s chk n=%ld conn=%d srv=%ld cur0=%ld proceed=%d tick_ms=0 last_tick_msc=0 post=%s\n",
                       BLD_NextLine(d), sess, chk, connected, now, c0, (int)proceed, st);
        } else {
            printf("C %ld %d %s\n", chk, (int)proceed, st);
        }
        if (!proceed) continue;
        for (int i = 0; i < k; i++) {
            long t = opens[i];
            if (t >= c0 || t <= s.last_sent) continue;
            int label = BL_LabelForCompleted(s, t);
            if (emit) printf("SLDIAG v1 ln=%ld sess=%s pub n=%ld open=%ld label=%d event=%s:%ld\n", BLD_NextLine(d), sess, chk, t, label, sess, chk);
            else printf("P %ld %ld %d\n", chk, t, label);
            s.last_sent = t;
        }
        if (!end) { if (emit) printf("SLDIAG v1 ln=%ld sess=%s fail n=%ld what=copyrates\n", BLD_NextLine(d), sess, chk); continue; }
        BL_EndCheck(s, c0, now, lag);
        state(s, st, sizeof st);
        if (emit) printf("SLDIAG v1 ln=%ld sess=%s end n=%ld post=%s\n", BLD_NextLine(d), sess, chk, st);
        else printf("E %ld %s\n", chk, st);
    }
    return 0;
}
