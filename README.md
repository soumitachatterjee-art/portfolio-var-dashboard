# Google Sheets VaR Reporting

Calculate one-day futures VaR from current MySQL positions and verified historical prices, and publish the results to Google Sheets. **Google Sheets is the current frontend.** The HTML pages have been removed.

## Current reports and coverage

| Report | Entry point | Coverage |
| --- | --- | --- |
| Original Fed Funds spreadsheet | `var_live_daemon.py` → `fed_funds_var.py` | Accounts with eligible Fed Funds futures positions |
| VAR_Interproducts | `cross_product_var.py` | The five configured accounts, with the product coverage below |

The selected accounts are LGBEE200, LGBEE554, LGBGG075, LGBEE017 and LGBEE371. Their order comes from `account_names` in the local inter-product configuration.

- **LGBEE200, LGBEE554, LGBEE017 and LGBEE371:** Fed Funds and three-month SOFR positions only. Other products held by these accounts are excluded.
- **LGBGG075:** EURIBOR, three-month SONIA and three-month ESTR futures, including cross-product covariance and conversion to USD.

Accounts labels each row's coverage. Summary shows the FF/SOFR subtotal separately from LGBGG075; it is not a combined total for every product in all five accounts.

## All-account database results

`account_var.py` calculates full-account futures risk across the exact product mappings supported by the history catalogue. `account_var_db.py` publishes one latest-result row per eligible account to the configured MySQL table. This is independent of the five-account Sheets restriction and does not change either spreadsheet.

The current destination is `stellarrisk.account_var95`. The initial publication on 7 December 2026 contained **139 eligible accounts**; **23 accounts were skipped**. Counts are recalculated each cycle. The whole account is skipped if it has options/nonfutures, an unmapped product, unavailable historical prices or current contract references, an invalid point value/FX rate, no positive reference price for a held expiry, or fewer than 60 aligned returns. Target sampling remains 252 observations. Micro and standard contracts are not substituted for one another.

Copy `var_results_db.example.json` to ignored `var_results_db.local.json` and fill `host`, `port`, `user`, `password`, `database` and `table`. The database must already exist. The destination user needs CREATE for initial table creation and SELECT/INSERT/DELETE for updates; alternatively, an administrator can create the table from `reports/account_var/create_table.sql` and grant the runtime privileges. Use the exact schema, including the ownership comment.

```powershell
python account_var_db.py                # calculate only; no destination write
python account_var_db.py --apply        # create/verify table and publish once
python account_var_db.py --apply --loop # refresh approximately every 60 seconds
```

The table has `account_id` as its primary key, plus `account_name`, `var95_usd`, `volatility_usd`, `observations`, `sample_start`, `sample_end`, `products` (JSON), `history_runs` (JSON), `positions_asof`, `calculated_at_utc`, `calculation_run_id` and `metadata` (JSON). Monetary columns are six-decimal numeric USD amounts; VaR uses the negative-loss convention. Metadata includes product sensitivities, reference-price dates and fixed FX inputs. Only `calculated_at_utc` is asserted to be UTC; `positions_asof` preserves the source database timestamp, whose timezone is unspecified.

Publication replaces the writer-owned table in one InnoDB transaction and verifies values before commit. Accounts that become incomplete or close their net positions are removed after a successful new snapshot. Failed source reads/calculations/inserts roll back or leave the previous snapshot unchanged. Unrelated existing tables are refused. An advisory lock prevents concurrent publication; an older nonempty batch cannot overwrite a newer stored batch. Results remain a latest snapshot, not an archive.

```sql
SELECT account_id, account_name, var95_usd, observations,
       sample_end, positions_asof, calculated_at_utc
FROM stellarrisk.account_var95
ORDER BY account_name;
```

Read in one query or a consistent transaction. All rows in a publication share `calculation_run_id`. Source histories remain pinned to the runs below: a new calculation timestamp does not mean historical prices were refreshed. Local results, skipped-account reasons and the publication receipt are saved under `reports/account_var/`.

## Sources and data flow

Current positions come from `stellarrisk.positions_current`, using `open_position`. Deleted rows, aggregator rows and options are excluded. FF/SOFR includes verified STS product aliases. Current contract-month/expiry references map held series to generic slots.

Historical prices come from **`generic_contract_data.daily_closes_refinitiv`**, versioned by `run_id`. The live writers do not use Excel volatility/correlation inputs or the old forward/backfilled `daily_closes` prices.

| Products | Historical source field | Run selection |
| --- | --- | --- |
| FF, SOFR3, EURIBOR, SONIA3 | Unadjusted `TRDPRC_1`, plus marked supported spread estimates | `historical_var.local.json` |
| ESTR3 | `SETTLE` | `lgbgg075_var.local.json` |

The companion tables are `refinitiv_history_runs` and `refinitiv_history_products`. Loaders require completed runs, verified product records and passed local verification files. LGBGG075 additionally verifies saved product row hashes.

**Live positions do not mean automatic historical-price ingestion.** Writers reload the selected history hourly, but do not fetch new price history or select newer runs. Fetching, verifying and selecting a new history run are separate operator actions.

As of 27 November 2026:

- Base run: `20261124T085106655595Z`, through 23 November 2026.
- ESTR run: `estr_20261126T102657598692Z`, covering 17 May 2023–25 November 2026, with 27,990 actual settlements and three unsupported first-listing-day gaps.
- Earlier ESTR dates are excluded. EURIBOR/SONIA history currently limits the common three-product sample end to 23 November 2026.

## Calculation and units

Historical risk factors follow rolling generic slots. Within each daily return, both prices must represent the **same physical expiry**; the previous price can be in another slot after a roll. Today's held expiry does not need to exist throughout the historical sample.

The calculation uses complete aligned weekday pairs. Missing prices, uncertain identities and nonpositive log-return prices are excluded. There is no additional forward-fill or backfill during VaR calculation.

The target is the latest **252 complete observations**, with a minimum of **60**. This is an observation count, not necessarily the last calendar year. Actual sample dates are shown in the reports; FF-only, joint FF/SOFR and LGBGG075 can use different dates.

```text
daily return[i] = ln(price_today / price_previous_same_expiry)
USD sensitivity[i] = reference_price[i] × local_price_point_value[i] / FX_units_per_USD[i]
exposure[i] = position[i] × USD sensitivity[i]
Σ = sample covariance of aligned decimal log returns (n − 1 denominator)
variance = exposureᵀ × Σ × exposure
volatility = sqrt(variance)
VaR 95% = −1.645 × volatility
VaR 99% = −2.326 × volatility
```

Reference prices are the latest saved closes for the currently held physical expiries. Their dates can differ from the position date. USD products use an FX divisor of 1. LGBGG075 uses current `stellarrisk.fx_rates_current.units_per_usd` EUR/GBP rates, fixed throughout the calculation; FX-rate changes are not separate risk factors.

| Product | Local currency per bp | Local currency per full price point |
| --- | ---: | ---: |
| Fed Funds | USD 41.67 | USD 4167 |
| SOFR3 | USD 25 | USD 2500 |
| EURIBOR / ESTR3 | EUR 25 | EUR 2500 |
| SONIA3 | GBP 25 | GBP 2500 |

The ×100 conversion is already included in the full-price-point value. **There is no additional ×100 or ÷100 adjustment after volatility or VaR.** This is zero-mean delta-normal VaR using linearized log-return P&L. Combined VaR includes covariance; standalone product/account VaRs must not be added to obtain portfolio VaR.

## Spreadsheet tabs

| VAR_Interproducts tab | Purpose |
| --- | --- |
| Summary | FF/SOFR subtotal and separately labelled LGBGG075 result |
| Accounts | Five selected accounts, combined risk and product standalone VaRs |
| Positions / Risk Factors | FF/SOFR positions, mappings and reference prices |
| Covariance / Correlation Matrix | FF/SOFR historical factor matrices |
| Account Breakdown | Formula-driven FF/SOFR example, preferring LGBEE200 |
| LGBGG075 Calculation | Three-product positions, USD exposures, covariance, product correlations and native VaR formulas |
| Methodology | Scope, units, sources and sample conventions |

LGBGG075's Accounts row links to its calculation tab. **Do not delete that tab while those links are used**; it can be hidden. Other accounts' additional-product columns are unavailable because their scope remains FF/SOFR.

The original FF sheet contains its configured results tab, Correlation Matrix, Volatility, C-Slot Mapping, Notes and an account worked example. Removing the separate FF example launcher did not remove the example generated by the main writer.

Native formulas are checked against Python results after publication. Inter-product monetary outputs are formatted as USD with two decimal places on every publish. Values stay numeric; parentheses mean negative losses. Writers clear/rewrite their managed ranges, so manual values or formatting may be overwritten.

## Local configuration

Use a Python environment compatible with the dependency versions in `requirements.txt` and `requirements-provider.txt`:

```powershell
python -m pip install -r requirements.txt
python -m pip install -r requirements-provider.txt
```

The requirements retain historical version pins and some legacy web dependencies. Installation into a different Python version has not been validated. Run commands from the repository root.

| Local file | Purpose |
| --- | --- |
| `var_config.local.json` | Positions DB and original FF sheet settings; copy `var_config.example.json` |
| `historical_db.local.json` | History MySQL settings: `host`, `port`, `user`, `password`, `database` (`generic_contract_data`) |
| `provider.local.json` | LSEG `app_key`; copy `provider.example.json` |
| `google-credentials.json` | Google service-account key; share both destination sheets with it as Editor |
| `historical_var.local.json` | Verified base `history_run_id`; copy its example |
| `cross_product_var.local.json` | Separate sheet ID, selected accounts, sampling and polling; copy its example |
| `lgbgg075_var.local.json` | `{"estr_history_run_id":"<verified-ESTR-run-id>"}`; required to include LGBGG075 |
| `refinitiv_refresh.local.json` | New base-history fetching/cleaning settings; copy its example |

`var_config.py` supports environment overrides: `DB_HOST_STELLARRISK`, `DB_USER_STELLARRISK`, `DB_PASS_STELLARRISK`, `DB_NAME_STELLARRISK`, `GOOGLE_SHEET_ID`, `GOOGLE_SHEET_TAB`, and `GOOGLE_CREDENTIALS_FILE`. The inter-product writer refuses the original FF destination.

Keep LSEG Workspace signed in for provider-reference refreshes. The app key must have the required entitlement. MySQL and LAN/VPN connectivity must also be available.

Credentials, local configurations, SQL dumps, reports, outputs, caches and logs are ignored by Git. A fresh clone is **not a data backup**: restore the MySQL runs and verification/reference snapshots under `reports/historical/`, including their referenced source files. The saved ESTR mapping and verified data are required; the one-time ESTR reconstruction commands have been retired.

## Running the reports

| Command | Effect |
| --- | --- |
| `python fed_funds_var.py --dry-run` | Calculate FF locally without publishing |
| `python fed_funds_var.py --once` | Publish FF once |
| `python var_live_daemon.py` | Run the continuous FF writer |
| `python cross_product_var.py` | Calculate the inter-product report locally |
| `python cross_product_var.py --publish` | Publish once |
| `python cross_product_var.py --publish --loop` | Run the continuous inter-product writer |

Both writers poll positions every 30 seconds and publish on position changes or when 60 seconds have elapsed, subject to processing time. Inter-product intervals are configurable. LGBGG075 recalculates on each publication. History reloads hourly; current provider references refresh daily.

`WATCH_VAR_WRITERS.ps1` checks every 30 seconds and restarts missing writers. It supervises both Sheets writers and, once `var_results_db.local.json` and a successful first-publication receipt exist, the all-account database writer. `INSTALL_VAR_AUTOSTART.ps1` installs its current-user Windows Startup shortcut. It starts after user login, not as a system service. A mutex prevents duplicate supervisors.

`START_CROSS_PRODUCT_VAR.ps1` is a manual joint-writer launcher that checks for an existing process. `START_VAR_DAEMON.bat` is a manual FF launcher, not a supervisor. Avoid duplicate writers. Disable autostart by removing `VAR Writers.lnk` from the user's Startup folder and stopping the supervisor.

Logs are `var_autostart.log`, `var_daemon.stdout.log` / `.stderr.log`, `cross_product_var.stdout.log` / `.stderr.log`, and `account_var_db.stdout.log` / `.stderr.log`. Previous logs end in `.log.previous`. Local results are in `reports/fed_funds/`, `reports/cross_product/`, `reports/selected_accounts/` and `reports/account_var/`.

## Fetching and cleaning historical prices

`refresh_refinitiv_history.py` builds a new base run directly from LSEG. It uses `daily_closes` only for product discovery, applies `product_contract_caps.py`, and writes provider actuals/supported spread estimates to the versioned new table.

```powershell
python refresh_refinitiv_history.py
python refresh_refinitiv_history.py --apply
python verify_refinitiv_history.py --run <run-id>
```

The first command previews; `--apply` writes. `--resume <run-id>` continues an identical configuration and scope. `--products <code> ...` limits the products. The Windows wrapper `RUN_REFINITIV_HISTORY.ps1` **writes by default**; use `-Preview` for its preview mode. History fetching is not part of writer autostart.

After verification, select a suitable complete run in the local history configuration. A focused single-product run cannot replace the base run if required FF/SOFR/EURIBOR/SONIA products are absent. The general fetcher supports unadjusted `TRDPRC_1`; it does not recreate the retired dated-contract ESTR settlement workflow.

The shared spread cleaner requires:

- Actual prices for both adjacent contracts on the target date.
- At least 10 earlier observations for each same-physical-contract spread pair, using the latest 20 within 60 calendar days.
- At least 20 earlier masked-price validation cases; spread error must be no worse than expiry-aware forward-fill.
- Agreement between the left/right implied prices within the earlier validation range.

It preserves non-null actuals, uses no future prices and never reuses estimates as source prices, training data or validation truth. Unsupported edge slots, unavailable neighbours and insufficient histories remain missing. A cleaning pass does not guarantee a complete grid or exact reconstruction of unobserved prices.

The standalone `clean_spread_prices.py` command targets the older `daily_closes` table and protects FF/SOFR3; the new-table refresh explicitly enables their cleaning. `audit_historical_closes.py` also currently audits the old table, so its output is not coverage of the live pinned run.

## Tests and verification

```powershell
python -m unittest discover -s tests -v
python verify_refinitiv_history.py --run <base-run-id>
python verify_var_writers.py
python verify_lgbgg075_sheet.py
```

The retained suite has **58 tests** covering contract dates, provider references, units/covariance, same-expiry returns, cleaning safeguards, source preservation, coverage counts, account aggregation, FX conversion and database snapshot replacement/rollback. Tests use fixtures without database or Sheets writes. Verification commands read the configured databases/sheets and save local reports.

These checks establish consistency with implemented rules and sources. They do not certify the vendor's generic-roll convention or constitute a VaR backtest. `verify_refinitiv_history.py` checks source/provenance safeguards but does not independently recompute every estimated price.

## Retained legacy tools and known mapping difference

`app.py`, `var_per_account.py`, the correlation workbook, PWA assets and Railway files are legacy material, not the current frontend. Do not use the old workbook-based exporter to refresh the live Sheets.

The older same-expiry cleaners, Excel import/reconciliation helpers, SQL inspection tools and provider-access checks remain for historical investigation. `contract_reference.py` contains the shared `ProviderExpiryMap` used by production cleaning. The old comparison experiment has been removed; the remaining SOFR Excel importer owns its workbook-reading and reconciliation helpers. `selected_accounts_var.py` is an earlier snapshot prototype, not the current selected-account engine.

`contract_reference.py` retains the live SOFR date rules, current ESTR mapping/validation and provider expiry parser. ESTR keeps the expiring contract through its last trading day and rolls next day. The supplied generic CSV rolls one day earlier; all 21,645 overlapping prices matched after accounting for that shift. Our reconstructed mapping is not a certified vendor generic export.

The retired fetch/cleaning/generator tools and obsolete audits/tests are no longer in the checkout. Existing MySQL runs, raw prices, backups and local reports were preserved.

## Troubleshooting

- **Positions unavailable:** check positions DB settings and LAN/VPN access.
- **Provider/reference error:** keep Workspace signed in, check entitlement and inspect the current-reference cache/date.
- **Unverified history:** check run/product status and required local verification/source snapshots; do not bypass the verification gate.
- **Stale prices:** compare history/reference dates with the positions timestamp. Hourly reload does not fetch new history.
- **LGBGG075 missing:** check its local configuration, verified ESTR run/mapping and EUR/GBP FX rates.
- **Sheet changes overwritten:** managed ranges belong to the publisher. Keep formula tabs that feed Accounts, and set currency formatting in code.
- **Writer stopped:** inspect supervisor/worker logs and startup configuration.

Documentation updated: **7 December 2026**.
