"""All-account futures VaR. Source databases are read-only; no Sheets writes."""
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import json
import logging
import math
from pathlib import Path
import re
import time
import uuid
import warnings

import mysql.connector
import numpy as np

import var_config as v
from contract_reference import calendar, map_day, validate_references
from cross_product_var import calibration

ROOT = Path(__file__).resolve().parent
OUT = ROOT / 'reports/account_var'
IST = timezone(timedelta(hours=5, minutes=30))
# Exact instrument mappings only. Micro/standard contracts are not substituted.
PRODUCTS = {
    '1 Month SOFR': ('FUT-9C-CN', 'XCME', 'USD'),
    '3 Month SOFR': ('FUT-9C-CM', 'XCME', 'USD'),
    'CME 30DayFedFunds': ('FUT-01-41', 'XCBT', 'USD'),
    'COMEX 1000oz Silver': ('FUT-04-S<', 'XCEC', 'USD'),
    'COMEX Silver': ('FUT-04-39', 'XCEC', 'USD'),
    'CRA': ('FUT-10-C7', 'XMOD', 'CAD'),
    'E-MICRO COMEX Gold': ('FUT-04-MG', 'XCEC', 'USD'),
    'EURIBOR': ('FUT-05-SF', 'IFLL', 'EUR'),
    'FTSE': ('FUT-05-FT', 'IFLL', 'GBP'),
    'ICE 3 MONTH SARON': ('FUT-05-NI', 'IFLL', 'CHF'),
    'ICE Brent Crude': ('FUT-19-BC', 'IFEU', 'USD'),
    'JPY': ('FUT-16-J1', 'XCME', 'USD'),
    'MINI-S&P500': ('FUT-16-ES', 'XCME', 'USD'),
    'MPC Dated SONIA': ('ICE-MPCSD', 'IFLL', 'GBP'),
    'Natural Gas (Phy)': ('FUT-07-NG', 'XNYM', 'USD'),
    'S&P500 Micro': ('FUT-16-MS', 'XCME', 'USD'),
    'SONIA THREE MONTH': ('FUT-05-JI', 'IFLL', 'GBP'),
    'Three Month ESTR Indexed Future': ('ICE-EON3', 'IFLL', 'EUR'),
    'Wheat': ('FUT-01-W-', 'XCBT', 'USD'),
}


class IncompleteAccount(ValueError):
    """Expected account-specific blocker, distinct from a source-system failure."""


def read_json(path):
    return json.loads(path.read_text(encoding='utf-8-sig'))


def save_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix('.tmp')
    temp.write_text(json.dumps(value, default=str, indent=2, allow_nan=False), encoding='utf-8')
    temp.replace(path)


def read_positions():
    conn = mysql.connector.connect(host=v.DB_HOST, user=v.DB_USER, password=v.DB_PASS,
                                   database=v.DB_NAME, connection_timeout=15)
    q = conn.cursor(dictionary=True)
    try:
        conn.start_transaction(consistent_snapshot=True, readonly=True)
        q.execute("SELECT account_id,account_name,product_type,product_name,product_series,product_raw_id,"
                  "currency,exchange_mic,point_value,SUM(open_position) AS quantity,"
                  "MAX(source_updated_at) AS positions_asof FROM positions_current "
                  "WHERE is_deleted=0 AND is_aggregator=0 "
                  "GROUP BY account_id,account_name,product_type,product_name,product_series,product_raw_id,"
                  "currency,exchange_mic,point_value HAVING SUM(open_position)<>0")
        positions = q.fetchall()
        q.execute('SELECT currency,units_per_usd,rate_date FROM fx_rates_current')
        fx = {r['currency']: r for r in q.fetchall()}
        # An empty source is treated as an outage/suspicious snapshot, not a
        # command to erase the previous destination snapshot.
        if not positions:
            raise ValueError('Empty positions source; destination must remain unchanged')
        return positions, fx
    finally:
        q.close(); conn.rollback(); conn.close()


def canonical_name(name):
    return name.removeprefix('STS_')


def reference_month(row):
    if row.get('contract_month'):
        return date.fromisoformat(row['contract_month'] + '-01')
    label = row.get('CONTR_MNTH')
    match = re.fullmatch(r'([A-Z]{3})(\d{1,4})', label.upper()) if isinstance(label, str) else None
    if not match:
        raise ValueError('Unrecognized provider contract month')
    expiry = date.fromisoformat(row['EXPIR_DATE'][:10])
    years = [y for y in range(expiry.year-2, expiry.year+3) if str(y).endswith(match[2])]
    if len(years) != 1:
        raise ValueError('Ambiguous provider contract year')
    month = date(years[0], datetime.strptime(match[1], '%b').month, 1)
    if abs((month.year-expiry.year)*12 + month.month-expiry.month) > 18:
        raise ValueError('Contract month too far from expiry')
    return month


def load_current_references(codes, catalog, asof):
    path = OUT / f'references_{asof}.json'
    cached = read_json(path) if path.exists() else {'as_of': str(asof), 'products': {}}
    if cached['as_of'] != str(asof):
        raise ValueError('Wrong reference-cache date')
    missing = codes - set(cached['products'])
    if missing:
        import lseg.data as ld
        key = read_json(ROOT/'provider.local.json')['app_key']
        disabled = logging.root.manager.disable
        try:
            logging.disable(logging.CRITICAL)
            with warnings.catch_warnings():
                warnings.simplefilter('ignore')
                ld.open_session(app_key=key)
                for code in sorted(missing):
                    if code == 'ICE-EON3':
                        refs = validate_references(read_json(ROOT/'reports/historical/estr_mapping/contract_reference.json'))
                        rows = [{'Instrument': r['generic_ric'], 'contract_month': r['contract_month'],
                                 'EXPIR_DATE': r['expiry_date']} for r in map_day(asof, calendar(asof), refs)]
                    else:
                        product = catalog[code]
                        universe = [product['prefix'] + str(i) for i in range(1, product['maximum']+1)]
                        frame = ld.get_data(universe, fields=['CONTR_MNTH', 'EXPIR_DATE'])
                        if frame is None or frame.empty:
                            raise ValueError('Empty provider reference for ' + code)
                        rows = json.loads(frame.to_json(orient='records', date_format='iso'))
                    cached['products'][code] = rows
                    save_json(path, cached)
        finally:
            ld.close_session(); logging.disable(disabled)
    result = defaultdict(lambda: defaultdict(list))
    for code in codes:
        prefix = catalog[code]['prefix']
        for row in cached['products'][code]:
            if not row.get('EXPIR_DATE'):
                continue
            expiry = date.fromisoformat(row['EXPIR_DATE'][:10])
            if expiry < asof:
                continue
            ric = row['Instrument']
            if not ric.startswith(prefix) or not ric[len(prefix):].isdigit():
                raise ValueError('Unexpected reference instrument')
            month = reference_month(row)
            result[code][month.strftime('%b%y').upper()].append((ric, expiry))
    return result


def load_history(codes, runs, asof):
    db = read_json(ROOT/'historical_db.local.json')
    conn = mysql.connector.connect(**db, connection_timeout=15)
    q = conn.cursor()
    h = {k: {} for k in ('prices', 'dates', 'expiry_maps', 'expiry_inverse')}
    latest = {}
    try:
        conn.start_transaction(consistent_snapshot=True, readonly=True)
        for code in sorted(codes):
            run = runs[code]
            directory = 'estr_cleaning' if code == 'ICE-EON3' else 'refinitiv_refresh'
            audit = read_json(ROOT/f'reports/historical/{directory}/{run}/verification.json')
            if audit.get('status') != 'passed' or audit.get('run_id') != run:
                raise ValueError('History has not passed verification: ' + code)
            q.execute('SELECT status FROM refinitiv_history_runs WHERE run_id=%s', (run,))
            if q.fetchone() not in [('completed',), ('completed_with_gaps',)]:
                raise ValueError('Incomplete history run')
            q.execute('SELECT status FROM refinitiv_history_products WHERE run_id=%s AND ctr_code=%s', (run, code))
            if q.fetchone() != ('verified',):
                raise ValueError('Unverified historical product: ' + code)
            q.execute('SELECT trade_date,generic_ric,close_value,expiry_date,price_kind,source_field '
                      'FROM daily_closes_refinitiv WHERE run_id=%s AND ctr_code=%s', (run, code))
            prices, dates, identities, inverse = {}, set(), {}, defaultdict(dict)
            ambiguous = set()
            for day, ric, value, expiry, kind, field in q:
                if day > asof:
                    continue
                if kind not in ('actual', 'spread_estimate'):
                    raise ValueError('Unsupported price kind')
                if kind == 'actual' and field != ('SETTLE' if code == 'ICE-EON3' else 'TRDPRC_1'):
                    raise ValueError('Wrong actual price field')
                if (day, ric) in prices or not math.isfinite(float(value)):
                    raise ValueError('Duplicate or nonfinite historical price')
                prices[day, ric] = float(value); dates.add(day)
                if expiry is not None and expiry >= day:
                    identities[day, ric] = expiry
                    if expiry in inverse[day]:
                        ambiguous.add((day, expiry))
                    inverse[day][expiry] = ric
                    if value > 0 and ((code, expiry) not in latest or day > latest[code, expiry][0]):
                        latest[code, expiry] = day, float(value), ric
            if not prices:
                raise ValueError('Previously verified history is empty: ' + code)
            for day, expiry in ambiguous:
                inverse[day].pop(expiry, None)
            for key, values in [('prices', prices), ('dates', dates), ('expiry_maps', identities), ('expiry_inverse', inverse)]:
                h[key][code] = values
    finally:
        q.close(); conn.rollback(); conn.close()
    return h, latest


def prepare_account(positions, fx, references, latest, available_codes):
    if any(p['product_type'] != 'F' for p in positions):
        raise IncompleteAccount('Options/nonfutures require a separate risk model')
    merged = {}
    for p in positions:
        name = canonical_name(p['product_name'])
        if name not in PRODUCTS:
            raise IncompleteAccount('No verified product mapping: ' + name)
        code, mic, currency = PRODUCTS[name]
        if code not in available_codes:
            raise IncompleteAccount('No saved historical prices: ' + name)
        if p['exchange_mic'] != mic or p['currency'] != currency:
            raise IncompleteAccount('Product exchange/currency mismatch: ' + name)
        value = float(p['point_value']) if p['point_value'] is not None else float('nan')
        if not math.isfinite(value) or value <= 0:
            raise IncompleteAccount('Invalid price-point value: ' + name)
        key = code, p['product_series'].strip().upper()
        if key not in merged:
            merged[key] = {'code': code, 'name': name, 'series': key[1], 'quantity': Decimal(0),
                           'point_value': value, 'currency': currency}
        if merged[key]['point_value'] != value:
            raise IncompleteAccount('Inconsistent point values for ' + name)
        merged[key]['quantity'] += Decimal(str(p['quantity']))
    factors = []
    for (code, series), p in sorted(merged.items()):
        if not p['quantity']:
            continue
        matches = references.get(code, {}).get(series, [])
        if len(matches) != 1:
            raise IncompleteAccount('Missing/ambiguous current reference: ' + p['name'] + ' ' + series)
        ric, expiry = matches[0]
        reference = latest.get((code, expiry))
        if reference is None:
            raise IncompleteAccount('No positive saved price for held expiry: ' + p['name'] + ' ' + series)
        rate = fx.get(p['currency'])
        divisor = 1.0 if p['currency'] == 'USD' else float(rate['units_per_usd']) if rate else float('nan')
        if not math.isfinite(divisor) or divisor <= 0:
            raise IncompleteAccount('Missing/invalid FX rate: ' + p['currency'])
        day, price, source_ric = reference
        factors.append({'product': code, 'product_name': p['name'], 'generic_ric': ric, 'series': series,
                        'quantity': float(p['quantity']), 'log_sensitivity': price*p['point_value']/divisor,
                        'reference_price': price, 'reference_date': str(day), 'reference_ric': source_ric,
                        'local_point_value': p['point_value'], 'currency': p['currency'], 'units_per_usd': divisor,
                        'fx_date': str(rate['rate_date']) if rate else None})
    if not factors:
        raise IncompleteAccount('Zero net futures positions')
    return factors


def calculate_account(positions, fx, references, latest, history, runs, run_id, calculated_at):
    factors = prepare_account(positions, fx, references, latest, set(history['prices']))
    codes = {f['product'] for f in factors}
    h = {key: {code: values[code] for code in codes} for key, values in history.items()}
    try:
        cov, matrix, observations, quality = calibration(h, factors, 252, 60, 'log_return')
    except ValueError as exc:
        if str(exc).startswith('Only '):
            raise IncompleteAccount(str(exc)) from exc
        raise
    quantity = np.array([f['quantity'] for f in factors])
    direct = float(np.std(matrix@quantity, ddof=1))
    variance = float(quantity@cov@quantity)
    if not np.isfinite(direct) or not np.isclose(direct**2, variance, rtol=1e-8, atol=1e-5):
        raise ValueError('Account covariance/direct P&L reconciliation failed')
    ids = {str(p['account_id']) for p in positions}
    names = {p['account_name'] for p in positions}
    if len(ids) != 1 or len(names) != 1:
        raise ValueError('Mixed account identity')
    timestamps = [p['positions_asof'] for p in positions if p.get('positions_asof') is not None]
    return {'account_id': ids.pop(), 'account_name': names.pop(), 'var95_usd': -1.645*direct,
            'volatility_usd': direct, 'observations': len(observations),
            'sample_start': quality['sample_first_change'], 'sample_end': quality['sample_last_change'],
            'products': sorted({f['product_name'] for f in factors}), 'history_runs': {code: runs[code] for code in sorted(codes)},
            'positions_asof': max(timestamps).isoformat() if timestamps else None,
            'calculated_at_utc': calculated_at, 'calculation_run_id': run_id,
            'metadata': {'model': 'one_day_zero_mean_delta_normal_log_returns', 'currency': 'USD',
                         'positions_asof_timezone': 'source_database_unspecified',
                         'fx_risk_modelled': False, 'factors': factors}}


class AccountVarEngine:
    def __init__(self):
        self.context = None
        self.loaded_at = 0
        self.signature = None

    def calculate(self):
        positions, fx = read_positions()
        asof = datetime.now(IST).date()
        base = read_json(ROOT/'historical_var.local.json')['history_run_id']
        estr = read_json(ROOT/'lgbgg075_var.local.json')['estr_history_run_id']
        manifest = read_json(ROOT/f'reports/historical/refinitiv_refresh/{base}/status.json')
        catalog = {p['code']: p for p in manifest['catalog']}
        available = {code for code, p in manifest['products'].items() if p.get('status') == 'verified' and p.get('actual_rows', 0)}
        available.add('ICE-EON3')
        held = {PRODUCTS[canonical_name(p['product_name'])][0] for p in positions
                if p['product_type'] == 'F' and canonical_name(p['product_name']) in PRODUCTS}
        codes = held & available
        runs = {code: estr if code == 'ICE-EON3' else base for code in codes}
        signature = str(asof), base, estr, tuple(sorted(codes))
        if self.signature != signature or time.monotonic()-self.loaded_at >= 3600:
            references = load_current_references(codes, catalog, asof)
            history, latest = load_history(codes, runs, asof)
            self.context = references, history, latest
            self.signature = signature; self.loaded_at = time.monotonic()
        references, history, latest = self.context
        grouped = defaultdict(list)
        for p in positions:
            grouped[str(p['account_id'])].append(p)
        run_id = str(uuid.uuid4())
        calculated_at = datetime.now(timezone.utc).isoformat(timespec='microseconds')
        results, skipped = [], []
        for aid, account in sorted(grouped.items()):
            try:
                results.append(calculate_account(account, fx, references, latest, history, runs, run_id, calculated_at))
            except IncompleteAccount as exc:
                skipped.append({'account_id': aid, 'account_name': account[0]['account_name'], 'reason': str(exc)})
        report = {'calculation_run_id': run_id, 'calculated_at_utc': calculated_at,
                  'source_accounts': len(grouped), 'eligible_accounts': len(results),
                  'skipped_accounts': skipped, 'results': results, 'positions_read': len(positions),
                  'history_runs': runs, 'destination_written': False}
        save_json(OUT/'latest.json', report)
        return report
