import unittest
from datetime import date,timedelta
from decimal import Decimal

from refresh_refinitiv_history import plan,digest,normalize_frame


class RefreshTests(unittest.TestCase):
    def example(self):
        days=[];day=date(2026,1,5)
        while len(days)<12:
            if day.weekday()<5:days.append(day)
            day+=timedelta(days=1)
        columns=[[f'FFc{i}',field] for i in range(1,4) for field in ('EXPIR_DATE','TRDPRC_1')]
        values=[]
        for index,day in enumerate(days):
            values.append(['2027-01-29',94.5,'2027-02-26',None if index==8 else 95.,'2027-03-31',95.5])
        payload={'fetched_at_utc':'2026-11-24T00:00:00+00:00',
                 'frame':{'index':[d.isoformat() for d in days],'columns':columns,'data':values}}
        config={'start_date':'2026-01-01','end_date':'2026-01-31','adjustments':'unadjusted',
                'spread_minimum_pairs':2,'spread_window':3,'maximum_history_age_days':60,'minimum_validation_cases':2}
        product={'code':'FUT-01-41','name':'Fed Funds','prefix':'FFc','maximum':3}
        return product,payload,config,days

    def test_new_table_ff_plan_preserves_actuals_and_estimates_only_missing(self):
        product,payload,config,days=self.example()
        records,summary=plan(product,payload,'a'*64,'run',config)
        self.assertEqual(summary['actual_rows'],35)
        self.assertEqual(summary['estimated_rows'],1)
        estimates=[r for r in records if r[7]=='spread_estimate']
        self.assertEqual(estimates[0][1],days[8])
        self.assertEqual(estimates[0][6],Decimal('95.000000000000'))
        self.assertEqual(len({(r[1],r[4]) for r in records}),len(records))

    def test_prices_without_expiry_are_kept_but_not_estimated(self):
        product,payload,config,days=self.example()
        payload['frame']['columns']=[[f'FFc{i}','TRDPRC_1'] for i in range(1,4)]
        payload['frame']['data']=[[r[1],r[3],r[5]] for r in payload['frame']['data']]
        records,summary=plan(product,payload,'a'*64,'run',config)
        self.assertEqual(summary['actual_rows'],35)
        self.assertEqual(summary['estimated_rows'],0)
        self.assertEqual(summary['actuals_without_expiry'],35)

    def test_requested_maximum_includes_never_returned_slots(self):
        product,payload,config,days=self.example()
        product['maximum']=4
        records,summary=plan(product,payload,'a'*64,'run',config)
        self.assertEqual(summary['slots_with_no_actual_prices'],[4])
        self.assertEqual(summary['remaining_gaps_on_observed_dates'],12)

    def test_hash_is_order_independent_and_detects_price_changes(self):
        product,payload,config,days=self.example()
        records,_=plan(product,payload,'a'*64,'run',config)
        self.assertEqual(digest(records),digest(list(reversed(records))))
        changed=[(*records[0][:6],Decimal('96'),*records[0][7:]),*records[1:]]
        self.assertNotEqual(digest(records),digest(changed))

    def test_unknown_provider_field_is_rejected(self):
        import pandas as pd
        frame=pd.DataFrame({'UNKNOWN':[1]},index=['2026-01-05'])
        with self.assertRaises(ValueError):normalize_frame(frame,['FFc1'])

    def test_flat_instrument_columns_require_explicit_price_only_request(self):
        import pandas as pd
        frame=pd.DataFrame({'FFc1':[95.],'FFc2':[96.]},index=['2026-01-05'])
        with self.assertRaises(ValueError):normalize_frame(frame,['FFc1','FFc2'])
        data=normalize_frame(frame,['FFc1','FFc2'],price_only=True)
        self.assertEqual(data['columns'],[['FFc1','TRDPRC_1'],['FFc2','TRDPRC_1']])


if __name__=='__main__':unittest.main()
