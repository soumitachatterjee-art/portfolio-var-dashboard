"""Fetch a fresh historical universe and spread estimates into separate tables.

No old prices are copied. daily_closes is read for instrument metadata only.
Run with --apply to write the new versioned tables; --resume RUN_ID continues
the exact same configuration. Local provider and database credentials stay in
provider.local.json and historical_db.local.json.
"""
import argparse
from collections import Counter,defaultdict
from datetime import date,datetime,timedelta,timezone
from decimal import Decimal
import csv,gzip,hashlib,json,logging,math,re,time,warnings
from pathlib import Path

from clean_spread_prices import build_plan,write_json
from evaluate_spread_fill import ProviderExpiryMap
from product_contract_caps import CONTRACT_CAPS,expected_max_slot

ROOT=Path(__file__).resolve().parent
OUTPUT=ROOT/'reports/historical/refinitiv_refresh'
DATA_TABLE='daily_closes_refinitiv'
PRODUCT_TABLE='refinitiv_history_products'
RUN_TABLE='refinitiv_history_runs'
PRECISION=Decimal('0.000000000001')
IST=timezone(timedelta(hours=5,minutes=30))


def connect(config):
    import mysql.connector
    if config.get('database')!='generic_contract_data':raise ValueError('Expected generic_contract_data database')
    return mysql.connector.connect(**config,connection_timeout=15)


def catalog(conn,extras):
    q=conn.cursor()
    q.execute('SELECT DISTINCT ctr_code,product_name,generic_ric,generic_number FROM daily_closes ORDER BY ctr_code,generic_number')
    grouped=defaultdict(list)
    for row in q:grouped[row[0]].append(row)
    q.close();conn.rollback();result=[]
    for code,rows in grouped.items():
        names={r[1] for r in rows}
        prefixes={r[2][:-len(str(r[3]))] for r in rows if r[3]>0 and r[2].endswith(str(r[3]))}
        if len(names)!=1 or len(prefixes)!=1:raise ValueError('Ambiguous product metadata: '+code)
        prefix=prefixes.pop()
        if any(r[2]!=f'{prefix}{r[3]}' for r in rows):raise ValueError('RIC/slot mismatch: '+code)
        result.append({'code':code,'name':names.pop(),'prefix':prefix,'maximum':expected_max_slot(code,max(r[3] for r in rows))})
    for item in extras:
        if any(p['code']==item['code'] for p in result):raise ValueError('Duplicate extra product')
        result.append(item)
    return sorted(result,key=lambda p:p['code'])


def prepare_tables(conn):
    q=conn.cursor()
    q.execute(f'''CREATE TABLE IF NOT EXISTS {RUN_TABLE} (
        run_id VARCHAR(80) PRIMARY KEY, config_sha256 CHAR(64) NOT NULL,
        status VARCHAR(40) NOT NULL, manifest JSON NOT NULL,
        started_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP) ENGINE=InnoDB''')
    q.execute(f'''CREATE TABLE IF NOT EXISTS {PRODUCT_TABLE} (
        run_id VARCHAR(80) NOT NULL, ctr_code VARCHAR(50) NOT NULL,
        status VARCHAR(40) NOT NULL, summary JSON NOT NULL,
        rows_sha256 CHAR(64) NOT NULL,
        PRIMARY KEY(run_id,ctr_code)) ENGINE=InnoDB''')
    q.execute(f'''CREATE TABLE IF NOT EXISTS {DATA_TABLE} (
        run_id VARCHAR(80) NOT NULL, trade_date DATE NOT NULL,
        ctr_code VARCHAR(50) NOT NULL, product_name VARCHAR(255) NOT NULL,
        generic_ric VARCHAR(50) NOT NULL, generic_number INT NOT NULL,
        close_value DECIMAL(30,12) NOT NULL, price_kind VARCHAR(30) NOT NULL,
        expiry_date DATE NULL, source_field VARCHAR(64) NOT NULL,
        source_sha256 CHAR(64) NOT NULL, provenance JSON NOT NULL,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        PRIMARY KEY(run_id,ctr_code,trade_date,generic_ric),
        INDEX idx_refinitiv_product_date (ctr_code,trade_date),
        INDEX idx_refinitiv_kind (run_id,price_kind)) ENGINE=InnoDB''')
    conn.commit();q.close()


def normalize_frame(frame,rics,price_only=False):
    data=json.loads(frame.to_json(orient='split',date_format='iso',double_precision=15))
    if all(isinstance(c,str) for c in data['columns']):
        columns=data['columns']
        if len(rics)==1 and set(columns)<= {'EXPIR_DATE','TRDPRC_1'}:
            data['columns']=[[rics[0],c] for c in columns]
        elif price_only and set(columns)<=set(rics):
            # A separate one-field request explicitly identified these as prices.
            data['columns']=[[c,'TRDPRC_1'] for c in columns]
        else:raise ValueError('Provider columns cannot be identified safely')
    if any(not isinstance(c,list) or len(c)!=2 for c in data['columns']):raise ValueError('Unexpected provider schema')
    if any(c[0] not in rics or c[1] not in ('EXPIR_DATE','TRDPRC_1') for c in data['columns']):raise ValueError('Unexpected returned instrument/field')
    if len({tuple(c) for c in data['columns']})!=len(data['columns']):raise ValueError('Duplicate provider fields')
    return data


def fetch(ld,product,config,path):
    rics=[f"{product['prefix']}{i}" for i in range(1,product['maximum']+1)]
    request={'universe':rics,'fields':['EXPIR_DATE',config['price_field']],
             'interval':'1D','start':config['start_date'],'end':config['end_date'],
             'adjustments':config['adjustments'],'count':10000}
    if path.exists():
        with gzip.open(path,'rt',encoding='utf-8') as f:cached=json.load(f)
        if cached['request']!=request:raise ValueError('Cached request does not match run')
        return cached
    for attempt in range(config['request_retries']):
        try:
            frame=ld.get_history(**request)
            if frame is None or frame.empty:raise ValueError('Provider returned no history')
            price_request=None
            if all(isinstance(c,str) for c in frame.columns) and set(frame.columns)<=set(rics):
                # Two fields were requested, so a flat instrument-only response
                # cannot establish which field survived. Fetch prices explicitly.
                price_request={**request,'fields':['TRDPRC_1']}
                frame=ld.get_history(**price_request)
                if frame is None or frame.empty:raise ValueError('Explicit price-only request returned no data')
            result={'request':request,'fetched_at_utc':datetime.now(timezone.utc).isoformat(),
                    'price_only_request':price_request,
                    'frame':normalize_frame(frame,rics,price_only=price_request is not None)}
            temp=path.with_suffix('.tmp')
            with gzip.open(temp,'wt',encoding='utf-8') as f:json.dump(result,f,allow_nan=False)
            temp.replace(path)
            return result
        except Exception as exc:
            if any(t in str(exc).lower() for t in ('access denied','not entitled','permission','invalid ric')):raise
            if attempt+1==config['request_retries']:raise
            time.sleep(min(5*(attempt+1),10))


def plan(product,payload,source_sha,run_id,config):
    frame=payload['frame'];mapping=ProviderExpiryMap(frame,product['prefix'])
    columns={tuple(c):i for i,c in enumerate(frame['columns'])}
    rows=[];records={};days=set();seen=set()
    for stamp,values in zip(frame['index'],frame['data']):
        day=date.fromisoformat(stamp[:10])
        if not config['start_date']<=day.isoformat()<=config['end_date']:raise ValueError('Price date outside request')
        for slot in range(1,product['maximum']+1):
            ric=f"{product['prefix']}{slot}";index=columns.get((ric,'TRDPRC_1'))
            if index is None or values[index] is None:continue
            value=Decimal(str(values[index]))
            if not value.is_finite() or abs(value)>=Decimal('1e18'):raise ValueError('Invalid provider price')
            value=value.quantize(PRECISION)
            key=day,ric
            if key in seen:raise ValueError('Duplicate instrument/date in provider history')
            seen.add(key);days.add(day)
            row=(day,product['code'],product['name'],ric,slot,value);rows.append(row)
            identity=mapping.lookup(day,ric)
            provenance={'provider':'LSEG Workspace','fetched_at_utc':payload['fetched_at_utc'],
                        'adjustments':config['adjustments'],'source_price':str(value),
                        'identity':identity[0] if identity else None}
            records[key]=(run_id,*row,'actual',identity[1] if identity else None,
                          'TRDPRC_1',source_sha,json.dumps(provenance,allow_nan=False))
    if not rows:return [],{'status':'no_actual_prices','actual_rows':0,'estimated_rows':0}
    fills,details=build_plan(rows,mapping,allow_protected=True,expected_maximum=product['maximum'],
        minimum=config['spread_minimum_pairs'],window=config['spread_window'],
        max_age=config['maximum_history_age_days'],validation_minimum=config['minimum_validation_cases'])
    for fill in fills:
        row=fill['row'];key=row[0],row[3]
        if key in records:raise ValueError('Estimate would replace an actual observation')
        if fill['method']!='spread_estimate':raise ValueError('Unexpected new provider price during spread planning')
        row=(*row[:5],row[5].quantize(PRECISION))
        records[key]=(run_id,*row,'spread_estimate',date.fromisoformat(fill['provenance']['expiry']),
                      'spread_estimate',source_sha,json.dumps(fill['provenance'],allow_nan=False))
    summary={'status':'verified','actual_rows':len(rows),'estimated_rows':len(fills),
             'observed_product_dates':len(days),'expected_maximum':product['maximum'],
             'remaining_gaps_on_observed_dates':len(days)*product['maximum']-len(records),
             'actuals_without_expiry':sum(mapping.lookup(r[0],r[3]) is None for r in rows),
             'first_date':min(days).isoformat(),'last_date':max(days).isoformat(),
             'slots_with_no_actual_prices':[i for i in range(1,product['maximum']+1) if i not in {r[4] for r in rows}],
             'cleaning':details}
    return [records[k] for k in sorted(records)],summary


def digest(records):
    h=hashlib.sha256()
    for row in sorted(records,key=lambda r:(r[2],r[1],r[4])):
        # JSON column key order is canonicalized, including MySQL's JSON output.
        values=list(row)
        values[6]=str(Decimal(values[6]).quantize(PRECISION))
        values[-1]=json.loads(values[-1]) if isinstance(values[-1],str) else values[-1]
        h.update(json.dumps(values,default=str,sort_keys=True,separators=(',',':')).encode())
        h.update(b'\n')
    return h.hexdigest()


SELECT_COLUMNS='run_id,trade_date,ctr_code,product_name,generic_ric,generic_number,close_value,price_kind,expiry_date,source_field,source_sha256,provenance'


def commit(conn,run_id,product,records,summary):
    # MySQL's binary JSON representation can change the last binary digits of
    # a floating-point spread. Compare with MySQL's own JSON conversion, while
    # requiring the stored DECIMAL price columns to remain exact to 12 places.
    q=conn.cursor();storage_records=[]
    for row in records:
        if row[7]=='spread_estimate':
            q.execute('SELECT CAST(%s AS JSON)',(row[-1],))
            storage_records.append((*row[:-1],q.fetchone()[0]))
        else:storage_records.append(row)
    expected=digest(storage_records)
    conn.rollback();conn.start_transaction()
    try:
        q.execute(f'SELECT rows_sha256 FROM {PRODUCT_TABLE} WHERE run_id=%s AND ctr_code=%s FOR UPDATE',(run_id,product['code']))
        previous=q.fetchone()
        if previous:
            q.execute(f'SELECT {SELECT_COLUMNS} FROM {DATA_TABLE} WHERE run_id=%s AND ctr_code=%s',(run_id,product['code']))
            if previous[0]!=expected or digest(q.fetchall())!=expected:raise ValueError('Committed product verification failed')
            conn.rollback();return
        for offset in range(0,len(records),250):
            batch=records[offset:offset+250]
            q.executemany(f'INSERT INTO {DATA_TABLE} ({SELECT_COLUMNS}) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)',batch)
            if q.rowcount!=len(batch):raise ValueError('Unexpected inserted row count')
        q.execute(f'SELECT {SELECT_COLUMNS} FROM {DATA_TABLE} WHERE run_id=%s AND ctr_code=%s',(run_id,product['code']))
        if digest(q.fetchall())!=expected:raise ValueError('New table values do not match the plan')
        q.execute(f'INSERT INTO {PRODUCT_TABLE} VALUES (%s,%s,%s,%s,%s)',
                  (run_id,product['code'],summary['status'],json.dumps(summary),expected))
        conn.commit()
    except Exception:conn.rollback();raise
    finally:q.close()


def export_summary(folder,manifest):
    rows=[]
    for p in manifest['catalog']:
        s=manifest['products'].get(p['code'],{})
        rows.append({'product_code':p['code'],'product_name':p['name'],'maximum_slot':p['maximum'],
                     'status':s.get('status','pending'),'actual_prices':s.get('actual_rows',0),
                     'spread_estimates':s.get('estimated_rows',0),
                     'remaining_gaps':s.get('remaining_gaps_on_observed_dates',''),
                     'last_price_date':s.get('last_date',''),'detail':s.get('error','')})
    with (folder/'product_summary.csv').open('w',encoding='utf-8-sig',newline='') as f:
        writer=csv.DictWriter(f,fieldnames=list(rows[0]));writer.writeheader();writer.writerows(rows)


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config',type=Path,default=ROOT/'refinitiv_refresh.local.json')
    parser.add_argument('--apply',action='store_true')
    parser.add_argument('--resume')
    parser.add_argument('--products',nargs='*',help='Optional product codes for a focused run')
    args=parser.parse_args()
    config=json.loads(args.config.read_text(encoding='utf-8-sig'))
    if config['price_field']!='TRDPRC_1' or config['adjustments']!='unadjusted':raise ValueError('Only unadjusted daily TRDPRC_1 is supported')
    run_id=args.resume or datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ')
    folder=OUTPUT/run_id;folder.mkdir(parents=True,exist_ok=True)
    status_path=folder/'status.json'
    manifest=json.loads(status_path.read_text()) if status_path.exists() else None
    config['end_date']=config['end_date'] or (manifest['config']['end_date'] if manifest else (datetime.now(IST).date()-timedelta(days=1)).isoformat())
    if date.fromisoformat(config['start_date'])>date.fromisoformat(config['end_date']):raise ValueError('Invalid history window')
    policy={'config':config,'contract_caps':CONTRACT_CAPS,'mode':'apply' if args.apply else 'preview','products':args.products}
    policy_sha=hashlib.sha256(json.dumps(policy,sort_keys=True).encode()).hexdigest()
    dbconfig=json.loads((ROOT/config['database_config']).read_text(encoding='utf-8-sig'))
    conn=connect(dbconfig);q=conn.cursor()
    q.execute("SELECT GET_LOCK('fresh_refinitiv_history',0)")
    if q.fetchone()!=(1,):raise ValueError('A fresh-history run is already active')
    q.close();conn.rollback()
    if manifest and manifest['policy_sha256']!=policy_sha:raise ValueError('Resume requires identical settings, scope, and mode')
    if not manifest:
        products=catalog(conn,config['extra_products'])
        if args.products:
            unknown=set(args.products)-{p['code'] for p in products}
            if unknown:raise ValueError('Unknown requested products')
            products=[p for p in products if p['code'] in args.products]
        manifest={'run_id':run_id,'policy_sha256':policy_sha,'config':config,'contract_caps':dict(CONTRACT_CAPS),
                  'catalog':products,'products':{},'mode':policy['mode'],'status':'initializing',
                  'original_table':'daily_closes','destination_table':DATA_TABLE,
                  'started_at_utc':datetime.now(timezone.utc).isoformat()}
    write_json(status_path,manifest)
    import lseg.data as ld
    provider=json.loads((ROOT/config['provider_config']).read_text(encoding='utf-8-sig'))
    if not provider.get('app_key'):raise ValueError('Add app_key to provider.local.json and keep Workspace signed in')
    logging.disable(logging.CRITICAL)
    try:
        with warnings.catch_warnings():
            warnings.simplefilter('ignore');ld.open_session(app_key=provider['app_key'])
            # Authenticate before creating any destination tables.
            check=ld.get_history('FFc1',fields=['TRDPRC_1'],interval='1D',count=2)
            if check is None or check.empty:raise ValueError('Provider connection check returned no data')
            if args.apply:prepare_tables(conn)
            manifest['status']='running';write_json(status_path,manifest)
            for i,product in enumerate(manifest['catalog'],1):
                code=product['code'];old=manifest['products'].get(code,{})
                if old.get('status') in ('verified','no_actual_prices'):continue
                if (folder/'PAUSE').exists():manifest['status']='paused';break
                print(f"[{i}/{len(manifest['catalog'])}] {code}: {product['prefix']}1..{product['maximum']}",flush=True)
                path=folder/(hashlib.sha256(code.encode()).hexdigest()[:16]+'.json.gz')
                try:
                    payload=fetch(ld,product,config,path)
                    sha=hashlib.sha256(path.read_bytes()).hexdigest()
                    records,summary=plan(product,payload,sha,run_id,config)
                    if (folder/'PAUSE').exists():manifest['status']='paused';break
                    if args.apply:commit(conn,run_id,product,records,summary)
                    summary['raw_file']=str(path.resolve());summary['raw_sha256']=sha
                    manifest['products'][code]=summary
                    print(f"  {summary['actual_rows']:,} actual / {summary['estimated_rows']:,} estimated",flush=True)
                except Exception as exc:
                    conn.rollback()
                    error=str(exc).replace(provider['app_key'],'[redacted]')[:400]
                    status='access_denied' if any(t in error.lower() for t in ('access denied','not entitled','permission')) else 'error'
                    manifest['products'][code]={'status':status,'error':error,'error_type':type(exc).__name__}
                    print('  '+status+': '+type(exc).__name__,flush=True)
                write_json(status_path,manifest);export_summary(folder,manifest)
            else:manifest['status']='completed_with_gaps' if any(s['status']!='verified' or s.get('remaining_gaps_on_observed_dates',0)>0 for s in manifest['products'].values()) else 'completed'
            if args.apply:
                # Independently reconcile product counts with committed observations.
                conn.rollback();q=conn.cursor()
                q.execute(f'SELECT ctr_code,price_kind,COUNT(*) FROM {DATA_TABLE} WHERE run_id=%s GROUP BY ctr_code,price_kind',(run_id,))
                committed={(code,kind):n for code,kind,n in q}
                for code,s in manifest['products'].items():
                    if s['status']=='verified' and (committed.get((code,'actual'),0)!=s['actual_rows'] or committed.get((code,'spread_estimate'),0)!=s['estimated_rows']):raise ValueError('Final database counts do not reconcile')
                q.execute(f'INSERT INTO {RUN_TABLE} (run_id,config_sha256,status,manifest) VALUES (%s,%s,%s,%s) ON DUPLICATE KEY UPDATE status=VALUES(status),manifest=VALUES(manifest)',
                          (run_id,policy_sha,manifest['status'],json.dumps(manifest)))
                conn.commit();q.close()
    except Exception:
        manifest['status']='interrupted_or_connection_failed'
        raise
    finally:
        try:ld.close_session()
        except Exception:pass
        manifest['updated_at_utc']=datetime.now(timezone.utc).isoformat()
        write_json(status_path,manifest);export_summary(folder,manifest)
        conn.close()
    totals={'run_id':run_id,'status':manifest['status'],'products':len(manifest['catalog']),
            'actual_prices':sum(s.get('actual_rows',0) for s in manifest['products'].values()),
            'spread_estimates':sum(s.get('estimated_rows',0) for s in manifest['products'].values()),
            'product_statuses':dict(Counter(s['status'] for s in manifest['products'].values()))}
    print(json.dumps(totals,indent=2),flush=True)
    print('STATUS: '+str(status_path.resolve()),flush=True)


if __name__=='__main__':main()
