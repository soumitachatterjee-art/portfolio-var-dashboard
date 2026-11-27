"""Read-only spread versus same-physical-expiry forward-fill comparison.

Each target is masked. Both the spread history and forward-fill source are
matched by dated contract identity; sources are strictly before the test date.
"""
import argparse
from collections import defaultdict, deque
from datetime import datetime, timezone
from decimal import Decimal
import csv
import json
from pathlib import Path
from statistics import median, mean

PRODUCTS={'FUT-04-HG':'Copper (HG)','FUT-07-CU':'WTI crude (CL)','FUT-01-C-':'Corn'}
TARGETS={code:(2,5) for code in PRODUCTS}
PREFIXES={'FUT-04-HG':'HGc','FUT-07-CU':'CLc','FUT-01-C-':'Cc'}


class ProviderExpiryMap:
    """Exact-date historical expiry metadata; never infer missing identities."""
    def __init__(self,data,prefix):
        from datetime import date
        self.identities={};self.provider_prices={}
        if any(not isinstance(c,(list,tuple)) or len(c)!=2 for c in data['columns']):
            self.unavailable_reason='Provider response has no explicitly identified historical expiry fields'
            return
        columns=[tuple(c) for c in data['columns']]
        indices={c:i for i,c in enumerate(columns)}
        rics=sorted({ric for ric,field in columns if field=='EXPIR_DATE'
                     and ric.startswith(prefix) and ric[len(prefix):].isdigit()},
                    key=lambda ric:int(ric[len(prefix):]))
        for stamp,values in zip(data['index'],data['data']):
            day=date.fromisoformat(stamp[:10])
            for ric in rics:
                value=values[indices[ric,'EXPIR_DATE']]
                if value is None:continue
                text=str(int(value)) if isinstance(value,(float,int)) else str(value)
                try:
                    expiry=date.fromisoformat(text[:10]) if '-' in text else datetime.strptime(text,'%Y%m%d').date()
                except ValueError:continue
                if expiry<day:continue
                self.identities[day,ric]=(f'LSEG:{prefix[:-1]}:{expiry.isoformat()}',expiry)
                if (ric,'TRDPRC_1') in indices:
                    price=values[indices[ric,'TRDPRC_1']]
                    if price is not None:self.provider_prices[day,ric]=float(price)

    def lookup(self,day,ric):
        return self.identities.get((day,ric))


def spaced(pool,count):
    if not pool or count<=0:return []
    count=min(count,len(pool))
    indices=sorted({round(i*(len(pool)-1)/(count-1)) for i in range(count)}) if count>1 else [0]
    return [pool[i] for i in indices]


def evaluate(prices,mappings,products=None,targets=None,prefixes=None,samples=8,window=20,minimum=10,max_age=60):
    products=products or PRODUCTS;targets=targets or TARGETS;prefixes=prefixes or PREFIXES
    candidates=defaultdict(list)
    for code,days in prices.items():
        mapping=mappings[code];prefix=prefixes[code]
        history=defaultdict(lambda:deque(maxlen=window))
        previous_actual={}
        for day,curve in sorted(days.items()):
            identities={slot:mapping.lookup(day,f'{prefix}{slot}') for slot in curve}
            available=[identity for identity in identities.values() if identity]
            if len(set(available))!=len(available):raise ValueError('Ambiguous dated contract on test day')
            for target in targets[code]:
                identity=mapping.lookup(day,f'{prefix}{target}')
                left_id=mapping.lookup(day,f'{prefix}{target-1}')
                right_id=mapping.lookup(day,f'{prefix}{target+1}')
                if not identity or not left_id or not right_id:continue
                prior=previous_actual.get(identity)
                if prior is None or (day-prior['date']).days>max_age:continue
                left,right=curve.get(target-1),curve.get(target+1)
                if left is None or right is None:continue
                left_history=history[identity,left_id];right_history=history[identity,right_id]
                for paired in (left_history,right_history):
                    while paired and (day-paired[0][0]).days>max_age:paired.popleft()
                if len(left_history)<minimum or len(right_history)<minimum:continue
                sl=median(v for _,v in left_history);sr=median(v for _,v in right_history)
                estimate=(left+sl+right+sr)/2
                # The target is read only after prediction, for scoring.
                actual=curve.get(target)
                if actual is None:continue
                forward=prior['price'];error=abs(estimate-actual);baseline=abs(forward-actual)
                candidates[code,target].append({
                    'product':products[code],'product_code':code,'target':f'C{target}',
                    'date':day.isoformat(),'actual':actual,'spread_estimate':estimate,'forward_fill':forward,
                    'spread_abs_error':error,'ffill_abs_error':baseline,
                    'better':'Tie' if abs(error-baseline)<1e-10 else 'Spread' if error<baseline else 'Expiry-aware FF',
                    'left_price':left,'left_spread_median':sl,'right_price':right,'right_spread_median':sr,
                    'left_samples':len(left_history),'right_samples':len(right_history),
                    'history_first_date':min(left_history[0][0],right_history[0][0]).isoformat(),
                    'history_last_date':max(left_history[-1][0],right_history[-1][0]).isoformat(),
                    'previous_target_date':prior['date'].isoformat(),
                    'actual_contract':identity[0],'actual_expiry':identity[1].isoformat(),
                    'ffill_source_slot':f"C{prior['slot']}",'ffill_source_contract':prior['identity'][0],
                    'source_changed_slot':prior['slot']!=target,
                })
            # Only after all test estimates are scored does today's data become
            # known history for later dates. Sources are actual observations.
            for slot,price in curve.items():
                identity=identities[slot]
                if identity:
                    previous_actual[identity]={'date':day,'slot':slot,'price':price,'identity':identity}
                neighbour=slot+1
                other=identities.get(neighbour)
                if identity and other:
                    spread=price-curve[neighbour]
                    history[identity,other].append((day,spread))
                    history[other,identity].append((day,-spread))
    cases=[];groups=[]
    for (code,target),pool in sorted(candidates.items()):
        moved=[c for c in pool if c['source_changed_slot']]
        stationary=[c for c in pool if not c['source_changed_slot']]
        chosen=spaced(moved,samples//2)+spaced(stationary,samples-min(samples//2,len(moved)))
        if len(chosen)<min(samples,len(pool)):
            used={c['date'] for c in chosen}
            chosen+=spaced([c for c in pool if c['date'] not in used],min(samples,len(pool))-len(chosen))
        chosen.sort(key=lambda c:c['date']);cases.extend(chosen)
        groups.append({'product':products[code],'target':f'C{target}','cases':len(chosen),'eligible_dates':len(pool),
            'spread_mae':mean(c['spread_abs_error'] for c in chosen),'ffill_mae':mean(c['ffill_abs_error'] for c in chosen),
            'spread_wins':sum(c['better']=='Spread' for c in chosen),
            'ffill_wins':sum(c['better']=='Expiry-aware FF' for c in chosen),'ties':sum(c['better']=='Tie' for c in chosen),
            'cross_slot_cases':sum(c['source_changed_slot'] for c in chosen)})
    return cases,groups


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config',type=Path,default=Path('historical_db.local.json'))
    parser.add_argument('--output',type=Path,default=Path('outputs/untouched_expiry_comparison'))
    parser.add_argument('--reference-dir',type=Path,default=Path('outputs/untouched_expiry_comparison'))
    args=parser.parse_args()
    import mysql.connector
    import hashlib
    mappings={};references={}
    for code,prefix in PREFIXES.items():
        file=args.reference_dir/f'expiries_{prefix[:-1]}.json'
        raw=file.read_bytes()
        mappings[code]=ProviderExpiryMap(json.loads(raw),prefix)
        references[code]={'path':str(file.resolve()),'sha256':hashlib.sha256(raw).hexdigest(),
                          'source':'LSEG daily history EXPIR_DATE and TRDPRC_1, 2020-01-01 through 2026-10-07'}
    conn=mysql.connector.connect(**json.loads(args.config.read_text(encoding='utf-8-sig')),connection_timeout=10)
    cursor=conn.cursor();prices=defaultdict(lambda:defaultdict(dict));counts=defaultdict(int)
    try:
        conn.start_transaction(consistent_snapshot=True,readonly=True)
        cursor.execute('SELECT ctr_code,trade_date,generic_ric,generic_number,close_value FROM daily_closes '
                       'WHERE ctr_code IN (%s,%s,%s) AND generic_number BETWEEN 1 AND 6',tuple(PRODUCTS))
        for code,day,ric,slot,value in cursor:
            if value is None or day.weekday()>=5:continue
            mapped=mappings[code]
            if mapped.lookup(day,ric) is None:
                counts[code+':missing_provider_expiry_excluded']+=1;continue
            provider_price=mapped.provider_prices.get((day,ric))
            if provider_price is None or abs(float(value)-provider_price)>0.0000001:
                counts[code+':unmatched_provider_price_excluded']+=1;continue
            counts[code+':provider_verified_actual_prices']+=1
            if slot in prices[code][day]:raise ValueError('Duplicate product/date/slot')
            prices[code][day][slot]=float(value)
    finally:
        cursor.close();conn.rollback();conn.close()
    cases,groups=evaluate(prices,mappings)
    if len(groups)!=sum(map(len,TARGETS.values())):raise ValueError('Insufficient provider-verified data for all requested products/slots')
    for c in cases:
        assert c['product_code'] not in {'FUT-01-41','FUT-9C-CM'}
        assert c['history_last_date']<c['date'] and c['previous_target_date']<c['date']
        assert c['actual_contract']==c['ffill_source_contract']
    summary={'case_count':len(cases),'products':len(PRODUCTS),'targets_per_product':2,
        'spread_wins':sum(c['better']=='Spread' for c in cases),
        'ffill_wins':sum(c['better']=='Expiry-aware FF' for c in cases),'ties':sum(c['better']=='Tie' for c in cases),
        'cross_slot_cases':sum(c['source_changed_slot'] for c in cases)}
    output={'generated_at_utc':datetime.now(timezone.utc).isoformat(),'summary':summary,'groups':groups,'cases':cases,
        'source_validation':dict(counts),'references':references,
        'method':'Expiry-aware FF uses the nearest earlier actual price with the identical provider-reported expiry, even in another generic slot. Spread histories also match both actual expiries. Latest 20 earlier paired observations per side, minimum 10, at most 60 days old.',
        'selection':'Up to half of each product/slot sample uses a different source slot. Other cases spread chronologically. No error-based selection.',
        'scope':'ONLY untouched copper, WTI crude and corn MySQL prices. All prices also match LSEG history, with exact-date historical EXPIR_DATE metadata. Unknown metadata and unmatched prices excluded; no inferred expiry mappings. FF and SOFR excluded entirely. No backfill, future observations, or MySQL writes.'}
    args.output.mkdir(parents=True,exist_ok=True)
    (args.output/'input.json').write_text(json.dumps(output,indent=2),encoding='utf-8')
    with (args.output/'cases.csv').open('w',encoding='utf-8-sig',newline='') as stream:
        writer=csv.DictWriter(stream,fieldnames=list(cases[0]));writer.writeheader();writer.writerows(cases)
    print(json.dumps({'summary':summary,'groups':groups,'source_validation':dict(counts)},indent=2))


if __name__=='__main__':main()
