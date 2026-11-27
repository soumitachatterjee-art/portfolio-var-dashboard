"""Shared read-only, pinned Refinitiv history for both live VaR writers."""
from collections import Counter,defaultdict
from datetime import date
import json
from pathlib import Path
import mysql.connector

ROOT=Path(__file__).resolve().parent
CODES={'FF':'FUT-01-41','SOFR3':'FUT-9C-CM'}


def load_history(groups=None):
    groups=tuple(groups or CODES)
    settings=json.loads((ROOT/'historical_var.local.json').read_text(encoding='utf-8-sig'))
    run_id=settings['history_run_id']
    if not run_id:raise ValueError('Configure a verified history_run_id')
    audit=ROOT/'reports/historical/refinitiv_refresh'/run_id/'verification.json'
    verification=json.loads(audit.read_text())
    if verification.get('status')!='passed' or verification.get('run_id')!=run_id:
        raise ValueError('The configured historical run has not passed verification')
    db=json.loads((ROOT/'historical_db.local.json').read_text(encoding='utf-8-sig'))
    conn=mysql.connector.connect(**db,connection_timeout=15);q=conn.cursor()
    prices={g:{} for g in groups};dates={g:set() for g in groups}
    identities={g:{} for g in groups};inverse={g:defaultdict(dict) for g in groups}
    kinds=Counter();ambiguous=set();codes={CODES[g]:g for g in groups}
    try:
        conn.start_transaction(consistent_snapshot=True,readonly=True)
        q.execute('SELECT status FROM refinitiv_history_runs WHERE run_id=%s',(run_id,))
        found=q.fetchone()
        if not found or found[0] not in ('completed','completed_with_gaps'):raise ValueError('Historical run is not complete')
        for group in groups:
            q.execute('SELECT status FROM refinitiv_history_products WHERE run_id=%s AND ctr_code=%s',(run_id,CODES[group]))
            if q.fetchone()!=('verified',):raise ValueError('Unverified historical product: '+group)
        placeholders=','.join(['%s']*len(codes))
        q.execute('SELECT ctr_code,trade_date,generic_ric,close_value,expiry_date,price_kind FROM daily_closes_refinitiv '
                  f'WHERE run_id=%s AND ctr_code IN ({placeholders})',(run_id,*codes))
        for code,day,ric,value,expiry,kind in q:
            if kind not in ('actual','spread_estimate'):raise ValueError('Unsupported historical observation type')
            group=codes[code];key=day,ric
            if key in prices[group]:raise ValueError('Duplicate history key')
            prices[group][key]=float(value);dates[group].add(day);kinds[group+':'+kind]+=1
            if expiry is not None and expiry>=day:
                identities[group][key]=expiry
                if expiry in inverse[group][day]:ambiguous.add((group,day,expiry))
                inverse[group][day][expiry]=ric
        for group,day,expiry in ambiguous:inverse[group][day].pop(expiry,None)
        if any(not dates[g] for g in groups):raise ValueError('No prices for a required product')
    finally:q.close();conn.rollback();conn.close()
    return {'prices':prices,'dates':dates,'expiry_maps':identities,'expiry_inverse':dict(inverse),
            'source':{'database':db['database'],'table':'daily_closes_refinitiv','run_id':run_id,
                      'counts':dict(kinds),'price_field':'TRDPRC_1','source_audit':'passed'}}
