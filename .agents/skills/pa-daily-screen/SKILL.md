---
name: pa-daily-screen
description: >-
  Run end-to-end daily Al Brooks Price Action stock screening from online charts
  (TradingView) without requiring user-supplied CSV files. Activate when the user asks
  to screen US stocks up to yesterday's completed Daily bar for Al Brooks patterns
  (ABC_CONT / H1-H2-L1-L2, BOP, H3_L3, RANGE_EDGE, FAILED_BREAKOUT, or any registered
  pattern in pa_research_screener/patterns_registry.py) and output Top 3-5 candidates.
---

# PA Daily Screen — Al Brooks Online Stock Screening SOP

This skill runs a **CSV-free, visual-first** daily US stock screening workflow combining
`pa_research_screener/patterns_registry.py` Stage 1 pre-filtering with live **TradingView**
visual inspection and programmatic hard-gate selection (`scripts/pa_screener.py`).

## Hard Research Boundaries
- **Read-only research only**: never authorize trades or touch execution/broker systems.
- **No future lookahead**: evaluate strictly up to the latest **completed** US Daily bar
  (`<= yesterday` / most recent closed US session). Never treat an incomplete live bar as closed.
- **Honest provenance**: always use `label_source="ai_visual_review"` or `"hybrid_ai_code_review"`;
  never write `"human_chart_review"`.
- **Inspect real charts**: never judge a pattern from text/numbers alone — always inspect actual
  TradingView chart screenshots via `read_file` (or a vision subagent for batches > 5 charts).
- **Never bypass login or CAPTCHA**: if TradingView prompts for sign-in or bot verification,
  pause and ask the user to complete it directly in the visible browser pane, then resume.

## Step-by-Step Procedure

### Step 1: Determine Completed Cutoff Date & Run Directory
1. Determine the latest completed US Daily trading date (skipping weekends and US market holidays).
2. Choose a clean scratch output directory under the conversation artifact scratch folder
   (e.g., `<ArtifactDir>/scratch/pa_screen_<YYYY-MM-DD>/`) so no temporary files pollute the repo.

### Step 2: Stage 1 — High-Recall Candidate Shortlist (10–15 Symbols)
Prefer the **incremental local SQLite cache** workflow (`cache-sync` -> `cache-scan`) so scanning
the expanded 350+ liquid US universe + causal `SPY`/`QQQ`/`IWM` & 12 Sector ETF regimes takes <2s:
```powershell
python scripts/pa_screener.py cache-sync --source auto --preset expanded --as-of-date <YYYY-MM-DD> --fetch-earnings
python scripts/pa_screener.py cache-scan --as-of-date <YYYY-MM-DD> --output-dir <run_dir> --max-candidates 12
```
(`--source auto` tries **Futu WebAPI** -> **Tiingo** `TIINGO_API_KEY` -> **Polygon** `POLYGON_API_KEY`
-> local **Futu OpenD** `127.0.0.1:11111` -> public endpoints; or seed offline via `--import-csv`.)
- **If `cache-scan` (or one-shot `fetch-scan`) succeeds (exit 0)**: read `<run_dir>/market_context.json`
  for the causal market/sector regime and `<run_dir>/web_capture_plan.json` for the shortlisted
  tickers, TradingView URLs, sector tags, earnings flags, causal **Weekly+Daily** alignment
  (`mtf_alignment`, `weekly_context` — note `select`/`benchmark` block `counter` Weekly-trend
  setups by default as `valid_no_trade` unless `--allow-counter-weekly` is explicitly passed), and Stage 1 coarse Brooks hints across all 16 registered
  pattern families (`--max-phase 2` default: Phase 1 `ABC_CONT`/`BOP`/`H3_L3`/`RANGE_EDGE`/`FAILED_BREAKOUT`
  + Phase 2 `MTR`/`FINAL_FLAG`/`CHANNEL`/`INSIDE_BAR_2BR`/`TRIANGLE`/`DOUBLE_TOP_BOTTOM`/`HEAD_SHOULDERS`/`VCP`/`OPENING_REVERSAL`).
- **If online sync is unavailable (no cached DB and network/provider unreachable)**: immediately
  switch to the **TradingView Browser Screener Fallback**:
  1. Invoke the built-in `browser` subagent to open `https://www.tradingview.com/screener/`.
  2. Filter for **US stocks**, **Market Cap `$3B–$100B`** (or liquid mid/large caps),
     **Volume * Price `>= $50M`** (high liquidity).
  3. Capture a balanced shortlist of **8–12 liquid tickers** covering both:
     - Strong directional leaders pulling back toward EMA20/EMA50 (`ABC_CONT` / `H1-H2-L1-L2` / `BOP`)
     - Stocks testing 3-month/52-week range highs or lows (`BOP` / `RANGE_EDGE` / `H3_L3` / `FAILED_BREAKOUT`)
  4. Record each ticker's symbol, exchange prefix, approximate market cap / dollar volume, and any visible earnings badge.

### Step 3: Stage 2 — Live TradingView Visual Chart Inspection
Delegate to the built-in `browser` subagent (reusing the same browser session) to inspect each
shortlisted symbol on TradingView (`https://www.tradingview.com/chart/?symbol=<SYMBOL>`):
1. Ensure **Daily (`1D`)** timeframe is active.
2. Check **2-year global context** first (major swing highs/lows, S/R, EMA20/50/200 if added or visible,
   trend vs. trading range), then **local 3–6 month zoom** for recent legs (`A/B/C`), bar overlap,
   and the latest completed signal bar.
3. Read the top OHLC legend values for the latest completed bar when clearly visible
   (`price_precision="ohlc_legend_exact"`), otherwise mark `price_precision="axis_zone_estimate"`.
4. Capture chart screenshots (saved by the browser subagent) and verify the real images via
   `read_file` (for > 5 charts or long sessions > 150k tokens, delegate image review to a subagent
   returning text-only findings).
5. Compare promising setups against `patterns/README.md` and `knowledge/brooks_visual_examples.json`
   (including counterexamples such as failed wedges or deep-pullback transitions to trading ranges).

### Step 4: Stage 3 — Programmatic Hard Gates & Final Report
1. Write `<run_dir>/web_reviews.json` conforming to `pa_research_screener.web_pipeline.WEB_REVIEW_SCHEMA`,
   making sure every non-`NONE` candidate includes:
   - `source_site: "tradingview"`, exact `chart_url`, `captured_at`, `chart_image_paths`
   - `market_cycle`, `direction`, `primary_pattern`, `internal_label`, `ema20_slope`, `ema50_slope`
   - `entry_price`, `structural_stop`, `first_obstacle`, `first_obstacle_label`, `price_precision`
   - `visual_evidence`, `competing_hypothesis`, `invalidation_condition`, `brooks_comparison`
2. Run the programmatic gatekeeper & report generator:
```powershell
python scripts/pa_screener.py web-select --reviews <run_dir>/web_reviews.json --output-dir <run_dir> --top-k 5
```
3. Present the concise final report to the user:
   - Top **3–5 actionable** candidates (fewer if fewer pass all hard gates — never pad the list!)
   - Exact TradingView chart links, market cycle, pattern/label, entry/stop/first-obstacle/space R,
     competing hypothesis, invalidation condition, and any `valid_no_trade` / `observation_only` notes
   - Explicit disclaimer: research-only visual screening; subjective confidence is not a validated win rate.
