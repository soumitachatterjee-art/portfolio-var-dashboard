"""Read-only selected-account VaR inputs and reproducible calculation."""
from pathlib import Path
from datetime import datetime,date
import json,logging,warnings,hashlib
from collections import defaultdict,Counter
import numpy as np
import pandas as pd
import mysql.connector
import var_config as v

ROOT=Path(__file__).resolve().parent
OUT=ROOT/'reports/selected_accounts';OUT.mkdir(parents=True,exist_ok=True)
ACCOUNTS=['LGBEE200','LGBEE554','LGBGG075','LGBEE017','LGBEE371']
PRODUCTS={
 'CME 30DayFedFunds':('FUT-01-41','FFc'),
 '3 Month SOFR':('FUT-9C-CM','SRAc'),
 '1 Month SOFR':('FUT-9C-CN','S1Rc'),
 'COMEX 1000oz Silver':('FUT-04-S<','SILc'),
 'CRA':('FUT-10-C7','CRAc'),
 'EURIBOR':('FUT-05-SF','FEIc'),
 'SONIA THREE MONTH':('FUT-05-JI','SON3c'),
 'MPC Dated SONIA':('ICE-MPCSD','MPCSDc'),
 'Three Month ESTR Indexed Future':('ICE-EON3','EON3c'),
}

def save(name,data):
 (OUT/name.replace('<','_')).write_text(json.dumps(data,default=str,indent=2),encoding='utf-8')

def snapshot():
 c=mysql.connector.connect(host=v.DB_HOST,user=v.DB_USER,password=v.DB_PASS,database=v.DB_NAME,connection_timeout=10)
 q=c.cursor(dictionary=True);c.start_transaction(consistent_snapshot=True,readonly=True)
 q.execute('SELECT account_id,account_name,product_name,product_series,exchange_mic,currency,point_value,total_net_position AS quantity,source_updated_at,db_written_at FROM positions_current WHERE account_name IN (%s,%s,%s,%s,%s) AND is_deleted=0 AND is_aggregator=0 AND product_type=%s AND total_net_position<>0',(*ACCOUNTS,'F'))
 positions=q.fetchall();q.execute('SELECT * FROM fx_rates_current');fx=q.fetchall();q.close();c.rollback();c.close()
 save('positions.json',positions);save('fx.json',fx)
 return positions

def reference():
 import lseg.data as ld
 logging.disable(logging.CRITICAL)
 with warnings.catch_warnings():
  warnings.simplefilter('ignore');ld.open_session(app_key=json.loads((ROOT/'provider.local.json').read_text(encoding='utf-8-sig'))['app_key'])
  try:
   for name,(code,prefix) in PRODUCTS.items():
    cached=ROOT/'reports/historical/spread_cleaning/reference'/(hashlib.sha256(code.encode()).hexdigest()[:16]+'.json')
    maximum=json.loads(cached.read_text())['requested_max'] if cached.exists() else {'FFc':35,'SRAc':45,'EON3c':20,'MPCSDc':8}[prefix]
    if (OUT/(code+'.current.json').replace('<','_')).exists():continue
    try:frame=ld.get_data([f'{prefix}{i}' for i in range(1,maximum+1)],fields=['CONTR_MNTH','EXPIR_DATE'])
    except Exception as exc:
     save(code+'.unavailable.json',{'reason':str(exc)});print('Reference unavailable:',name,flush=True);continue
    save(code+'.current.json',json.loads(frame.to_json(orient='records',date_format='iso')))
    print('Reference saved:',name,flush=True)
   for code,prefix,maximum in [('ICE-EON3','EON3c',20),('ICE-MPCSD','MPCSDc',8)]:
    if (OUT/(code+'.history.json')).exists() or not (OUT/(code+'.current.json')).exists():continue
    try:
     frame=ld.get_history([f'{prefix}{i}' for i in range(1,maximum+1)],fields=['EXPIR_DATE','TRDPRC_1'],interval='1D',start='2020-01-01',end='2026-10-27')
     save(code+'.history.json',json.loads(frame.to_json(orient='split',date_format='iso')))
     print('History saved:',code,flush=True)
    except Exception as exc:save(code+'.unavailable.json',{'reason':str(exc)})
  finally:ld.close_session()

if __name__=='__main__':
 snapshot();reference()
