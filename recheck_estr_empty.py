"""Check all available history fields for the 14 previously empty ESTR RICs.

Availability metadata only is saved. No database access or price persistence.
"""
from pathlib import Path
from datetime import datetime,timedelta,timezone
import csv,json,logging,warnings

ROOT=Path(__file__).resolve().parent
RICS=['EON3H3^2','EON3J3^2','EON3K3^2','EON3M3^2','EON3N3^2','EON3Q3^2',
      'EON3J7','EON3K7','EON3Z0','EON3M31','EON3Z31','EON3H32','EON3M32','EON3U32']


def main():
    import lseg.data as ld
    import pandas as pd
    import numpy as np
    key=json.loads((ROOT/'provider.local.json').read_text(encoding='utf-8-sig'))['app_key']
    now=datetime.now(timezone(timedelta(hours=5,minutes=30)))
    end=(now.date()-timedelta(days=1)).isoformat()
    folder=ROOT/'reports/historical/estr_ric_access'/('recheck_'+now.strftime('%Y%m%dT%H%M%S'))
    folder.mkdir(parents=True,exist_ok=True);results=[]
    def save():
        (folder/'availability.json').write_text(json.dumps({'start':'2019-01-01','end':end,'database_used':False,'prices_persisted':False,'results':results},indent=2),encoding='utf-8')
        if results:
            with (folder/'availability.csv').open('w',newline='',encoding='utf-8-sig') as f:
                writer=csv.DictWriter(f,fieldnames=list(results[0]));writer.writeheader();writer.writerows(results)
    logging.disable(logging.CRITICAL)
    try:
        with warnings.catch_warnings():
            warnings.simplefilter('ignore');ld.open_session(app_key=key)
            # Start with the user's example to distinguish fields immediately.
            for ric in [RICS[-1],*RICS[:-1]]:
                for mode in ('all_default_fields','explicit_settlement'):
                    row={'ric':ric,'request':mode,'status':'pending','field_counts':'','first_date':'','last_date':'','detail':''}
                    try:
                        kwargs={'universe':ric,'interval':'1D','start':'2019-01-01','end':end,'count':10000}
                        if mode=='explicit_settlement':kwargs['fields']=['TRDPRC_1','SETTLE'];kwargs['adjustments']='unadjusted'
                        frame=ld.get_history(**kwargs)
                        fields={};dates=[]
                        if frame is not None:
                            for i,col in enumerate(frame.columns):
                                values=pd.to_numeric(frame.iloc[:,i],errors='coerce')
                                mask=values.notna() & np.isfinite(values)
                                count=int(mask.sum())
                                fields[str(col)]=count
                                if count:dates.extend(frame.index[mask])
                        row['status']='fields_available' if dates else 'no_history_returned'
                        row['field_counts']=json.dumps(fields)
                        if dates:row.update(first_date=str(min(dates))[:10],last_date=str(max(dates))[:10])
                    except Exception as exc:
                        row.update(status='request_error',detail=str(exc).replace(key,'[redacted]')[:600])
                    results.append(row);save()
                    print(json.dumps(row),flush=True)
    finally:
        try:ld.close_session()
        except Exception:pass
        save()
    print('REPORT: '+str(folder/'availability.csv'),flush=True)


if __name__=='__main__':main()
