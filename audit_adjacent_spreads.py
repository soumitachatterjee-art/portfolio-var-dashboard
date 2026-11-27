"""Count same-date adjacent-slot overlaps in the existing coverage extract.

Read-only: no price estimates, cleaning, or database writes. Uses C1 through
the highest slot recorded for each product, matching the max-slot report.
"""
import argparse
from collections import Counter
import csv
import json
from pathlib import Path
from product_contract_caps import expected_max_slot


def adjacent_pairs(valid_slots):
    return {i for i in valid_slots if i+1 in valid_slots}


def audit(source, output):
    report = json.loads((source/'coverage.json').read_text(encoding='utf-8'))
    products = {p['ctr_code']:p for p in report['products']}
    overlap = Counter()
    valid_counts = Counter()
    checked = Counter()
    with (source/'daily_max_slots/missing_contracts_by_date.csv').open(encoding='utf-8-sig',newline='') as stream:
        for row in csv.DictReader(stream):
            code = row['product_code']
            maximum = int(row['expected_contracts'])
            missing = {int(s[1:]) for s in row['missing_contracts'].split('; ') if s}
            valid = set(range(1,maximum+1)) - missing
            if len(valid) != int(row['contracts_with_close']):
                raise ValueError('Inconsistent source coverage row')
            valid_counts.update((code,i) for i in valid)
            overlap.update((code,i) for i in adjacent_pairs(valid))
            checked[code] += 1
    rows = []
    for code,p in sorted(products.items(),key=lambda pair:(pair[1]['product_names'][0],pair[0])):
        maximum = expected_max_slot(code,max(s['generic_number'] for s in p['series']))
        if checked[code] != p['observed_product_dates']:
            raise ValueError('Source product/date count changed')
        for s in p['series']:
            if s['generic_number'] > maximum:
                continue
            if valid_counts[code,s['generic_number']] != s['valid_close_dates']:
                raise ValueError('Source slot coverage does not reconcile')
        for i in range(1,maximum):
            left,right,shared = valid_counts[code,i],valid_counts[code,i+1],overlap[code,i]
            if not 0 <= shared <= min(left,right):
                raise ValueError('Invalid overlap count')
            rows.append({'product':'; '.join(p['product_names']), 'product_code':code,
                'pair':f'C{i}-C{i+1}', 'left_days':left, 'right_days':right,
                'shared_dates':shared,
                'status':'No overlap' if shared==0 else 'One shared date' if shared==1 else 'Overlap available',
                'zero_overlap_reason':('A slot never observed' if not left or not right else 'Seen on different dates') if not shared else '',
                'data_basis':'Includes prior SOFR fills' if code=='FUT-9C-CM' else 'Stored closes'})
    zero = [r for r in rows if r['shared_dates']==0]
    summary = {'source_snapshot_utc':report['generated_at_utc'], 'products':len(products),
        'pairs_checked':len(rows), 'pairs_without_overlap':len(zero),
        'products_without_overlap':len({r['product_code'] for r in zero}),
        'zero_pairs_with_both_slots_seen':sum(r['left_days']>0 and r['right_days']>0 for r in zero),
        'pairs_with_one_shared_date':sum(r['shared_dates']==1 for r in rows)}
    output.mkdir(parents=True,exist_ok=True)
    for name,items in [('all_pairs.csv',rows),('no_overlap_pairs.csv',zero)]:
        with (output/name).open('w',encoding='utf-8-sig',newline='') as stream:
            writer=csv.DictWriter(stream,fieldnames=list(rows[0]))
            writer.writeheader();writer.writerows(items)
    (output/'input.json').write_text(json.dumps({'summary':summary,'pairs':rows,'zero':zero},indent=2),encoding='utf-8')
    return summary


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source',type=Path,default=Path('reports/historical/max_slot_coverage'))
    parser.add_argument('--output',type=Path,default=Path('outputs/spread_pair_coverage'))
    args=parser.parse_args()
    print(json.dumps(audit(args.source,args.output),indent=2))
