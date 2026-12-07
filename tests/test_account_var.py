from datetime import date, timedelta
import math
import unittest
import numpy as np

from account_var import IncompleteAccount, calculate_account, prepare_account, reference_month


class AccountCalculationTests(unittest.TestCase):
    def fixture(self):
        code, expiry = 'FUT-05-JI', date(2027,3,16)
        p = {'account_id':'1','account_name':'TEST','product_type':'F',
             'product_name':'SONIA THREE MONTH','product_series':'DEC26','exchange_mic':'IFLL',
             'currency':'GBP','point_value':2500,'quantity':2,'positions_asof':None}
        return p, {'GBP':{'units_per_usd':.8,'rate_date':date(2026,12,7)}}, \
            {code:{'DEC26':[('SON3c2',expiry)]}}, {(code,expiry):(date(2026,11,23),95.,'SON3c2')}, code, expiry

    def test_fx_division_and_full_point_multiplier_are_applied_once(self):
        p,fx,refs,latest,code,_=self.fixture()
        factor=prepare_account([p],fx,refs,latest,{code})[0]
        self.assertEqual(factor['log_sensitivity'],95.*2500/.8)
        self.assertEqual(factor['quantity'],2)

    def test_options_or_unmapped_products_skip_whole_account(self):
        p,fx,refs,latest,code,_=self.fixture()
        for change in ({'product_type':'O'},{'product_name':'unmapped'}):
            with self.assertRaises(IncompleteAccount):
                prepare_account([p,dict(p,**change)],fx,refs,latest,{code})

    def test_missing_current_reference_or_reference_price_is_not_zero(self):
        p,fx,refs,latest,code,_=self.fixture()
        for ref,prices in [({},latest),(refs,{})]:
            with self.assertRaises(IncompleteAccount):prepare_account([p],fx,ref,prices,{code})

    def test_alias_positions_net_before_risk_calculation(self):
        p,fx,refs,latest,code,_=self.fixture()
        f=prepare_account([p,dict(p,product_name='STS_SONIA THREE MONTH',quantity=-1)],fx,refs,latest,{code})
        self.assertEqual(f[0]['quantity'],1)

    def test_history_gap_or_short_sample_is_not_padded(self):
        p,fx,refs,latest,code,expiry=self.fixture()
        history={'prices':{code:{(date(2026,1,5),'SON3c2'):95.}},'dates':{code:{date(2026,1,5),date(2026,1,6)}},
                 'expiry_maps':{code:{(date(2026,1,5),'SON3c2'):expiry}},'expiry_inverse':{code:{date(2026,1,5):{expiry:'SON3c2'}}}}
        with self.assertRaises(IncompleteAccount):
            calculate_account([p],fx,refs,latest,history,{code:'base'},'run','2026-12-07T12:00:00+00:00')

    def test_full_calculation_matches_independent_dollar_pnl_stddev(self):
        p,fx,refs,latest,code,expiry=self.fixture()
        days=[];day=date(2026,1,5)
        while len(days)<61:
            if day.weekday()<5:days.append(day)
            day+=timedelta(days=1)
        values=[95.+.02*math.sin(i) for i in range(len(days))]
        h={'prices':{code:{(d,'SON3c2'):v for d,v in zip(days,values)}},'dates':{code:set(days)},
           'expiry_maps':{code:{(d,'SON3c2'):expiry for d in days}},
           'expiry_inverse':{code:{d:{expiry:'SON3c2'} for d in days}}}
        r=calculate_account([p],fx,refs,latest,h,{code:'base'},'run','2026-12-07T12:00:00+00:00')
        expected=np.std(np.log(np.array(values[1:])/values[:-1])*2*95.*2500/.8,ddof=1)
        self.assertAlmostEqual(r['var95_usd'],-1.645*expected)
        self.assertEqual(r['observations'],60)

    def test_provider_label_year_is_resolved_across_year_boundary(self):
        self.assertEqual(reference_month({'CONTR_MNTH':'DEC6','EXPIR_DATE':'2027-01-01'}),date(2026,12,1))
        self.assertEqual(reference_month({'CONTR_MNTH':'FEB7','EXPIR_DATE':'2026-12-31'}),date(2027,2,1))


if __name__=='__main__':unittest.main()
