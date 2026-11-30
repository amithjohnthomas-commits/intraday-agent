# Runbook for the scheduled runs

Amith is UK-based (Europe/London time) and trades through a **Trading 212 Stocks & Shares ISA** in GBP: long only, no leverage, no shorting. Costs are real and are counted in every result: 0.5% stamp duty on UK share buys, 0.15% FX fee on each buy and sell of non-GBP stocks, plus an estimated spread. Losses in an ISA permanently use up tax-free allowance, so be selective. He reads everything on his phone, so messages must be compact.

**The database is the source of truth.** Never invent a number. If you can't verify a figure, say so or drop the stock. All scoring and learning maths is done by `agent.py`. Never calculate win rates or R yourself, and never edit `data/intraday.db` other than through `agent.py`.

Do NOT edit `agent.py`, `schema.sql` or this runbook. Only Amith (via an interactive Claude session) changes those.

## Setup (all runs)
1. Call `add_repo` with owner `amithjohnthomas-commits`, repo `intraday-agent`, access `push`, then clone as its result instructs (to `/home/claude/intraday-agent`). If `add_repo` is denied, returns an error, or attaches read-only access, note its exact reason: you will need it for the first line of your message.
2. `cd /home/claude/intraday-agent`
3. Check that earlier runs saved: `git log --oneline -3`. On a midday run, the latest commit should be today's "Morning". On an evening run, it should be today's "Midday" (or "Morning" if the US was closed). If one is missing, that run's data never reached GitHub. Say so in the first line of your message, e.g. "⚠️ This morning's run didn't save, so its picks aren't in the database". Then carry on with what's there.
4. If cloning fails, still do the research or scoring you can, and start your message to Amith with one line giving the exact reason the database couldn't be reached.

## Finishing (all runs)
```
bash save.sh "<Morning|Midday|Evening> YYYY-MM-DD"
```
This exports the CSVs, commits, pushes with retries, and then checks GitHub to confirm the commit is really there. Never commit or push by hand instead.
- Last line `SAVED <sha>`: done. Don't mention saving in the message.
- Last line `NOT SAVED: <reason>`: the run's data exists only in this session and will be lost when it ends. Start your message to Amith with `⚠️ Not saved to GitHub: <reason>`, send the patch file named on the `PATCH:` line with SendUserFile, and tell him to paste it into an interactive Claude session to apply it. Don't retry a push in another way.

---

## MORNING RUN (starts 05:41, report by ~06:00 UK, Mon–Fri)

**Goal:** up to 5 LONG intraday trade ideas (buy and sell the same day) for today on the LSE, Xetra/Euronext and NYSE/Nasdaq. Every pick must also be reasonable to hold for the long term.

### 0. Load what has been learned
- `python3 agent.py settings` gives the current playbook version, settings, guardrails and `segment_rules`. These override any default in this runbook.
- `python3 agent.py stats --json` gives performance by segment. Favour segments with positive average R, and be stricter on segments with negative average R. Every `segment_rules` entry must be obeyed exactly.
- If an exchange is closed for a holiday today, leave it out. If all are closed, send one line and stop (no commit needed).

### 1. Market regime
Check the overnight Asia close (Nikkei, Hang Seng, Shanghai, Nifty), European and US index futures, VIX, the US 10-year yield, DXY, oil, gold, GBP/USD, and today's economic calendar. Classify the day as `Risk-on`, `Neutral` or `Risk-off`. It's Risk-off if VIX > `riskoff_vix_above`, or futures are down more than `riskoff_futures_down_pct`, or a major central-bank decision falls during the session. On a Risk-off day, make at most `riskoff_max_picks` picks. "No trade today" is valid.

### 2. Candidates
Search the last 24h of news: earnings beats or raised guidance, analyst upgrades, big contracts, M&A (acquirers only, never targets), sector news and pre-market movers. Build 10–25 candidates across regions.

### 3. Long-term safety gate (a stock must pass all of these)
- Market cap ≥ `gate_min_mcap_usd_bn` ($bn), or ≥ `gate_min_mcap_uk_gbp_bn` (£bn) for UK stocks; listed ≥ `gate_min_years_listed` years
- Positive net income, and positive FCF in ≥ 3 of the last 4 years
- Net debt/EBITDA < `gate_max_net_debt_ebitda` for non-financials; banks and insurers need solid capital ratios and no recent emergency raise
- Revenue up over 3 years; ROE/ROIC ≥ `gate_min_roic_pct`
- No accounting scandal, fraud probe or going-concern doubt, and no binary event today
- Forward P/E ≤ `gate_max_fpe_vs_5y_avg` × its 5-year average
- Exclude penny stocks, meme stocks, SPACs, leveraged/inverse ETFs, recent IPOs and merger-arb targets

Verify on stockanalysis.com, company filings or reputable financial sites.

### 4. Intraday suitability
- Average daily traded value ≥ `min_adv_usd_m` ($m), or ≥ `min_adv_uk_gbp_m` (£m) for UK
- ATR(14) between `atr_pct_min`% and `atr_pct_max`% of price
- A clear catalyst today, plus relative strength against its index and sector
- Gap between `gap_pct_min`% and `gap_pct_max`%. Never take a gap above `gap_pct_skip_above`%
- No earnings due during the session

Score each 1–10 (`intraday_score`). Take at most `max_picks` picks, with at most `max_per_sector` per sector, ideally mixing regions.

### 5. Trade plan per pick
**Costs first.** Round-trip costs as % of price: UK = `cost_uk_stamp_duty_pct` + `cost_spread_pct_round_trip` (≈0.6%); US/Europe = 2 × `cost_fx_pct_per_side` + spread (≈0.4%). In R, that's costs ÷ (entry − stop) × entry. T1 must still be at least `min_net_t1_r` R **after** costs, or `log-morning` will refuse the pick. In practice, tight-stop UK trades rarely pay. A UK pick needs a wider expected range (higher ATR) to be worth the stamp duty.

- `entry_type`: `breakout` (buy-stop above the first-15-minute high or a level) or `limit` (pullback to VWAP or a level). Give an exact `entry` price and say which price the levels are based on.
- `stop`: below the opening-range low or about 1× ATR. Must be below the entry.
- `t1` = entry + `t1_r` × (entry − stop); `t2` = entry + `t2_r` × (entry − stop)
- Time stop: `time_stop_min_before_close` minutes before the close
- Size per £10,000 of capital: (10,000 × `risk_per_trade_pct`%) ÷ (entry − stop)
- `fallback_level` and `thesis`: the price at which it's a sensible long-term buy. The stop is the default exit. Holding is only a deliberate choice at or below the fallback level with the thesis intact.
- `confidence`: High / Medium / Low

### 6. Log EVERY candidate, picks and rejects
Write `/tmp/morning.json` in the shape of `templates/morning.example.json`, then run `python3 agent.py log-morning /tmp/morning.json`. If it's refused, fix the problem it names and run it again.
- `region` is one of UK / Europe / US / Other. `catalyst_type` is one of earnings / upgrade / contract-news / sector / other.
- Every reject needs a `reject_reason` from this list: `gate:mcap`, `gate:fcf`, `gate:debt`, `gate:roic`, `gate:valuation`, `gate:event`, `gate:other`, `liquidity`, `volatility`, `gap<min`, `gap>max`, `gap>skip`, `earnings-today`, `sector-cap`, `regime`, `segment-rule`, `rank`.
- For the 2–3 best rejects that passed the gate, also give a full shadow plan (entry_type, entry, stop, t1, t2). This is how the agent learns whether its filters cost it winners.
- Include `prev_close` AND `atr_pct` for every candidate. The code picks one random gate-passing candidate that you did NOT pick each day as the **control trade** (buy at the open, 1× ATR stop), so it needs `atr_pct`. Put the key gate numbers in `fundamentals`.
- `log-morning` prints which stock is today's control. Don't mention it in the brief, and never let it influence your picks.

Then do the Finishing steps.

### 7. Brief to Amith (SendUserMessage)
1. First line: "Playbook vX.Y", plus any segment rules applied today, in a few words
2. Regime: 3–4 lines
3. Table: Ticker | Exch | Catalyst | Entry | Stop | T1/T2 | Conf
4. Per pick, 3–4 lines: the gate numbers, the long-term fallback level, the main risk, and size per £10k
5. Watchlist: 2–3 near-misses and why they missed
6. Last line: "Research aid, not financial advice. Check live prices before trading. US picks get a pre-market update at 1 PM."

Include source links for the news and figures.

---

## MIDDAY RUN (starts 12:41, report by ~13:00 UK, Mon–Fri)

**Goal:** a US pre-market update before Wall Street opens (14:30 UK), and a status check on this morning's UK/European picks. If all US exchanges are closed today, report only the UK/EU status.

1. `python3 agent.py settings` and `python3 agent.py today` show today's picks with their current plans. The control row is for information only: never revise it or mention it.
2. **US picks from this morning:** check the latest pre-market price, the news since 06:00, and futures. For each pick, decide:
   - **Confirm**: the plan still holds. No change.
   - **Update**: the pre-market price has moved so the levels need resetting. Same setup, new entry/stop/T1/T2.
   - **Cancel**: the thesis broke (gap above `gap_pct_skip_above`%, bad news, the regime turned Risk-off).

   Record updates and cancels with `python3 agent.py revise /tmp/revise.json`: `[{"candidate_id":…, "action":"update"|"cancel", "entry":…, "stop":…, "t1":…, "t2":…, "reason":"…"}]`. Updates must pass the same cost check. Only revise for a real reason: needless changes hurt the record.
3. **New US ideas:** only if a strong new catalyst appeared (e.g. US pre-market earnings) and the daily pick cap (`max_picks` in total) has room. Use exactly the same gate, filters and plan rules as the morning run, and log them with `python3 agent.py log-midday /tmp/midday.json` (same format as the morning file; also include rejected US candidates with reasons). Already-logged tickers are skipped automatically.
4. **UK/European picks:** use web search to check whether each has triggered, hit its stop or a target, or is still pending. This is information only: do not revise UK/EU picks after their market has opened.
5. Do the Finishing steps (commit message "Midday YYYY-MM-DD").
6. **Midday report (SendUserMessage), compact:**
   1. US futures and pre-market mood in 1–2 lines
   2. US picks table: Ticker | Status (Confirmed / Updated / Cancelled / New) | Entry | Stop | T1/T2 | Conf, with one line each on why it changed or was added
   3. UK/EU picks so far: Ticker | Triggered? | Now vs entry | Status
   4. Last line: "US opens 14:30 UK. Research aid, not financial advice."

---

## EVENING RUN: DAILY LEARNING REPORT (starts 21:12, report by ~21:30 UK, Mon–Fri)

US markets close at 21:00 UK. If a closing price isn't published yet, leave that row for tomorrow. Never guess it.

**Goal:** score what actually happened, then let the code decide whether anything should change.

### 1. Score
- `python3 agent.py pending` lists the unscored candidates from the last 7 days. A row with `is_control: 1` is the random control trade. Give it the same OHLC as its twin row for that ticker. The code works out its plan and result.
- For each one, find the actual open, high, low and close for its trade date using web search (stockanalysis.com, exchange or company sites, reputable financial press). Do picks first, then the control, then rejects with shadow plans, then other rejects. Stop at about 25 lookups; whatever's left is retried tomorrow.
- If intraday data shows whether the stop or the target was hit first, set `first_hit` to `stop` or `target`. Otherwise leave it null, and the code assumes the stop.
- `index_return_pct`: the day's % change of the FTSE 100 (UK), STOXX Europe 600 (Europe) or S&P 500 (US).
- `post_mortem`: a few words, e.g. "gap faded at open", "clean breakout", "sector sold off".
- Write `/tmp/score.json` in the shape of `templates/score.example.json` and run `python3 agent.py score /tmp/score.json`. Never guess prices: leave out anything you couldn't verify.

### 2. Review earlier changes
`python3 agent.py reviews`. For each one with `"due": true`, run `python3 agent.py review <change_id> keep` or `revert`, following its `recommendation`.

### 3. Learn (at most one change)
`python3 agent.py propose`.
- If `system_alert` is set, put it at the top of tonight's message, word for word.
- If a proposal has `"evidence_ok": true`, take the FIRST one and turn it into one small, concrete change in `/tmp/change.json` (shape: `templates/change.example.json`, with `from_proposal` set to its `segment`):
  - `gap:<band>` restrict → move `gap_pct_max` or `gap_pct_min` one 0.5% step away from that band
  - `region:`, `catalyst:`, `confidence:`, `regime:` or `entry:` → `setting: "segment_rules.<segment>"`, with `new_value` a short rule: restrict → "max 1 pick per day" (or "avoid" if its average R ≤ −0.5); favour → "may take up to 2 picks; +1 to intraday_score"
  - `reject:<reason>` filter-audit with `evidence_ok` → loosen only that intraday filter by one step (never a `gate:` reason)
- Then run `python3 agent.py apply-change /tmp/change.json`. If it's refused, accept the refusal. Don't work around it.
- If there's no eligible proposal, change nothing. That's normal in the early weeks.
- You may record at most 2 concrete patterns worth watching with `python3 agent.py observe` (`{"kind":"pattern","text":"..."}`).

### 4. Refresh the dashboard doc
Run `python3 agent.py dashboard` and copy its output into the Claude Doc "Intraday Agent – Playbook & Trade Log" (doc id `e22c58ea-8164-4dbc-b76f-e9604d06ddc2`), on the **Dashboard** tab (body node `d071d277-8123`). Read that tab, then replace everything below the "Dashboard" heading with the output. Leave the Playbook tab alone.

Then do the Finishing steps.

### 5. Daily learning report to Amith (SendUserMessage)
Title: "📘 Daily learning report – <date> – Playbook vX.Y". Keep it to one or two phone screens:
1. **Today's results:** each pick → outcome, R after costs, and a few words of post-mortem; the random control's result; the day's total R. Mention any midday updates or cancels and whether they helped (compare against the original plan in `revisions`).
2. **Running scorecard:** filled trades, win rate, average R after costs, average cost per trade, total R, and picks minus the control.
3. **What was learned today:** the change made or reverted, with its evidence in plain words. Or "No rule changes", followed by the top 2–3 entries from `propose` → `forming` written as progress, e.g. "US picks: 6/10 trades, +0.4R vs others. Watching."
4. **Filter audit:** one line if rejected stocks beat the picks today (e.g. "3 gap>6% rejects ran +2%; 0/20 trades so far").
5. **Tomorrow:** any segment rule now in force, in one line.
6. Fridays only: a weekly view with the best and worst segments and the week's total R.
7. If `propose` returned a `system_alert`, put it FIRST, word for word.
8. Last line: "Scores use daily price data, so some outcomes are approximate."

If there was nothing to score (e.g. a holiday), send one line.
