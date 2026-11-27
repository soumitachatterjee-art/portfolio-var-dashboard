"""Joint one-day Fed Funds/SOFR futures VaR with a separate Google Sheets writer.

Default: calculate and save local results. --publish writes only the configured
separate spreadsheet. --loop refreshes live positions without reloading history
on every poll. Futures only; no option delta or cross-source TT book aggregation.
"""

import argparse
from collections import Counter
from datetime import date, datetime, timedelta, timezone
import hashlib
import json
import logging
from pathlib import Path
import time
import warnings

import mysql.connector
import numpy as np
import pandas as pd

from clean_sofr3_by_expiry import ContractMap
from generate_sofr_contract_map import add_months, contract_dates
from import_sofr3_missing import save_json
from var_config import DB_HOST, DB_USER, DB_PASS, DB_NAME


ROOT = Path(__file__).resolve().parent
OUTPUT = ROOT / "reports" / "cross_product"
ALIASES = {"CME 30DayFedFunds": "FF", "STS_CME 30DayFedFunds": "FF",
           "3 Month SOFR": "SOFR3", "STS_3 Month SOFR": "SOFR3"}
CODES = {"FF": "FUT-01-41", "SOFR3": "FUT-9C-CM"}
MULTIPLIERS = {"FF": 4167.0, "SOFR3": 2500.0}
IST = timezone(timedelta(hours=5, minutes=30))


def now_ist():
    return datetime.now(IST)


def load_reference(force=False):
    """Current provider mapping includes unheld contracts and serial months."""
    path = OUTPUT / "reference.json"
    today = now_ist().date()
    if path.exists() and not force:
        cached = json.loads(path.read_text(encoding="utf-8"))
        if cached["as_of"] == today.isoformat():
            return cached
    import lseg.data as ld
    key = json.loads((ROOT / "provider.local.json").read_text(encoding="utf-8-sig"))["app_key"]
    disabled = logging.root.manager.disable
    logging.disable(logging.CRITICAL)
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            ld.open_session(app_key=key)
            universe = [f"FFc{i}" for i in range(1, 36)] + [f"SRAc{i}" for i in range(1, 46)]
            data = ld.get_data(universe=universe, fields=["CONTR_MNTH", "EXPIR_DATE"])
            rows = json.loads(data.to_json(orient="records", date_format="iso"))
    finally:
        try:
            ld.close_session()
        finally:
            logging.disable(disabled)
    if len(rows) != 80:
        raise ValueError("Incomplete current provider contract reference")
    mapping = current_reference_mapping(rows, today)
    result = {"as_of": today.isoformat(), "mapping": mapping, "provider_rows": rows}
    OUTPUT.mkdir(parents=True, exist_ok=True)
    save_json(path, result)
    return result


def current_reference_mapping(rows, today):
    """Validate provider identities without assuming the current serial slot count."""
    expected_rics = {f"FFc{i}" for i in range(1, 36)} | {f"SRAc{i}" for i in range(1, 46)}
    if len(rows) != 80 or {row["Instrument"] for row in rows} != expected_rics:
        raise ValueError("Incomplete or duplicate current provider instruments")
    mapping = {"FF": {}, "SOFR3": {}}
    for row in rows:
        ric = row["Instrument"]
        expiry = date.fromisoformat(row["EXPIR_DATE"][:10])
        group = "FF" if ric.startswith("FFc") else "SOFR3"
        if group == "FF":
            year, month = expiry.year, expiry.month
            slot = int(ric[3:])
            if (year, month) != add_months(today.year, today.month, slot - 1):
                raise ValueError("Fed Funds provider listing does not match the monthly convention")
        else:
            # SOFR contract month is the start of its reference quarter;
            # provider expiration is three calendar months later. Derive the
            # year from the full expiry, not the ambiguous one-digit month label.
            year, month = add_months(expiry.year, expiry.month, -3)
            _, settlement = contract_dates(year, month)
            if settlement != expiry:
                raise ValueError(f"Invalid provider SOFR expiry for {ric}")
        if expiry < today:
            raise ValueError(f"Expired provider reference for {ric}")
        series = date(year, month, 1).strftime("%b%y").upper()
        if row["CONTR_MNTH"] != date(year, month, 1).strftime("%b").upper() + str(year)[-1]:
            raise ValueError("Provider reference-month label mismatch")
        if series in mapping[group]:
            raise ValueError(f"Duplicate provider contract month: {group} {series}")
        mapping[group][series] = ric
    return mapping


def load_positions(reference, groups=None, account_names=None):
    conn = mysql.connector.connect(host=DB_HOST, user=DB_USER, password=DB_PASS,
                                   database=DB_NAME, connection_timeout=10)
    c = conn.cursor(dictionary=True)
    try:
        conn.start_transaction(consistent_snapshot=True, readonly=True)
        aliases={name:group for name,group in ALIASES.items() if not groups or group in groups}
        placeholders = ",".join(["%s"] * len(aliases))
        account_clause=''
        params=list(aliases)
        if account_names:
            account_clause=' AND account_name IN ('+','.join(['%s']*len(account_names))+')'
            params.extend(account_names)
        c.execute("SELECT account_id, MAX(account_name) AS account_name, product_name, product_series, "
                  "SUM(open_position) AS quantity, MIN(point_value) AS min_multiplier, "
                  "MAX(point_value) AS max_multiplier, MAX(source_updated_at) AS source_updated_at "
                  f"FROM positions_current WHERE product_name IN ({placeholders}) AND product_type='F' "
                  "AND is_deleted=0 AND is_aggregator=0 "+account_clause+" GROUP BY account_id,product_name,product_series "
                  "HAVING SUM(open_position)<>0", params)
        raw = c.fetchall()
    finally:
        c.close()
        conn.rollback()
        conn.close()
    merged = {}
    for row in raw:
        group = ALIASES[row["product_name"]]
        multiplier = MULTIPLIERS[group]
        if row["min_multiplier"] is None or float(row["min_multiplier"]) != multiplier or float(row["max_multiplier"]) != multiplier:
            raise ValueError(f"Unexpected price-point multiplier for {group}")
        series = row["product_series"].strip().upper()
        ric = reference["mapping"][group].get(series)
        if not ric:
            raise ValueError(f"Unmapped nonzero position: {group} {series}")
        key = str(row["account_id"]), group, ric
        item = merged.setdefault(key, {"account_id": key[0], "account_name": row["account_name"],
            "product": group, "series": series, "generic_ric": ric, "quantity": 0,
            "point_value": multiplier, "price_bpv": multiplier / 100.0, "source_updated_at": ""})
        item['current_expiry']=next(r['EXPIR_DATE'][:10] for r in reference['provider_rows'] if r['Instrument']==ric)
        item["quantity"] += int(row["quantity"])
        stamp = row["source_updated_at"].isoformat() if row["source_updated_at"] else ""
        item["source_updated_at"] = max(item["source_updated_at"], stamp)
    result = sorted([row for row in merged.values() if row["quantity"] != 0],
                    key=lambda row: (row["account_id"], row["product"], row["series"]))
    if not result:
        raise ValueError("No nonzero futures positions found for either product")
    return result


def load_account_registry(names):
    if not names:return {}
    conn=mysql.connector.connect(host=DB_HOST,user=DB_USER,password=DB_PASS,database=DB_NAME,connection_timeout=10)
    c=conn.cursor()
    try:
        c.execute('SELECT DISTINCT account_name,account_id FROM positions_current WHERE account_name IN ('+
                  ','.join(['%s']*len(names))+') AND is_deleted=0',names)
        registry={}
        for name,account_id in c:
            if name in registry and registry[name]!=str(account_id):raise ValueError('Ambiguous account name: '+name)
            registry[name]=str(account_id)
        return registry
    finally:c.close();conn.close()


def load_history():
    from var_history import load_history as load_verified_history
    return load_verified_history()


def factors_from_positions(positions):
    factors = {}
    for row in positions:
        key = row["product"], row["generic_ric"]
        factors[key] = {"product": key[0], "generic_ric": key[1], "series": row["series"],
                        "point_value": row["point_value"], "price_bpv": row["price_bpv"]}
        if 'current_expiry' in row:factors[key]['current_expiry']=row['current_expiry']
    return sorted(factors.values(), key=lambda row: (row["product"],
                  int(row["generic_ric"][3:] if row["product"] == "FF" else row["generic_ric"][4:])))


def attach_reference_prices(history, factors):
    """Latest saved close for the actual expiry held now, across historical slots."""
    if 'expiry_maps' in history:
        for f in factors:
            group=f['product'];expiry=date.fromisoformat(f['current_expiry'])
            candidates=[(day,ric,price) for (day,ric),price in history['prices'][group].items()
                        if day<=now_ist().date() and history['expiry_maps'][group].get((day,ric))==expiry]
            if not candidates:raise ValueError(f"Reference price unavailable for {group} {f['series']}")
            day,ric,price=max(candidates)
            if not np.isfinite(price) or price<=0:raise ValueError('Positive reference price required')
            f.update(reference_date=day.isoformat(),reference_ric=ric,reference_price=price,
                     log_sensitivity=price*f['point_value'])
        return
    requested = {(f['product'], f['series']) for f in factors}
    latest = {}
    for group, prices in history['prices'].items():
        for (day, ric), price in prices.items():
            if day > now_ist().date():
                continue
            if group == 'FF':
                year, month = add_months(day.year, day.month, int(ric[3:])-1)
            else:
                identity = history['sofr_mapping'].lookup(day, ric)
                if identity is None:
                    continue
                year, month = map(int, identity[0].split(':')[-1].split('-'))
            series = date(year, month, 1).strftime('%b%y').upper()
            key = group, series
            if key not in requested:
                continue
            if key not in latest or day > latest[key][0]:
                latest[key] = day, ric, price
    for f in factors:
        item = latest.get((f['product'], f['series']))
        if item is None or not np.isfinite(item[2]) or item[2] <= 0:
            raise ValueError(f"Positive reference close unavailable for {f['product']} {f['series']}")
        f.update(reference_date=item[0].isoformat(), reference_ric=item[1], reference_price=item[2],
                 log_sensitivity=item[2] * 100.0 * f['price_bpv'])


def calibration(history, factors, lookback, minimum, return_method="price_difference"):
    if return_method not in ("price_difference", "log_return"):
        raise ValueError("Unknown return method")
    prices, mapping = history["prices"], history.get("sofr_mapping")
    groups={f['product'] for f in factors}
    start = max(min(history['dates'][g]) for g in groups)
    end = min(max(history['dates'][g]) for g in groups)
    # Explicit weekdays prevent a gap in both feeds being silently treated as one day.
    calendar = [stamp.date() for stamp in pd.bdate_range(start, end)]
    all_dates = {day for group in history["dates"].values() for day in group}
    inverse = {}
    for day in calendar if 'expiry_maps' not in history else []:
        inverse[day] = {}
        for slot in range(1, 45):
            identity = mapping.lookup(day, f"SRAc{slot}")
            if identity:
                inverse[day][identity[0]] = f"SRAc{slot}"
    observations, rejected = [], Counter()
    for previous, today in zip(calendar, calendar[1:]):
        changes, log_returns = [], []
        missing = None
        for factor in factors:
            group, ric = factor["product"], factor["generic_ric"]
            if 'expiry_maps' in history:
                expiry=history['expiry_maps'][group].get((today,ric))
                previous_ric=history['expiry_inverse'][group].get(previous,{}).get(expiry)
                if expiry is None or previous_ric is None:
                    missing='same-expiry paired metadata unavailable';break
            elif group == "SOFR3":
                identity = mapping.lookup(today, ric)
                if identity is None:
                    missing = "unmapped SOFR target"
                    break
                previous_ric = inverse[previous].get(identity[0])
                if previous_ric is None:
                    missing = "same SOFR contract unavailable on previous weekday"
                    break
            else:
                slot = int(ric[3:])
                month_step = (today.year - previous.year) * 12 + today.month - previous.month
                previous_ric = f"FFc{slot + month_step}"
            a, b = prices[group].get((previous, previous_ric)), prices[group].get((today, ric))
            if a is None or b is None:
                missing = "missing paired close"
                break
            if not np.isfinite(a) or not np.isfinite(b):
                missing = "nonfinite paired close"
                break
            if return_method == "log_return":
                if a <= 0 or b <= 0:
                    missing = "nonpositive paired close (log undefined)"
                    break
                log_return = float(np.log(b / a))
                log_returns.append(log_return)
                changes.append(log_return * factor['log_sensitivity'])
            else:
                change_in_bp = 100.0 * (b - a)
                changes.append(change_in_bp * factor["price_bpv"])
        if missing:
            rejected[missing] += 1
        else:
            observations.append({"previous_date": previous.isoformat(), "date": today.isoformat(),
                                 "changes": changes, "log_returns": log_returns})
    used = observations[-lookback:]
    if len(used) < minimum:
        raise ValueError(f"Only {len(used)} aligned same-contract changes; minimum is {minimum}")
    matrix = np.array([row["changes"] for row in used], dtype=float)
    covariance = np.atleast_2d(np.cov(matrix, rowvar=False, ddof=1))
    if not np.isfinite(covariance).all():
        raise ValueError("Nonfinite joint covariance")
    eigenvalues = np.linalg.eigvalsh(covariance)
    if float(eigenvalues.min()) < -1e-8 * max(1.0, float(np.diag(covariance).max())):
        raise ValueError("Joint covariance fails positive-semidefinite check")
    return covariance, matrix, used, {
        "observations": len(used), "all_available_aligned_changes": len(observations),
        "sample_first_change": used[0]["date"], "sample_last_change": used[-1]["date"],
        "source_first_date": start.isoformat(), "source_last_common_date": end.isoformat(),
        "weekend_dates_excluded": sum(day.weekday() >= 5 for day in all_dates),
        "rejected_pairs": dict(rejected), "minimum_covariance_eigenvalue": float(eigenvalues.min()),
    }


def variance(vector, covariance):
    value = float(vector @ covariance @ vector)
    tolerance = 1e-8 * max(1.0, float(np.abs(vector) @ np.abs(covariance) @ np.abs(vector)))
    if value < -tolerance:
        raise ValueError("Negative portfolio variance")
    return max(value, 0.0)


def portfolio_metrics(vector, covariance, factors):
    mask = np.array([row["product"] == "FF" for row in factors])
    ff = np.where(mask, vector, 0.0)
    sofr = np.where(mask, 0.0, vector)
    ff_vol = float(np.sqrt(variance(ff, covariance)))
    sofr_vol = float(np.sqrt(variance(sofr, covariance)))
    combined = float(np.sqrt(variance(vector, covariance)))
    cross_covariance = float(ff @ covariance @ sofr)
    correlation = cross_covariance / (ff_vol * sofr_vol) if ff_vol and sofr_vol else None
    if correlation is not None and abs(correlation) > 1 + 1e-8:
        raise ValueError("Product P&L correlation exceeds its valid range")
    return {"ff_volatility": ff_vol, "sofr_volatility": sofr_vol,
            "combined_volatility": combined, "ff_var95": -1.645 * ff_vol,
            "ff_var99": -2.326 * ff_vol, "sofr_var95": -1.645 * sofr_vol,
            "sofr_var99": -2.326 * sofr_vol, "combined_var95": -1.645 * combined,
            "combined_var99": -2.326 * combined,
            "diversification95": 1.645 * (ff_vol + sofr_vol - combined),
            "product_pnl_correlation": correlation,
            "ff_price_bpv": float(ff @ np.array([row["price_bpv"] for row in factors])),
            "sofr_price_bpv": float(sofr @ np.array([row["price_bpv"] for row in factors]))}


def calculate(positions, history, config):
    factors = factors_from_positions(positions)
    attach_reference_prices(history, factors)
    covariance, matrix, observations, quality = calibration(
        history, factors, int(config["lookback_observations"]), int(config["minimum_observations"]), return_method="log_return")
    index = {(row["product"], row["generic_ric"]): i for i, row in enumerate(factors)}
    accounts = {}
    for row in positions:
        account = accounts.setdefault(row["account_id"], {"name": row["account_name"], "vector": np.zeros(len(factors))})
        account["vector"][index[(row["product"], row["generic_ric"])]] += row["quantity"]
    results = []
    for account_id, account in sorted(accounts.items(), key=lambda item: item[1]["name"]):
        results.append({"account_id": account_id, "account_name": account["name"],
                        **portfolio_metrics(account["vector"], covariance, factors)})
    net = np.sum([account["vector"] for account in accounts.values()], axis=0)
    aggregate = portfolio_metrics(net, covariance, factors)
    # Independent check: covariance VaR agrees with the sample P&L standard deviation.
    direct_vol = float(np.std(matrix @ net, ddof=1))
    if not np.isclose(direct_vol, aggregate["combined_volatility"], rtol=1e-9, atol=1e-6):
        raise ValueError("Direct P&L and covariance calculations disagree")
    timestamp = now_ist().isoformat(timespec="seconds")
    for i, factor in enumerate(factors):
        factor["net_position"] = float(net[i])
        factor["one_contract_daily_volatility"] = float(np.sqrt(max(covariance[i, i], 0)))
    quality.update({"positions_timestamp_ist": timestamp, "accounts": len(results),
                    "risk_factors": len(factors),
                    "history_age_calendar_days": (now_ist().date() - date.fromisoformat(quality["sample_last_change"])).days})
    quality['history_source']=history.get('source',{})
    return {"timestamp_ist": timestamp, "aggregate": aggregate, "accounts": results,
            "positions": positions, "factors": factors, "covariance": covariance.tolist(),
            "observations": observations, "quality": quality,
            "return_method": "log_return",
            "display_scale_vs_dollar_var": 1.0,
            "log_covariance": np.atleast_2d(np.cov(np.asarray([o['log_returns'] for o in observations]), rowvar=False, ddof=1)).tolist(),
            "scope": "Stellar futures in Fed Funds and 3 Month SOFR, including verified STS aliases; options excluded",
            "method": "One-business-day, zero-mean delta-normal VaR using same-physical-contract log price returns LN(Pt/Pprevious); dollar sensitivity = latest available same-expiry close x 100 x $/bp (equivalently, price x point value); conversion applied once; complete joint sample; P&L is linearized in log returns"}



def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=ROOT / "cross_product_var.local.json")
    parser.add_argument("--publish", action="store_true")
    parser.add_argument("--loop", action="store_true")
    parser.add_argument("--refresh-reference", action="store_true")
    args = parser.parse_args()
    config = json.loads(args.config.read_text(encoding="utf-8-sig"))
    OUTPUT.mkdir(parents=True, exist_ok=True)
    history, loaded_at = None, 0
    last_hash, published_at = None, 0
    while True:
        try:
            reference = load_reference(force=args.refresh_reference)
            args.refresh_reference = False
            positions = load_positions(reference,account_names=config.get('account_names'))
            fingerprint = hashlib.sha256(json.dumps(positions, sort_keys=True).encode()).hexdigest()
            current = time.monotonic()
            if history is None or current - loaded_at >= float(config["reload_history_seconds"]):
                history, loaded_at = load_history(), current
                last_hash = None
            if fingerprint != last_hash or current - published_at >= float(config["publish_seconds"]):
                report = calculate(positions, history, config)
                if config.get('account_names'):
                    report['requested_account_names']=config['account_names']
                    report['account_registry']=load_account_registry(config['account_names'])
                    report['scope']='Selected accounts: '+', '.join(config['account_names'])+'; Fed Funds/SOFR3 futures only; other products excluded'
                if 'LGBGG075' in config.get('account_names',[]) and (ROOT/'lgbgg075_var.local.json').exists():
                    from lgbgg075_var import calculate as calculate_lgbgg075
                    report['lgbgg075']=calculate_lgbgg075(config)
                save_json(OUTPUT / "latest.json", report)
                if args.publish:
                    from cross_product_sheets import publish
                    url = publish(report, config["google_sheet_id"])
                    count=len(report['accounts'])+int(bool(report.get('lgbgg075')))
                    print(f"[{report['timestamp_ist']}] Published {count} accounts to {url}", flush=True)
                print(json.dumps({"timestamp_ist": report["timestamp_ist"],
                    "aggregate": report["aggregate"], "quality": report["quality"]}, indent=2), flush=True)
                last_hash, published_at = fingerprint, current
            if not args.loop:
                break
            time.sleep(float(config["poll_seconds"]))
        except KeyboardInterrupt:
            break
        except Exception as exc:
            if not args.loop:
                raise
            print(f"[{now_ist().isoformat()}] ERROR {type(exc).__name__}: {exc}", flush=True)
            time.sleep(float(config["poll_seconds"]))


if __name__ == "__main__":
    main()
