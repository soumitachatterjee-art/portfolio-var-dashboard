"""Read-only comparison of an EON3 generic CSV to the ESTR run used by VaR."""
import argparse
from collections import Counter, defaultdict
import csv
from datetime import date, datetime, timezone
from decimal import Decimal
import hashlib
import json
from pathlib import Path

import mysql.connector

ROOT = Path(__file__).resolve().parent
TOLERANCE = Decimal('0.00000001')


def export(path, rows, fields):
    with path.open('w', newline='', encoding='utf-8-sig') as handle:
        writer = csv.DictWriter(handle, fieldnames=fields)
        writer.writeheader(); writer.writerows(rows)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('csv', type=Path)
    args = parser.parse_args()
    raw = args.csv.read_bytes()
    source, dates = {}, set()
    with args.csv.open(newline='', encoding='utf-8-sig') as handle:
        reader = csv.DictReader(handle)
        rics = [f'EON3c{i}' for i in range(1, 25)]
        if reader.fieldnames != ['Date', *rics]:
            raise ValueError('Expected Date and EON3c1 through EON3c24')
        for row in reader:
            day = date.fromisoformat(row['Date'].strip())
            if day in dates:
                raise ValueError('Duplicate CSV date: ' + str(day))
            dates.add(day)
            for ric in rics:
                text = row[ric].strip()
                if not text:
                    continue
                value = Decimal(text)
                if not value.is_finite():
                    raise ValueError('Nonfinite CSV price')
                source[day, ric] = value
    run = json.loads((ROOT/'lgbgg075_var.local.json').read_text(encoding='utf-8-sig'))['estr_history_run_id']
    db = json.loads((ROOT/'historical_db.local.json').read_text(encoding='utf-8-sig'))
    conn = mysql.connector.connect(**db, connection_timeout=15)
    q = conn.cursor(dictionary=True)
    try:
        conn.start_transaction(consistent_snapshot=True, readonly=True)
        q.execute('SELECT status FROM refinitiv_history_runs WHERE run_id=%s', (run,))
        status = q.fetchone()['status']
        if status not in ('completed', 'completed_with_gaps'):
            raise ValueError('Incomplete configured run')
        q.execute('SELECT trade_date,generic_ric,generic_number,close_value,expiry_date,price_kind,source_field,provenance '
                  'FROM daily_closes_refinitiv WHERE run_id=%s AND ctr_code=%s', (run, 'ICE-EON3'))
        all_rows = q.fetchall()
    finally:
        q.close(); conn.rollback(); conn.close()
    selected = [r for r in all_rows if r['generic_number'] <= 24]
    current = {(r['trade_date'], r['generic_ric']): r for r in selected}
    if len(current) != len(selected):
        raise ValueError('Duplicate MySQL key')
    first, last = min(r['trade_date'] for r in all_rows), max(r['trade_date'] for r in all_rows)
    rows, counts, by_contract = [], Counter(), defaultdict(Counter)
    equal = 0
    for day, ric in sorted(set(source) | set(current), key=lambda k: (k[0], int(k[1][5:]))):
        a, record = source.get((day, ric)), current.get((day, ric))
        b = record['close_value'] if record else None
        if a is not None and b is not None:
            if abs(a-b) <= TOLERANCE:
                equal += 1
                continue
            kind = 'price_difference'
        elif a is not None:
            kind = ('csv_before_selected_period' if day < first else
                    'csv_after_database_end' if day > last else 'missing_in_database')
        else:
            kind = ('database_before_csv_period' if day < min(dates) else
                    'database_after_csv_period' if day > max(dates) else 'missing_in_csv')
        provenance = json.loads(record['provenance']) if record else {}
        rows.append({'date': str(day), 'contract': ric, 'difference_type': kind,
                     'csv_price': str(a) if a is not None else '', 'mysql_price': str(b) if b is not None else '',
                     'csv_minus_mysql': str(a-b) if a is not None and b is not None else '',
                     'mysql_actual_ric': provenance.get('actual_ric', ''),
                     'mysql_expiry': str(record['expiry_date']) if record else '',
                     'mysql_price_kind': record['price_kind'] if record else '',
                     'mysql_source_field': record['source_field'] if record else ''})
        counts[kind] += 1; by_contract[ric][kind] += 1
    folder = ROOT/'reports/historical/estr_comparison'/datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')
    folder.mkdir(parents=True)
    fields = ['date','contract','difference_type','csv_price','mysql_price','csv_minus_mysql',
              'mysql_actual_ric','mysql_expiry','mysql_price_kind','mysql_source_field']
    export(folder/'all_differences.csv', rows, fields)
    for name in ['price_difference','missing_in_database','missing_in_csv']:
        export(folder/f'{name}.csv', [r for r in rows if r['difference_type']==name], fields)
    export(folder/'coverage_differences.csv', [r for r in rows if r['difference_type'] not in
           ('price_difference','missing_in_database','missing_in_csv')], fields)
    daily = []
    for day in sorted({r['date'] for r in rows}):
        items = [r for r in rows if r['date']==day]
        daily.append({'date':day,'price_differences':sum(r['difference_type']=='price_difference' for r in items),
                      'missing_in_database':sum(r['difference_type']=='missing_in_database' for r in items),
                      'missing_in_csv':sum(r['difference_type']=='missing_in_csv' for r in items),
                      'contracts_with_price_difference':'; '.join(r['contract'] for r in items if r['difference_type']=='price_difference')})
    export(folder/'differences_by_date.csv', daily, list(daily[0]) if daily else ['date'])
    summary = {'database':db['database'],'table':'daily_closes_refinitiv','run_id':run,
               'csv_path':str(args.csv.resolve()),'csv_sha256':hashlib.sha256(raw).hexdigest(),
               'csv_first_date':str(min(dates)),'csv_last_date':str(max(dates)), 'csv_dates':len(dates),
               'mysql_first_date':str(first),'mysql_last_date':str(last),
               'csv_nonblank_prices':len(source),'mysql_prices_c1_c24':len(current),'matching_prices':equal,
               'tolerance':str(TOLERANCE),'counts':dict(counts),
               'by_contract':dict(by_contract),'database_modified':False,
               'price_difference_dates':sorted({r['date'] for r in rows if r['difference_type']=='price_difference'})}
    (folder/'summary.json').write_text(json.dumps(summary, indent=2))
    print(json.dumps({k:v for k,v in summary.items() if k not in ('by_contract','price_difference_dates')},indent=2))
    print('REPORT:', folder)


if __name__=='__main__':main()
