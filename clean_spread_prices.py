"""Resumable, audited spread imputation; excludes Fed Funds and SOFR3.

Preview by default. --apply commits each product atomically, preserving every
nonnull price. Estimates never become price observations or spread samples.
"""
import argparse
from collections import Counter, defaultdict, deque
from datetime import date, datetime, timezone
from decimal import Decimal, ROUND_HALF_EVEN
import gzip
import hashlib
import json
import logging
import math
from pathlib import Path
from statistics import mean, median
import warnings

from evaluate_spread_fill import ProviderExpiryMap
from product_contract_caps import CONTRACT_CAPS, expected_max_slot

ROOT=Path(__file__).resolve().parent
EXCLUDED={'FUT-01-41','FUT-9C-CM'}
COLS='trade_date,ctr_code,product_name,generic_ric,generic_number,close_value'
PRECISION=Decimal('0.00000001')


def write_json(path,value):
    path.parent.mkdir(parents=True,exist_ok=True)
    tmp=path.with_suffix('.tmp')
    tmp.write_text(json.dumps(value,indent=2)+'\n',encoding='utf-8');tmp.replace(path)


def row_json(row):
    return [row[0].isoformat(),*row[1:5],str(row[5]) if row[5] is not None else None]


def fingerprint(rows):
    h=hashlib.sha256()
    for row in sorted(rows,key=lambda r:(r[0],r[3])):
        h.update(json.dumps(row_json(row),separators=(',',':')).encode());h.update(b'\n')
    return h.hexdigest()


def source_entry(day,ric,price,identity):
    return {'date':day.isoformat(),'ric':ric,'price':price,'identity':identity[0],
            'expiry':identity[1].isoformat()}


def verified_excel_actuals(rows):
    """Recognize exact unchanged inserts from verified actual-price imports."""
    directories={'FUT-07-RB':'rbob_excel','FUT-17-F<':'iron_ore_excel','FUT-16-NK':'nikkei_excel'}
    code=rows[0][1]
    if code not in directories:return {},[]
    current={(r[0],r[3]):r[5] for r in rows}
    actuals={};sources=[]
    for path in sorted((ROOT/'reports/historical'/directories[code]).glob('*/import.json')):
        data=json.loads(path.read_text(encoding='utf-8'))
        if data.get('status')!='verified' or data.get('product')!=code:continue
        inserted=[o for o in data.get('observations',[]) if o.get('state')=='missing']
        if len(inserted)!=data.get('inserted_rows'):raise ValueError('Invalid actual-price import manifest')
        count=0
        for observation in inserted:
            key=date.fromisoformat(observation['date']),observation['ric']
            price=Decimal(observation['excel_close'])
            if current.get(key)==price:
                actuals[key]=price;count+=1
        if count:sources.append({'manifest':str(path.resolve()),'sha256':hashlib.sha256(path.read_bytes()).hexdigest(),'matched_rows':count})
    return actuals,sources


def build_plan(rows,mapping,synthetic_keys=None,minimum=10,window=20,max_age=60,validation_minimum=20,confirmed_actuals=None,allow_protected=False,expected_maximum=None):
    """One chronological pass. Every fill is decided before learning today's targets."""
    if not rows:raise ValueError('Empty product')
    code=rows[0][1]
    if (code in EXCLUDED and not allow_protected) or {r[1] for r in rows}!={code}:raise ValueError('Excluded or mixed product')
    if len({r[2] for r in rows})!=1:raise ValueError('Inconsistent product name')
    original={(r[0],r[3]):r for r in rows}
    if len(original)!=len(rows):raise ValueError('Duplicate source rows')
    prefixes={r[3][:-len(str(r[4]))] for r in rows if r[4]>0 and r[3].endswith(str(r[4]))}
    if len(prefixes)!=1:raise ValueError('Inconsistent RIC prefix')
    prefix=prefixes.pop();observed_maximum=max(r[4] for r in rows)
    maximum=expected_max_slot(code,expected_maximum if expected_maximum is not None else observed_maximum)
    if maximum<1:raise ValueError('Expected maximum must be positive')
    if any(r[3]!=f'{prefix}{r[4]}' for r in rows):raise ValueError('RIC/slot mismatch')
    synthetic_keys=synthetic_keys or set()
    confirmed_actuals=confirmed_actuals or {}
    calendar=sorted({r[0] for r in rows})
    if hasattr(mapping,'identities') and not mapping.identities:
        return [],{'status':'expiry_reference_unavailable','max_slot':maximum,
                   'observed_dates':len(calendar),'detail':getattr(mapping,'unavailable_reason','No usable historical expiry dates returned')}
    matched=mismatched=0
    for r in rows:
        if r[5] is None or (r[0],r[3]) in synthetic_keys:continue
        provider=mapping.provider_prices.get((r[0],r[3]))
        if provider is not None and mapping.lookup(r[0],r[3]):
            if abs(float(r[5])-provider)<=1e-7:matched+=1
            else:mismatched+=1
    stats=Counter(provider_price_matches=matched,provider_price_mismatches=mismatched)
    stats['observed_max_slot']=observed_maximum
    if matched<20 or mismatched/max(1,matched+mismatched)>.01:
        return [],{'status':'provider_price_validation_failed',**stats}
    histories=defaultdict(lambda:deque(maxlen=window))
    scores=defaultdict(lambda:deque(maxlen=60))
    previous_actual={};fills=[]
    aggregate_scores=[]
    for day in calendar:
        if day.weekday()>=5:
            stats['weekend_dates_not_filled']+=1;continue
        identities={i:mapping.lookup(day,f'{prefix}{i}') for i in range(1,maximum+1)}
        valid=[v for v in identities.values() if v]
        if len(valid)!=len(set(valid)):
            stats['ambiguous_expiry_dates_skipped']+=1;continue
        known={}
        # Genuine provider observations take priority over estimates if present.
        for slot in range(1,maximum+1):
            ric=f'{prefix}{slot}';k=day,ric;old=original.get(k)
            identity=identities[slot]
            provider=mapping.provider_prices.get(k)
            if old is not None and old[5] is not None:
                if k not in synthetic_keys and identity and (
                    (provider is not None and abs(float(old[5])-provider)<=1e-7)
                    or confirmed_actuals.get(k)==old[5]):
                    known[slot]=float(old[5])
                continue
            stats['missing_cells_before']+=1
            if not identity:
                stats['missing_expiry_metadata']+=1;continue
            if provider is not None and math.isfinite(provider) and abs(provider)<1e12:
                price=Decimal(str(provider)).quantize(PRECISION,rounding=ROUND_HALF_EVEN)
                record={'row':(day,code,rows[0][2],ric,slot,price),'method':'provider_actual',
                        'provenance':{'identity':identity[0],'expiry':identity[1].isoformat(),
                                      'provider_field':'TRDPRC_1','provider_price':provider}}
                fills.append(record);known[slot]=float(price);stats['provider_actual_recoveries']+=1
        today_scores=[]
        for slot in range(1,maximum+1):
            ric=f'{prefix}{slot}';old=original.get((day,ric))
            missing=(old is None or old[5] is None) and slot not in known
            if slot in (1,maximum):
                if missing and identities[slot]:stats['one_sided_boundary_left_unfilled']+=1
                continue
            identity,left_id,right_id=identities[slot],identities[slot-1],identities[slot+1]
            if not identity:continue
            if not left_id or not right_id or slot-1 not in known or slot+1 not in known:
                if missing:stats['same_day_neighbour_unavailable']+=1
                continue
            left_history=histories[identity,left_id];right_history=histories[identity,right_id]
            for history in (left_history,right_history):
                while history and (day-history[0]['day']).days>max_age:history.popleft()
            if len(left_history)<minimum or len(right_history)<minimum:
                if missing:stats['insufficient_same_expiry_spread_history']+=1
                continue
            sl=median(e['spread'] for e in left_history);sr=median(e['spread'] for e in right_history)
            left_price,right_price=known[slot-1],known[slot+1]
            left_estimate,right_estimate=left_price+sl,right_price+sr
            estimate=(left_estimate+right_estimate)/2
            disagreement=abs(left_estimate-right_estimate)
            prior=previous_actual.get(identity)
            if slot in known and prior and (day-prior['day']).days<=max_age:
                score={'day':day,'spread_error':abs(estimate-known[slot]),
                       'ffill_error':abs(prior['price']-known[slot]),'disagreement':disagreement}
                today_scores.append((slot,score));aggregate_scores.append(score)
            if not missing:continue
            evidence=scores[slot]
            while evidence and (day-evidence[0]['day']).days>max_age:evidence.popleft()
            if len(evidence)<validation_minimum:
                stats['insufficient_prior_masked_validation']+=1;continue
            spread_mae=mean(s['spread_error'] for s in evidence)
            ffill_mae=mean(s['ffill_error'] for s in evidence)
            if spread_mae>ffill_mae+1e-10:
                stats['spread_worse_than_expiry_ffill_in_prior_validation']+=1;continue
            ordered=sorted(s['disagreement'] for s in evidence)
            limit=max(1e-8,ordered[math.ceil(.95*len(ordered))-1])
            if disagreement>limit+1e-10:
                stats['neighbour_estimates_disagree']+=1;continue
            if not math.isfinite(estimate) or abs(estimate)>=1e12:
                stats['invalid_estimate']+=1;continue
            price=Decimal(str(estimate)).quantize(PRECISION,rounding=ROUND_HALF_EVEN)
            provenance={'identity':identity[0],'expiry':identity[1].isoformat(),
                'left':source_entry(day,f'{prefix}{slot-1}',left_price,left_id),
                'right':source_entry(day,f'{prefix}{slot+1}',right_price,right_id),
                'left_spread_median':sl,'right_spread_median':sr,
                'left_estimate':left_estimate,'right_estimate':right_estimate,
                'agreement_limit':limit,'prior_validation_count':len(evidence),
                'prior_spread_mae':spread_mae,'prior_expiry_ffill_mae':ffill_mae,
                'left_history':[dict(e,day=e['day'].isoformat()) for e in left_history],
                'right_history':[dict(e,day=e['day'].isoformat()) for e in right_history]}
            fills.append({'row':(day,code,rows[0][2],ric,slot,price),'method':'spread_estimate','provenance':provenance})
            stats['spread_estimates']+=1
        # Estimated cells are deliberately NOT added to known prices or history.
        for slot,price in known.items():
            identity=identities[slot]
            previous_actual[identity]={'day':day,'price':price}
            if slot+1 in known:
                other_id=identities[slot+1]
                spread=price-known[slot+1]
                a=source_entry(day,f'{prefix}{slot}',price,identity)
                b=source_entry(day,f'{prefix}{slot+1}',known[slot+1],other_id)
                histories[identity,other_id].append({'day':day,'spread':spread,'target':a,'neighbour':b})
                histories[other_id,identity].append({'day':day,'spread':-spread,'target':b,'neighbour':a})
        for slot,score in today_scores:scores[slot].append(score)
    stats['masked_validation_cases']=len(aggregate_scores)
    if aggregate_scores:
        stats['masked_spread_mae']=mean(s['spread_error'] for s in aggregate_scores)
        stats['masked_expiry_ffill_mae']=mean(s['ffill_error'] for s in aggregate_scores)
    stats['remaining_gaps']=stats['missing_cells_before']-len(fills)
    return fills,{'status':'planned','max_slot':maximum,'observed_dates':len(calendar),**stats}


def fetch_reference(ld,product,rows,cache):
    prefix=rows[0][3][:-len(str(rows[0][4]))]
    maximum=max(r[4] for r in rows)
    first=min(r[0] for r in rows);last=max(r[0] for r in rows)
    path=cache/(hashlib.sha256(product.encode()).hexdigest()[:16]+'.json')
    if path.exists():
        data=json.loads(path.read_text())
        if data.get('requested_max')==maximum and data.get('requested_first')==first.isoformat() and data.get('requested_last')==last.isoformat():
            return ProviderExpiryMap(data,prefix),path
    seed=cache/'HG_full.json'
    if product=='FUT-04-HG' and maximum==40 and seed.exists():
        data=json.loads(seed.read_text())
    else:
        frame=ld.get_history(universe=[f'{prefix}{i}' for i in range(1,maximum+1)],
             fields=['EXPIR_DATE','TRDPRC_1'],interval='1D',start=first.isoformat(),end=last.isoformat())
        if frame is None or frame.empty:raise ValueError('Provider returned empty history')
        data=json.loads(frame.to_json(orient='split',date_format='iso'))
        if maximum==1 and data['columns'] and isinstance(data['columns'][0],str):
            data['columns']=[[f'{prefix}1',c] for c in data['columns']]
    data.update(requested_max=maximum,requested_first=first.isoformat(),requested_last=last.isoformat())
    write_json(path,data)
    return ProviderExpiryMap(data,prefix),path


def prepare_tables(conn):
    c=conn.cursor()
    c.execute('''CREATE TABLE IF NOT EXISTS daily_close_imputations (
        ctr_code VARCHAR(50) NOT NULL, trade_date DATE NOT NULL, generic_ric VARCHAR(50) NOT NULL,
        run_id VARCHAR(80) NOT NULL, method VARCHAR(30) NOT NULL,
        close_value DECIMAL(20,8) NOT NULL, original_row_absent BOOLEAN NOT NULL,
        provenance JSON NOT NULL, created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
        PRIMARY KEY (ctr_code,trade_date,generic_ric), INDEX idx_imputation_run (run_id)) ENGINE=InnoDB''')
    c.execute('''CREATE TABLE IF NOT EXISTS daily_close_cleaning_runs (
        run_id VARCHAR(80) NOT NULL, ctr_code VARCHAR(50) NOT NULL,
        before_sha256 CHAR(64) NOT NULL, after_sha256 CHAR(64) NOT NULL,
        backup_path TEXT NOT NULL, summary JSON NOT NULL,
        created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
        PRIMARY KEY (run_id,ctr_code)) ENGINE=InnoDB''')
    conn.commit();c.close()


def commit_product(conn,code,rows,fills,summary,folder,run_id,reference):
    if code in EXCLUDED:raise ValueError('Protected product')
    before={(r[0],r[3]):r for r in rows};expected=dict(before)
    for f in fills:
        r=f['row'];old=before.get((r[0],r[3]))
        if r[1]!=code or (old is not None and old[5] is not None):raise ValueError('Attempt to overwrite an existing price')
        expected[r[0],r[3]]=r
    backup=folder/'before.json.gz'
    with gzip.open(backup,'wt',encoding='utf-8') as stream:json.dump({'product':code,'rows':[row_json(r) for r in rows]},stream)
    record={'status':'prepared','product':code,'run_id':run_id,'summary':summary,
            'before_sha256':fingerprint(rows),'after_sha256':fingerprint(expected.values()),
            'reference':str(reference.resolve()),'reference_sha256':hashlib.sha256(reference.read_bytes()).hexdigest(),
            'fills':[{'row':row_json(f['row']),'method':f['method'],'provenance':f['provenance']} for f in fills]}
    record_path=folder/'fills.json.gz'
    def save_record():
        with gzip.open(record_path,'wt',encoding='utf-8') as stream:json.dump(record,stream)
    save_record();c=conn.cursor();committed=False
    try:
        conn.rollback();conn.start_transaction(isolation_level='REPEATABLE READ')
        c.execute(f'SELECT {COLS} FROM daily_closes WHERE ctr_code=%s FOR UPDATE',(code,))
        locked=c.fetchall()
        if fingerprint(locked)!=record['before_sha256']:raise ValueError('Source changed after plan; re-plan required')
        inserts=[f['row'] for f in fills if (f['row'][0],f['row'][3]) not in before]
        updates=[(f['row'][5],f['row'][0],code,f['row'][3]) for f in fills if (f['row'][0],f['row'][3]) in before]
        for part in range(0,len(inserts),500):
            batch=inserts[part:part+500]
            c.executemany(f'INSERT INTO daily_closes ({COLS}) VALUES (%s,%s,%s,%s,%s,%s)',batch)
            if c.rowcount!=len(batch):raise ValueError('Unexpected insert count')
        for part in range(0,len(updates),500):
            batch=updates[part:part+500]
            c.executemany('UPDATE daily_closes SET close_value=%s WHERE trade_date=%s AND ctr_code=%s AND generic_ric=%s AND close_value IS NULL',batch)
            if c.rowcount!=len(batch):raise ValueError('Unexpected null-fill count')
        provenance=[]
        for f in fills:
            r=f['row'];provenance.append((code,r[0],r[3],run_id,f['method'],r[5],(r[0],r[3]) not in before,json.dumps(f['provenance'])))
        for part in range(0,len(provenance),100):
            c.executemany('INSERT INTO daily_close_imputations (ctr_code,trade_date,generic_ric,run_id,method,close_value,original_row_absent,provenance) VALUES (%s,%s,%s,%s,%s,%s,%s,%s)',provenance[part:part+100])
        c.execute(f'SELECT {COLS} FROM daily_closes WHERE ctr_code=%s',(code,));after=c.fetchall()
        if len(after)!=len(expected) or fingerprint(after)!=record['after_sha256']:raise ValueError('Unexpected product changes')
        c.execute('INSERT INTO daily_close_cleaning_runs (run_id,ctr_code,before_sha256,after_sha256,backup_path,summary) VALUES (%s,%s,%s,%s,%s,%s)',
                  (run_id,code,record['before_sha256'],record['after_sha256'],str(backup.resolve()),json.dumps(summary)))
        conn.commit();committed=True
        c.execute(f'SELECT {COLS} FROM daily_closes WHERE ctr_code=%s',(code,));after=c.fetchall()
        if len(after)!=len(expected) or fingerprint(after)!=record['after_sha256']:raise ValueError('Post-commit verification failed')
        record['status']='verified';save_record()
    except Exception:
        if not committed:conn.rollback()
        record['status']='committed_verification_pending' if committed else 'rolled_back';save_record();raise
    finally:
        conn.rollback();c.close()


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--apply',action='store_true')
    parser.add_argument('--products',nargs='*')
    parser.add_argument('--output',type=Path,default=ROOT/'reports/historical/spread_cleaning')
    parser.add_argument('--resume',type=str)
    args=parser.parse_args()
    import mysql.connector
    import lseg.data as ld
    config=json.loads((ROOT/'historical_db.local.json').read_text(encoding='utf-8-sig'))
    if config.get('database')!='generic_contract_data':raise ValueError('Wrong database')
    conn=mysql.connector.connect(**config,connection_timeout=10)
    lock_cursor=conn.cursor()
    lock_cursor.execute("SELECT GET_LOCK('generic_contract_spread_cleaning',0)")
    if lock_cursor.fetchone()!=(1,):raise ValueError('Another spread-cleaning batch is running')
    lock_cursor.close();conn.rollback()
    if args.apply:prepare_tables(conn)
    c=conn.cursor();c.execute('SELECT DISTINCT ctr_code FROM daily_closes ORDER BY ctr_code')
    codes=[r[0] for r in c if r[0] not in EXCLUDED and (not args.products or r[0] in args.products)]
    run_id=args.resume or datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ')
    base=args.output/run_id;base.mkdir(parents=True,exist_ok=True)
    cache=args.output/'reference';cache.mkdir(exist_ok=True)
    c.execute(f'SELECT {COLS} FROM daily_closes WHERE ctr_code IN (%s,%s)',tuple(sorted(EXCLUDED)))
    protected_before=fingerprint(c.fetchall());conn.rollback()
    status_path=base/'status.json'
    status=json.loads(status_path.read_text()) if status_path.exists() else {'run_id':run_id,'mode':'apply' if args.apply else 'preview','products':{},'excluded_products':sorted(EXCLUDED)}
    if status['mode']!=('apply' if args.apply else 'preview'):
        raise ValueError('Resume must use the same preview/apply mode')
    if args.resume and status.get('contract_caps',{})!=CONTRACT_CAPS:
        raise ValueError('Contract caps changed; start a new run instead of resuming an older policy')
    status['contract_caps']=dict(CONTRACT_CAPS)
    if args.resume:
        pause_file=base/'PAUSE'
        if pause_file.exists():pause_file.unlink()
        status['paused_by_user']=False
        status['resumed_at_utc']=datetime.now(timezone.utc).isoformat()
        status.pop('finished_at_utc',None)
    # The database is authoritative if an earlier process stopped just after
    # commit but before its status JSON was written.
    if args.apply:
        c.execute('SELECT ctr_code,summary FROM daily_close_cleaning_runs WHERE run_id=%s',(run_id,))
        for done_code,done_summary in c.fetchall():
            done=json.loads(done_summary) if isinstance(done_summary,str) else done_summary
            done['status']='verified'
            status['products'][done_code]=done
        conn.rollback()
    status['protected_before_sha256']=protected_before
    write_json(status_path,status)
    logging.disable(logging.CRITICAL)
    try:
        with warnings.catch_warnings():
            warnings.simplefilter('ignore');ld.open_session(app_key=json.loads((ROOT/'provider.local.json').read_text(encoding='utf-8-sig'))['app_key'])
            for n,code in enumerate(codes,1):
                if (base/'PAUSE').exists():
                    status['paused_by_user']=True
                    print('Pause requested; no further products will be changed.',flush=True)
                    break
                previous=status['products'].get(code)
                if previous and previous.get('status') in ('verified','no_eligible_fills'):continue
                print(f'[{n}/{len(codes)}] {code}: reading original prices and expiry metadata',flush=True)
                folder=base/hashlib.sha256(code.encode()).hexdigest()[:16];folder.mkdir(exist_ok=True)
                try:
                    c.execute(f'SELECT {COLS} FROM daily_closes WHERE ctr_code=%s',(code,));rows=c.fetchall();conn.rollback()
                    synthetic=set()
                    c.execute("SELECT COUNT(*) FROM information_schema.TABLES WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME='daily_close_imputations'")
                    has_provenance=c.fetchone()[0]
                    if has_provenance:
                        c.execute("SELECT trade_date,generic_ric FROM daily_close_imputations WHERE ctr_code=%s AND method='spread_estimate'",(code,));synthetic=set(c.fetchall())
                    conn.rollback()
                    mapping,reference=fetch_reference(ld,code,rows,cache)
                    confirmed,excel_sources=verified_excel_actuals(rows)
                    fills,summary=build_plan(rows,mapping,synthetic,confirmed_actuals=confirmed)
                    summary.update(verified_excel_actual_rows=len(confirmed),verified_excel_sources=excel_sources)
                    summary.update(product=code,product_name=rows[0][2],before_rows=len(rows),planned_fills=len(fills),folder=str(folder.resolve()))
                    write_json(folder/'plan_summary.json',summary)
                    if (base/'PAUSE').exists():
                        status['paused_by_user']=True
                        print('Pause requested before commit; this plan was not applied.',flush=True)
                        break
                    if args.apply and fills:
                        commit_product(conn,code,rows,fills,summary,folder,run_id,reference)
                        summary['status']='verified'
                    elif not fills:summary['status']='no_eligible_fills' if summary['status']=='planned' else summary['status']
                    status['products'][code]=summary
                    print(f"  {summary['status']}: {summary.get('spread_estimates',0)} spread fills, {summary.get('provider_actual_recoveries',0)} actual recoveries",flush=True)
                except Exception as exc:
                    conn.rollback()
                    status['products'][code]={'product':code,'status':'error','error_type':type(exc).__name__,'error':str(exc)[:240] if isinstance(exc,ValueError) else type(exc).__name__}
                    print(f'  ERROR {type(exc).__name__}; product left for review',flush=True)
                write_json(status_path,status)
    finally:
        try:ld.close_session()
        except Exception:pass
        c.execute(f'SELECT {COLS} FROM daily_closes WHERE ctr_code IN (%s,%s)',tuple(sorted(EXCLUDED)))
        status['excluded_products_unchanged']=fingerprint(c.fetchall())==protected_before
        status['finished_at_utc']=datetime.now(timezone.utc).isoformat()
        write_json(status_path,status);c.close();conn.rollback();conn.close()
    if not status['excluded_products_unchanged']:raise ValueError('Protected product snapshot changed during run')
    print('BATCH STATUS: '+str(status_path.resolve()),flush=True)


if __name__=='__main__':main()
