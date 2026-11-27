"""Reconcile committed spread fills and create readable report source data."""
import argparse
from collections import Counter
import csv
import gzip
import json
from pathlib import Path

from audit_historical_closes import audit
from clean_spread_prices import EXCLUDED,COLS,fingerprint


REASONS={
 'missing_expiry_metadata':('No dated expiry reference','price cells'),
 'same_day_neighbour_unavailable':('A required same-day neighbour is missing','price cells'),
 'insufficient_same_expiry_spread_history':('Too few earlier observed spreads for the same expiry pair','price cells'),
 'insufficient_prior_masked_validation':('Too few earlier masked-price tests','price cells'),
 'spread_worse_than_expiry_ffill_in_prior_validation':('Spread estimates underperformed expiry-aware forward-fill in earlier tests','price cells'),
 'neighbour_estimates_disagree':('Left and right implied prices disagree beyond the prior validation range','price cells'),
 'one_sided_boundary_left_unfilled':('Curve edge: two-sided method is unavailable','price cells'),
 'weekend_dates_not_filled':('Weekend dates skipped','dates'),
 'ambiguous_expiry_dates_skipped':('Ambiguous provider expiry mapping','dates'),
 'invalid_estimate':('Estimate is nonfinite or outside database precision','price cells'),
}


def gaps(product):
    return max(s['generic_number'] for s in product['series'])*product['observed_product_dates']-sum(s['valid_close_dates'] for s in product['series'])


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--run',required=True)
    parser.add_argument('--output',type=Path,default=Path('outputs/spread_cleaning_results'))
    args=parser.parse_args()
    import mysql.connector
    folder=Path('reports/historical/spread_cleaning')/args.run
    status=json.loads((folder/'status.json').read_text())
    config=json.loads(Path('historical_db.local.json').read_text(encoding='utf-8-sig'))
    baseline=json.loads(Path('reports/historical/max_slot_coverage/coverage.json').read_text())
    after=audit(config)
    before_map={p['ctr_code']:p for p in baseline['products']}
    after_map={p['ctr_code']:p for p in after['products']}
    (folder/'after_coverage.json').write_text(json.dumps(after,indent=2),encoding='utf-8')
    conn=mysql.connector.connect(**config,connection_timeout=10);c=conn.cursor()
    c.execute('SELECT ctr_code,method,COUNT(*) FROM daily_close_imputations WHERE run_id=%s GROUP BY ctr_code,method',(args.run,))
    fills={(code,method):count for code,method,count in c}
    c.execute('SELECT ctr_code,before_sha256,after_sha256,backup_path FROM daily_close_cleaning_runs WHERE run_id=%s',(args.run,))
    committed=c.fetchall()
    checks=[]
    for code,expected_before,expected_after,backup_path in committed:
        # Commit records already prove the before/after hashes. Recheck the live
        # post-state and every pre-existing nonnull price against its backup.
        c.execute(f'SELECT {COLS} FROM daily_closes WHERE ctr_code=%s',(code,));rows=c.fetchall()
        if fingerprint(rows)!=expected_after:raise ValueError('Post-cleaning product differs from committed result: '+code)
        with gzip.open(backup_path,'rt',encoding='utf-8') as stream:old=json.load(stream)['rows']
        from datetime import date
        from decimal import Decimal
        old_rows=[(date.fromisoformat(r[0]),*r[1:5],Decimal(r[5]) if r[5] is not None else None) for r in old]
        if fingerprint(old_rows)!=expected_before:raise ValueError('Backup fingerprint failed: '+code)
        current={(r[0].isoformat(),r[3]):r for r in rows}
        for row in old:
            if row[5] is not None:
                from decimal import Decimal
                if current[row[0],row[3]][5]!=Decimal(row[5]):raise ValueError('Original price changed: '+code)
        checks.append({'product':code,'original_nonnull_prices_preserved':True,'after_hash_verified':True})
    c.execute("SELECT COUNT(*) FROM daily_close_imputations WHERE run_id=%s AND method='spread_estimate' AND (JSON_EXTRACT(provenance,'$.left.price') IS NULL OR JSON_EXTRACT(provenance,'$.right.price') IS NULL OR JSON_LENGTH(JSON_EXTRACT(provenance,'$.left_history'))<10 OR JSON_LENGTH(JSON_EXTRACT(provenance,'$.right_history'))<10)",(args.run,))
    if c.fetchone()[0]:raise ValueError('A fill lacks required spread evidence')
    for side in ('left','right'):
        c.execute(f'''SELECT COUNT(*) FROM daily_close_imputations i
            CROSS JOIN JSON_TABLE(i.provenance,'$.{side}_history[*]' COLUMNS(
                sample_day DATE PATH '$.day',
                target_identity VARCHAR(150) PATH '$.target.identity',
                neighbour_identity VARCHAR(150) PATH '$.neighbour.identity')) AS h
            WHERE i.run_id=%s AND i.method='spread_estimate' AND
            (h.sample_day>=i.trade_date
             OR h.target_identity<>JSON_UNQUOTE(JSON_EXTRACT(i.provenance,'$.identity'))
             OR h.neighbour_identity<>JSON_UNQUOTE(JSON_EXTRACT(i.provenance,'$.{side}.identity')))''',(args.run,))
        if c.fetchone()[0]:raise ValueError('Future or wrong-expiry training source found')
        c.execute(f'''SELECT COUNT(*) FROM daily_close_imputations i
            JOIN daily_close_imputations n ON n.ctr_code=i.ctr_code AND n.trade_date=i.trade_date
                AND n.generic_ric=JSON_UNQUOTE(JSON_EXTRACT(i.provenance,'$.{side}.ric'))
            WHERE i.run_id=%s AND i.method='spread_estimate' AND n.method='spread_estimate' ''',(args.run,))
        if c.fetchone()[0]:raise ValueError('An estimated price was reused as a neighbour')
    c.execute('SELECT COUNT(*) FROM daily_close_imputations WHERE run_id=%s AND ctr_code IN (%s,%s)',(args.run,*sorted(EXCLUDED)))
    if c.fetchone()[0]:raise ValueError('Protected product appears in fill records')
    c.execute(f'SELECT {COLS} FROM daily_closes WHERE ctr_code IN (%s,%s)',tuple(sorted(EXCLUDED)))
    if status.get('protected_before_sha256') and fingerprint(c.fetchall())!=status['protected_before_sha256']:
        raise ValueError('Protected product snapshot changed')
    c.close();conn.close()
    products=[];reasons=[]
    codes=sorted((set(before_map)|set(after_map))-EXCLUDED)
    for code in codes:
        old=before_map[code];new=after_map[code];result=status['products'].get(code,{})
        spread=fills.get((code,'spread_estimate'),0);actual=fills.get((code,'provider_actual'),0)
        before_missing,after_missing=gaps(old),gaps(new)
        if before_missing-after_missing!=spread+actual:raise ValueError('Gap count does not reconcile: '+code)
        raw_state=result.get('status','not_processed')
        label=('Partially filled' if after_missing else 'Complete within max-slot rule') if spread+actual else 'No eligible fills'
        if raw_state in ('error','expiry_reference_unavailable','provider_price_validation_failed','not_processed'):
            label={'error':'Needs reference review','expiry_reference_unavailable':'Needs reference review','provider_price_validation_failed':'Price/reference check failed','not_processed':'Not processed'}[raw_state]
        ranked=sorted(((result.get(key,0),text) for key,(text,_) in REASONS.items()),reverse=True)
        next_step=ranked[0][1] if ranked and ranked[0][0] else result.get('error','No additional supported fill')
        if raw_state=='provider_price_validation_failed':next_step='Provider price/expiry validation did not pass'
        if raw_state=='expiry_reference_unavailable':next_step='No usable historical expiry field from provider'
        products.append({'product':'; '.join(new['product_names']),'code':code,'spread_fills':spread,
            'actual_recoveries':actual,'gaps_before':before_missing,'gaps_after':after_missing,
            'status':label,'main_remaining_reason':next_step})
        for key,(text,unit) in REASONS.items():
            if result.get(key,0):reasons.append({'product':'; '.join(new['product_names']),'code':code,'reason':text,'count':result[key],'unit':unit})
    products.sort(key=lambda p:(p['product'],p['code']))
    reasons.sort(key=lambda p:(p['product'],p['reason']))
    summary={'run_id':args.run,'products_checked':len(products),'products_with_fills':len(committed),
        'spread_estimates':sum(p['spread_fills'] for p in products),'actual_recoveries':sum(p['actual_recoveries'] for p in products),
        'remaining_max_slot_gaps':sum(p['gaps_after'] for p in products),
        'excluded_products_unchanged':True,'original_prices_preserved':True,
        'products_needing_reference_review':sum(p['status'] in ('Needs reference review','Price/reference check failed','Not processed') for p in products)}
    args.output.mkdir(parents=True,exist_ok=True)
    source={'summary':summary,'products':products,'reasons':reasons,'verification':checks}
    (args.output/'input.json').write_text(json.dumps(source,indent=2),encoding='utf-8')
    for name,items in [('product_results.csv',products),('unfilled_reasons.csv',reasons)]:
        if items:
            with (args.output/name).open('w',encoding='utf-8-sig',newline='') as stream:
                writer=csv.DictWriter(stream,fieldnames=list(items[0]));writer.writeheader();writer.writerows(items)
    status['database_committed_products']=[x[0] for x in committed]
    status['database_committed_fill_count']=summary['spread_estimates']+summary['actual_recoveries']
    status['verification_summary']=summary
    (folder/'status.json').write_text(json.dumps(status,indent=2)+'\n',encoding='utf-8')
    print(json.dumps(summary,indent=2))


if __name__=='__main__':main()
