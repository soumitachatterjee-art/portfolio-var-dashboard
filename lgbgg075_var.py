"""Three-product LGBGG075 VaR using the existing roll-aware log-return model."""
from collections import Counter, defaultdict
from datetime import date, timedelta
import hashlib
import json
import logging
from pathlib import Path
import time
import warnings

import mysql.connector
import numpy as np

import var_config as v
from cross_product_var import attach_reference_prices, calibration, now_ist
from generate_estr_contract_map import calendar, map_day, validate_references
from refresh_refinitiv_history import digest, SELECT_COLUMNS

ROOT = Path(__file__).resolve().parent
OUT = ROOT / 'reports/selected_accounts'
PRODUCTS = {
    'EURIBOR': ('EURIBOR', 'FUT-05-SF', 'FEIc', 'EUR'),
    'SONIA THREE MONTH': ('SONIA', 'FUT-05-JI', 'SON3c', 'GBP'),
    'Three Month ESTR Indexed Future': ('ESTR', 'ICE-EON3', 'EON3c', 'EUR'),
}
_HISTORY = None
_LOADED = 0


def live_inputs():
    conn = mysql.connector.connect(host=v.DB_HOST, user=v.DB_USER, password=v.DB_PASS,
                                   database=v.DB_NAME, connection_timeout=15)
    q = conn.cursor(dictionary=True)
    try:
        conn.start_transaction(consistent_snapshot=True, readonly=True)
        q.execute("SELECT account_id,account_name,product_name,product_series,currency,"
                  "MIN(point_value) AS pv_min,MAX(point_value) AS pv_max,SUM(open_position) AS quantity,"
                  "MAX(source_updated_at) AS updated FROM positions_current WHERE account_name=%s "
                  "AND is_deleted=0 AND is_aggregator=0 AND product_type='F' "
                  "GROUP BY account_id,account_name,product_name,product_series,currency HAVING SUM(open_position)<>0",
                  ('LGBGG075',))
        positions = q.fetchall()
        q.execute("SELECT currency,units_per_usd,rate_date FROM fx_rates_current WHERE currency IN ('EUR','GBP')")
        fx = {r['currency']: r for r in q.fetchall()}
        if not positions or {p['product_name'] for p in positions} - set(PRODUCTS):
            raise ValueError('Missing positions or unsupported LGBGG075 product')
        if len({str(p['account_id']) for p in positions}) != 1:
            raise ValueError('Ambiguous account ID')
        for p in positions:
            expected = PRODUCTS[p['product_name']][3]
            if p['currency'] != expected or p['pv_min'] != 2500 or p['pv_max'] != 2500:
                raise ValueError('Unexpected currency or price-point value')
            if expected not in fx or float(fx[expected]['units_per_usd']) <= 0:
                raise ValueError('Missing positive FX rate')
        return positions, fx
    finally:
        q.close(); conn.rollback(); conn.close()


def current_mapping(today, maxima):
    OUT.mkdir(parents=True, exist_ok=True)
    path = OUT / 'lgbgg075_current_reference.json'
    if path.exists():
        cached = json.loads(path.read_text())
        if cached['as_of'] == str(today):
            return cached['mapping']
    import lseg.data as ld
    universe = [f'{prefix}{i}' for group, (_, prefix, maximum) in maxima.items()
                if group != 'ESTR' for i in range(1, maximum + 1)]
    key = json.loads((ROOT / 'provider.local.json').read_text(encoding='utf-8-sig'))['app_key']
    old_logging = logging.root.manager.disable
    try:
        logging.disable(logging.CRITICAL)
        with warnings.catch_warnings():
            warnings.simplefilter('ignore')
            ld.open_session(app_key=key)
            frame = ld.get_data(universe, fields=['CONTR_MNTH', 'EXPIR_DATE'])
            rows = json.loads(frame.to_json(orient='records', date_format='iso'))
    finally:
        ld.close_session(); logging.disable(old_logging)
    mapping = {g: {} for g in ('EURIBOR', 'SONIA', 'ESTR')}
    for row in rows:
        ric = row['Instrument']
        group = 'EURIBOR' if ric.startswith('FEIc') else 'SONIA'
        if not row.get('EXPIR_DATE'):
            continue
        expiry = date.fromisoformat(row['EXPIR_DATE'][:10])
        # SONIA contract month names the start of the accrual quarter.
        month = expiry.replace(day=1)
        if group == 'SONIA':
            from generate_estr_contract_map import shift_month
            month = shift_month(month, -3)
        series = month.strftime('%b%y').upper()
        if row['CONTR_MNTH'] != month.strftime('%b').upper() + str(month.year)[-1] or expiry < today:
            raise ValueError('Current provider month/expiry mismatch')
        if series in mapping[group]:
            raise ValueError('Duplicate current contract month')
        mapping[group][series] = {'ric': ric, 'expiry': str(expiry)}
    refs = validate_references(json.loads((ROOT / 'reports/historical/estr_mapping/contract_reference.json').read_text()))
    for row in map_day(today, calendar(today), refs):
        if not row['actual_ric']:
            raise ValueError('ESTR reference needs refreshing')
        series = date.fromisoformat(row['contract_month'] + '-01').strftime('%b%y').upper()
        mapping['ESTR'][series] = {'ric': row['generic_ric'], 'expiry': row['expiry_date']}
    path.write_text(json.dumps({'as_of': str(today), 'mapping': mapping}, indent=2))
    return mapping


def history():
    global _HISTORY, _LOADED
    if _HISTORY is not None and time.monotonic() - _LOADED < 3600:
        return _HISTORY
    config = json.loads((ROOT / 'lgbgg075_var.local.json').read_text(encoding='utf-8-sig'))
    base = json.loads((ROOT / 'historical_var.local.json').read_text(encoding='utf-8-sig'))['history_run_id']
    estr = config['estr_history_run_id']
    for audit, run in [(ROOT / f'reports/historical/refinitiv_refresh/{base}/verification.json', base),
                       (ROOT / f'reports/historical/estr_cleaning/{estr}/verification.json', estr)]:
        verified = json.loads(audit.read_text())
        if verified.get('status') != 'passed' or verified.get('run_id') != run:
            raise ValueError('Historical run has not passed verification')
    db = json.loads((ROOT / 'historical_db.local.json').read_text(encoding='utf-8-sig'))
    conn = mysql.connector.connect(**db, connection_timeout=15)
    q = conn.cursor()
    prices, dates, identities, inverse = {}, {}, {}, {}
    maxima, kinds = {}, Counter()
    try:
        conn.start_transaction(consistent_snapshot=True, readonly=True)
        for group, code, prefix, _ in PRODUCTS.values():
            run = estr if group == 'ESTR' else base
            q.execute('SELECT status FROM refinitiv_history_runs WHERE run_id=%s', (run,))
            if q.fetchone() not in [('completed',), ('completed_with_gaps',)]:
                raise ValueError('Incomplete history run')
            q.execute('SELECT status,rows_sha256 FROM refinitiv_history_products WHERE run_id=%s AND ctr_code=%s', (run, code))
            status, expected = q.fetchone()
            q.execute(f'SELECT {SELECT_COLUMNS} FROM daily_closes_refinitiv WHERE run_id=%s AND ctr_code=%s', (run, code))
            rows = q.fetchall()
            if status != 'verified' or digest(rows) != expected:
                raise ValueError('Historical product readback failed: ' + group)
            prices[group], dates[group], identities[group], inverse[group] = {}, set(), {}, defaultdict(dict)
            maxima[group] = code, prefix, max(r[5] for r in rows)
            for row in rows:
                _, day, _, _, ric, _, value, kind, expiry, field, _, _ = row
                if day < date(2023, 5, 17):
                    continue
                if kind not in ('actual', 'spread_estimate'):
                    raise ValueError('Unsupported history kind')
                if kind == 'actual' and field != ('SETTLE' if group == 'ESTR' else 'TRDPRC_1'):
                    raise ValueError('Unexpected source field')
                key = day, ric
                if key in prices[group]:
                    raise ValueError('Duplicate generic/date')
                prices[group][key] = float(value); dates[group].add(day); kinds[group + ':' + kind] += 1
                if expiry is not None and expiry >= day:
                    if expiry in inverse[group][day]:
                        raise ValueError('Ambiguous historical expiry')
                    identities[group][key] = expiry
                    inverse[group][day][expiry] = ric
    finally:
        q.close(); conn.rollback(); conn.close()
    _HISTORY = {'prices': prices, 'dates': dates, 'expiry_maps': identities, 'expiry_inverse': inverse,
                'maxima': maxima, 'source': {'database': db['database'], 'table': 'daily_closes_refinitiv',
                'base_run_id': base, 'estr_run_id': estr, 'counts': dict(kinds),
                'fields': {'ESTR': 'SETTLE', 'EURIBOR': 'TRDPRC_1', 'SONIA': 'TRDPRC_1'}}}
    _LOADED = time.monotonic()
    return _HISTORY


def metrics(matrix, quantities, products):
    pnl = matrix @ quantities
    vol = float(np.std(pnl, ddof=1))
    standalone = {}
    product_pnls = []
    product_order = ['ESTR', 'EURIBOR', 'SONIA']
    for group in product_order:
        mask = np.array([g == group for g in products])
        series = matrix[:, mask] @ quantities[mask]
        product_pnls.append(series)
        s = float(np.std(series, ddof=1))
        standalone[group] = {'volatility': s, 'var95': -1.645 * s, 'var99': -2.326 * s}
    product_cov = np.cov(product_pnls, ddof=1)
    product_std = np.sqrt(np.maximum(np.diag(product_cov), 0))
    correlation = [[float(product_cov[i,j] / (product_std[i]*product_std[j]))
                    if product_std[i] and product_std[j] else None for j in range(3)] for i in range(3)]
    return {'combined_volatility': vol, 'combined_var95': -1.645 * vol, 'combined_var99': -2.326 * vol,
            'diversification95': sum(-p['var95'] for p in standalone.values()) - 1.645 * vol,
            'standalone': standalone, 'product_order': product_order,
            'product_correlation': correlation}


def calculate(config):
    positions, fx = live_inputs()
    hist = history()
    reference = current_mapping(now_ist().date(), hist['maxima'])
    factors = []
    for p in positions:
        group = PRODUCTS[p['product_name']][0]
        series = p['product_series'].strip().upper()
        current = reference[group].get(series)
        if current is None:
            raise ValueError(f'Unmapped held contract: {group} {series}')
        rate = fx[p['currency']]
        factors.append({'product': group, 'series': series, 'generic_ric': current['ric'],
                        'current_expiry': current['expiry'], 'quantity': float(p['quantity']),
                        'currency': p['currency'], 'local_point_value': float(p['pv_min']),
                        'units_per_usd': float(rate['units_per_usd']), 'fx_date': str(rate['rate_date']),
                        'point_value': float(p['pv_min']) / float(rate['units_per_usd'])})
    factors.sort(key=lambda f: (f['product'], int(f['generic_ric'].split('c')[-1])))
    if len({(f['product'], f['generic_ric']) for f in factors}) != len(factors):
        raise ValueError('Duplicate mapped position')
    attach_reference_prices(hist, factors)
    cov, matrix, observations, quality = calibration(hist, factors,
        int(config['lookback_observations']), int(config['minimum_observations']), 'log_return')
    quantities = np.array([f['quantity'] for f in factors])
    result = metrics(matrix, quantities, [f['product'] for f in factors])
    if not np.isclose(result['combined_volatility'], np.sqrt(quantities @ cov @ quantities), rtol=1e-10):
        raise ValueError('Direct P&L and covariance VaR disagree')
    log_cov = np.atleast_2d(np.cov(np.array([o['log_returns'] for o in observations]), rowvar=False, ddof=1))
    report = {'account_id': str(positions[0]['account_id']), 'account_name': 'LGBGG075',
              'timestamp_ist': now_ist().isoformat(timespec='seconds'), **result,
              'factors': factors, 'log_covariance': log_cov.tolist(), 'quality': quality,
              'history_source': hist['source'], 'observations': observations,
              'fx': {k: dict(v, units_per_usd=float(v['units_per_usd']), rate_date=str(v['rate_date'])) for k, v in fx.items()},
              'method': 'Rolling generic risk factors; same-physical-expiry daily log returns, including across slot changes. Current price x local point value / FX units per USD. Fixed FX; FX-rate risk excluded.'}
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / 'lgbgg075_latest.json').write_text(json.dumps(report, indent=2))
    return report
