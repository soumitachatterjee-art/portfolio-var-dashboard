"""Fetch dated ESTR settlements, map generics and reuse the existing spread cleaner.

Starts 17 May 2023. --apply saves a separate versioned run; live VaR is unchanged.
"""
import argparse
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import csv
import hashlib
import json
import logging
from pathlib import Path
import warnings

from clean_spread_prices import build_plan, write_json
from generate_estr_contract_map import calendar, map_day, validate_references
from refresh_refinitiv_history import connect, prepare_tables, commit, DATA_TABLE, RUN_TABLE

ROOT = Path(__file__).resolve().parent
START = date(2023, 5, 17)
PRODUCT = {'code': 'ICE-EON3', 'name': 'ICE THREE MONTH ESTR FUTURES', 'maximum': 31}
PRECISION = Decimal('0.000000000001')


class EstrMap:
    def __init__(self, rows, prices):
        self.identities = {(date.fromisoformat(r['trade_date']), r['generic_ric']):
                           (r['actual_ric'], date.fromisoformat(r['expiry_date']))
                           for r in rows if r['actual_ric']}
        self.provider_prices = prices

    def lookup(self, day, ric):
        return self.identities.get((day, ric))


def plan(raw, mapping_rows, run_id, source_sha):
    actuals = {}
    for ric, payload in raw.items():
        for stamp, value in payload['prices']:
            key = date.fromisoformat(stamp), ric
            if key in actuals:
                raise ValueError('Duplicate dated price')
            price = Decimal(str(value)).quantize(PRECISION)
            if not price.is_finite() or abs(price) >= Decimal('1e12'):
                raise ValueError('Invalid settlement')
            actuals[key] = price
    rows, records, prices = [], {}, {}
    for mapped in mapping_rows:
        day = date.fromisoformat(mapped['trade_date'])
        if day < START:
            raise ValueError('Mapping includes the excluded early period')
        value = actuals.get((day, mapped['actual_ric']))
        if value is None:
            continue
        ric, slot = mapped['generic_ric'], mapped['generic_number']
        row = (day, PRODUCT['code'], PRODUCT['name'], ric, slot, value)
        rows.append(row)
        prices[day, ric] = float(value)
        provenance = {'actual_ric': mapped['actual_ric'], 'source_field': 'SETTLE',
                      'mapping_method': mapped['mapping_method'], 'source_price': str(value)}
        records[day, ric] = (run_id, *row, 'actual', date.fromisoformat(mapped['expiry_date']),
                             'SETTLE', source_sha, json.dumps(provenance))
    if not rows:
        raise ValueError('No mapped actual settlements')
    mapping = EstrMap(mapping_rows, prices)
    fills, details = build_plan(rows, mapping, expected_maximum=31)
    if details['status'] != 'planned':
        raise ValueError('Spread planning failed: ' + json.dumps(details))
    for fill in fills:
        row = fill['row']
        key = row[0], row[3]
        if key in records or fill['method'] != 'spread_estimate':
            raise ValueError('Fill would replace actual or use unexpected method')
        row = (*row[:5], row[5].quantize(PRECISION))
        provenance = dict(fill['provenance'], source_field='SETTLE', mapping_method='exchange_rule_reconstruction')
        records[key] = (run_id, *row, 'spread_estimate', date.fromisoformat(provenance['expiry']),
                        'spread_estimate', source_sha, json.dumps(provenance))
    observed_days = {r[0] for r in rows}
    # Match the existing cleaner: assess gaps only on observed market dates.
    gaps = [dict(r, reason='unsupported_by_existing_spread_rules') for r in mapping_rows
            if date.fromisoformat(r['trade_date']) in observed_days
            and date.fromisoformat(r['trade_date']).weekday() < 5
            and (date.fromisoformat(r['trade_date']), r['generic_ric']) not in records]
    summary = {'status': 'verified', 'actual_rows': len(rows), 'estimated_rows': len(fills),
               'remaining_gaps_on_observed_dates': len(gaps), 'observed_product_dates': len(observed_days),
               'first_date': str(min(observed_days)), 'last_date': str(max(observed_days)),
               'source_field': 'SETTLE', 'cleaning': details,
               'mapping_limitation': 'Exchange-rule reconstruction; direct ESTR generic rollover unverified'}
    return [records[k] for k in sorted(records)], summary, gaps


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--apply', action='store_true')
    parser.add_argument('--end', type=date.fromisoformat,
                        default=datetime.now(timezone(timedelta(hours=5, minutes=30))).date() - timedelta(days=1))
    args = parser.parse_args()
    if args.end < START:
        parser.error('End is before 17 May 2023')
    run_id = 'estr_' + datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ')
    folder = ROOT / 'reports/historical/estr_cleaning' / run_id
    folder.mkdir(parents=True)
    reference_path = ROOT / 'reports/historical/estr_mapping/contract_reference.json'
    reference = json.loads(reference_path.read_text())
    refs = validate_references(reference)
    contracts = calendar(args.end)
    mapping_rows = []
    day = START
    while day <= args.end:
        mapping_rows.extend(map_day(day, contracts, refs))
        day += timedelta(days=1)
    if any(not r['actual_ric'] for r in mapping_rows):
        raise ValueError('Missing physical contract reference; refresh mapping metadata first')
    write_json(folder / 'mapping_snapshot.json', mapping_rows)
    write_json(folder / 'reference_snapshot.json', reference)
    import lseg.data as ld
    import pandas as pd
    key = json.loads((ROOT / 'provider.local.json').read_text(encoding='utf-8-sig'))['app_key']
    cache = ROOT / 'reports/historical/estr_cleaning/raw' / f'{START}_{args.end}'
    cache.mkdir(parents=True, exist_ok=True)
    raw = {}
    logging.disable(logging.CRITICAL)
    rics = sorted({r['actual_ric'] for r in mapping_rows})
    try:
        with warnings.catch_warnings():
            warnings.simplefilter('ignore')
            ld.open_session(app_key=key)
            for i, ric in enumerate(rics, 1):
                path = cache / (hashlib.sha256(ric.encode()).hexdigest()[:16] + '.json')
                request = {'universe': ric, 'fields': ['SETTLE'], 'interval': '1D',
                           'start': str(START), 'end': str(args.end), 'adjustments': 'unadjusted', 'count': 10000}
                if path.exists():
                    payload = json.loads(path.read_text())
                    if payload['request'] != request:
                        raise ValueError('Cached request mismatch')
                else:
                    frame = ld.get_history(**request)
                    if frame is None or frame.empty or list(frame.columns) != ['SETTLE']:
                        raise ValueError(f'No explicit SETTLE history for {ric}')
                    prices = []
                    for stamp, value in frame['SETTLE'].items():
                        if pd.isna(value):
                            continue
                        stamp = str(stamp)[:10]
                        if not str(START) <= stamp <= str(args.end):
                            raise ValueError('Price outside requested date range')
                        prices.append([stamp, str(value)])
                    payload = {'request': request, 'fetched_at_utc': datetime.now(timezone.utc).isoformat(), 'prices': prices}
                    write_json(path, payload)
                raw[ric] = payload
                print(f'[{i}/{len(rics)}] {ric}: {len(payload["prices"])} settlements', flush=True)
    finally:
        ld.close_session()
    write_json(folder / 'source.json', raw)
    source_sha = hashlib.sha256((folder / 'source.json').read_bytes()).hexdigest()
    records, summary, gaps = plan(raw, mapping_rows, run_id, source_sha)
    write_json(folder / 'records.json', [[str(v) if isinstance(v, (date, Decimal)) else v for v in r] for r in records])
    write_json(folder / 'remaining_gaps.json', gaps)
    if gaps:
        with (folder / 'remaining_gaps.csv').open('w', newline='', encoding='utf-8-sig') as handle:
            writer = csv.DictWriter(handle, fieldnames=list(gaps[0]))
            writer.writeheader(); writer.writerows(gaps)
    manifest = {'run_id': run_id, 'start_date': str(START), 'end_date': str(args.end),
                'source_sha256': source_sha, 'product': PRODUCT, 'summary': summary,
                'database_applied': False, 'live_var_changed': False}
    write_json(folder / 'summary.json', manifest)
    if args.apply:
        db = json.loads((ROOT / 'historical_db.local.json').read_text(encoding='utf-8-sig'))
        conn = connect(db)
        try:
            prepare_tables(conn)
            commit(conn, run_id, PRODUCT, records, summary)
            q = conn.cursor()
            status = 'completed_with_gaps' if gaps else 'completed'
            manifest['database_applied'] = True
            q.execute(f'INSERT INTO {RUN_TABLE} (run_id,config_sha256,status,manifest) VALUES (%s,%s,%s,%s)',
                      (run_id, source_sha, status, json.dumps(manifest)))
            conn.commit(); q.close()
        finally:
            conn.close()
        manifest['database_applied'] = True
        write_json(folder / 'summary.json', manifest)
    print(json.dumps(manifest, indent=2), flush=True)


if __name__ == '__main__':
    main()
