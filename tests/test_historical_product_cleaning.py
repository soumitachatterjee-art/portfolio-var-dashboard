from datetime import date
from decimal import Decimal
import unittest

from clean_historical_closes import FedFundsMap, IntervalMap, plan


def row(day, slot, price, product='TEST'):
    return (date.fromisoformat(day), product, product, f'Tc{slot}', slot,
            Decimal(price) if price is not None else None)


def mapping():
    return IntervalMap({'product':'TEST', 'source':'Synthetic test reference', 'intervals':[
        {'generic_ric':'Tc1','start_date':'2026-01-01','end_date':'2026-01-01','contract_id':'A','expiry_date':'2026-01-01'},
        {'generic_ric':'Tc1','start_date':'2026-01-02','end_date':'2026-01-03','contract_id':'B','expiry_date':'2026-01-04'},
        {'generic_ric':'Tc2','start_date':'2026-01-01','end_date':'2026-01-01','contract_id':'B','expiry_date':'2026-01-04'},
        {'generic_ric':'Tc2','start_date':'2026-01-02','end_date':'2026-01-03','contract_id':'C','expiry_date':'2026-01-04'},
    ]}, 'TEST')


class GenericProductCleaningTests(unittest.TestCase):
    def test_forward_fill_follows_dated_contract_across_roll(self):
        rows=[row('2026-01-01',1,'95'),row('2026-01-01',2,'96'),row('2026-01-02',2,'97')]
        fills,_=plan(rows,mapping())
        item=next(f for f in fills if f['row'][0]==date(2026,1,2) and f['row'][3]=='Tc1')
        self.assertEqual(item['row'][5],Decimal('96'))
        self.assertEqual(item['source_row'][3],'Tc2')
        self.assertEqual(item['contract_id'],'B')

    def test_backfill_uses_future_actual_without_crossing_identity(self):
        rows=[row('2026-01-01',1,'95'),row('2026-01-02',2,'97'),row('2026-01-03',1,'96')]
        fills,_=plan(rows,mapping(),direction='backward')
        item=next(f for f in fills if f['row'][0]==date(2026,1,1) and f['row'][3]=='Tc2')
        self.assertEqual(item['row'][5],Decimal('96'))
        self.assertEqual(item['source_row'][3],'Tc1')

    def test_synthetic_prices_are_not_source_observations(self):
        rows=[row('2026-01-01',2,'96'),row('2026-01-02',1,'96'),row('2026-01-03',2,'97')]
        fills,_=plan(rows,mapping(),{(date(2026,1,2),'Tc1')})
        item=next(f for f in fills if f['row'][0]==date(2026,1,3) and f['row'][3]=='Tc1')
        self.assertEqual(item['source_row'][0],date(2026,1,1))

    def test_unknown_identity_and_nonnull_prices_are_preserved(self):
        rows=[row('2026-01-01',1,'0'),row('2026-01-02',1,'-1'),row('2026-01-03',3,'99')]
        fills,counts=plan(rows,mapping())
        self.assertFalse(any(f['row'][3]=='Tc3' for f in fills))
        # Existing zero/negative prices are preserved; a later missing Tc1
        # observation may legitimately use the earlier price of contract B.
        existing={(r[0],r[3]) for r in rows if r[5] is not None}
        self.assertFalse(any((f['row'][0],f['row'][3]) in existing for f in fills))
        self.assertEqual([r[5] for r in rows[:2]],[Decimal('0'),Decimal('-1')])
        self.assertGreater(counts['gaps_without_verified_identity'],0)

    def test_duplicate_rows_are_rejected(self):
        r=row('2026-01-01',1,'95')
        with self.assertRaises(ValueError):
            plan([r,r],mapping())

    def test_fed_funds_month_roll_and_expiry_filter(self):
        from calendar import monthrange
        rows=[]
        for slot in range(1,36):
            month=2026*12+10+slot-1
            y,m=month//12,month%12+1
            rows.append({'Instrument':f'FFc{slot}', 'EXPIR_DATE':date(y,m,monthrange(y,m)[1]).isoformat(),
                         'CONTR_MNTH':date(y,m,1).strftime('%b').upper()+str(y)[-1]})
        mapped=FedFundsMap({'as_of':'2026-11-18','provider_rows':rows})
        self.assertEqual(mapped.lookup(date(2026,1,30),'FFc2'),mapped.lookup(date(2026,2,2),'FFc1'))
        self.assertIsNone(mapped.lookup(date(2026,1,31),'FFc1'))
        self.assertFalse(mapped.allow_leading_backfill)


if __name__ == '__main__':
    unittest.main()
