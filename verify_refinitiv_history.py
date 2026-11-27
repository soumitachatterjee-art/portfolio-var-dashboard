"""Read-only audit of a fresh Refinitiv history run and spread source evidence."""
import argparse,gzip,hashlib,json
from collections import Counter
from datetime import date
from decimal import Decimal
from pathlib import Path

from clean_spread_prices import COLS,fingerprint
from refresh_refinitiv_history import ROOT,OUTPUT,DATA_TABLE,PRODUCT_TABLE,PRECISION,SELECT_COLUMNS,connect,digest


def verify(run_id):
    folder=OUTPUT/run_id
    manifest=json.loads((folder/'status.json').read_text())
    if manifest['status'] not in ('completed','completed_with_gaps'):raise ValueError('Run has not finished')
    conn=connect(json.loads((ROOT/manifest['config']['database_config']).read_text(encoding='utf-8-sig')))
    q=conn.cursor();totals=Counter();checks=[]
    try:
        for product in manifest['catalog']:
            code=product['code'];summary=manifest['products'].get(code,{})
            if summary.get('status') not in ('verified','no_actual_prices'):continue
            raw=Path(summary['raw_file'])
            if hashlib.sha256(raw.read_bytes()).hexdigest()!=summary['raw_sha256']:raise ValueError('Source file changed: '+code)
            with gzip.open(raw,'rt',encoding='utf-8') as f:payload=json.load(f)
            frame=payload['frame'];source={}
            for stamp,values in zip(frame['index'],frame['data']):
                day=date.fromisoformat(stamp[:10])
                for column,value in zip(frame['columns'],values):
                    if column[1]=='TRDPRC_1' and value is not None:
                        source[day,column[0]]=Decimal(str(value)).quantize(PRECISION)
            q.execute(f'SELECT {SELECT_COLUMNS} FROM {DATA_TABLE} WHERE run_id=%s AND ctr_code=%s',(run_id,code))
            records=q.fetchall()
            q.execute(f'SELECT rows_sha256 FROM {PRODUCT_TABLE} WHERE run_id=%s AND ctr_code=%s',(run_id,code))
            saved=q.fetchone()
            if saved is None or digest(records)!=saved[0]:raise ValueError('Saved row hash mismatch: '+code)
            actual={(r[1],r[4]):r for r in records if r[7]=='actual'}
            if set(actual)!=set(source):raise ValueError('Actual/source dates differ: '+code)
            for key,row in actual.items():
                if row[6]!=source[key]:raise ValueError('Actual price differs from source: '+code)
            for row in records:
                if not 1<=row[5]<=product['maximum']:raise ValueError('Record exceeds selected cap')
                if row[10]!=summary['raw_sha256']:raise ValueError('Record source hash mismatch')
                if row[7]=='actual':continue
                if row[7]!='spread_estimate':raise ValueError('Unknown observation type')
                provenance=json.loads(row[-1])
                if provenance['prior_validation_count']<manifest['config']['minimum_validation_cases']:raise ValueError('Insufficient prior validation')
                if provenance['prior_spread_mae']>provenance['prior_expiry_ffill_mae']+1e-8:raise ValueError('Failed baseline check')
                if row[8].isoformat()!=provenance['expiry']:raise ValueError('Wrong target expiry')
                for side in ('left','right'):
                    neighbour=provenance[side]
                    key=row[1],neighbour['ric']
                    if key not in actual:raise ValueError('Synthetic or missing same-day neighbour')
                    if abs(float(actual[key][6])-neighbour['price'])>1e-7:raise ValueError('Neighbour price mismatch')
                    history=provenance[side+'_history']
                    if len(history)<manifest['config']['spread_minimum_pairs']:raise ValueError('Insufficient spread samples')
                    for sample in history:
                        day=date.fromisoformat(sample['day'])
                        if not 0<(row[1]-day).days<=manifest['config']['maximum_history_age_days']:raise ValueError('Future or stale spread source')
                        for entry in (sample['target'],sample['neighbour']):
                            key=date.fromisoformat(entry['date']),entry['ric']
                            if key[0]!=day or key not in actual:raise ValueError('Nonactual historical spread source')
                            if abs(float(actual[key][6])-entry['price'])>1e-7:raise ValueError('Historical source price mismatch')
                        if sample['target']['identity']!=provenance['identity'] or sample['neighbour']['identity']!=neighbour['identity']:raise ValueError('Wrong dated contract in spread history')
                totals['estimates_verified']+=1
            totals['actual_prices_verified']+=len(actual)
            checks.append({'code':code,'records':len(records),'hash_verified':True})
            print('Verified '+code,flush=True)
        old=ROOT/'reports/historical/spread_cleaning/20261118T140513007787Z/status.json'
        protected=None
        if old.exists():
            expected=json.loads(old.read_text()).get('protected_before_sha256')
            if expected:
                q.execute(f'SELECT {COLS} FROM daily_closes WHERE ctr_code IN (%s,%s)',('FUT-01-41','FUT-9C-CM'))
                protected=fingerprint(q.fetchall())==expected
                if not protected:raise ValueError('Original FF/SOFR3 snapshot changed; investigate before claiming preservation')
        result={'run_id':run_id,'products_verified':len(checks),**totals,
                'original_ff_sofr3_snapshot_unchanged':protected,
                'status':'passed','products':checks}
        (folder/'verification.json').write_text(json.dumps(result,indent=2),encoding='utf-8')
        print(json.dumps({k:v for k,v in result.items() if k!='products'},indent=2))
        return result
    finally:q.close();conn.close()


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('--run',required=True)
    verify(parser.parse_args().run)
