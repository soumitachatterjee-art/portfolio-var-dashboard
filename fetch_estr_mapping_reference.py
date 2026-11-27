"""Fetch contract identity metadata only; no prices, SQL or Sheets writes."""
from pathlib import Path
from datetime import datetime,timedelta,timezone
import hashlib,json,logging,warnings

ROOT=Path(__file__).resolve().parent
OUT=ROOT/'reports/historical/estr_mapping'


def main():
    import lseg.data as ld
    availability=json.loads((ROOT/'reports/historical/estr_ric_access/20261125T163145/availability.json').read_text())
    rics=[r['ric'] for r in availability['rics'] if r['status'] in ('available','available_settlement')]
    OUT.mkdir(parents=True,exist_ok=True);cache=OUT/'reference';cache.mkdir(exist_ok=True)
    key=json.loads((ROOT/'provider.local.json').read_text(encoding='utf-8-sig'))['app_key']
    today=datetime.now(timezone(timedelta(hours=5,minutes=30))).date().isoformat()
    result={'as_of':today,'source':'LSEG Workspace historical EXPIR_DATE and CRT_MNTH',
            'prices_requested':False,'database_used':False,'contracts':{},'errors':{}}
    logging.disable(logging.CRITICAL)
    try:
        with warnings.catch_warnings():
            warnings.simplefilter('ignore');ld.open_session(app_key=key)
            for i,ric in enumerate(rics,1):
                path=cache/(hashlib.sha256(ric.encode()).hexdigest()[:16]+'.json')
                try:
                    if path.exists():data=json.loads(path.read_text())
                    else:
                        frame=ld.get_history(ric,fields=['EXPIR_DATE','CRT_MNTH'],interval='1D',
                            start='2023-03-01',end=today,count=10000)
                        if frame is None or frame.empty:raise ValueError('No metadata returned')
                        if list(frame.columns)!=['EXPIR_DATE','CRT_MNTH']:raise ValueError('Unexpected metadata fields')
                        data={'ric':ric,'fetched_at_utc':datetime.now(timezone.utc).isoformat(),
                              'frame':json.loads(frame.to_json(orient='split',date_format='iso'))}
                        path.write_text(json.dumps(data,indent=2),encoding='utf-8')
                    expiries={str(int(row[0])) for row in data['frame']['data'] if row[0] is not None}
                    months={str(int(row[1])) for row in data['frame']['data'] if row[1] is not None}
                    if not expiries or len(months)!=1:raise ValueError('Missing expiry or changing contract month')
                    # Some early serial records had provisional expiry metadata.
                    # Preserve every value; the generator must validate the final
                    # value against the exchange rule before accepting it.
                    latest=next(row[0] for row in reversed(data['frame']['data']) if row[0] is not None)
                    expiry=datetime.strptime(str(int(latest)),'%Y%m%d').date().isoformat()
                    month=months.pop()
                    if len(month)!=6:raise ValueError('Expected full YYYYMM contract month')
                    result['contracts'][ric]={'ric':ric,'contract_month':month[:4]+'-'+month[4:],
                        'expiry_date':expiry,'reference_path':str(path.resolve()),
                        'observed_expiry_values':sorted(expiries),
                        'reference_sha256':hashlib.sha256(path.read_bytes()).hexdigest(),
                        'first_metadata_date':data['frame']['index'][0][:10],
                        'last_metadata_date':data['frame']['index'][-1][:10]}
                    print(f'[{i}/{len(rics)}] {ric}: {month}, expiry {expiry}',flush=True)
                except Exception as exc:
                    result['errors'][ric]=str(exc).replace(key,'[redacted]')[:350]
                    print(f'[{i}/{len(rics)}] {ric}: reference unavailable',flush=True)
                (OUT/'contract_reference.json').write_text(json.dumps(result,indent=2),encoding='utf-8')
    finally:
        try:ld.close_session()
        except Exception:pass
    print(json.dumps({'verified_contracts':len(result['contracts']),'errors':result['errors']},indent=2),flush=True)


if __name__=='__main__':main()
