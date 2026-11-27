"""Reconstruct ESTR generic identities. Does not read prices or write databases.

Listing dates and EOD rollover are reconstructed, not a vendor generic export.
Missing reference contracts retain their place in the curve.
"""
import argparse
import csv
from datetime import date, datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent
LAUNCH = date(2023, 3, 27)
SOURCES = [
    'https://www.ice.com/products/82908552',
    'https://www.ice.com/products/82908552/Three-Month-ESTR-Indexed-Future/expiry',
    'https://www.ice.com/publicdocs/circulars/23042.pdf',
]


def shift_month(month, offset):
    n = month.year * 12 + month.month - 1 + offset
    y, m = divmod(n, 12)
    return date(y, m + 1, 1)


def third_wednesday(month):
    return month + timedelta(days=(2 - month.weekday()) % 7 + 14)


def contract_dates(month):
    """Six-year quarterly listing, six-month serial listing, inclusive LTD."""
    first = third_wednesday(shift_month(month, -72 if month.month % 3 == 0 else -6))
    last = third_wednesday(shift_month(month, 3)) - timedelta(days=1)
    return max(LAUNCH, first), last


def calendar(end):
    month = date(2023, 3, 1)
    result = []
    while month <= shift_month(end.replace(day=1), 75):
        first, last = contract_dates(month)
        if first <= end:
            result.append({'contract_month': month.strftime('%Y-%m'),
                           'first_trade_date': first.isoformat(), 'expiry_date': last.isoformat()})
        month = shift_month(month, 1)
    return result


def map_day(day, contracts, references):
    if day < LAUNCH:
        return []
    active = [c for c in contracts if c['first_trade_date'] <= day.isoformat() <= c['expiry_date']]
    active.sort(key=lambda c: c['contract_month'])
    return [dict(c, trade_date=day.isoformat(), generic_ric=f'EON3c{i}', generic_number=i,
                 actual_ric=references.get(c['contract_month'], {}).get('ric', ''),
                 reference_status='verified_identity' if c['contract_month'] in references else 'missing_reference',
                 mapping_method='exchange_rule_reconstruction')
            for i, c in enumerate(active, 1)]


def validate_references(payload):
    if payload.get('errors'):
        raise ValueError('Resolve reference fetch errors before building a mapping')
    by_month = {}
    for item in payload['contracts'].values():
        month = date.fromisoformat(item['contract_month'] + '-01')
        if month < date(2023, 3, 1):
            raise ValueError('Pre-launch contract identity')
        if contract_dates(month)[1].isoformat() != item['expiry_date']:
            raise ValueError(f"Expiry disagrees with exchange rule: {item['ric']}")
        path = Path(item['reference_path'])
        if hashlib.sha256(path.read_bytes()).hexdigest() != item['reference_sha256']:
            raise ValueError(f"Reference hash mismatch: {item['ric']}")
        if item['contract_month'] in by_month:
            raise ValueError('Duplicate physical contract month')
        by_month[item['contract_month']] = item
    return by_month


def write_csv(path, rows):
    if not rows:
        path.write_text('', encoding='utf-8')
        return
    with path.open('w', newline='', encoding='utf-8-sig') as handle:
        writer = csv.DictWriter(handle, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--start', type=date.fromisoformat, default=date(2020, 1, 1))
    parser.add_argument('--end', type=date.fromisoformat,
                        default=datetime.now(timezone(timedelta(hours=5, minutes=30))).date())
    parser.add_argument('--output', type=Path, default=ROOT / 'reports/historical/estr_mapping')
    parser.add_argument('--reference', type=Path,
                        default=ROOT / 'reports/historical/estr_mapping/contract_reference.json')
    args = parser.parse_args()
    if args.end < args.start:
        parser.error('--end must not precede --start')
    reference = json.loads(args.reference.read_text(encoding='utf-8'))
    refs = validate_references(reference)
    contracts = calendar(args.end)
    # Independent current ICE calendar snapshot: validates all 31 listing/expiry pairs.
    with (ROOT / 'references/ice_estr_expiries_20261126.csv').open(encoding='utf-8') as handle:
        official = list(csv.DictReader(handle))
    for item in official:
        first, last = contract_dates(date.fromisoformat(item['contract_month'] + '-01'))
        if (first.isoformat(), last.isoformat()) != (item['first_trade_date'], item['last_trade_date']):
            raise ValueError(f"ICE calendar mismatch: {item['contract_month']}")
    snapshot = map_day(date(2026, 11, 26), calendar(date(2026, 11, 26)), refs)
    if [r['contract_month'] for r in snapshot] != [r['contract_month'] for r in official]:
        raise ValueError('Current reconstructed chain differs from ICE calendar')
    rows, intervals, previous = [], [], {}
    day = max(args.start, LAUNCH)
    while day <= args.end:
        for row in map_day(day, contracts, refs):
            rows.append(row)
            key = (row['generic_ric'], row['contract_month'])
            if key not in previous:
                interval = {k: v for k, v in row.items() if k != 'trade_date'}
                interval.update(start_date=day.isoformat(), end_date=day.isoformat())
                previous[key] = interval
                intervals.append(interval)
            else:
                previous[key]['end_date'] = day.isoformat()
        day += timedelta(days=1)
    warnings = [f"{r['ric']}: historical expiry metadata changed; final value matches exchange rule"
                for r in refs.values() if len(r.get('observed_expiry_values', [])) > 1]
    missing = [r for r in rows if not r['actual_ric']]
    validation = {
        'status': 'passed_rule_validation', 'as_of': args.end.isoformat(),
        'identity_references': len(refs), 'ice_calendar_contracts_checked': len(official),
        'daily_mapping_rows': len(rows), 'intervals': len(intervals),
        'missing_reference_rows': len(missing), 'warnings': warnings,
        'sources': SOURCES, 'prices_used': False, 'database_modified': False,
        'limitations': [
            'Rule-based reconstruction; direct ESTR generic entitlement is unavailable.',
            'Six-year quarterly and six-month serial listing rules are extrapolated historically; initial listing timing is not independently verified.',
            'LTD is included in daily mapping; next-day rollover was spot-checked on SONIA, not directly on ESTR.',
            'Calendar-day mapping supplies identities only; weekends and missing prices are not filled.',
        ],
    }
    args.output.mkdir(parents=True, exist_ok=True)
    for name, data in [('daily_mapping', rows), ('mapping_intervals', intervals),
                       ('current_mapping', map_day(args.end, contracts, refs)),
                       ('contract_calendar', contracts)]:
        write_csv(args.output / f'{name}.csv', data)
    (args.output / 'mapping.json').write_text(json.dumps(
        {'product': 'ICE-EON3', 'validation': validation, 'intervals': intervals}, indent=2), encoding='utf-8')
    (args.output / 'validation.json').write_text(json.dumps(validation, indent=2), encoding='utf-8')
    print(json.dumps(validation, indent=2))


if __name__ == '__main__':
    main()
