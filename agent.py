#!/usr/bin/env python3
"""Intraday agent database + scoring engine.

All maths (scoring, stats, learning thresholds, guardrails) lives here so the
numbers are exact and reproducible. The scheduled Claude runs gather data by
web search, write it to JSON, and call these commands.

Commands
  init                         create the database with playbook v1.0
  settings                     print the current playbook version + settings (JSON)
  log-morning FILE.json        log a morning run: regime + every candidate (picks and rejects)
  log-midday FILE.json         log new US ideas at midday (shares the daily pick cap; skips already-logged)
  today [DATE]                 today's picks + control with current plans
  revise FILE.json             midday update/cancel of today's open picks (original kept in `revisions`)
  pending [DAYS]               candidates from the last DAYS (default 7) that still need an outcome
  score FILE.json              record actual prices for candidates and score them
  stats [--json]               scorecard: overall, by segment, by version, filter audit
  propose                      learning proposals that meet the Learning rules (JSON)
  apply-change FILE.json       apply ONE settings change (guardrails enforced)
  reviews                      changes whose review is due, with keep/revert evidence
  review CHANGE_ID keep|revert record a review decision (revert creates a new version)
  observe FILE.json            record a pattern / lesson / note
  dashboard                    markdown dashboard for the Claude Doc
  export-csv                   write every table to exports/*.csv (readable git history)
"""
import csv
import json
import os
import random
import sqlite3
import sys
from datetime import date, datetime, timezone
from statistics import mean, stdev

HERE = os.path.dirname(os.path.abspath(__file__))
DB = os.environ.get("INTRADAY_DB", os.path.join(HERE, "data", "intraday.db"))

# ---- Playbook v1.0 -------------------------------------------------------
DEFAULT_SETTINGS = {
    "gate_min_mcap_usd_bn": 10,
    "gate_min_mcap_uk_gbp_bn": 5,
    "gate_max_net_debt_ebitda": 2.5,
    "gate_min_roic_pct": 10,
    "gate_max_fpe_vs_5y_avg": 1.5,
    "gate_min_years_listed": 5,
    "min_adv_usd_m": 50,
    "min_adv_uk_gbp_m": 20,
    "atr_pct_min": 1.5,
    "atr_pct_max": 4.0,
    "gap_pct_min": 0.5,
    "gap_pct_max": 4.0,
    "gap_pct_skip_above": 6.0,
    "entry_style": "opening-range breakout (first 15 min) or pullback to VWAP",
    "stop_rule": "below opening-range low or 1x ATR",
    "t1_r": 1.5,
    "t2_r": 2.5,
    "time_stop_min_before_close": 30,
    "riskoff_vix_above": 25,
    "riskoff_futures_down_pct": 1.0,
    "riskoff_max_picks": 2,
    "max_picks": 5,
    "max_per_sector": 2,
    "risk_per_trade_pct": 0.5,
    "favoured_catalysts": ["earnings", "upgrade", "contract-news"],
    "avoided_setups": ["gap > skip level", "M&A targets", "earnings during session"],
    # Trading 212 Stocks ISA costs (round trip, as % of price)
    "cost_uk_stamp_duty_pct": 0.5,       # SDRT on UK share purchases
    "cost_fx_pct_per_side": 0.15,        # FX fee on non-GBP buys and sells
    "cost_spread_pct_round_trip": 0.10,  # estimated bid/ask + slippage for large caps
    "min_net_t1_r": 1.0,                 # T1 must still be >= 1.0R after costs
    "segment_rules": {},   # learned, e.g. {"region:Europe": "max 1 pick", "catalyst:upgrade": "require score >= 7"}
}

# Guardrails: direction each protected setting may move. Anything else is free to tune.
#   "up"   = may only increase (stricter);  "down" = may only decrease (stricter)
#   "lock" = may never change (Amith only)
PROTECTED = {
    "gate_min_mcap_usd_bn": "up",
    "gate_min_mcap_uk_gbp_bn": "up",
    "gate_max_net_debt_ebitda": "down",
    "gate_min_roic_pct": "up",
    "gate_max_fpe_vs_5y_avg": "down",
    "gate_min_years_listed": "up",
    "max_picks": "down",
    "max_per_sector": "down",
    "risk_per_trade_pct": "down",
    "riskoff_max_picks": "down",
    "cost_uk_stamp_duty_pct": "lock",
    "cost_fx_pct_per_side": "lock",
    "cost_spread_pct_round_trip": "up",
    "min_net_t1_r": "up",
}

# Learning rules
MIN_TRADES_TUNE = 10        # evidence needed to tune one setting / add a lesson
MIN_TRADES_SETUP = 20       # evidence needed to add/remove a whole setup type
MIN_EDGE_R = 0.30           # segment must differ from the rest by >= 0.3R on average
MIN_T_STAT = 2.0            # ...and the difference must be statistically clear (Welch t >= 2)
SYSTEM_ALERT_TRADES = 30    # after this many trades, warn if overall expectancy is negative
REVIEW_AFTER = 10           # trades under a new version before keep/revert review


def now():
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def connect():
    os.makedirs(os.path.dirname(DB), exist_ok=True)
    con = sqlite3.connect(DB)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys = ON")
    return con


def load_json(path):
    with open(path) as f:
        return json.load(f)


def current_version(con):
    row = con.execute("SELECT * FROM playbook_versions WHERE is_current = 1").fetchone()
    if not row:
        sys.exit("No current playbook version. Run: agent.py init")
    return row["version"], json.loads(row["settings_json"])


def costs_pct_for(region, s, override=None):
    """Round-trip trading costs as % of price for a Trading 212 GBP ISA."""
    spread = s.get("cost_spread_pct_round_trip", 0.10)
    if region == "UK":
        base = s.get("cost_uk_stamp_duty_pct", 0.5) + spread
    else:
        base = 2 * s.get("cost_fx_pct_per_side", 0.15) + spread
    # An override may only make costs MORE conservative, never cheaper.
    return round(max(base, override or 0), 3)


def next_version(v):
    major, minor = v.lstrip("v").split(".")
    return f"v{major}.{int(minor) + 1}"


# ---- Commands ----------------------------------------------------------------
def cmd_init():
    con = connect()
    with open(os.path.join(HERE, "schema.sql")) as f:
        con.executescript(f.read())
    if not con.execute("SELECT 1 FROM playbook_versions").fetchone():
        con.execute(
            "INSERT INTO playbook_versions VALUES (?,?,?,?,?,1)",
            ("v1.0", date.today().isoformat(), None, json.dumps(DEFAULT_SETTINGS), "Starting settings"),
        )
    con.commit()
    print(f"Database ready at {DB}")


def cmd_settings():
    con = connect()
    v, s = current_version(con)
    print(json.dumps({"version": v, "settings": s,
                      "protected": PROTECTED,
                      "learning_rules": {"min_trades_tune": MIN_TRADES_TUNE,
                                         "min_trades_setup": MIN_TRADES_SETUP,
                                         "min_edge_r": MIN_EDGE_R,
                                         "review_after_trades": REVIEW_AFTER}}, indent=2))


def pick_errors(c, s):
    """Validation every pick must pass (also used for midday revisions)."""
    errors = []
    if not c.get("gate_passed"):
        errors.append(f"{c['ticker']}: a pick must pass the long-term gate")
    for k in ("entry", "stop", "t1", "t2", "entry_type", "confidence"):
        if c.get(k) in (None, ""):
            errors.append(f"{c['ticker']}: pick is missing {k}")
    if c.get("entry") and c.get("stop") and c["stop"] >= c["entry"]:
        errors.append(f"{c['ticker']}: stop must be below entry (long only)")
    elif c.get("entry") and c.get("stop") and c.get("t1"):
        risk = c["entry"] - c["stop"]
        cost_r = c["entry"] * costs_pct_for(c["region"], s, c.get("costs_pct")) / 100 / risk
        net_t1 = (c["t1"] - c["entry"]) / risk - cost_r
        if net_t1 < s.get("min_net_t1_r", 1.0):
            errors.append(f"{c['ticker']}: T1 is only {net_t1:.2f}R after costs ({cost_r:.2f}R); needs "
                          f">= {s.get('min_net_t1_r', 1.0)}R. Widen the target if justified, or drop the pick.")
    return errors


def cmd_log_morning(path, kind="morning"):
    """JSON: {trade_date, regime, market:{...}, summary, candidates:[{...}]}
    kind = morning (full scan) or midday (new US ideas only; same validation, shared daily pick cap)."""
    d = load_json(path)
    con = connect()
    v, s = current_version(con)
    existing = {(r["ticker"], r["exchange"]) for r in con.execute(
        "SELECT ticker, exchange FROM candidates WHERE trade_date = ? AND is_control = 0", (d["trade_date"],))}
    dupes = [c["ticker"] for c in d.get("candidates", []) if (c["ticker"].upper(), c["exchange"]) in existing]
    if dupes:
        print(f"Skipping already-logged candidates (use `revise` to change a pick): {', '.join(dupes)}")
        d["candidates"] = [c for c in d.get("candidates", []) if (c["ticker"].upper(), c["exchange"]) not in existing]
    already = con.execute("SELECT COUNT(*) FROM candidates WHERE trade_date = ? AND selected = 1",
                          (d["trade_date"],)).fetchone()[0]
    picks = [c for c in d.get("candidates", []) if c.get("selected")]
    if already + len(picks) > s["max_picks"]:
        sys.exit(f"Refused: {already} picks already today + {len(picks)} new exceeds max_picks={s['max_picks']}")
    errors = [e for c in picks for e in pick_errors(c, s)]
    if errors:
        sys.exit("Refused:\n  " + "\n  ".join(errors))
    cur = con.execute(
        "INSERT INTO runs (run_date, kind, playbook_version, regime, market_json, summary, created_at)"
        " VALUES (?,?,?,?,?,?,?)",
        (d["trade_date"], kind, v, d.get("regime"), json.dumps(d.get("market", {})), d.get("summary"), now()),
    )
    run_id = cur.lastrowid
    def insert(c, is_control=0):
        con.execute(
            """INSERT OR REPLACE INTO candidates (run_id, trade_date, playbook_version, ticker, exchange, region,
               sector, catalyst_type, catalyst, gap_pct, atr_pct, prev_close, fundamentals_json, gate_passed,
               intraday_score, selected, reject_reason, entry_type, entry, stop, t1, t2, confidence,
               fallback_level, thesis, is_control, costs_pct)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (run_id, d["trade_date"], v, c["ticker"].upper(), c["exchange"], c["region"], c.get("sector"),
             c.get("catalyst_type"), c.get("catalyst"), c.get("gap_pct"), c.get("atr_pct"), c.get("prev_close"),
             json.dumps(c.get("fundamentals", {})), int(bool(c.get("gate_passed"))), c.get("intraday_score"),
             int(bool(c.get("selected"))), c.get("reject_reason"), c.get("entry_type"), c.get("entry"),
             c.get("stop"), c.get("t1"), c.get("t2"), c.get("confidence"), c.get("fallback_level"),
             c.get("thesis"), is_control, costs_pct_for(c["region"], s, c.get("costs_pct"))),
        )

    n = 0
    for c in d.get("candidates", []):
        insert(c)
        n += 1
    # Control group: one RANDOM gate-passing stock that was NOT picked, traded mechanically (buy at the open,
    # 1x ATR stop). Chosen by code, not by Claude, so it measures whether the selection adds value.
    # Picks are excluded so the control never duplicates a pick (that would compare a stock with itself).
    pool = [c for c in d.get("candidates", [])
            if c.get("gate_passed") and c.get("atr_pct") and not c.get("selected")]
    control = None
    has_control = con.execute("SELECT 1 FROM candidates WHERE trade_date = ? AND is_control = 1",
                              (d["trade_date"],)).fetchone()
    if pool and not has_control:
        ctl = dict(random.Random(d["trade_date"]).choice(pool))
        ctl.update(selected=False, reject_reason="control", entry_type="open", entry=None, stop=None, t1=None,
                   t2=None, confidence=None, fallback_level=None, thesis=None)
        insert(ctl, is_control=1)
        control = ctl["ticker"].upper()
    con.commit()
    ctl_msg = control or ("already set this morning" if has_control else "none (no ATR data)")
    print(f"Logged {kind} run {run_id} ({v}): {n} candidates, {len(picks)} picks, control = {ctl_msg}")


def cmd_revise(path):
    """JSON: [{candidate_id, action: "update"|"cancel", entry?, stop?, t1?, t2?, entry_type?, reason}]
    Midday changes to today's unscored picks. Updates must still pass every pick check (incl. costs).
    A cancelled pick becomes a reject ('cancelled-midday'), so the filter audit shows if cancelling helped."""
    con = connect()
    _, s = current_version(con)
    for r in load_json(path):
        c = con.execute("""SELECT c.* FROM candidates c LEFT JOIN outcomes o USING (candidate_id)
                           WHERE c.candidate_id = ? AND c.selected = 1 AND o.candidate_id IS NULL""",
                        (r["candidate_id"],)).fetchone()
        if not c:
            print(f"skip {r['candidate_id']}: not an open, unscored pick")
            continue
        c = dict(c)
        old = {k: c[k] for k in ("entry_type", "entry", "stop", "t1", "t2")}
        if r["action"] == "cancel":
            con.execute("UPDATE candidates SET selected = 0, reject_reason = 'cancelled-midday' WHERE candidate_id = ?",
                        (c["candidate_id"],))
            new = None
        else:
            new = {k: r.get(k, c[k]) for k in old}
            errs = pick_errors({**c, **new, "gate_passed": c["gate_passed"]}, s)
            if errs:
                print("refused: " + "; ".join(errs))
                continue
            con.execute("UPDATE candidates SET entry_type=?, entry=?, stop=?, t1=?, t2=? WHERE candidate_id=?",
                        (new["entry_type"], new["entry"], new["stop"], new["t1"], new["t2"], c["candidate_id"]))
        con.execute("INSERT INTO revisions (candidate_id, revised_at, action, old_json, new_json, reason)"
                    " VALUES (?,?,?,?,?,?)", (c["candidate_id"], now(), r["action"], json.dumps(old),
                                              json.dumps(new) if new else None, r.get("reason")))
        print(f"{c['ticker']}: {r['action']} recorded")
    con.commit()


def cmd_today(trade_date=None):
    """Today's picks and control with their current plans (for the midday run)."""
    con = connect()
    d = trade_date or date.today().isoformat()
    rows = con.execute("""SELECT candidate_id, ticker, exchange, region, selected, is_control, entry_type, entry, stop,
                                 t1, t2, confidence, costs_pct, reject_reason FROM candidates
                          WHERE trade_date = ? AND (selected = 1 OR is_control = 1 OR reject_reason = 'cancelled-midday')
                          ORDER BY region, candidate_id""", (d,)).fetchall()
    print(json.dumps([dict(r) for r in rows], indent=2))


def cmd_pending(days=7):
    """Candidates without an outcome from the last `days` calendar days (older ones stay unscored)."""
    con = connect()
    rows = con.execute(
        """SELECT c.candidate_id, c.trade_date, c.ticker, c.exchange, c.region, c.selected,
                  c.entry IS NOT NULL AS has_plan, c.reject_reason, c.is_control
           FROM candidates c LEFT JOIN outcomes o USING (candidate_id)
           WHERE o.candidate_id IS NULL AND c.trade_date >= date('now', ?)
           ORDER BY c.trade_date, c.selected DESC, has_plan DESC""", (f"-{int(days)} days",)
    ).fetchall()
    print(json.dumps([dict(r) for r in rows], indent=2))


def score_trade(c, o, s=None):
    """Deterministic, conservative scoring from daily OHLC (+ optional first_hit), net of costs."""
    res = score_gross(c, o, s or DEFAULT_SETTINGS)
    if res["r_gross"] is not None and res["filled"]:
        risk = res["plan"]["entry"] - res["plan"]["stop"]
        res["cost_r"] = round(res["fill_price"] * (c.get("costs_pct") or 0) / 100 / risk, 2)
        res["r_multiple"] = round(res["r_gross"] - res["cost_r"], 2)
    elif res["r_gross"] is not None:
        res["cost_r"], res["r_multiple"] = 0.0, res["r_gross"]
    return res


def score_gross(c, o, s):
    res = {"filled": None, "fill_price": None, "outcome": "Unscored", "r_gross": None, "r_multiple": None,
           "cost_r": None, "ambiguous": 0, "plan": None}
    if c["entry_type"] == "open":  # control trade: mechanical plan from the open and ATR
        if not c.get("atr_pct"):
            return res
        risk = o["open"] * c["atr_pct"] / 100
        c = dict(c, entry=o["open"], stop=o["open"] - risk, t1=o["open"] + s["t1_r"] * risk,
                 t2=o["open"] + s["t2_r"] * risk)
    if c["entry"] is None or c["stop"] is None:
        return res
    entry, stop, t1, t2 = c["entry"], c["stop"], c["t1"], c["t2"]
    res["plan"] = {"entry": entry, "stop": stop, "t1": t1, "t2": t2}
    risk = entry - stop
    if risk <= 0:
        return res
    if c["entry_type"] == "open":
        filled, fill = True, o["open"]
    elif c["entry_type"] == "limit":
        filled = o["low"] <= entry
        fill = min(entry, o["open"]) if filled else None
    else:  # breakout buy-stop
        filled = o["high"] >= entry
        fill = max(entry, o["open"]) if filled else None
    res["filled"] = int(filled)
    if not filled:
        res.update(outcome="No fill", r_gross=0.0)
        return res
    res["fill_price"] = fill
    hit_stop = o["low"] <= stop
    hit_t1 = t1 is not None and o["high"] >= t1
    hit_t2 = t2 is not None and o["high"] >= t2
    if hit_stop and hit_t1:
        if o.get("first_hit") == "target":
            hit_stop = False
        else:  # unknown order or stop first -> assume the stop (never flatter results)
            res["ambiguous"] = int(o.get("first_hit") is None)
            hit_t1 = hit_t2 = False
    if hit_stop:
        res.update(outcome="Stop", r_gross=round((stop - fill) / risk, 2))
    elif hit_t2:
        res.update(outcome="T2", r_gross=round(((t1 - fill) + (t2 - fill)) / 2 / risk, 2))
    elif hit_t1:  # half at T1, half at the close (time stop)
        res.update(outcome="T1", r_gross=round(((t1 - fill) + (o["close"] - fill)) / 2 / risk, 2))
    else:
        res.update(outcome="Time exit", r_gross=round((o["close"] - fill) / risk, 2))
    return res


def cmd_score(path):
    """JSON: [{candidate_id, open, high, low, close, first_hit?, index_return_pct?, post_mortem?, data_source}]"""
    con = connect()
    _, s = current_version(con)
    out = []
    for o in load_json(path):
        c = con.execute("SELECT * FROM candidates WHERE candidate_id = ?", (o["candidate_id"],)).fetchone()
        if not c:
            print(f"skip: no candidate {o['candidate_id']}")
            continue
        if not (o["low"] <= min(o["open"], o["close"]) and o["high"] >= max(o["open"], o["close"])):
            print(f"skip {c['ticker']}: OHLC inconsistent {o}")
            continue
        r = score_trade(dict(c), o, s)
        if r["plan"] and c["entry_type"] == "open":   # store the mechanical plan for transparency
            con.execute("UPDATE candidates SET entry=?, stop=?, t1=?, t2=? WHERE candidate_id=?",
                        (round(r["plan"]["entry"], 4), round(r["plan"]["stop"], 4), round(r["plan"]["t1"], 4),
                         round(r["plan"]["t2"], 4), c["candidate_id"]))
        otc = round((o["close"] / o["open"] - 1) * 100, 2)
        dr = round((o["close"] / c["prev_close"] - 1) * 100, 2) if c["prev_close"] else None
        con.execute(
            """INSERT OR REPLACE INTO outcomes (candidate_id, open, high, low, close, first_hit, index_return_pct,
               filled, fill_price, outcome, r_multiple, r_gross, cost_r, ambiguous, open_to_close_pct,
               day_return_pct, post_mortem, data_source, scored_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (c["candidate_id"], o["open"], o["high"], o["low"], o["close"], o.get("first_hit"),
             o.get("index_return_pct"), r["filled"], r["fill_price"], r["outcome"], r["r_multiple"], r["r_gross"],
             r["cost_r"], r["ambiguous"], otc, dr, o.get("post_mortem"), o.get("data_source"), now()),
        )
        r.pop("plan", None)
        out.append({"ticker": c["ticker"], "selected": c["selected"], "control": c["is_control"], **r,
                    "open_to_close_pct": otc})
    con.commit()
    print(json.dumps(out, indent=2))


# ---- Stats -------------------------------------------------------------------
def _trades(con, selected=1, control=0):
    return [dict(r) for r in con.execute(
        """SELECT c.*, o.*, r.regime, strftime('%w', c.trade_date) AS dow
           FROM candidates c JOIN outcomes o USING (candidate_id) JOIN runs r USING (run_id)
           WHERE c.selected = ? AND c.is_control = ? AND o.filled = 1 AND o.r_multiple IS NOT NULL
           ORDER BY c.trade_date, c.candidate_id""", (selected, control))]


def summarise(rs):
    if not rs:
        return {"n": 0, "win_rate": None, "avg_r": None, "total_r": None}
    R = [t["r_multiple"] for t in rs]
    return {"n": len(R), "win_rate": round(sum(r > 0 for r in R) / len(R), 3),
            "avg_r": round(mean(R), 3), "total_r": round(sum(R), 2)}


def welch_t(a, b):
    if len(a) < 2 or len(b) < 2:
        return 0.0
    va, vb = stdev(a) ** 2 / len(a), stdev(b) ** 2 / len(b)
    return (mean(a) - mean(b)) / ((va + vb) ** 0.5) if va + vb > 0 else 0.0


def gap_band(g):
    if g is None:
        return "unknown"
    return "<1%" if g < 1 else "1-2%" if g < 2 else "2-4%" if g < 4 else "4%+"


SEGMENTS = {
    "region": lambda t: t["region"],
    "regime": lambda t: t["regime"],
    "catalyst": lambda t: t["catalyst_type"],
    "confidence": lambda t: t["confidence"],
    "gap": lambda t: gap_band(t["gap_pct"]),
    "entry": lambda t: t["entry_type"],
    "weekday": lambda t: ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"][int(t["dow"])],
    "version": lambda t: t["playbook_version"],
}


def compute_stats(con):
    picks = _trades(con, 1)
    shadows = _trades(con, 0)
    controls = _trades(con, 0, control=1)
    R = [t["r_multiple"] for t in picks]
    streak = worst = 0
    for r in R:
        streak = streak + 1 if r <= 0 else 0
        worst = max(worst, streak)
    logged = con.execute("SELECT COUNT(*) FROM candidates WHERE selected = 1").fetchone()[0]
    nofill = con.execute("""SELECT COUNT(*) FROM candidates c JOIN outcomes o USING (candidate_id)
                            WHERE c.selected = 1 AND o.filled = 0""").fetchone()[0]
    amb = sum(t["ambiguous"] for t in picks)
    idx = [t["index_return_pct"] for t in picks if t["index_return_pct"] is not None]
    seg = {}
    for name, f in SEGMENTS.items():
        groups = {}
        for t in picks:
            groups.setdefault(f(t) or "unknown", []).append(t)
        seg[name] = {k: summarise(v) for k, v in sorted(groups.items())}
    # Filter audit: how did rejected stocks do, by reason?
    audit = {}
    for r in con.execute(
        """SELECT c.reject_reason AS reason, COUNT(*) AS n, AVG(o.open_to_close_pct) AS avg_otc,
                  AVG(CASE WHEN o.filled = 1 THEN o.r_multiple END) AS shadow_avg_r,
                  SUM(CASE WHEN o.filled = 1 THEN 1 ELSE 0 END) AS shadow_n
           FROM candidates c JOIN outcomes o USING (candidate_id)
           WHERE c.selected = 0 AND c.is_control = 0 GROUP BY c.reject_reason"""):
        audit[r["reason"] or "unspecified"] = {
            "n": r["n"], "avg_open_to_close_pct": round(r["avg_otc"], 2) if r["avg_otc"] is not None else None,
            "shadow_trades": r["shadow_n"],
            "shadow_avg_r": round(r["shadow_avg_r"], 3) if r["shadow_avg_r"] is not None else None}
    pick_otc = con.execute("""SELECT AVG(o.open_to_close_pct) FROM candidates c JOIN outcomes o USING (candidate_id)
                              WHERE c.selected = 1""").fetchone()[0]
    sp, sc = summarise(picks), summarise(controls)
    costs = [t["cost_r"] for t in picks if t["cost_r"] is not None]
    gross = [t["r_gross"] for t in picks if t["r_gross"] is not None]
    return {
        "control": {**sc, "picks_minus_control_r": round(sp["avg_r"] - sc["avg_r"], 3)
                    if sp["avg_r"] is not None and sc["avg_r"] is not None else None},
        "overall": {"picks_logged": logged, "no_fills": nofill, **sp,
                    "avg_r_before_costs": round(mean(gross), 3) if gross else None,
                    "avg_cost_r": round(mean(costs), 3) if costs else None,
                    "max_losing_streak": worst, "ambiguous_scored_as_stop": amb,
                    "avg_index_return_pct_on_trade_days": round(mean(idx), 2) if idx else None,
                    "picks_avg_open_to_close_pct": round(pick_otc, 2) if pick_otc is not None else None},
        "segments": seg,
        "shadow_plans": summarise(shadows),
        "filter_audit": audit,
    }


def cmd_stats(as_json):
    s = compute_stats(connect())
    if as_json:
        print(json.dumps(s, indent=2))
    else:
        print(render_scorecard(s))


def fmt(x, pct=False):
    if x is None:
        return "–"
    return f"{x * 100:.0f}%" if pct else f"{x:+.2f}" if isinstance(x, float) else str(x)


def render_scorecard(s):
    o = s["overall"]
    lines = ["| Measure | Value |", "|---|---|",
             f"| Picks logged | {o['picks_logged']} |", f"| Filled trades | {o['n']} |",
             f"| No fills | {o['no_fills']} |", f"| Win rate | {fmt(o['win_rate'], True)} |",
             f"| Average R after costs (expectancy) | {fmt(o['avg_r'])} |",
             f"| Average R before costs | {fmt(o['avg_r_before_costs'])} |",
             f"| Average cost per trade (R) | {fmt(o['avg_cost_r'])} |",
             f"| Total R after costs | {fmt(o['total_r'])} |",
             f"| Random control: trades / avg R | {s['control']['n']} / {fmt(s['control']['avg_r'])} |",
             f"| Picks minus random control (R) | {fmt(s['control']['picks_minus_control_r'])} |",
             f"| Max losing streak | {o['max_losing_streak']} |",
             f"| Ambiguous days scored as stop | {o['ambiguous_scored_as_stop']} |",
             f"| Picks avg open→close % | {fmt(o['picks_avg_open_to_close_pct'])} |",
             f"| Index avg on trade days % | {fmt(o['avg_index_return_pct_on_trade_days'])} |", ""]
    seg_rows = [f"| {name}: {k} | {v['n']} | {fmt(v['win_rate'], True)} | {fmt(v['avg_r'])} |"
                for name, groups in s["segments"].items() for k, v in groups.items()]
    lines += (["| Segment | Trades | Win rate | Avg R |", "|---|---|---|---|"] + seg_rows) if seg_rows \
        else ["_No segment data yet._"]
    lines += ["", "**Filter audit (rejected stocks)**", ""]
    audit = [f"| {k} | {v['n']} | {fmt(v['avg_open_to_close_pct'])} | {v['shadow_trades']} | {fmt(v['shadow_avg_r'])} |"
             for k, v in s["filter_audit"].items()]
    lines += (["| Reject reason | Stocks | Avg open→close % | Shadow trades | Shadow avg R |", "|---|---|---|---|---|"]
              + audit) if audit else ["_No rejected stocks scored yet._"]
    return "\n".join(lines)


# ---- Learning ----------------------------------------------------------------
def compute_proposals(con):
    v, settings = current_version(con)
    picks = _trades(con, 1)
    proposals, forming = [], []
    if len(picks) < MIN_TRADES_TUNE:
        return {"version": v, "filled_trades": len(picks), "proposals": [], "system_alert": None, "forming": [],
                "note": f"Not enough evidence yet: {len(picks)}/{MIN_TRADES_TUNE} filled trades."}
    for name, f in SEGMENTS.items():
        if name in ("version", "weekday"):   # weekday patterns are almost always noise
            continue
        groups = {}
        for t in picks:
            groups.setdefault(f(t) or "unknown", []).append(t)
        for k, ts in groups.items():
            rest = [t for t in picks if (f(t) or "unknown") != k]
            if len(ts) < MIN_TRADES_TUNE or len(rest) < MIN_TRADES_TUNE:
                if len(ts) >= 3 and rest:
                    a0, b0 = summarise(ts), summarise(rest)
                    if abs(a0["avg_r"] - b0["avg_r"]) >= MIN_EDGE_R:
                        forming.append({"segment": f"{name}:{k}", "trades": len(ts), "needed": MIN_TRADES_TUNE,
                                        "avg_r": a0["avg_r"], "rest_avg_r": b0["avg_r"]})
                continue
            a, b = summarise(ts), summarise(rest)
            edge = a["avg_r"] - b["avg_r"]
            t = welch_t([x["r_multiple"] for x in ts], [x["r_multiple"] for x in rest])
            if abs(edge) < MIN_EDGE_R or abs(t) < MIN_T_STAT:
                continue
            if edge > 0 and a["avg_r"] <= 0:   # only favour segments that actually make money
                continue
            setup_level = name in ("catalyst", "entry") and a["avg_r"] < 0
            needed = MIN_TRADES_SETUP if setup_level else MIN_TRADES_TUNE
            proposals.append({
                "segment": f"{name}:{k}",
                "direction": "favour" if edge > 0 else "restrict",
                "segment_stats": a, "rest_stats": b, "edge_r": round(edge, 3), "t_stat": round(t, 2),
                "evidence_ok": len(ts) >= needed, "min_trades_needed": needed,
                "suggestion": (f"Favour {name} '{k}' (e.g. allow higher rank / confidence)" if edge > 0 else
                               f"Restrict {name} '{k}' (e.g. max 1 pick, require score >= 7, or avoid)"),
            })
    # Filter audit: rejected-but-would-have-won patterns (never loosens the safety gate)
    for reason, d in compute_stats(con)["filter_audit"].items():
        overall = summarise(picks)["avg_r"]
        if d["shadow_trades"] and d["shadow_trades"] >= MIN_TRADES_SETUP and d["shadow_avg_r"] is not None \
                and d["shadow_avg_r"] - overall >= MIN_EDGE_R:
            proposals.append({
                "segment": f"reject:{reason}", "direction": "filter-audit",
                "shadow_avg_r": d["shadow_avg_r"], "picks_avg_r": overall, "shadow_trades": d["shadow_trades"],
                "evidence_ok": not reason.startswith("gate:"),
                "suggestion": ("Safety-gate rejects outperformed. Gate is protected: report to Amith, do not loosen."
                               if reason.startswith("gate:") else
                               f"Rejects for '{reason}' outperformed picks: consider loosening that intraday filter one step."),
            })
    proposals.sort(key=lambda p: (not p["evidence_ok"], -abs(p.get("edge_r", 0))))
    overall = summarise(picks)
    alert = []
    if len(picks) >= SYSTEM_ALERT_TRADES and overall["avg_r"] < 0:
        alert.append(f"SYSTEM ALERT: after {len(picks)} filled trades the expectancy after costs is "
                     f"{overall['avg_r']:+.2f}R. The strategy is losing money; stay on paper trading.")
    ctl = summarise(_trades(con, 0, control=1))
    if len(picks) >= SYSTEM_ALERT_TRADES and ctl["n"] >= 20 and overall["avg_r"] <= ctl["avg_r"]:
        alert.append(f"SYSTEM ALERT: picks ({overall['avg_r']:+.2f}R) are not beating the random control group "
                     f"({ctl['avg_r']:+.2f}R over {ctl['n']} trades). The stock selection is not adding value yet.")
    alert = " ".join(alert) or None
    forming.sort(key=lambda f: -f["trades"])
    return {"version": v, "filled_trades": len(picks), "overall": overall, "system_alert": alert,
            "proposals": proposals, "forming": forming[:8]}


def cmd_propose():
    print(json.dumps(compute_proposals(connect()), indent=2))


def cmd_apply_change(path):
    """JSON: {from_proposal: "<segment from `propose`>", setting, new_value, rationale}
    setting may be a top-level key, or 'segment_rules.<segment>' to add a learned rule.
    The evidence is taken from the database, never from the caller."""
    d = load_json(path)
    con = connect()
    props = {p["segment"]: p for p in compute_proposals(con)["proposals"]}
    prop = props.get(d.get("from_proposal"))
    if not prop:
        sys.exit(f"Refused: '{d.get('from_proposal')}' is not a current proposal. Run `propose` first.")
    if not prop["evidence_ok"]:
        sys.exit(f"Refused: proposal '{prop['segment']}' does not meet the evidence threshold yet.")
    d["evidence"] = {k: prop[k] for k in ("segment_stats", "rest_stats", "edge_r", "t_stat",
                                          "shadow_avg_r", "picks_avg_r", "shadow_trades") if k in prop}
    d["evidence"]["n"] = prop.get("segment_stats", {}).get("n") or prop.get("shadow_trades", 0)
    today = date.today().isoformat()
    if con.execute("SELECT 1 FROM changes WHERE change_date = ?",
                   (today,)).fetchone():
        sys.exit("Refused: one change per day is already used.")
    v, s = current_version(con)
    key, new = d["setting"], d["new_value"]
    if key.startswith("segment_rules."):
        seg = key.split(".", 1)[1]
        old = s["segment_rules"].get(seg)
        s["segment_rules"][seg] = new
    else:
        if key not in s:
            sys.exit(f"Refused: unknown setting {key}")
        old = s[key]
        rule = PROTECTED.get(key)
        if rule == "lock" or (rule == "up" and new < old) or (rule == "down" and new > old):
            sys.exit(f"Refused: {key} is a guardrail and may only move {rule} (old={old}, new={new}).")
        s[key] = new
    ev = d.get("evidence", {})
    if ev.get("n", 0) < MIN_TRADES_TUNE:
        sys.exit(f"Refused: evidence n={ev.get('n', 0)} is below {MIN_TRADES_TUNE} trades.")
    nv = next_version(v)
    con.execute("UPDATE playbook_versions SET is_current = 0")
    con.execute("INSERT INTO playbook_versions VALUES (?,?,?,?,?,1)", (nv, today, v, json.dumps(s), d.get("rationale")))
    con.execute(
        "INSERT INTO changes (change_date, from_version, to_version, setting, old_value, new_value, evidence_json,"
        " review_after_trades) VALUES (?,?,?,?,?,?,?,?)",
        (today, v, nv, key, json.dumps(old), json.dumps(new), json.dumps(ev), REVIEW_AFTER))
    con.execute("INSERT INTO observations (obs_date, playbook_version, kind, status, text, evidence_json)"
                " VALUES (?,?,?,?,?,?)", (today, nv, "lesson", "confirmed",
                                          d.get("obs_text") or d.get("rationale") or f"{key} -> {new}", json.dumps(ev)))
    con.commit()
    print(f"Applied {key}: {old} -> {new}. Playbook {v} -> {nv}. Review after {REVIEW_AFTER} trades.")


def cmd_reviews():
    con = connect()
    out = []
    for ch in con.execute("SELECT * FROM changes WHERE review_result IS NULL ORDER BY change_id"):
        after = [t for t in _trades(con, 1) if t["playbook_version"] == ch["to_version"]]
        before = [t for t in _trades(con, 1) if t["playbook_version"] == ch["from_version"]][-max(len(after), REVIEW_AFTER):]
        a, b = summarise(after), summarise(before)
        due = a["n"] >= ch["review_after_trades"]
        rec = None
        if due and a["avg_r"] is not None and b["avg_r"] is not None:
            rec = "keep" if a["avg_r"] >= b["avg_r"] else "revert"
        out.append({"change_id": ch["change_id"], "setting": ch["setting"], "from": ch["from_version"],
                    "to": ch["to_version"], "due": due, "trades_since": a["n"], "after": a, "before": b,
                    "recommendation": rec})
    print(json.dumps(out, indent=2))


def cmd_review(change_id, decision):
    con = connect()
    ch = con.execute("SELECT * FROM changes WHERE change_id = ?", (int(change_id),)).fetchone()
    if not ch or ch["review_result"]:
        sys.exit("No open change with that id.")
    today = date.today().isoformat()
    con.execute("UPDATE changes SET review_result = ?, reviewed_at = ? WHERE change_id = ?",
                ("kept" if decision == "keep" else "reverted", today, ch["change_id"]))
    if decision == "revert":
        v, s = current_version(con)
        key, old = ch["setting"], json.loads(ch["old_value"])
        if key.startswith("segment_rules."):
            seg = key.split(".", 1)[1]
            s["segment_rules"].pop(seg, None) if old is None else s["segment_rules"].__setitem__(seg, old)
        else:
            s[key] = old
        nv = next_version(v)
        con.execute("UPDATE playbook_versions SET is_current = 0")
        con.execute("INSERT INTO playbook_versions VALUES (?,?,?,?,?,1)",
                    (nv, today, v, json.dumps(s), f"Revert change {ch['change_id']} ({key})"))
        con.execute("INSERT INTO observations (obs_date, playbook_version, kind, status, text) VALUES (?,?,?,?,?)",
                    (today, nv, "lesson", "rejected", f"Reverted {key} -> {old}: results got worse"))
        print(f"Reverted {key} to {old}. Playbook {v} -> {nv}.")
    else:
        print(f"Kept change {ch['change_id']} ({ch['setting']}).")
    con.commit()


def cmd_observe(path):
    """JSON: {kind: pattern|lesson|note|filter-audit, text, status?, evidence?}"""
    d = load_json(path)
    con = connect()
    v, _ = current_version(con)
    con.execute("INSERT INTO observations (obs_date, playbook_version, kind, status, text, evidence_json)"
                " VALUES (?,?,?,?,?,?)", (date.today().isoformat(), v, d["kind"], d.get("status", "watching"),
                                          d["text"], json.dumps(d.get("evidence", {}))))
    con.commit()
    print("Observation saved.")


def cmd_dashboard():
    con = connect()
    v, s = current_version(con)
    st = compute_stats(con)
    out = [f"_Generated {now()} from the database. Playbook **{v}**._", "", "## Scorecard", "", render_scorecard(st),
           "", "## Current settings", "", "| Setting | Value |", "|---|---|"]
    for k, val in s.items():
        lock = " 🔒" if k in PROTECTED else ""
        out.append(f"| {k}{lock} | {json.dumps(val) if isinstance(val, (list, dict)) else val} |")
    out += ["", "## Recent trades (last 15)", ""]
    hdr = ["| Date | Ticker | Region | Catalyst | Conf | Entry | Stop | Outcome | R |", "|---|---|---|---|---|---|---|---|---|"]
    rows = []
    for r in con.execute(
        """SELECT c.trade_date, c.ticker, c.region, c.catalyst_type, c.confidence, c.entry, c.stop, o.outcome,
                  o.r_multiple, o.ambiguous FROM candidates c LEFT JOIN outcomes o USING (candidate_id)
           WHERE c.selected = 1 ORDER BY c.trade_date DESC, c.candidate_id DESC LIMIT 15"""):
        oc = (r["outcome"] or "Pending") + (" (ambiguous)" if r["ambiguous"] else "")
        rows.append(f"| {r['trade_date']} | {r['ticker']} | {r['region']} | {r['catalyst_type'] or '–'} | "
                    f"{r['confidence'] or '–'} | {r['entry']} | {r['stop']} | {oc} | {fmt(r['r_multiple'])} |")
    out += (hdr + rows) if rows else ["_No trades yet._"]
    out += ["", "## Change log", ""]
    ch = [f"| {r['change_date']} | {r['from_version']}→{r['to_version']} | {r['setting']} | "
          f"{r['old_value']} → {r['new_value']} | {r['review_result'] or 'open'} |"
          for r in con.execute("SELECT * FROM changes ORDER BY change_id DESC")]
    out += (["| Date | Version | Setting | Old → New | Review |", "|---|---|---|---|---|"] + ch) if ch \
        else ["_No changes yet (v1.0 starting settings)._"]
    out += ["", "## Lessons & patterns", ""]
    obs = con.execute("SELECT * FROM observations ORDER BY obs_id DESC LIMIT 20").fetchall()
    out += [f"- {o['obs_date']} [{o['kind']}, {o['status']}] {o['text']}" for o in obs] or ["_None yet._"]
    print("\n".join(out))


def cmd_export_csv():
    con = connect()
    os.makedirs(os.path.join(HERE, "exports"), exist_ok=True)
    for (t,) in con.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"):
        cur = con.execute(f"SELECT * FROM {t}")
        with open(os.path.join(HERE, "exports", f"{t}.csv"), "w", newline="") as f:
            w = csv.writer(f)
            w.writerow([c[0] for c in cur.description])
            w.writerows(cur.fetchall())
    print("Exported CSVs to exports/")


def main(argv):
    if not argv:
        sys.exit(__doc__)
    cmd, args = argv[0], argv[1:]
    table = {
        "init": lambda: cmd_init(), "settings": lambda: cmd_settings(),
        "log-morning": lambda: cmd_log_morning(args[0]),
        "log-midday": lambda: cmd_log_morning(args[0], kind="midday"),
        "revise": lambda: cmd_revise(args[0]), "today": lambda: cmd_today(args[0] if args else None),
        "pending": lambda: cmd_pending(args[0] if args else 7),
        "score": lambda: cmd_score(args[0]), "stats": lambda: cmd_stats("--json" in args),
        "propose": lambda: cmd_propose(), "apply-change": lambda: cmd_apply_change(args[0]),
        "reviews": lambda: cmd_reviews(), "review": lambda: cmd_review(args[0], args[1]),
        "observe": lambda: cmd_observe(args[0]), "dashboard": lambda: cmd_dashboard(),
        "export-csv": lambda: cmd_export_csv(),
    }
    if cmd not in table:
        sys.exit(__doc__)
    table[cmd]()


if __name__ == "__main__":
    main(sys.argv[1:])
