import unittest
from datetime import date
from contract_reference import LAUNCH, calendar, estr_contract_dates as contract_dates, map_day


class EstrMappingTests(unittest.TestCase):
    def test_no_prelaunch_mapping(self):
        self.assertEqual(map_day(date(2023, 3, 26), calendar(LAUNCH), {}), [])

    def test_listing_dates(self):
        self.assertEqual(contract_dates(date(2027, 5, 1))[0], date(2026, 11, 18))
        self.assertEqual(contract_dates(date(2032, 9, 1))[0], date(2026, 9, 16))

    def test_missing_reference_keeps_slot(self):
        day = date(2026, 11, 26)
        rows = map_day(day, calendar(day), {'2026-11': {'ric': 'EON3X6'}})
        self.assertEqual(rows[2]['actual_ric'], 'EON3X6')
        self.assertEqual(rows[2]['generic_ric'], 'EON3c3')
        self.assertEqual(rows[1]['actual_ric'], '')
        self.assertEqual(len(rows), 31)

    def test_expiry_inclusive_and_roll_next_day(self):
        contracts = calendar(date(2026, 12, 16))
        before = map_day(date(2026, 12, 15), contracts, {})
        after = map_day(date(2026, 12, 16), contracts, {})
        self.assertEqual(before[0]['contract_month'], '2026-09')
        self.assertEqual(after[0]['contract_month'], '2026-10')
        self.assertEqual(after[-1]['contract_month'], '2032-12')

    def test_listing_day_inclusive(self):
        contracts = calendar(date(2026, 11, 18))
        self.assertNotIn('2027-05', [r['contract_month'] for r in map_day(date(2026, 11, 17), contracts, {})])
        self.assertIn('2027-05', [r['contract_month'] for r in map_day(date(2026, 11, 18), contracts, {})])


class SofrDateTests(unittest.TestCase):
    def test_holiday_separates_last_trade_and_settlement(self):
        from contract_reference import contract_dates as sofr_dates
        self.assertEqual(sofr_dates(2024,3),(date(2024,6,18),date(2024,6,20)))
        self.assertEqual(sofr_dates(2030,3),(date(2030,6,18),date(2030,6,20)))

    def test_normal_expiry_and_month_shift(self):
        from contract_reference import contract_dates as sofr_dates, add_months
        self.assertEqual(sofr_dates(2026,6),(date(2026,9,15),date(2026,9,16)))
        self.assertEqual(add_months(2026,11,3),(2027,2))


if __name__ == '__main__':
    unittest.main()
