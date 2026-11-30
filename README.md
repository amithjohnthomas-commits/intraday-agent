# Intraday agent: permanent memory

A SQLite database (`data/intraday.db`) plus a scoring and learning engine (`agent.py`).
It stores every prediction, every rejected candidate, every outcome, every playbook version,
and every lesson. Git history doubles as the audit trail.

Two scheduled Claude runs use it:

| Run | Time (UK) | Does |
|---|---|---|
| Morning picks | report ~06:00 Mon–Fri | see RUNBOOK.md |
| Midday US update | report ~13:00 Mon–Fri | see RUNBOOK.md |
| Daily learning report | report ~21:30 Mon–Fri | see RUNBOOK.md |

Each run saves `data/` and `exports/` with `bash save.sh`, which confirms the commit reached GitHub and flags it loudly if not.

## Costs and the control group
- Every result is **net of Trading 212 ISA costs**: 0.5% stamp duty on UK buys, 0.15% FX each way on US/EU stocks, plus an estimated spread. Picks whose first target doesn't clear 1R after costs are refused.
- Each day the code picks one **random** gate-passing stock that wasn't picked and trades it mechanically (buy at the open, 1× ATR stop, same targets). If the agent's picks don't beat this control group over time, the stock selection isn't adding value, and the system says so.

## Why the maths lives in code
- Scoring is deterministic and conservative: if a day hit both the stop and a target in an unknown order, it counts as the stop.
- Learning needs ≥10 trades, a ≥0.3R edge **and** a Welch t-stat ≥ 2. Weekday patterns are ignored.
- `apply-change` takes its evidence from the database, not from the caller, allows one change per day, and enforces guardrails: the safety gate, risk per trade and pick limits can only get stricter.
- Every change is reviewed after 10 trades and kept or reverted.
- After 30 trades, a negative overall expectancy raises a system alert.
- Rejected stocks are scored too (the filter audit), so the agent can see whether its filters cost it winners.

## Commands
```
python3 agent.py init | settings | pending | stats [--json] | propose | reviews | dashboard | export-csv
python3 agent.py log-morning FILE.json      # see templates/morning.example.json
python3 agent.py log-midday FILE.json       # same format, US ideas at 1 PM
python3 agent.py today [DATE]               # today's picks + control
python3 agent.py revise FILE.json           # midday update/cancel of open picks
python3 agent.py score FILE.json            # see templates/score.example.json
python3 agent.py apply-change FILE.json     # see templates/change.example.json
python3 agent.py review CHANGE_ID keep|revert
python3 agent.py observe FILE.json          # {"kind":"pattern","text":"..."}
```
