# Portfolio VaR Dashboard and Account Reporting

Google Sheets is the current frontend. The HTML dashboard pages (`index.html` and `login.html`) have been removed. The remaining Flask/PWA files are legacy components; the dashboard setup instructions below are historical and do not describe a working frontend in this checkout.

Calculate parametric Value at Risk (VaR) using live MySQL positions. Both live Google Sheets reports use verified history from `generic_contract_data.daily_closes_refinitiv`; the Flask dashboard and legacy exporters still use `FUT-01-41-VAR-CORREL.xlsx`.

The project currently has three independent workflows:

- **Per-account reporting to Google Sheets:** `var_live_daemon.py` monitors positions continuously; `var_per_account.py` produces a one-time CSV export and Sheets update.
- **Legacy portfolio backend:** `app.py` retains the older Flask API and workbook-based calculations. Its HTML frontend has been retired.
- **Inter-product reporting:** `cross_product_var.py` publishes Fed Funds/SOFR standalone and combined futures VaR to the separate spreadsheet. LGBGG075 additionally includes its full EURIBOR/SONIA/ESTR futures account, with a native worked calculation.

The dashboard queries MySQL directly. It does not read Google Sheets or `var_by_account.csv`, and starting Flask does not start the daemon.

## Data and calculation

Positions come from `stellarrisk.positions_current`. Live writers use Fed Funds or Fed Funds/SOFR3 futures, including verified STS aliases, and exclude deleted/aggregator rows. Reporting groups open positions by account and series; the legacy dashboard nets Fed Funds positions across accounts.

For the legacy dashboard/exporters, the workbook supplies:

- `CORREL`: the 35-by-35 correlation matrix labelled `FFc1` through `FFc35` on both axes.
- `VAR`: the `Std.Dev` column for the same labels, loaded with `skiprows=5`.

Those legacy paths symmetrize the correlation matrix when needed and use:

```text
d[i]           = net_position[i] * multiplier[i]
covariance[i,j] = correlation[i,j] * std_dev[i] * std_dev[j]
variance       = d.T @ covariance @ d
volatility     = sqrt(variance)
VaR 95%        = -1.645 * volatility
VaR 99%        = -2.326 * volatility
```

VaR is returned as a negative loss amount. Live reports instead calculate sample covariance of same-expiry log returns from the pinned verified database run; their exposure is `positions x reference price x point_value`. See the shared-history section below for the current source, mapping, units and sample rules.

### Contract mapping and implementation differences

Live reports use provider contract-month/expiry references for current slots and stored historical expiry dates for returns. The legacy dashboard/exporters sort observed expirations into sequential C-slots and extend monthly zero-position slots to C35; that older mapping is not used by the live writers.

| Path | Mapping source | Sensitivity multiplier |
| --- | --- | --- |
| `var_live_daemon.py`, `cross_product_var.py` | Provider current reference and stored historical expiry | Price-scaled log exposure; FF point value 4167, SOFR3 2500 |
| `var_per_account.py` | Legacy sorted nonzero source series | Fixed `41.67` |
| `app.py` | All product series in the table, including zero-position rows | `MAX(point_value)` per series; `4167.0` fallback where a series has no position data |
| `calc_lgbgg210.py` | Delegates to the current FF live report for a one-time refresh | Same database/log-return calculation as `var_live_daemon.py` |

These paths are not numerically interchangeable. The fixed multipliers differ by a factor of 100; confirm workbook volatility units and database point values before comparing results.

## Local setup

Run commands from the project directory so relative workbook, HTML, and credentials paths resolve correctly. Python 3.10 is a practical environment for the pinned dependencies; the repository does not pin a Python runtime.

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\Activate.ps1
```

Alternatively, use `.\.venv\Scripts\python.exe` instead of `python` in subsequent commands without activating the environment.

Required inputs and access:

- For the legacy dashboard/exporters only: `FUT-01-41-VAR-CORREL.xlsx` in the project directory. The live writers require `historical_db.local.json` and `historical_var.local.json` with a verified run instead.
- Network access to the configured MySQL server. Reporting scripts currently target a private LAN address, so the machine running them needs LAN/VPN connectivity.
- For Sheets reporting, a Google service-account key saved as `google-credentials.json`, Sheets and Drive API access, and Editor sharing of the target spreadsheet with that service account.

Dependencies include Flask, Flask-CORS, Flask-Session, pandas, NumPy, MySQL Connector, openpyxl, Gunicorn, gspread, and google-auth. Flask currently uses built-in signed-cookie sessions; Flask-Session is listed but not initialized.

## Per-account Google Sheets reporting

### Configuration

Reporting scripts import settings from `var_config.py`. On a fresh checkout, copy the example and enter your local credentials and spreadsheet ID:

```powershell
Copy-Item var_config.example.json var_config.local.json
```

`var_config.local.json` is ignored by Git. Environment variables override its values: `DB_HOST_STELLARRISK`, `DB_USER_STELLARRISK`, `DB_PASS_STELLARRISK`, `DB_NAME_STELLARRISK`, `GOOGLE_SHEET_ID`, `GOOGLE_SHEET_TAB`, and `GOOGLE_CREDENTIALS_FILE`. Defaults are `stellarrisk`, `Sheet1`, and `google-credentials.json` for the database name, tab, and key filename; host, user, password, and spreadsheet ID must be configured.

This local configuration applies to reporting scripts. Flask continues to read environment variables directly. Workbook/product constants remain in the individual scripts. Service-account keys and generated `var_by_account.csv` are also ignored by Git.

### Continuous monitoring

```powershell
python var_live_daemon.py
```

The daemon:

1. Loads the pinned verified database history and reloads it hourly. Current provider references refresh daily.
2. Refreshes reference tabs (`Correlation Matrix`, `Volatility`, `C-Slot Mapping`, `Notes`) and the formula-driven worked example.
3. Polls grouped account/series positions every **30 seconds**, hashing them to detect changes.
4. Recalculates per-account VaR and replaces the results tab on the first run, on position changes, or when **60 seconds** have elapsed since the last successful update. Timing depends on polling and processing time.
5. Retries failed position reads after the polling interval. Stop a foreground run with `Ctrl+C`.

`START_VAR_DAEMON.bat` changes to the project directory and launches `python var_live_daemon.py` in a separate process using Python on PATH. Stop that Python process or use `Ctrl+C` in its console; closing the launcher does not reliably stop it. The batch file does not install a Windows service or automatic restart.

The live daemon no longer uses workbook metrics. It saves local results under `reports/fed_funds/` and refreshes Sheets. `WATCH_VAR_WRITERS.ps1` supervises this daemon and the joint writer and restarts them after exits; the configured startup supervisor uses the existing Python runtime.

### One-time export

```powershell
python var_per_account.py
```

This calculates accounts with nonzero source positions, overwrites `var_by_account.csv`, rewrites reference tabs, and replaces the results tab. The CSV is saved before the Sheets sync, so it can remain available if the upload fails.

Both main reporting scripts target `Sheet1`, falling back to the first worksheet if it is missing. Results updates **clear the entire selected worksheet** and rewrite headers and data. Reference tabs are also cleared and rewritten.

### Result columns

| Column | Meaning |
| --- | --- |
| Account ID / Account Name | Account identifiers from MySQL |
| Total Positions (contracts) | Signed net sum of contracts, not gross exposure |
| Total DV01 ($/bp) | Signed sum of the sensitivity vector |
| Portfolio Volatility ($/day) | Square root of portfolio variance |
| VaR @ 95% / VaR @ 99% | Negative VaR values |
| Timestamp | Calculation time on the machine running Python, without a timezone offset |

Accounts are calculated separately. Summing account VaRs does not reproduce the netted aggregate portfolio VaR.

## Flask dashboard

### Configuration and startup

`app.py` reads these environment variables. It does not load `.env` files automatically.

| Variable | Default / purpose |
| --- | --- |
| `DB_HOST_STELLARRISK` | Empty; set the reachable MySQL host |
| `DB_USER_STELLARRISK` | Empty; set the database user |
| `DB_PASS_STELLARRISK` | Empty; set the database password |
| `DB_NAME_STELLARRISK` | Empty; normally `stellarrisk` |
| `ALLOWED_EMAIL_DOMAIN` | `@axxela.in` |
| `SECRET_KEY` | Random at process startup; set a stable secret across restarts/workers |
| `PORT` | `5000` |
| `FLASK_ENV` | `production`; `development` enables Flask debug mode |

```powershell
$env:DB_HOST_STELLARRISK = '<database-host>'
$env:DB_USER_STELLARRISK = '<database-user>'
$env:DB_PASS_STELLARRISK = '<database-password>'
$env:DB_NAME_STELLARRISK = 'stellarrisk'
$env:ALLOWED_EMAIL_DOMAIN = '@axxela.in'
$env:SECRET_KEY = '<stable-random-secret>'
python app.py
```

Open `http://localhost:5000/login` and enter an email ending in the configured domain. Login checks the suffix only: there is no password, verification email, or mailbox-ownership check. The `SESSION_TIMEOUT` constant is unused; a 24-hour session expiry is not configured.

The dashboard displays volatility, 95%/99% VaR, net positions, total sensitivity, and position details. Auto-refresh is optional. The service worker caches static assets, but fresh risk calculations require backend and database connectivity; offline live VaR is not supported.

### Routes

| Route | Behavior |
| --- | --- |
| `GET /` | Dashboard; requires a session |
| `GET/POST /login` | Login page / establish an email session |
| `GET /login.html` | Login page |
| `GET/POST /logout` | Clear session and redirect to login |
| `GET /api/user` | Authentication status; 401 without a session |
| `GET /api/health` | Process status and timestamp; does not check MySQL or Excel |
| `GET /api/var` | Authenticated aggregate metrics, nonzero position details, and all 35 slots |
| `GET /api/var/summary` | Authenticated aggregate metrics only; still performs the full calculation |
| `GET /manifest.json`, `GET /sw.js` | PWA assets |

Workbook metrics are re-read on every VaR request despite the `_excel_cache` variable. Each request also queries live positions and mapping data.

### Deployment

`Procfile` defines the web process for a Unix-like host:

```text
web: gunicorn app:app --bind 0.0.0.0:$PORT
```

This starts only Flask. Run the reporting daemon separately on a machine with database connectivity. Public hosting needs an explicit network route to the private MySQL server.

`RAILWAY_DEPLOY.md` and `RAILWAY_QUICK_START.txt` contain earlier deployment instructions. Hosting prices, availability, and any claimed live deployment are not verified here. There is no `.replit` configuration in the current repository.

The current `static_folder='.'` setting serves the project root, potentially exposing source, workbook, credential, and generated files. Address this configuration before public deployment. Email suffix checking alone does not verify organizational identity.

## Joint Fed Funds / SOFR Google Sheet

`cross_product_var.py` uses current futures positions for Fed Funds and 3 Month SOFR, including their verified STS aliases. Deleted rows, aggregator rows, and options are excluded. It uses provider-confirmed current generic mappings, including unheld serial months, rather than ranking only the contracts held. Live SOFR identities are derived from provider contract-month and expiry metadata, with expiry-date and uniqueness checks; changes in the provider serial listing count do not require a fixed slot-order match.

The calculation reads both products from `generic_contract_data.daily_closes`. It uses the latest 252 complete, aligned weekday changes and one joint sample covariance matrix. Each historical change compares the same physical contract on both dates, finding the earlier price in a different generic slot when a roll requires it. Missing paired prices and uncertain SOFR identities are excluded; no extra price filling takes place during VaR calculation.

The joint report now uses log price returns: `r = ln(close_today / close_previous)` for the same actual contract. The latest available saved close for each held expiry supplies the reference price (its price, date, and historical source generic appear in Risk Factors). Approximate dollar P&L per contract is `reference_close * 100 * price_bpv * r`, with `price_bpv = 41.67` for Fed Funds and `25.00` for SOFR. Nonpositive paired prices are excluded because log returns are undefined. This is dollar-scaled delta-normal VaR, using linearized log-return P&L rather than exact exponential repricing. The per-bp to per-price-point conversion is applied exactly once; no extra scaling is applied after volatility or VaR. The original intra-product writer is unchanged. Database point values of 4167 and 2500 are per full price point and are validated before conversion to per-bp sensitivities. Dollar portfolio volatility is `sqrt(q.T @ covariance @ q)`, and the reported one-day VaRs are `-1.645 * volatility` and `-2.326 * volatility`, with zero expected daily P&L. Combined VaR includes cross-product covariance and is not the sum of standalone VaRs.

Copy `cross_product_var.example.json` to ignored `cross_product_var.local.json` and set a **separate** `google_sheet_id`, shared as Editor with the existing service account. The writer refuses the original Fed Funds destination. A logged-in LSEG Workspace session and `provider.local.json` supply current reference metadata when the daily cache needs refreshing.

```powershell
python cross_product_var.py
python cross_product_var.py --publish
python cross_product_var.py --publish --loop
```

The first command calculates locally; the second also publishes once; the third monitors positions. `START_CROSS_PRODUCT_VAR.ps1` starts one hidden background writer with local stdout/stderr logs and prevents duplicate launches. It polls every 30 seconds, publishes on changes or every 60 seconds, and reloads historical data hourly. These intervals and the sample size are configurable. `INSTALL_VAR_AUTOSTART.ps1` installs a hidden current-user Windows Startup shortcut for `WATCH_VAR_WRITERS.ps1`. Both VaR writers start when this user signs in after a reboot; the supervisor checks every 30 seconds and restarts missing writers. A named mutex prevents duplicate supervisors, and process checks preserve already-running writers. It runs in the signed-in desktop session because LSEG Workspace is required for reference refresh. The local MySQL server and network must also be available. Supervisor activity is recorded in ignored `var_autostart.log`; each writer retains its own logs, with the previous run saved as `.log.previous`. To disable automatic startup, remove `VAR Writers.lnk` from the current user Startup folder and stop the supervisor process.

The separate spreadsheet contains Summary, Accounts, Account Breakdown, Positions, Risk Factors, Covariance, Correlation Matrix, and Methodology tabs. Account Breakdown shows a current dual-product account (LGBGG210 when available), with native formulas for exposures, standalone variance, cross-product covariance, combined variance, volatility, and both confidence levels. The worked example links log-return covariance from the full Covariance tab, with a compact matrix below the breakdown. Calibration, Quality, and Calculation Inputs tabs are omitted. The worked example is checked against the Python risk engine on every publish. Supporting tabs are retained alongside the worked example. The Summary includes a VaR comparison chart. Local results are saved under ignored `reports/cross_product/`. The existing Fed Funds daemon continues independently.

The VaR calculation reads the cleaned MySQL closes directly, including the explicitly requested same-contract forward/backfills. Cleaning audit logs are not runtime inputs or requirements for the report. The historical sample end date and its age relative to current positions remain visible. As first published on 2026-11-11, the report covers 107 accounts and 36 risk factors using 252 aligned changes from 2025-09-25 through 2026-10-07; quantities and results change with the live book.

## Supported spread-based cleaning

Both live VaR writers now read the **same verified historical run** from `generic_contract_data.daily_closes_refinitiv`. Set its run ID in ignored `historical_var.local.json` (template: `historical_var.example.json`). `var_history.py` requires the completed run, verified product records and a passed `verification.json`; it does not fall back to `daily_closes`, Excel volatility inputs, or the old SOFR reconstruction. Stored historical expiries pair the same physical contract on consecutive weekdays. Unknown identities and missing paired prices are excluded. The price field is daily unadjusted `TRDPRC_1`, including marked supported spread estimates.

`var_live_daemon.py` delegates to `fed_funds_var.py` for the original Fed Funds spreadsheet, including its correlation, volatility, mapping, notes and worked-example tabs. `cross_product_var.py` remains the FF/SOFR joint spreadsheet writer. Both use decimal log returns, price-scaled dollar exposure (`positions x reference close x point_value`), and -1.645/-2.326 times portfolio volatility. FF's point value is 4167 (=41.67 $/bp x100); SOFR3 is 2500 (=25 $/bp x100). No final VaR rescaling is applied. Current position scope remains Stellar futures/open positions, including verified STS aliases and excluding deleted/aggregator records.

The FF-only calibration takes the latest 252 complete FF observations; the joint calibration takes up to 252 complete observations available for both, with a minimum of 60. Their sample dates can differ, so standalone FF values need not match across the two sheets. Counts, source run, sample dates and unit conventions are shown in the sheets. Both loop writers reload history hourly and refresh positions every 30 seconds, publishing at least every 60 seconds. `--dry-run` on `fed_funds_var.py` calculates without publishing; `--once` publishes once. Omitting `--publish` on `cross_product_var.py` calculates locally.

`account_names` in `cross_product_var.local.json` restricts the entire joint report to the requested accounts (currently LGBEE200, LGBEE554, LGBGG075, LGBEE017 and LGBEE371). The Accounts tab preserves that order and shows an explicit unavailable row for a requested account without FF/SOFR positions; it does not report zero risk for the account's other products. The worked example prefers LGBEE200. The original FF-only report retains its own all-account scope.

### Fresh Refinitiv history in separate tables

`refresh_refinitiv_history.py` rebuilds history directly from LSEG, without copying any previously filled prices from `daily_closes`. It reads that table only to discover product names, RIC prefixes and highest slots, applies `product_contract_caps.py`, and includes ICE ESTR (`EON3c`) and MPC-dated SONIA (`MPCSDc`) as separately configured products. The default history starts on 1 January 2020 and ends yesterday in India time. Missing subscriptions remain visible as access errors; a table is never described as complete merely because its fetch finished.

ESTR dated-contract mapping (26 November 2026): `fetch_estr_mapping_reference.py` caches LSEG `CRT_MNTH` and `EXPIR_DATE` for the 73 accessible physical RICs; `generate_estr_contract_map.py` reconstructs daily `EON3cN` identities from exchange listing/expiry rules. Run the fetch with the existing provider environment, then `python generate_estr_contract_map.py`. Outputs are under `reports/historical/estr_mapping/`: `daily_mapping.csv`, `mapping_intervals.csv`, `current_mapping.csv`, `contract_calendar.csv`, `mapping.json`, and `validation.json`. The generator uses no prices: missing observations or reference RICs cannot compress slot numbering. No slots are generated before the 27 March 2023 launch. It includes the last trading day and rolls the next day.

The reconstruction checks all 73 final provider expiries and the 31 current contracts against the saved ICE calendar in `references/ice_estr_expiries_20261126.csv`. Six early serial RICs have changing historical expiry metadata; all original values are retained and their final expiries match the rule. Historical listing timing and ESTR-specific daily roll timing remain assumptions: current listing dates validate the calendar rules, while the inclusive-expiry roll convention was spot-checked on SONIA. This is not a directly verified vendor generic export. These scripts produce identity mappings only; they do not fetch/clean prices, modify MySQL, or change live VaR writers. Validation: `python -m unittest test_estr_contract_map.py`.

`clean_estr_history.py --apply` fetches unadjusted `SETTLE` prices for the dated ESTR contracts and applies that mapping from **17 May 2023 onward**, leaving the earlier period excluded. Settlement is used uniformly, including contracts without trade prices. It reuses `clean_spread_prices.build_plan` unchanged: actual prices on both neighbouring slots, medians of up to 20 earlier same-physical-contract spreads (at least 10 per side, at most 60 days old), at least 20 prior masked checks, and agreement/accuracy gates. Estimates never become new observations. Raw prices, mapping/reference snapshots, source hashes, planned records, remaining gaps and a summary are saved under `reports/historical/estr_cleaning/`. Apply writes a separate `estr_*` run to `generic_contract_data.daily_closes_refinitiv` and its run/product metadata tables, with transactional price readback verification. It does not change the pinned history run or live VaR. Preview without `--apply`; integration tests: `python -m unittest tests.test_estr_cleaning`.

LGBGG075 now has a separate three-product calculation in `lgbgg075_var.py`, included by the joint writer when the account is requested and `lgbgg075_var.local.json` exists (copy the example to pin the ESTR run). It reads current `open_position` futures for EURIBOR, SONIA and ESTR, validates their 2500 local-currency price-point values, and divides local dollar sensitivities by the current `units_per_usd` EUR/GBP rates. FX rates are fixed for the calculation; FX-rate risk is excluded. EURIBOR/SONIA use the existing verified base run; ESTR uses its independently verified `estr_*` run. All three products use history from 17 May 2023 onward and the latest 252 complete aligned returns, with the existing 60-observation minimum. Historical factors follow rolling generic slots, pairing the same physical expiry across each daily return (including slot changes), rather than requiring each currently held expiry to exist throughout the historical sample. No additional filling occurs during VaR calculation.

The existing Google spreadsheet's Accounts row includes LGBGG075 combined USD VaR, plus EURIBOR, SONIA and ESTR standalone columns. `LGBGG075 Calculation` contains native formulas for price-scaled USD exposures, portfolio and product variance, VaR, log-return covariance and product correlations. Formula results and the Accounts row are read back and checked against the Python calculation after publishing. The other four account rows and the original worked-example/matrix tabs retain their FF/SOFR scope; Summary labels that subtotal separately. Their VaRs are not presented as full multi-product account risks. Tests: `python -m unittest tests.test_lgbgg075_var`.

Copy `refinitiv_refresh.example.json` to ignored `refinitiv_refresh.local.json`. Put the app key in ignored `provider.local.json` as `{"app_key":"YOUR_KEY"}`, and keep LSEG Workspace signed in. The current implementation uses a desktop Workspace session; an app key by itself does not supply a platform username/password session or bypass entitlements. MySQL connection settings remain in `historical_db.local.json`.

```powershell
python refresh_refinitiv_history.py --apply
# Continue the same run after interruption or fixing credentials:
python refresh_refinitiv_history.py --apply --resume RUN_ID
# Or use the supplied PowerShell launcher (bundled Python/dependency paths):
.\RUN_REFINITIV_HISTORY.ps1 -Resume RUN_ID
# Read-only final source/provenance audit:
python verify_refinitiv_history.py --run RUN_ID
```

Omit `--apply` for a preview that fetches and caches prices without creating database tables. `--products CODE ...` restricts a test run. A run saves raw response files, configuration, source hashes, per-product status, and `product_summary.csv` under `reports/historical/refinitiv_refresh/RUN_ID/`. Creating a `PAUSE` file inside that run folder stops before the next product commit; remove it to resume. Each product commits atomically and its saved values are reconciled against the plan.

The new table is `generic_contract_data.daily_closes_refinitiv`; every record has a `run_id`, `price_kind` (`actual` or `spread_estimate`), source field, source response hash, expiry when available, and provenance. Runs coexist without replacing one another. Filter by the intended run ID before calculating VaR. `refinitiv_history_runs` and `refinitiv_history_products` hold progress and verification summaries. Existing tables and live VaR writers are not redirected.

The daily source field is **unadjusted `TRDPRC_1`**, not a settlement-price feed. Provider values are stored to 12 decimal places even when expiry metadata is unavailable. Estimates use the latest 20 earlier spreads between the same dated contracts, at least 10 observations per side within 60 calendar days, both same-day actual neighbours, and at least 20 earlier masked-price validation cases. Estimates must perform at least as well as the forward-fill baseline and pass the left/right agreement check. Estimates never become source observations. The shared planner explicitly permits FF/SOFR3 only for this new-table path; the existing writer still protects those products. Unknown expiries, unavailable neighbours, unsupported edge slots and inadequate histories remain missing. No forward-fill or backfill is applied to the new table.

`product_contract_caps.py` records the user's expected-slot caps for 11 products: RB 37, HG 34, orange juice 8, Brazilian real 7, Korean won 6, Nikkei 4, SGX TWD 4, one-month SOFR 17, Murban 6, TOPIX 5, and SGX-OTC iron ore 39. Daily missing-slot exports, adjacent-pair audits, and spread cleaning use these limits. Existing prices above the limits remain stored. These are user-selected coverage limits, not verified historical listing schedules. Start a new cleaning run after changing caps; old batches retain their original policy.

`clean_spread_prices.py` previews the spread method for products other than Fed Funds (`FUT-01-41`) and SOFR 3 Months (`FUT-9C-CM`). Add `--apply` to write eligible fills. Each product commits atomically with a compressed pre-change backup, original-price preservation checks, and post-commit verification. `--resume RUN_ID` continues an existing batch without reapplying committed products.

The cleaner uses historical LSEG `EXPIR_DATE` identities and verifies stored source prices against historical `TRDPRC_1`. A spread estimate requires actual prices on both adjacent contracts on that date, at least ten earlier observations for each identical dated pair (latest twenty, no more than sixty days old), and at least twenty earlier masked-price tests. Recent spread error must be no worse than same-expiry forward-fill; left/right implied-price disagreement must stay within the earlier validation range. Predictions are decided before learning that day's target closes. Estimates are never reused as neighbour prices, training observations, or future validation truth. Existing non-null prices are preserved. Genuine provider observations, if available for a gap, take priority over estimation.

This is a supported-cell pass, not forced completion of the max-slot grid. Boundary slots, consecutive missing runs without actual neighbours, unknown expiry mappings, and inadequate or unstable histories remain missing. Do not equate global pair overlap with availability on a particular date. Unlisted slot/date combinations can also appear under the user's maximum-slot coverage rule.

Database tables `daily_close_imputations` and `daily_close_cleaning_runs` retain each fill's method, date, identity, price, source evidence, run, and backup fingerprints. For original-observation analyses, exclude rows marked `spread_estimate`; provider-actual recoveries remain genuine observations. The cleaner is not part of Windows automatic startup. Creating a `PAUSE` file in a running batch folder requests a stop before the next product commit; explicit `--resume` clears that request.

`summarize_spread_cleaning.py --run RUN_ID` independently checks committed database results against backups, verifies the protected FF/SOFR snapshots, and writes per-product results and reasons for unfilled gaps under ignored `outputs/spread_cleaning_results/`.

## Expiry-aware imputation comparison

`evaluate_spread_fill.py` performs a read-only masked-price comparison of spread estimates and expiry-aware forward-fill using untouched copper (HG), WTI crude (CL), and corn data. Fed Funds and SOFR are excluded. The historical reference files under ignored `outputs/untouched_expiry_comparison/` contain LSEG `get_history` results for `EXPIR_DATE` and `TRDPRC_1`, covering 2020-01-01 through 2026-10-07. Each target, neighbour, training point, and fill source is a stored MySQL close matched to LSEG history; unknown expiry metadata and unmatched closes are excluded.

Forward-fill follows the identical provider-reported expiry across generic slot changes. Spread medians also follow the same dated pair, using only earlier observations. The 48-case demonstration tests C2/C5, eight dates per product/slot, including twelve different-source-slot cases. Selection is stratified by roll behaviour and spread chronologically, not chosen by error. This small single-gap demonstration does not validate production cleaning or long missing runs. The workbook shows actual prices, both estimates and errors, dated identities, source dates/slots, and spread inputs. Earlier same-slot and FF/SOFR comparison workbooks have been removed. No MySQL prices are changed.

## SOFR historical-data preparation

Historical daily prices are stored separately in local MySQL at `generic_contract_data.daily_closes`. Its connection settings are read from ignored `historical_db.local.json` (`host`, `port`, `database`, `user`, `password`). This is separate from the live positions database.

- `audit_historical_closes.py` audits product/series/date occurrences without changing MySQL. Add `--daily-max-slots --output reports/historical/max_slot_coverage` for a detailed product/date report using C1 through the highest `generic_number` ever observed for each product. Outputs under `daily_max_slots/` include a combined CSV, one CSV per product, product maxima and occurrence counts, separate whole-product-absent date flags, and a ZIP bundle. Every observed product date is included, even when no contracts are missing. Missing rows and null closes are distinguished; zero/negative closes remain present. This requested maximum-slot rule includes never-observed internal slots and applies the same maximum to all dates, without expiry or listing adjustments.
- `reconcile_sofr3.py` compares saved prices from `Documents/numbers.xlsx`, tab `SOFR3`, with `FUT-9C-CM`.
- `import_sofr3_missing.py` previews missing observations; `--apply` inserts only missing rows. Existing MySQL prices take precedence over conflicting workbook prices. Identical repeated Excel columns are deduplicated.
- `audit_sofr_position_overlap.py` counts aligned actual-data observations for current SOFR holdings, excluding active synthetic fills. Its default held-expiry mapping is provisional; `--mapping` can supply a verified current expiry-to-slot mapping.
- `refresh_sofr_provider_reference.py` refreshes provider metadata and caches historical dated-price checks using a logged-in LSEG Workspace session. Its app key is stored in ignored `provider.local.json` (see `provider.example.json`); the optional SDK dependency is in `requirements-provider.txt`.
- `generate_sofr_contract_map.py` automatically reconstructs daily contract identities using historical CME listing regimes, expiry rules, holiday handling, and provider roll-date spot checks. It generates the ignored mapping JSON; monthly intervals do not need manual maintenance.
- `clean_sofr3_by_expiry.py` previews forward-fill using historical actual-contract identities; `--apply` writes the plan. `forward_fill_sofr3.py` delegates to this implementation. The earlier generic-slot-only fill method is retired.

Filling is allowed only when the target date and source observation map to the **same actual dated contract**. A source can be in another generic slot if that actual contract moved along the curve. Forward-fill uses an earlier actual price; explicit backfill uses a later actual price. Unknown mappings and expired contracts are left unfilled. Generated values never become source observations for subsequent fills.

Generated mappings include their reference sources, assumptions, validation results, and historical intervals. Rule reconstruction has been checked against current provider metadata and sampled historical prices; it is not an exhaustive historical reference export. Seven-day windows on either side of the 2022/2023 serial-listing changes are excluded because provider transition timing can differ from official listing dates. Never-listed slots and the gap between last trading day and provider rollover are also left unmapped.

An independently supplied mapping can alternatively use this JSON structure. Current held expiry labels alone do not establish historical generic identities.

```json
{
  "product": "FUT-9C-CM",
  "source": "Reference export or documented mapping source",
  "intervals": [
    {
      "generic_ric": "SRAc1",
      "start_date": "YYYY-MM-DD",
      "end_date": "YYYY-MM-DD",
      "contract_id": "Unique actual dated contract identifier",
      "expiry_date": "YYYY-MM-DD"
    }
  ]
}
```

To regenerate the mapping automatically and preview cleaning:

```powershell
python refresh_sofr_provider_reference.py
python generate_sofr_contract_map.py
python clean_sofr3_by_expiry.py --mapping historical_contract_map.local.json
```

Add `--apply` to the cleaner command to write its preview. Existing actual prices remain unchanged. Every run saves the mapping used, a pre-change snapshot, fill direction, and provenance linking filled prices to their actual source. It can carry a price across a change in generic slot when the dated contract identity agrees. It never uses synthetic rows as new actual observations or guesses unknown identities. To explicitly backfill remaining mapped gaps, use `python clean_sofr3_by_expiry.py --mapping historical_contract_map.local.json --direction backward --apply`. Such fills use future observations and are recorded separately as `back_fill_*.json`.

As of 2026-11-11, the 21,672 additional actual SOFR observations have been imported. The 4,553 earlier slot-only synthetic inserts were retracted. The reconstructed same-contract method then added 5,508 forward fills while preserving all 60,404 actual observations. Of these fills, 2,430 drew the same physical contract's earlier price from a different rolling slot. At the user's request, another 5,900 gaps were backfilled using the next actual observation of the same dated contract. The table now contains 71,812 SOFR rows. The remaining 3,252 gaps have unknown or inapplicable target identities and remain unfilled. The 916 existing actual prices outside mapped intervals remain preserved but are not used as fill sources. Reports, provider checks, source-cell provenance, mapping snapshots, and retraction records are under ignored `reports/historical/sofr3/`.

## Diagnostics and supporting files

Run the isolated contract-cleaning tests with `python -m unittest discover -s tests -v`. These cover historical listing regimes, roll boundaries, holiday handling, contract identity, and source-price preservation without database writes.

The obsolete workbook-based debug writers and one-off schema/Sheet1 probes were removed. Current supporting tools are listed below; run live writers only against the intended destination.

| File | Purpose and side effects |
| --- | --- |
| `verify_refinitiv_history.py` | Read-only verification of provider-history runs and cleaning provenance |
| `verify_var_writers.py`, `verify_lgbgg075_sheet.py` | Read back published values and check calculations |
| `calc_lgbgg210.py` | One-time refresh of the database-based FF report and its worked example |
| `var_config.py`, `var_config.example.json` | Shared reporting configuration and a credential-free setup example |
| `manifest.json`, `sw.js` | PWA metadata and static caching |
| `positions_current.sql` | Local database dump; runtime paths query MySQL rather than loading this file |
| `.agents/` | Earlier planning/design notes, including workflows and files absent from the current implementation |

## Troubleshooting

- **Database failure:** check LAN/VPN connectivity and configuration for the specific entry point. Check environment overrides and `var_config.local.json`; Flask reads environment variables directly.
- **Workbook failure:** check filename, working directory, `CORREL` labels, and the `VAR` sheet's `Std.Dev` column and header offset.
- **Sheets errors:** check the local service-account key, API access, spreadsheet ID, and Editor sharing. Confirm the target worksheet before running a writer.
- **Stale live metrics:** check `historical_var.local.json`, its verified source run, writer logs and current provider reference. History reloads hourly; current references refresh daily. Workbook troubleshooting applies only to legacy paths.
- **Dashboard 401:** sign in through `/login`; VaR APIs require a session cookie.
- **Dashboard/Sheets discrepancies:** compare multipliers, volatility units, included series, and mapping rules above.

Documentation updated: **2026-11-24**. Both live Sheets were refreshed and their source/formulas checked on this date; later connectivity and deployment changes require runtime verification.
