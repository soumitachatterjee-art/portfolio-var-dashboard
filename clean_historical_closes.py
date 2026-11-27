"""Same-expiry price filling for products with a supported historical mapping.

Preview by default. Fed Funds supports conservative forward fill using its
monthly chain. Other products require an explicit dated mapping; no generic
slot-only filling is performed. MySQL writes require --apply.
"""
import argparse
from bisect import bisect_right
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import hashlib
import json
from pathlib import Path

COLUMNS = 'trade_date,ctr_code,product_name,generic_ric,generic_number,close_value'
ROOT = Path(__file__).resolve().parent
FF = 'FUT-01-41'


def save_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix('.tmp')
    temporary.write_text(json.dumps(data, indent=2) + '\n', encoding='utf-8')
    temporary.replace(path)


def serialize(row):
    return dict(zip(COLUMNS.split(','), [row[0].isoformat(), *row[1:5],
                                        str(row[5]) if row[5] is not None else None]))


def key(row):
    return row[0], row[3]


class IntervalMap:
    allow_leading_backfill = True

    def __init__(self, data, product):
        if data.get('product') != product or not data.get('source') or not data.get('intervals'):
            raise ValueError('A product-matched mapping with a source and historical intervals is required')
        self.product = product
        self.metadata = data
        self.intervals = defaultdict(list)
        expiries = {}
        for item in data['intervals']:
            start, end, expiry = [date.fromisoformat(item[k]) for k in ('start_date', 'end_date', 'expiry_date')]
            identity, ric = item['contract_id'], item['generic_ric']
            if not identity or not ric or not start <= end <= expiry:
                raise ValueError('Invalid mapping interval or actual expiry')
            if identity in expiries and expiries[identity] != expiry:
                raise ValueError('Inconsistent actual expiry')
            expiries[identity] = expiry
            self.intervals[ric].append((start, end, identity, expiry))
        self.starts = {}
        for ric, intervals in self.intervals.items():
            intervals.sort()
            if any(a[1] >= b[0] for a, b in zip(intervals, intervals[1:])):
                raise ValueError('Overlapping mapping intervals')
            self.starts[ric] = [item[0] for item in intervals]

    def lookup(self, day, ric):
        i = bisect_right(self.starts.get(ric, []), day) - 1
        if i < 0:
            return None
        item = self.intervals[ric][i]
        return (item[2], item[3]) if day <= item[1] else None


class FedFundsMap:
    """Monthly dated identity. An earlier actual price proves prior listing.

    Leading backfills are withheld: the historical far-month listing horizon
    has not been established by the current provider snapshot.
    """
    product = FF
    allow_leading_backfill = False

    def __init__(self, reference):
        from pandas.tseries.holiday import USFederalHolidayCalendar, GoodFriday
        class Calendar(USFederalHolidayCalendar):
            rules = USFederalHolidayCalendar.rules + [GoodFriday]
        self.calendar = Calendar()
        self.holidays = {}
        self.month_ends = {}
        self.metadata = {
            'product': FF, 'method': 'monthly_same_expiry_forward_only',
            'source': 'https://www.cmegroup.com/rulebook/CBOT/III/22.pdf',
            'reference_as_of': reference['as_of'],
            'convention': 'FFc1 is the current delivery month; FFcN is N-1 months later',
            'expiry_policy': 'Conservative last-business-day filter using US federal holidays and Good Friday',
            'leading_backfill': 'Withheld without historical listing-start evidence',
        }
        day = date.fromisoformat(reference['as_of'])
        rows = [r for r in reference['provider_rows'] if r['Instrument'].startswith('FFc')]
        if len(rows) != 35 or len({r['Instrument'] for r in rows}) != 35:
            raise ValueError('Incomplete Fed Funds provider reference')
        for r in rows:
            slot = int(r['Instrument'][3:])
            month = day.year * 12 + day.month - 1 + slot - 1
            y, m = month // 12, month % 12 + 1
            expiry = date.fromisoformat(r['EXPIR_DATE'][:10])
            if (expiry.year, expiry.month) != (y, m):
                raise ValueError('Provider does not confirm the monthly Fed Funds chain')
            if r['CONTR_MNTH'] != date(y, m, 1).strftime('%b').upper() + str(y)[-1]:
                raise ValueError('Provider contract month is inconsistent')

    def lookup(self, day, ric):
        if not ric.startswith('FFc') or not ric[3:].isdigit() or int(ric[3:]) < 1:
            raise ValueError('Invalid Fed Funds generic')
        month = day.year * 12 + day.month - 1 + int(ric[3:]) - 1
        y, m = month // 12, month % 12 + 1
        if (y, m) not in self.month_ends:
            if y not in self.holidays:
                self.holidays[y] = {x.date() for x in self.calendar.holidays(start=f'{y}-01-01', end=f'{y}-12-31')}
            following = date(y + (m == 12), m % 12 + 1, 1)
            expiry = following - timedelta(days=1)
            while expiry.weekday() >= 5 or expiry in self.holidays[y]:
                expiry -= timedelta(days=1)
            self.month_ends[y, m] = expiry
        expiry = self.month_ends[y, m]
        return (f'CME:FF:{y:04d}-{m:02d}', expiry) if day <= expiry else None


def plan(rows, mapping, synthetic_keys=None, direction='forward'):
    if direction not in ('forward', 'backward'):
        raise ValueError('Invalid fill direction')
    synthetic_keys = synthetic_keys or set()
    original = {key(r): r for r in rows}
    if not rows or len(original) != len(rows) or {r[1] for r in rows} != {mapping.product}:
        raise ValueError('Unique rows from exactly the mapped product are required')
    if len({r[2] for r in rows}) != 1:
        raise ValueError('Inconsistent product name')
    prefixes = {r[3][:-len(str(r[4]))] for r in rows if r[3].endswith(str(r[4])) and r[4] >= 1}
    if len(prefixes) != 1:
        raise ValueError('A single verified generic prefix is required')
    prefix = next(iter(prefixes))
    if any(r[3] != f'{prefix}{r[4]}' or r[4] < 1 for r in rows):
        raise ValueError('Generic RIC/slot mismatch')
    rics = [f'{prefix}{i}' for i in range(1, max(r[4] for r in rows)+1)]
    actual_first = {}
    for r in rows:
        identity = mapping.lookup(r[0], r[3])
        if r[5] is not None and key(r) not in synthetic_keys and identity:
            actual_first[identity] = min(actual_first.get(identity, r[0]), r[0])
    counts, fills, nearest = Counter(), [], {}
    for day in sorted({r[0] for r in rows}, reverse=direction == 'backward'):
        identities = {}
        for slot, ric in enumerate(rics, 1):
            identity = mapping.lookup(day, ric)
            if identity:
                if identity in identities:
                    raise ValueError('Actual contract appears in multiple slots on the same date')
                identities[identity] = ric
            old = original.get((day, ric))
            if old is not None and old[5] is not None:
                if identity and key(old) not in synthetic_keys:
                    nearest[identity] = old
                counts['existing_prices_preserved'] += 1
                continue
            if identity is None:
                counts['gaps_without_verified_identity'] += 1
                continue
            if direction == 'backward' and not mapping.allow_leading_backfill and day < actual_first.get(identity, date.max):
                counts['leading_gaps_require_listing_evidence'] += 1
                continue
            source = nearest.get(identity)
            if source is None:
                counts['gaps_without_same_contract_source'] += 1
                continue
            if not (source[0] < day if direction == 'forward' else source[0] > day):
                raise ValueError('Fill source has wrong date order')
            row = (day, mapping.product, rows[0][2], ric, slot, source[5])
            fills.append({'row': row, 'source_row': source, 'contract_id': identity[0],
                          'expiry_date': identity[1], 'direction': direction,
                          'action': 'insert_missing_row' if old is None else 'fill_null_close'})
            counts['fills'] += 1
            counts['fills_across_generic_roll'] += source[3] != ric
    return fills, dict(counts)


def run(config, product, output, mapping, apply=False):
    import mysql.connector
    if config.get('database') != 'generic_contract_data' or mapping.product != product:
        raise ValueError('Wrong database or mapping product')
    conn = mysql.connector.connect(**config, connection_timeout=10)
    cursor = conn.cursor()
    record = None
    record_path = None
    committed = False
    try:
        cursor.execute("SELECT ENGINE FROM information_schema.TABLES WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME='daily_closes'")
        if cursor.fetchone() != ('InnoDB',):
            raise ValueError('InnoDB is required for transactional cleaning')
        conn.rollback()
        conn.start_transaction(isolation_level='REPEATABLE READ', readonly=not apply)
        cursor.execute(f'SELECT {COLUMNS} FROM daily_closes WHERE ctr_code=%s' + (' FOR UPDATE' if apply else ''), (product,))
        rows = cursor.fetchall()
        before = {key(r): r for r in rows}
        if len(before) != len(rows):
            raise ValueError('Duplicate rows must be resolved first')
        synthetic = set()
        for path in sorted(output.glob('cleaning_*.json')):
            prior = json.loads(path.read_text())
            if prior.get('product') != product or prior.get('status') == 'rolled_back':
                continue
            for item in prior.get('fills', []):
                k = date.fromisoformat(item['trade_date']), item['generic_ric']
                if k in before:
                    if before[k][5] != Decimal(item['close_value']):
                        raise ValueError('A previously generated price changed; inspect provenance before reusing it')
                    synthetic.add(k)
        forward, fc = plan(rows, mapping, synthetic, 'forward')
        expected = dict(before)
        for f in forward:
            expected[key(f['row'])] = f['row']
        backward, bc = plan(list(expected.values()), mapping, synthetic | {key(f['row']) for f in forward}, 'backward')
        fills = forward + backward
        for f in backward:
            expected[key(f['row'])] = f['row']
        summary = {'product': product, 'before_rows': len(rows), 'after_rows': len(expected),
                   'forward_fills': len(forward), 'backfills': len(backward),
                   'forward_counts': fc, 'backward_counts': bc,
                   'existing_nonnull_prices_preserved': True}
        output.mkdir(parents=True, exist_ok=True)
        save_json(output / 'preview.json', {'status': 'preview', **summary, 'mapping': mapping.metadata})
        if not apply or not fills:
            return {'status': 'no_changes_needed' if apply and not fills else 'preview', **summary}
        stamp = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ')
        backup = output / f'before_{stamp}.json'
        save_json(backup, {'product': product, 'rows': [serialize(r) for r in rows]})
        record_path = output / f'cleaning_{stamp}.json'
        record = {'status': 'prepared', 'product': product, 'method': 'same_actual_contract',
                  'summary': summary, 'backup': str(backup.resolve()), 'mapping': mapping.metadata,
                  'fills': [{**serialize(f['row']), 'action': f['action'], 'direction': f['direction'],
                             'contract_id': f['contract_id'], 'expiry_date': f['expiry_date'].isoformat(),
                             'source': serialize(f['source_row'])} for f in fills]}
        save_json(record_path, record)
        for f in fills:
            r = f['row']
            if f['action'] == 'insert_missing_row':
                cursor.execute(f'INSERT INTO daily_closes ({COLUMNS}) VALUES (%s,%s,%s,%s,%s,%s)', r)
            else:
                cursor.execute('UPDATE daily_closes SET close_value=%s WHERE trade_date=%s AND ctr_code=%s AND generic_ric=%s AND close_value IS NULL',
                               (r[5], r[0], product, r[3]))
            if cursor.rowcount != 1:
                raise ValueError('Unexpected fill write count')
        cursor.execute(f'SELECT {COLUMNS} FROM daily_closes WHERE ctr_code=%s', (product,))
        after_rows = cursor.fetchall()
        after = {key(r): r for r in after_rows}
        if len(after_rows) != len(expected) or after != expected:
            raise ValueError('Unexpected product changes; rolling back')
        conn.commit()
        committed = True
        record['status'] = 'committed'
        save_json(record_path, record)
        cursor.execute(f'SELECT {COLUMNS} FROM daily_closes WHERE ctr_code=%s', (product,))
        checked = cursor.fetchall()
        if len(checked) != len(expected) or {key(r): r for r in checked} != expected:
            raise ValueError('Post-commit verification failed')
        record['status'] = 'verified'
        record['verified_at_utc'] = datetime.now(timezone.utc).isoformat()
        save_json(record_path, record)
        return {'status': 'verified', **summary, 'record': str(record_path.resolve())}
    except Exception:
        if not committed:
            conn.rollback()
        if record is not None:
            record['status'] = 'committed_verification_pending' if committed else 'rolled_back'
            save_json(record_path, record)
        raise
    finally:
        conn.rollback()
        cursor.close()
        conn.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--product', required=True)
    parser.add_argument('--mapping', type=Path)
    parser.add_argument('--config', type=Path, default=ROOT/'historical_db.local.json')
    parser.add_argument('--output', type=Path)
    parser.add_argument('--apply', action='store_true')
    args = parser.parse_args()
    if args.mapping:
        mapping = IntervalMap(json.loads(args.mapping.read_text(encoding='utf-8-sig')), args.product)
    elif args.product == FF:
        mapping = FedFundsMap(json.loads((ROOT/'reports/cross_product/reference.json').read_text()))
    else:
        parser.error('No rules are registered for this product; provide its dated --mapping JSON')
    folder = args.output or ROOT/'reports/historical/cleaning'/hashlib.sha256(args.product.encode()).hexdigest()[:12]
    result = run(json.loads(args.config.read_text(encoding='utf-8-sig')), args.product, folder, mapping, args.apply)
    print(json.dumps(result, indent=2))


if __name__ == '__main__':
    main()
