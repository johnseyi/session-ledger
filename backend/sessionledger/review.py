"""Session Review (read-only). Joins the FROZEN historical classifier output to the saved MT5 bars so a person can see
WHY a London session did or did not produce a historical setup.

It never recomputes a verdict for display: every verdict, event and time below comes from the saved replay output; the
saved bars supply the prices that evidence it. Numbers derived here are cross-checked against the classifier's own
fields and the page reports the result. Only DEVELOPMENT sessions are shown; reserved sessions stay withheld.
No entry/exit pricing, fills, P&L or orders exist here, and nothing is written.
"""
from __future__ import annotations

import hashlib
import json
import re
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from threading import Lock

from .config import ROOT
from .replay import signals
from .replay.bars import CANDLE_SECONDS, ServerClock, parse_bars

OUTPUT_PATH = ROOT / "replay/outputs/smc-v1-historical-r3a-run1.json"
BARS_PATH = ROOT / "replay/inputs/eurusd-m5-bars.csv"
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
PIP = signals.PIP
THR = signals.THRESHOLD

RULES = {"TOUCH": "H5", "SWEEP": "H4", "SWEEP_IGNORED_WHILE_PENDING": "H6", "CONFIRMED": "H6 · H9",
         "SWEEP_EXPIRED": "H6", "SWEEP_EXPIRED_AT_WINDOW_END": "H6 · H3", "SESSION_VOID_DOUBLE_SWEEP": "H7",
         "LATER_SWEEP_NOT_TAKEN_ATTEMPT_USED": "H8"}
TITLES = {"TOUCH": "Touch — not a sweep", "SWEEP": "Sweep", "SWEEP_IGNORED_WHILE_PENDING": "Second sweep ignored while one is pending",
          "CONFIRMED": "Confirmation", "SWEEP_EXPIRED": "Sweep expired — never confirmed",
          "SWEEP_EXPIRED_AT_WINDOW_END": "Sweep cut off at the end of the watch window",
          "SESSION_VOID_DOUBLE_SWEEP": "Session voided — one candle swept both sides",
          "LATER_SWEEP_NOT_TAKEN_ATTEMPT_USED": "Later sweep — not taken (attempt already used)"}

# What the classifier's `candle_open_*` field means for each event kind (inspected in replay/signals.py, 24 Nov 2026).
FIELD_MEANING = {
    "default": "open time of the candle that caused the event",
    "SWEEP_EXPIRED": "open time of the LAST (third) candle of the confirmation window, the candle that completed the expiry",
    "SWEEP_EXPIRED_AT_WINDOW_END": "open time of the SWEEP candle (not the last candle); the window ended after the 10:55 candle",
}

_lock = Lock()
_cache: dict = {}


class ReviewError(Exception):
    def __init__(self, code: int, message: str, detail=None):
        super().__init__(message)
        self.code, self.message, self.detail = code, message, detail


def _london(t: datetime) -> str:
    return t.astimezone(signals.LONDON).strftime("%H:%M")


def _utc(t: datetime) -> str:
    return t.astimezone(signals.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _pips(x: Decimal) -> str:
    return format(x / PIP, "f")


def _px(x: Decimal) -> str:
    """A price at the instrument's 5 decimals (THR carries 6 places, which would print 1.098980)."""
    return format(x.quantize(Decimal("0.00001")), "f")


def _sig(path):
    st = path.stat()
    return (st.st_mtime_ns, st.st_size)


def _load() -> dict:
    key = (_sig(OUTPUT_PATH), _sig(BARS_PATH))
    with _lock:
        if _cache.get("key") == key:
            return _cache["val"]
        out_raw, bars_raw = OUTPUT_PATH.read_bytes(), BARS_PATH.read_bytes()
        out = json.loads(out_raw)
        bars_sha = hashlib.sha256(bars_raw).hexdigest()
        candles = parse_bars(bars_raw, ServerClock())
        fresh = signals.run_historical(bars_raw, ServerClock(), False)
        checks = [
            {"name": "bars file matches the hash recorded in the replay output", "ok": bars_sha == out["inputs"]["bars_sha256"],
             "detail": bars_sha[:16]},
            {"name": "classifier version matches", "ok": out["strategy_version"] == signals.STRATEGY_VERSION,
             "detail": out["strategy_version"]},
            {"name": "frozen parameters unchanged since the output was written", "ok": out["params_sha256"] == signals.PARAMS_SHA256,
             "detail": signals.PARAMS_SHA256[:16]},
            {"name": "saved output equals a fresh run of the frozen classifier on the saved bars", "ok": fresh == out,
             "detail": "sessions and events identical"},
            {"name": "every action is NONE", "ok": all(s["action"] == "NONE" for s in out["sessions"]), "detail": "actions: NONE"},
            {"name": "not an evaluation run (reserve withheld)", "ok": out.get("evaluation_run") is False, "detail": ""},
        ]
        val = {"out": out, "bars_sha": bars_sha, "by_open": {c.open_utc: c for c in candles},
               "integrity": {"ok": all(c["ok"] for c in checks), "checks": checks},
               "output_sha256": hashlib.sha256(out_raw).hexdigest()}
        _cache["key"], _cache["val"] = key, val
        return val


def _need_ok(v: dict):
    if not v["integrity"]["ok"]:
        raise ReviewError(409, "The replay output does not match the saved bars or the frozen classifier; the review is withheld.",
                          v["integrity"])


def _row_summary(kind: str, c, H, L, hm: str, events: list[dict], rec: dict) -> str:
    ev = next((e for e in events if e["kind"] == kind and (e["deciding_candle"] or e["candle"])["open_london"] == hm), None)
    cl = ev["classifier"] if ev else {}
    side = cl.get("side")
    if kind == "TOUCH":
        px, bound = (c.high, H) if side == "up" else (c.low, L)
        lvl = _px(H + THR) if side == "up" else _px(L - THR)
        how = "exactly on" if cl.get("excursion_pips") in ("0", "0.0") else f"{cl.get('excursion_pips')} pip beyond"
        return f"{'High' if side == 'up' else 'Low'} {px} was {how} {'H' if side == 'up' else 'L'} {bound}; a sweep needed {lvl}."
    if kind == "SWEEP":
        px = c.high if side == "up" else c.low
        return (f"Opened inside at {c.open}; {'high' if side == 'up' else 'low'} {px} is {cl.get('excursion_pips')} pips "
                f"{'above H' if side == 'up' else 'below L'}. Close {c.close} {'inside' if L < c.close < H else 'still outside'}.")
    if kind == "CONFIRMED":
        return (f"Closed at {c.close}, strictly inside {L}–{H}: {cl.get('direction')} confirmed. "
                f"Knowable at {ev['result_knowable_london'] if ev else ''} London.")
    if kind in ("SWEEP_EXPIRED", "SWEEP_EXPIRED_AT_WINDOW_END"):
        w = ev["window"] if ev else []
        return (f"Last permitted candle closed at {c.close}; none of the {len(w)} window closes was strictly inside. "
                f"Expiry knowable at {ev['result_knowable_london'] if ev else ''} London.")
    if kind == "SESSION_VOID_DOUBLE_SWEEP":
        return "Opened inside and swept both sides: the session is void (H7)."
    if kind == "LATER_SWEEP_NOT_TAKEN_ATTEMPT_USED":
        return "A later sweep was recorded but not taken: one attempt per session (H8)."
    if kind == "SWEEP_IGNORED_WHILE_PENDING":
        return "A second sweep while one was pending: recorded and ignored (H6)."
    return ""


def state_at_close(watch_hms: list[str], events: list[dict]) -> dict[str, tuple[str, str]]:
    """State of the setup when each watch-window candle CLOSED, derived only from the frozen classifier's recorded
    events (no re-classification). Returns {open_london: (code, text)}. Codes: IDLE, PENDING, CONFIRMED,
    SIGNAL_RECORDED, EXPIRED, VOID."""
    last = watch_hms[-1] if watch_hms else None
    kinds: dict[str, set] = {}
    direction = None
    for e in events:
        hm = last if e["kind"] == "SWEEP_EXPIRED_AT_WINDOW_END" else e["candle_open_london"]
        kinds.setdefault(hm, set()).add(e["kind"])
        if e["kind"] == "CONFIRMED":
            direction = e.get("direction")
    out, pending, terminal = {}, None, None
    for i, hm in enumerate(watch_hms):
        k = kinds.get(hm, set())
        if terminal == "signal":
            out[hm] = ("SIGNAL_RECORDED", "Signal recorded · attempt used")
            continue
        if terminal == "void":
            out[hm] = ("VOID", "Session void")
            continue
        if "SESSION_VOID_DOUBLE_SWEEP" in k:
            terminal = "void"
            out[hm] = ("VOID", "Session void · both sides swept")
            continue
        if "SWEEP" in k and pending is None:
            pending = i
        if "CONFIRMED" in k:
            terminal, pending = "signal", None
            out[hm] = ("CONFIRMED", f"Confirmed · {direction}")
            continue
        if "SWEEP_EXPIRED" in k or "SWEEP_EXPIRED_AT_WINDOW_END" in k:
            pending = None
            out[hm] = ("EXPIRED", "Expired · window ended" if "SWEEP_EXPIRED_AT_WINDOW_END" in k else "Expired · no confirmation")
            continue
        if pending is not None:
            out[hm] = ("PENDING", f"Sweep pending · candle {i - pending + 1} of {signals.CANDLE_COUNT}")
        else:
            out[hm] = ("IDLE", "No sweep pending")
    return out


def list_sessions() -> dict:
    v = _load()
    _need_ok(v)
    out = v["out"]
    items = []
    for s in out["sessions"]:
        if s["session_class"] != "DEVELOPMENT":
            continue
        d = date.fromisoformat(s["london_date"])
        sg = s["signal"] or {}
        items.append({"london_date": s["london_date"], "weekday": d.strftime("%a"), "status": s["status"],
                      "direction": sg.get("direction"), "known_at_london": sg.get("known_at_london")})
    return {"sessions": items, "withheld": {"evaluation_reserve": sum(1 for s in out["sessions"] if s["session_class"] == "EVALUATION_RESERVE"),
                                           "weekend_days_not_sessions": sum(1 for s in out["sessions"] if s["status"] == "NOT_A_SESSION_WEEKEND")},
            "classifier": out["strategy_version"], "data_class": "DEVELOPMENT"}


def session_detail(day_s: str) -> dict:
    if not DATE_RE.match(day_s):
        raise ReviewError(404, "not a session date")
    v = _load()
    _need_ok(v)
    out = v["out"]
    rec = next((s for s in out["sessions"] if s["london_date"] == day_s), None)
    if rec is None:
        raise ReviewError(404, "no such session in the saved output")
    if rec["session_class"] != "DEVELOPMENT":
        raise ReviewError(403, "withheld: only DEVELOPMENT sessions can be reviewed", {"session_class": rec["session_class"]})
    day = date.fromisoformat(day_s)
    by_open = v["by_open"]
    L, H = (Decimal(rec["range"]["L"]), Decimal(rec["range"]["H"])) if rec["range"].get("H") else (None, None)
    checks: list[dict] = []

    def chk(name, ok, detail=""):
        checks.append({"name": name, "ok": bool(ok), "detail": detail})

    # ---- range, recomputed independently from the saved bars
    range_view = None
    on_slots = signals._slots(day, time(0, 0), time(7, 0))
    watch_slots = signals._slots(day, time(8, 0), time(11, 0))
    if H is not None:
        on = [by_open[t] for t in on_slots]
        hi_c = next(c for c in on if c.high == max(x.high for x in on))
        lo_c = next(c for c in on if c.low == min(x.low for x in on))
        chk("overnight H and L recomputed from the saved bars equal the classifier's", max(c.high for c in on) == H and min(c.low for c in on) == L,
            f"H {H} · L {L}")
        range_view = {"H": str(H), "L": str(L), "width_pips": rec["range"]["width_pips"], "candles": len(on_slots),
                      "window": "candles OPENING 00:00–06:55 London (the 07:00 candle is excluded)",
                      "H_set_by_open_london": _london(hi_c.open_utc), "L_set_by_open_london": _london(lo_c.open_utc),
                      "sweep_level_up": _px(H + THR), "sweep_level_down": _px(L - THR)}

    # ---- watch-window candles
    cmap = {_london(t): by_open[t] for t in watch_slots if t in by_open}
    open_to_idx = {_london(t): i for i, t in enumerate(watch_slots)}
    watch_hms = [_london(t) for t in watch_slots]

    def plus5(hm: str) -> datetime:
        return by_open[watch_slots[open_to_idx[hm]]].close_utc

    def cview(hm: str) -> dict:
        c = cmap[hm]
        return {"open_london": hm, "open_utc": _utc(c.open_utc), "knowable_london": _london(c.close_utc),
                "knowable_utc": _utc(c.close_utc), "o": str(c.open), "h": str(c.high), "l": str(c.low), "c": str(c.close)}

    events = []
    if H is not None:
        last_sweep_hm = None
        for e in rec["events"]:
            kind, hm = e["kind"], e["candle_open_london"]
            decide = watch_hms[-1] if kind == "SWEEP_EXPIRED_AT_WINDOW_END" else hm
            sweep_hm = hm if kind in ("SWEEP", "SWEEP_IGNORED_WHILE_PENDING", "SWEEP_EXPIRED_AT_WINDOW_END") else last_sweep_hm
            if kind == "SWEEP":
                last_sweep_hm = hm
            c = cmap[hm]
            side = e.get("side")
            ev = {"kind": kind, "title": TITLES[kind], "rule": RULES[kind], "side": side,
                  "candle": cview(hm), "deciding_candle": cview(decide) if decide != hm else None,
                  "candle_open_london": hm, "result_knowable_london": _london(plus5(decide)),
                  "result_knowable_utc": _utc(plus5(decide)),
                  "classifier_field_meaning": FIELD_MEANING.get(kind, FIELD_MEANING["default"]),
                  "evidence": [], "window": None, "classifier": e}
            inside_open = L <= c.open <= H
            if kind in ("TOUCH", "SWEEP", "SWEEP_IGNORED_WHILE_PENDING") and side:
                up = side == "up"
                exc = (c.high - H) if up else (L - c.low)
                ext, bound, lvl = (c.high, H, _px(H + THR)) if up else (c.low, L, _px(L - THR))
                chk(f"{hm} {kind.lower()} excursion {_pips(exc)} pip equals the classifier's {e.get('excursion_pips')}",
                    _pips(exc) == e.get("excursion_pips"))
                ev["evidence"] += [f"Opens inside the range ({L} ≤ open {c.open} ≤ {H}): {'yes' if inside_open else 'NO'}. (H4 needs this.)",
                                   (f"{'High' if up else 'Low'} {ext} is exactly on {'H' if up else 'L'} {bound} (0 pip beyond)." if exc == 0 else
                                    f"{'High' if up else 'Low'} {ext} is {_pips(abs(exc))} pip {'above H' if up else 'below L'} {bound}."),
                                   f"A sweep needs the {'high ≥' if up else 'low ≤'} {lvl} (1.0 pip beyond the boundary); here {_pips(abs(exc))} pip is "
                                   f"{'at least' if kind != 'TOUCH' else 'less than'} 1.0 pip → {'sweep (H4)' if kind != 'TOUCH' else 'a touch only (H5): it starts nothing and uses no attempt'}."]
                if kind != "TOUCH":
                    ev["evidence"].append(f"Its own close {c.close} is {'inside' if L < c.close < H else 'outside'} the range "
                                          f"(strictly inside means {L} < close < {H}).")
            elif kind == "CONFIRMED":
                ev["window"] = []
                ev["evidence"] += [f"Close {c.close}: {L} < {c.close} < {H} → strictly inside, both bounds (H6).",
                                   f"Direction: {e['direction']} (reversal of the {side or 'sweep'} move, H9)."]
            elif kind in ("SWEEP_EXPIRED", "SWEEP_EXPIRED_AT_WINDOW_END"):
                ev["window"] = []
                ev["evidence"] += ["None of the candles in the window closed strictly inside the range, so the sweep never confirmed and "
                                   "consumed no attempt (H6)."]
            elif kind == "SESSION_VOID_DOUBLE_SWEEP":
                ev["evidence"] += [f"Opens inside the range and its high {c.high} ≥ {_px(H + THR)} AND its low {c.low} ≤ {_px(L - THR)}: M5 data cannot say which came first (H7)."]
            elif kind == "LATER_SWEEP_NOT_TAKEN_ATTEMPT_USED":
                ev["evidence"] += ["A signal was already confirmed in this session; only the first one is taken (H8). Recorded, not traded."]
            events.append(ev)

        # confirmation windows (the sweep candle plus the next two slots, cut off at 10:55)
        for ev in events:
            if ev["kind"] in ("CONFIRMED", "SWEEP_EXPIRED", "SWEEP_EXPIRED_AT_WINDOW_END"):
                end_hm = ev["candle_open_london"] if ev["kind"] != "SWEEP_EXPIRED_AT_WINDOW_END" else watch_hms[-1]
                sweep_hm = next(x["candle_open_london"] for x in reversed(events[:events.index(ev)]) if x["kind"] == "SWEEP") \
                    if ev["kind"] != "SWEEP_EXPIRED_AT_WINDOW_END" else ev["candle_open_london"]
                i0 = open_to_idx[sweep_hm]
                i1 = min(open_to_idx[end_hm], i0 + signals.CANDLE_COUNT - 1)
                ev["sweep_candle_open_london"] = sweep_hm
                ev["window"] = []
                for i in range(i0, i1 + 1):
                    cc = cmap[watch_hms[i]]
                    ev["window"].append({"slot": i - i0 + 1, "open_london": watch_hms[i], "knowable_london": _london(cc.close_utc),
                                         "close": str(cc.close), "inside": L < cc.close < H})
                if ev["kind"] == "CONFIRMED":
                    chk(f"confirming close {cmap[ev['candle_open_london']].close} equals the classifier's {ev['classifier']['close']}",
                        str(cmap[ev['candle_open_london']].close) == ev["classifier"]["close"])
                    chk("only the last window candle closes inside (earlier ones did not confirm)",
                        [w["inside"] for w in ev["window"]][-1] and not any(w["inside"] for w in ev["window"][:-1]))
                    ev["evidence"].insert(0, f"Candle {len(ev['window'])} of the {signals.CANDLE_COUNT}-candle confirmation window that starts with the sweep candle "
                                              f"{sweep_hm} (the sweep candle itself counts as candle 1).")
                    ev["evidence"].append(f"Known when this candle COMPLETES: opened {ev['candle_open_london']}, completed {ev['result_knowable_london']} "
                                          "(open + 5 min). That completion time is what the classifier reports as `known_at`.")
                else:
                    ev["evidence"].insert(0, f"The window is the sweep candle {sweep_hm} plus the next two slots"
                                             f"{' (cut short by the end of the watch window)' if len(ev['window']) < signals.CANDLE_COUNT else ''}.")
                    chk(f"every window candle closed outside the range at expiry ({sweep_hm})", not any(w["inside"] for w in ev["window"]))
                    ev["evidence"].append(f"Expiry is known when the last candle completes: it opened {ev['deciding_candle']['open_london'] if ev['deciding_candle'] else ev['candle_open_london']}, "
                                          f"completed {ev['result_knowable_london']}.")
        sg = rec["signal"]
        if sg:
            conf = next(e for e in events if e["kind"] == "CONFIRMED")
            chk("classifier known_at equals confirming candle open + 5 min", sg["known_at_london"] == conf["result_knowable_london"],
                f"{conf['candle_open_london']} → {sg['known_at_london']}")
            chk("classifier sweep and confirming candle opens match the event list",
                sg["confirming_candle_open_london"] == conf["candle_open_london"] and sg["sweep_candle_open_london"] == conf["sweep_candle_open_london"])
            chk("classifier confirming close equals the saved bar", sg["confirming_close"] == str(cmap[sg["confirming_candle_open_london"]].close))

    # ---- candle table
    pend_ranges = []
    for ev in events:
        if ev["kind"] == "SWEEP":
            pend_ranges.append([open_to_idx[ev["candle_open_london"]], None])
        elif ev["kind"] in ("CONFIRMED", "SWEEP_EXPIRED", "SWEEP_EXPIRED_AT_WINDOW_END") and pend_ranges and pend_ranges[-1][1] is None:
            pend_ranges[-1][1] = open_to_idx[ev["candle_open_london"]] if ev["kind"] != "SWEEP_EXPIRED_AT_WINDOW_END" else len(watch_hms) - 1
    by_hm_roles: dict[str, list[str]] = {}
    for ev in events:
        by_hm_roles.setdefault(ev["deciding_candle"]["open_london"] if ev["deciding_candle"] else ev["candle_open_london"], []).append(ev["kind"])
    rows = []
    states = state_at_close(watch_hms, rec["events"])
    if H is not None:
        for i, hm in enumerate(watch_hms):
            if hm not in cmap:
                rows.append({"open_london": hm, "missing": True})
                continue
            c = cmap[hm]
            pending = any(a <= i <= (b if b is not None else -1) for a, b in pend_ranges)
            inside_open = L <= c.open <= H
            note = None
            roles = by_hm_roles.get(hm, [])
            if not roles:
                if not inside_open and not pending and L < c.close < H:
                    note = "Opens outside the range and closes back inside, but no sweep is pending: there is nothing to confirm (H4, H6)."
                elif not inside_open and (c.high >= H + THR or c.low <= L - THR):
                    note = "Opens outside the range, so it cannot be a sweep (H4)."
            code, text = states[hm]
            reentry = bool(note and note.startswith("Opens outside the range and closes back inside")) and code == "IDLE"
            decisive = bool(roles) or reentry or code in ("PENDING", "CONFIRMED", "EXPIRED")
            rule = (" · ".join(dict.fromkeys(RULES[k] for k in roles)) if roles else
                    ("H4 · H6" if reentry else (f"H6 · window" if code == "PENDING" else "")))
            if roles:
                summary = _row_summary(roles[0], c, H, L, hm, events, rec)
            elif code == "PENDING":
                summary = (f"Window {text.split('· ')[1]} closed at {c.close}: "
                           f"{'strictly inside' if L < c.close < H else 'not strictly inside'} {L}–{H}.")
            elif reentry:
                summary = f"Closed back inside at {c.close}, but no sweep was pending: nothing to confirm."
            else:
                summary = None
            rows.append({**cview(hm), "inside_open": inside_open, "above_H_pips": _pips(c.high - H), "below_L_pips": _pips(L - c.low),
                         "close_inside": L < c.close < H, "sweep_pending": pending, "roles": roles, "note": note,
                         "state_code": code, "state_at_close": text, "decisive": decisive, "rule": rule, "summary": summary})
        # Re-entry candles inside a pending window are explained by the confirmation window, not a note
    watch_inside = sum(1 for r in rows if r.get("inside_open"))
    if H is not None and rows:
        windows_ok = all((r["state_code"] in ("PENDING", "CONFIRMED", "EXPIRED")) == r["sweep_pending"] for r in rows if not r.get("missing"))
        chk("state at candle close agrees with the confirmation windows", windows_ok)

    # ---- plain-language explanation (templated from the numbers above)
    expl: list[str] = []
    status, sg = rec["status"], rec["signal"]
    if status == "RANGE_UNEVALUABLE":
        expl.append("The overnight range could not be built from complete data, so no verdict is given (H1).")
    elif H is not None:
        expl.append(f"The overnight range is L {L} to H {H} ({rec['range']['width_pips']} pips), built from the candles that OPENED between 00:00 and 06:55 London.")
        for ev in events:
            k = ev["kind"]
            if k == "TOUCH":
                px = ev["candle"]["h"] if ev["side"] == "up" else ev["candle"]["l"]
                beyond = ("exactly on the boundary" if Decimal(ev["classifier"]["excursion_pips"]) == 0
                          else f"only {ev['classifier']['excursion_pips']} pip beyond the boundary")
                expl.append(f"The candle that opened at {ev['candle_open_london']} reached {px} ({'high' if ev['side']=='up' else 'low'}), {beyond}. "
                            f"A sweep needs at least 1.0 pip beyond it, so this is a touch (H5): it started nothing and used no attempt.")
            elif k == "SWEEP":
                expl.append(f"The candle that opened at {ev['candle_open_london']} opened inside the range and went {ev['classifier']['excursion_pips']} pips "
                            f"{'above H' if ev['side']=='up' else 'below L'}. That is at least 1.0 pip, so it is a {ev['side']}ward sweep (H4); "
                            f"it began a three-candle window to close back inside.")
            elif k == "CONFIRMED":
                w = ev["window"]
                expl.append(f"The candle that opened at {ev['candle_open_london']} (candle {len(w)} of {signals.CANDLE_COUNT}) closed at {ev['candle']['c']}, strictly inside "
                            f"{L}–{H}, so the sweep is confirmed: {ev['classifier']['direction']} (H6, H9). It opened at {ev['candle_open_london']} but the result only "
                            f"became knowable when the candle completed, at {ev['result_knowable_london']} London.")
            elif k == "SWEEP_EXPIRED":
                w = ev["window"]
                expl.append(f"The window ({', '.join(x['open_london'] for x in w)}) had no close strictly inside the range (closes "
                            f"{', '.join(x['close'] for x in w)}), so the sweep expired. The last candle opened at {ev['candle_open_london']}; "
                            f"the expiry became knowable when it completed, at {ev['result_knowable_london']} London.")
            elif k == "SWEEP_EXPIRED_AT_WINDOW_END":
                expl.append(f"The sweep candle opened at {ev['candle_open_london']} but the watch window ended (last candle opens 10:55) before it confirmed; "
                            f"known at {ev['result_knowable_london']} London.")
            elif k == "SESSION_VOID_DOUBLE_SWEEP":
                expl.append(f"The candle that opened at {ev['candle_open_london']} swept both sides, so the session is voided (H7).")
            elif k == "LATER_SWEEP_NOT_TAKEN_ATTEMPT_USED":
                expl.append(f"A later sweep at {ev['candle_open_london']} was recorded but not taken: one attempt per session (H8).")
        for r in rows:
            if r.get("note", "") and r["note"].startswith("Opens outside the range and closes back inside"):
                expl.append(f"The {r['open_london']} candle closed back inside ({r['c']}) after opening outside, but no sweep was pending, so that close confirmed nothing.")
        if status == "NO_SETUP" and not events:
            if watch_inside == 0:
                expl.append("No setup: every watch-window candle opened already outside the range, and a sweep must open inside it (H4).")
            else:
                expl.append(f"No setup: none of the {watch_inside} watch-window candles that opened inside the range went 1.0 pip beyond a boundary.")
        if status == "QUALIFIES":
            expl.append("Result: QUALIFIES as a historical setup. This is a classification only; the action is NONE and no entry, exit, fill or profit is implied.")
        elif status == "NO_SETUP":
            expl.append("Result: NO_SETUP. No sweep in the watch window was confirmed.")
        elif status == "SESSION_VOID_DOUBLE_SWEEP":
            expl.append("Result: session voided.")

    return {
        "london_date": day_s, "weekday": day.strftime("%A"), "session_class": rec["session_class"], "status": status,
        "decision_id": rec["decision_id"], "action": rec["action"],
        "range": range_view, "signal": sg, "events": events, "candles": rows, "explanation": expl,
        "watch_window": "candles OPENING 08:00–10:55 London",
        "time_labels": {"open": "When the candle STARTED (its open time). The classifier's `candle_open_*` fields are open times.",
                        "knowable": "When the candle COMPLETED = open + 5 min. A candle's close, and anything decided from it, is only known then. "
                                    "The classifier's `known_at_*` field is the only knowable time it reports; other knowable times on this page are open + 5 min, derived here."},
        "frozen_historical": {"status": status, "evidence_source": rec["evidence_source"],
                              "meaning": "Classification from the saved MT5 history export (retrospective). Not a live decision."},
        "live": {"live_confirmation": rec["live_confirmation"], "live_entry": rec["live_entry"],
                 "why": "The journal holds quotes and heartbeats only. It has no contemporaneous completed-bar record, and sampled quotes do not reproduce "
                        "the MT5 bar's high, low or close, so live confirmation cannot be established from this dataset. The export is never used as live evidence."},
        "verification": {"ok": all(c["ok"] for c in checks), "checks": checks, "integrity": v["integrity"]},
        "source": {"strategy_version": out["strategy_version"], "params_sha256": out["params_sha256"],
                   "replay_output": str(OUTPUT_PATH.relative_to(ROOT)) if OUTPUT_PATH.is_relative_to(ROOT) else str(OUTPUT_PATH), "replay_output_sha256": v["output_sha256"],
                   "bars_sha256": v["bars_sha"], "journal_read": out["inputs"]["journal_read"]},
    }
