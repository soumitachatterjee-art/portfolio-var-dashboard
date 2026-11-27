"""Import actual RBOB/Iron Ore C31/C33 or Nikkei C3 closes from Sheet3.

Preview by default. --apply inserts absent rows only; all existing prices,
including conflicts and previous estimates, remain unchanged.
"""
import argparse
from collections import Counter
from datetime import datetime, timezone
from decimal import Decimal
import gzip
import hashlib
import json
from pathlib import Path

import openpyxl
import mysql.connector

from clean_spread_prices import COLS, fingerprint, row_json, write_json

ROOT=Path(__file__).resolve().parent
PRODUCT='FUT-07-RB'
RICS={'RBc31':31,'RBc33':33}
PROFILES={
    PRODUCT:('RBc',RICS,'rbob_excel',2,5),
    'FUT-17-F<':('SZZFc',{'SZZFc31':31,'SZZFc33':33},'iron_ore_excel',2,5),
    'FUT-16-NK':('NKc',{'NKc3':3},'nikkei_excel',6,7),
}


def load_prices(path,rics=None,min_col=2,max_col=5):
    rics=rics or RICS
    instruments=list(rics)
    workbook=openpyxl.load_workbook(path,read_only=True,data_only=True)
    observations={};stats=Counter()
    try:
        sheet=workbook['Sheet3']
        rows=sheet.iter_rows(min_row=2,min_col=min_col,max_col=max_col,values_only=True)
        if tuple(next(rows))!=tuple(ric for ric in instruments for _ in range(2)):
            raise ValueError('Unexpected instrument headers in selected columns')
        if tuple(next(rows))!=('Timestamp','CLOSE')*len(instruments):
            raise ValueError('Unexpected field headers in selected columns')
        for row_number,values in enumerate(rows,4):
            for i,ric in enumerate(instruments):
                offset=i*2
                day,value=values[offset:offset+2]
                if day is None and value is None:continue
                if not isinstance(day,datetime) or isinstance(value,bool) or not isinstance(value,(int,float,Decimal)):
                    stats['invalid_or_missing_pairs']+=1;continue
                price=Decimal(str(value))
                if not price.is_finite() or abs(price)>=Decimal('1e12'):
                    raise ValueError(f'Invalid close in row {row_number}')
                price=price.quantize(Decimal('0.00000001'))
                key=day.date(),ric
                if key in observations and observations[key]['price']!=price:
                    raise ValueError(f'Conflicting Excel duplicates: {key}')
                from openpyxl.utils import get_column_letter
                observations[key]={'price':price,'cells':f'{get_column_letter(min_col+offset)}{row_number}:{get_column_letter(min_col+offset+1)}{row_number}'}
        if not observations:raise ValueError('No valid source prices')
        return observations,dict(stats)
    finally:workbook.close()


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source',type=Path,default=Path(r'C:\Users\Axxela\Documents\numbers.xlsx'))
    parser.add_argument('--apply',action='store_true')
    parser.add_argument('--product',choices=sorted(PROFILES),default=PRODUCT)
    args=parser.parse_args()
    product=args.product
    prefix,rics,report_directory,min_col,max_col=PROFILES[product]
    source_hash=hashlib.sha256(args.source.read_bytes()).hexdigest()
    observations,source_stats=load_prices(args.source,rics,min_col,max_col)
    if hashlib.sha256(args.source.read_bytes()).hexdigest()!=source_hash:raise ValueError('Workbook changed while reading')
    config=json.loads((ROOT/'historical_db.local.json').read_text(encoding='utf-8-sig'))
    if config.get('database')!='generic_contract_data':raise ValueError('Wrong database')
    conn=mysql.connector.connect(**config,connection_timeout=10);cursor=conn.cursor()
    run_id=datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ')
    folder=ROOT/'reports/historical'/report_directory/run_id;folder.mkdir(parents=True)
    from openpyxl.utils import get_column_letter
    report={'run_id':run_id,'source':str(args.source),'source_sha256':source_hash,'sheet':'Sheet3','columns':f'{get_column_letter(min_col)}:{get_column_letter(max_col)}',
            'product':product,'policy':'Insert absent rows only; preserve every existing row',
            'mode':'apply' if args.apply else 'preview','source_stats':source_stats}
    committed=False
    try:
        cursor.execute("SELECT GET_LOCK('generic_contract_spread_cleaning',0)")
        if cursor.fetchone()!=(1,):raise ValueError('A cleaning/import batch is already running')
        conn.rollback()
        conn.start_transaction(isolation_level='REPEATABLE READ')
        cursor.execute(f'SELECT {COLS} FROM daily_closes WHERE ctr_code=%s'+(' FOR UPDATE' if args.apply else ''),(product,))
        before=cursor.fetchall()
        if not before or len({r[2] for r in before})!=1:raise ValueError('Ambiguous target product metadata')
        if any(r[3]!=f'{prefix}{r[4]}' for r in before):raise ValueError('Target product RIC mismatch')
        existing={(r[0],r[3]):r for r in before};planned=[];counts=Counter();details=[]
        for (day,ric),observation in sorted(observations.items()):
            price=observation['price'];old=existing.get((day,ric))
            state='missing' if old is None else 'matching' if old[5]==price else 'conflicting'
            counts[ric+'_'+state]+=1
            details.append({'date':day.isoformat(),'ric':ric,'excel_close':str(price),
                            'stored_close':str(old[5]) if old else None,'state':state,'cells':observation['cells']})
            if old is None:planned.append((day,product,before[0][2],ric,rics[ric],price))
        report.update(source_observations=len(observations),first_date=min(k[0] for k in observations).isoformat(),
                      last_date=max(k[0] for k in observations).isoformat(),counts=dict(counts),
                      planned_inserts=len(planned),before_sha256=fingerprint(before),observations=details,status='preview')
        if args.apply:
            with gzip.open(folder/'before.json.gz','wt',encoding='utf-8') as stream:
                json.dump({'rows':[row_json(r) for r in before]},stream)
            report['status']='prepared';write_json(folder/'import.json',report)
            for offset in range(0,len(planned),500):
                batch=planned[offset:offset+500]
                cursor.executemany(f'INSERT INTO daily_closes ({COLS}) VALUES (%s,%s,%s,%s,%s,%s)',batch)
                if cursor.rowcount!=len(batch):raise ValueError('Insert count mismatch')
            expected=fingerprint(before+planned)
            cursor.execute(f'SELECT {COLS} FROM daily_closes WHERE ctr_code=%s',(product,))
            if fingerprint(cursor.fetchall())!=expected:raise ValueError('Original-price or insert verification failed')
            conn.commit();committed=True
            cursor.execute(f'SELECT {COLS} FROM daily_closes WHERE ctr_code=%s',(product,))
            if fingerprint(cursor.fetchall())!=expected:raise ValueError('Post-commit verification failed')
            report.update(status='verified',inserted_rows=len(planned),after_sha256=expected,original_prices_preserved=True)
        write_json(folder/'import.json',report)
        print(json.dumps({k:v for k,v in report.items() if k!='observations'},indent=2))
        print('Report: '+str(folder/'import.json'))
    except Exception as exc:
        conn.rollback()
        report.update(status='committed_verification_pending' if committed else 'rolled_back',error=type(exc).__name__)
        write_json(folder/'import.json',report)
        raise
    finally:
        cursor.close();conn.close()


if __name__=='__main__':main()
