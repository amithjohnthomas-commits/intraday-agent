-- Intraday agent: permanent record of every prediction, outcome, version and lesson.
PRAGMA foreign_keys = ON;

-- Every version of the playbook settings. Exactly one row has is_current = 1.
CREATE TABLE IF NOT EXISTS playbook_versions (
    version        TEXT PRIMARY KEY,          -- e.g. v1.0, v1.1
    created_at     TEXT NOT NULL,             -- ISO date
    parent_version TEXT,
    settings_json  TEXT NOT NULL,             -- full settings snapshot
    rationale      TEXT,
    is_current     INTEGER NOT NULL DEFAULT 0
);

-- One row per scheduled run (morning picks or evening review).
CREATE TABLE IF NOT EXISTS runs (
    run_id           INTEGER PRIMARY KEY AUTOINCREMENT,
    run_date         TEXT NOT NULL,           -- trading date, ISO
    kind             TEXT NOT NULL CHECK (kind IN ('morning','midday','evening')),
    playbook_version TEXT NOT NULL REFERENCES playbook_versions(version),
    regime           TEXT CHECK (regime IN ('Risk-on','Neutral','Risk-off') OR regime IS NULL),
    market_json      TEXT,                    -- VIX, futures, Asia close, calendar events...
    summary          TEXT,
    created_at       TEXT NOT NULL
);

-- Every stock considered: picks AND rejects (rejects let the agent audit its own filters).
CREATE TABLE IF NOT EXISTS candidates (
    candidate_id     INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id           INTEGER NOT NULL REFERENCES runs(run_id),
    trade_date       TEXT NOT NULL,
    playbook_version TEXT NOT NULL,
    ticker           TEXT NOT NULL,
    exchange         TEXT NOT NULL,
    region           TEXT NOT NULL CHECK (region IN ('UK','Europe','US','Other')),
    sector           TEXT,
    catalyst_type    TEXT,                    -- earnings / upgrade / contract-news / sector / other
    catalyst         TEXT,
    gap_pct          REAL,                    -- pre-market / indicated gap
    atr_pct          REAL,
    prev_close       REAL,
    fundamentals_json TEXT,                   -- mcap, ND/EBITDA, ROIC, fwd P/E vs 5y avg, FCF history
    gate_passed      INTEGER NOT NULL,        -- long-term safety gate
    intraday_score   REAL,                    -- 1-10
    selected         INTEGER NOT NULL,        -- 1 = a pick sent to Amith
    reject_reason    TEXT,                    -- e.g. 'gate:debt', 'gap>6%', 'liquidity', 'sector cap', 'rank'
    -- Trade plan (required for picks; optional "shadow" plan for near-miss rejects)
    entry_type       TEXT CHECK (entry_type IN ('breakout','limit','open') OR entry_type IS NULL),
    entry            REAL,
    stop             REAL,
    t1               REAL,
    t2               REAL,
    confidence       TEXT CHECK (confidence IN ('High','Medium','Low') OR confidence IS NULL),
    fallback_level   REAL,
    thesis           TEXT,
    is_control       INTEGER NOT NULL DEFAULT 0,  -- 1 = random control trade (buy at open, 1x ATR stop)
    costs_pct        REAL                         -- round-trip costs as % of price (stamp duty, FX, spread)
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_cand ON candidates(trade_date, ticker, exchange, is_control);

-- What actually happened, for every candidate (picks and rejects).
CREATE TABLE IF NOT EXISTS outcomes (
    candidate_id   INTEGER PRIMARY KEY REFERENCES candidates(candidate_id),
    open           REAL NOT NULL,
    high           REAL NOT NULL,
    low            REAL NOT NULL,
    close          REAL NOT NULL,
    first_hit      TEXT CHECK (first_hit IN ('stop','target') OR first_hit IS NULL), -- from intraday data if known
    index_return_pct REAL,                    -- benchmark index that day
    filled         INTEGER,
    fill_price     REAL,
    outcome        TEXT,                      -- No fill / Stop / T1 / T2 / Time exit / Unscored
    r_multiple     REAL,                      -- NET of costs (this is what learning uses)
    r_gross        REAL,                      -- before costs
    cost_r         REAL,                      -- costs expressed in R
    ambiguous      INTEGER NOT NULL DEFAULT 0,
    open_to_close_pct REAL,
    day_return_pct REAL,                      -- close vs prev_close
    post_mortem    TEXT,
    data_source    TEXT,
    scored_at      TEXT NOT NULL
);

-- Patterns, lessons and notes the agent has observed.
CREATE TABLE IF NOT EXISTS observations (
    obs_id           INTEGER PRIMARY KEY AUTOINCREMENT,
    obs_date         TEXT NOT NULL,
    playbook_version TEXT NOT NULL,
    kind             TEXT NOT NULL CHECK (kind IN ('pattern','lesson','note','filter-audit')),
    status           TEXT NOT NULL DEFAULT 'watching' CHECK (status IN ('watching','confirmed','rejected')),
    text             TEXT NOT NULL,
    evidence_json    TEXT
);

-- Every settings change, and its later review (keep / revert).
CREATE TABLE IF NOT EXISTS changes (
    change_id      INTEGER PRIMARY KEY AUTOINCREMENT,
    change_date    TEXT NOT NULL,
    from_version   TEXT NOT NULL,
    to_version     TEXT NOT NULL,
    setting        TEXT NOT NULL,
    old_value      TEXT,
    new_value      TEXT,
    evidence_json  TEXT NOT NULL,
    review_after_trades INTEGER NOT NULL DEFAULT 10,
    review_result  TEXT CHECK (review_result IN ('kept','reverted') OR review_result IS NULL),
    reviewed_at    TEXT,
    review_evidence_json TEXT
);

-- Midday revisions to a pick's plan (or cancellations), with the original kept for audit.
CREATE TABLE IF NOT EXISTS revisions (
    revision_id   INTEGER PRIMARY KEY AUTOINCREMENT,
    candidate_id  INTEGER NOT NULL REFERENCES candidates(candidate_id),
    revised_at    TEXT NOT NULL,
    action        TEXT NOT NULL CHECK (action IN ('update','cancel')),
    old_json      TEXT NOT NULL,
    new_json      TEXT,
    reason        TEXT
);

CREATE INDEX IF NOT EXISTS idx_cand_date ON candidates(trade_date);
CREATE INDEX IF NOT EXISTS idx_cand_version ON candidates(playbook_version);
