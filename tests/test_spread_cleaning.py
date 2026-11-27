from datetime import date,timedelta
from decimal import Decimal
import unittest
from unittest.mock import patch

from clean_spread_prices import build_plan


class Reference:
    def __init__(self,rows):
        self.provider_prices={(r[0],r[3]):float(r[5]) for r in rows if r[5] is not None}
    def lookup(self,day,ric):
        return (f'EXPIRY-{ric}',date(2027,1,29))


class SpreadCleaningTests(unittest.TestCase):
    def test_verified_excel_actual_can_supply_neighbour_without_provider_price(self):
        rows,target,_=self.setup_data();ref=Reference(rows)
        ref.provider_prices={k:v for k,v in ref.provider_prices.items() if k[1]!='Tc1'}
        without,_=self.plan(rows,ref)
        self.assertFalse(without)
        actuals={(r[0],r[3]):r[5] for r in rows if r[4]==1}
        fills,_=build_plan(rows,ref,minimum=2,window=3,validation_minimum=2,confirmed_actuals=actuals)
        self.assertEqual(len(fills),1)
        self.assertEqual(fills[0]['row'][5],Decimal('95.00000000'))
        # A provenance flag never permits reuse of a synthetic observation.
        fills,_=build_plan(rows,ref,{(target,'Tc1')},minimum=2,window=3,validation_minimum=2,confirmed_actuals=actuals)
        self.assertFalse(fills)
    def test_cap_blocks_fills_above_limit_without_changing_existing_rows(self):
        rows,target,_=self.setup_data()
        rows=[r for r in rows if not (r[0]==target and r[4]==3)]
        before=list(rows)
        ref=Reference(rows)
        ref.provider_prices[target,'Tc2']=95.
        ref.provider_prices[target,'Tc3']=95.5
        with patch.dict('product_contract_caps.CONTRACT_CAPS',{'TEST':2}):
            fills,summary=self.plan(rows,ref)
        self.assertEqual([f['row'][4] for f in fills],[2])
        self.assertEqual(summary['max_slot'],2)
        self.assertEqual(rows,before)
    def setup_data(self):
        days=[];day=date(2026,1,5)
        while len(days)<12:
            if day.weekday()<5:days.append(day)
            day+=timedelta(days=1)
        rows=[(d,'TEST','Test product',f'Tc{i}',i,Decimal(str(p)))
              for d in days for i,p in [(1,94.5),(2,95.),(3,95.5)]]
        target=days[8]
        rows=[r for r in rows if not (r[0]==target and r[4]==2)]
        return rows,target,days
    def plan(self,rows,reference=None,synthetic=None):
        return build_plan(rows,reference or Reference(rows),synthetic,
                          minimum=2,window=3,validation_minimum=2)
    def test_same_day_neighbours_and_past_spreads_fill_missing_close(self):
        rows,target,_=self.setup_data();fills,summary=self.plan(rows)
        f=next(f for f in fills if f['row'][0]==target and f['row'][4]==2)
        self.assertEqual(f['method'],'spread_estimate')
        self.assertEqual(f['row'][5],Decimal('95.00000000'))
        self.assertTrue(all(h['day']<target.isoformat() for h in f['provenance']['left_history']))
        self.assertEqual(summary['spread_estimates'],1)
    def test_future_actual_price_cannot_change_earlier_estimate(self):
        rows,target,days=self.setup_data();before,_=self.plan(rows)
        changed=[r[:5]+(Decimal('999'),) if r[0]==days[-1] and r[4]==2 else r for r in rows]
        after,_=self.plan(changed)
        self.assertEqual(next(f for f in before if f['row'][0]==target),
                         next(f for f in after if f['row'][0]==target))
    def test_existing_nonnull_prices_never_appear_in_plan(self):
        rows,_,_=self.setup_data();fills,_=self.plan(rows)
        existing={(r[0],r[3]) for r in rows if r[5] is not None}
        self.assertTrue(all((f['row'][0],f['row'][3]) not in existing for f in fills))
    def test_estimated_neighbour_is_never_used(self):
        rows,target,_=self.setup_data();fills,summary=self.plan(rows,synthetic={(target,'Tc1')})
        self.assertFalse(any(f['row'][0]==target and f['row'][4]==2 for f in fills))
        self.assertGreater(summary['same_day_neighbour_unavailable'],0)
    def test_missing_expiry_leaves_gap_unfilled(self):
        rows,target,_=self.setup_data();ref=Reference(rows);original=ref.lookup
        ref.lookup=lambda d,r:None if d==target and r=='Tc2' else original(d,r)
        fills,summary=self.plan(rows,ref)
        self.assertFalse(fills)
        self.assertEqual(summary['missing_expiry_metadata'],1)
    def test_actual_provider_price_is_preferred(self):
        rows,target,_=self.setup_data();ref=Reference(rows);ref.provider_prices[target,'Tc2']=95.25
        fills,summary=self.plan(rows,ref)
        self.assertEqual(fills[0]['method'],'provider_actual')
        self.assertEqual(fills[0]['row'][5],Decimal('95.25000000'))
        self.assertEqual(summary['provider_actual_recoveries'],1)
    def test_disagreement_between_neighbours_prevents_fill(self):
        rows,target,_=self.setup_data()
        rows=[r[:5]+(Decimal('90'),) if r[0]==target and r[4]==1 else r for r in rows]
        fills,summary=self.plan(rows)
        self.assertFalse(fills)
        self.assertEqual(summary['neighbour_estimates_disagree'],1)
    def test_ff_and_sofr_are_protected(self):
        rows,_,_=self.setup_data()
        for code in ('FUT-01-41','FUT-9C-CM'):
            changed=[(r[0],code,*r[2:]) for r in rows]
            with self.assertRaises(ValueError):self.plan(changed)
    def test_price_only_provider_response_cannot_supply_expiry_identity(self):
        from evaluate_spread_fill import ProviderExpiryMap
        rows,_,_=self.setup_data()
        mapping=ProviderExpiryMap({'columns':['Tc1','Tc2','Tc3'],
            'index':['2026-01-05T00:00:00'],'data':[[94.5,95.,95.5]]},'Tc')
        fills,summary=self.plan(rows,mapping)
        self.assertFalse(fills)
        self.assertEqual(summary['status'],'expiry_reference_unavailable')


if __name__=='__main__':unittest.main()
