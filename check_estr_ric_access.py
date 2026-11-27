"""Read-only history access check: no database connections or price persistence."""
from collections import Counter
from datetime import datetime,timedelta,timezone
from pathlib import Path
import csv,json,logging,time,warnings

ROOT=Path(__file__).resolve().parent
RICS='''EON3V9^1
EON3X9^1
EON3Z9^1
EON3F0^2
EON3G0^2
EON3H0^2
EON3J0^2
EON3K0^2
EON3M0^2
EON3N0^2
EON3Q0^2
EON3U0^2
EON3V0^2
EON3X0^2
EON3Z0^2
EON3F1^2
EON3G1^2
EON3H1^2
EON3J1^2
EON3K1^2
EON3M1^2
EON3N1^2
EON3Q1^2
EON3U1^2
EON3V1^2
EON3X1^2
EON3Z1^2
EON3F2^2
EON3G2^2
EON3H2^2
EON3J2^2
EON3K2^2
EON3M2^2
EON3N2^2
EON3Q2^2
EON3U2^2
EON3V2^2
EON3X2^2
EON3Z2^2
EON3F3^2
EON3G3^2
EON3H3^2
EON3J3^2
EON3K3^2
EON3M3^2
EON3N3^2
EON3Q3^2
EON3U3^2
EON3V3^2
EON3X3^2
EON3Z3^2
EON3F4^2
EON3G4^2
EON3H4^2
EON3J4^2
EON3K4^2
EON3M4^2
EON3N4^2
EON3Q4^2
EON3U4^2
EON3V4^2
EON3X4^2
EON3Z4^2
EON3F5^2
EON3G5^2
EON3H5^2
EON3J5^2
EON3K5^2
EON3M5^2
EON3N5^2
EON3Q5^2
EON3U5^2
EON3V5^2
EON3X5^2
EON3Z5^2
EON3F6^2
EON3G6^2
EON3H6^2
EON3J6^2
EON3K6^2
EON3M6^2
EON3N6^2
EON3Q6^2
EON3U6
EON3V6
EON3X6
EON3Z6
EON3F7
EON3G7
EON3H7
EON3J7
EON3K7
EON3M7
EON3U7
EON3Z7
EON3H8
EON3M8
EON3U8
EON3Z8
EON3H9
EON3M9
EON3U9
EON3Z9
EON3H0
EON3M0
EON3U0
EON3Z0
EON3H31
EON3M31
EON3U31
EON3Z31
EON3H32
EON3M32
EON3U32'''.splitlines()


def category(message):
    value=message.lower()
    if any(v in value for v in ('permission','access denied','not entitled','accessdenied')):return 'access_denied'
    if any(v in value for v in ('invalid ric','not found','unknown ric','unable to resolve','invalid universe')):return 'invalid_or_unresolved'
    if 'no data' in value or 'no successful response' in value:return 'no_history_returned'
    return 'request_error'


def main():
    import lseg.data as ld
    import pandas as pd
    import numpy as np
    if len(RICS)!=len(set(RICS)):raise ValueError('Duplicate supplied RICs')
    key=json.loads((ROOT/'provider.local.json').read_text(encoding='utf-8-sig'))['app_key']
    now=datetime.now(timezone(timedelta(hours=5,minutes=30)))
    end=(now.date()-timedelta(days=1)).isoformat();start='2019-01-01'
    folder=ROOT/'reports/historical/estr_ric_access'/now.strftime('%Y%m%dT%H%M%S')
    folder.mkdir(parents=True,exist_ok=True);results=[]
    logging.disable(logging.CRITICAL)
    def save():
        summary={'start_date':start,'end_date':end,'price_field':'TRDPRC_1','requested':len(RICS),
                 'checked':len(results),'counts':dict(Counter(r['status'] for r in results)),
                 'database_used':False,'prices_persisted':False}
        (folder/'availability.json').write_text(json.dumps({'summary':summary,'rics':results},indent=2),encoding='utf-8')
        if results:
            with (folder/'availability.csv').open('w',encoding='utf-8-sig',newline='') as f:
                writer=csv.DictWriter(f,fieldnames=list(results[0]));writer.writeheader();writer.writerows(results)
        return summary
    try:
        with warnings.catch_warnings():
            warnings.simplefilter('ignore');ld.open_session(app_key=key)
            control=ld.get_history('FFc1',fields=['TRDPRC_1'],interval='1D',count=1)
            if control is None or control.empty:raise ValueError('Connection control request failed')
            print(f'Connection works. Checking {len(RICS)} exact RICs, {start} through {end}.',flush=True)
            for i,ric in enumerate(RICS,1):
                row={'ric':ric,'status':'pending','observations':0,'first_date':'','last_date':'','detail':''}
                for attempt in range(2):
                    try:
                        frame=ld.get_history(ric,fields=['TRDPRC_1'],interval='1D',start=start,end=end,count=10000,adjustments='unadjusted')
                        if frame is None or frame.empty:row['status']='no_history_returned'
                        else:
                            if len(frame.columns)!=1:raise ValueError('Unexpected price response columns')
                            values=pd.to_numeric(frame.iloc[:,0],errors='coerce')
                            valid=values.notna() & np.isfinite(values)
                            dates=frame.index[valid]
                            if len(dates):
                                row.update(status='available',observations=len(dates),first_date=str(min(dates))[:10],last_date=str(max(dates))[:10])
                            else:row['status']='no_history_returned'
                        break
                    except Exception as exc:
                        message=str(exc).replace(key,'[redacted]')[:550]
                        state=category(message)
                        if state=='request_error' and attempt==0:time.sleep(1);continue
                        row.update(status=state,detail=message);break
                results.append(row);save()
                print(f"[{i}/{len(RICS)}] {ric}: {row['status']} ({row['observations']} prices)",flush=True)
    finally:
        try:ld.close_session()
        except Exception:pass
        summary=save()
    print(json.dumps(summary,indent=2),flush=True)
    print('Availability report: '+str(folder/'availability.csv'),flush=True)


if __name__=='__main__':main()
