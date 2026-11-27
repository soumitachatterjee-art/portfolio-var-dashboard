import unittest

from audit_historical_closes import daily_slot_rows


class DailyContractCoverageTests(unittest.TestCase):
    def test_user_cap_excludes_higher_slots_from_coverage_counts(self):
        product={'dates':{'2026-01-05'},'series':{
            1:{'observed':{'2026-01-05'},'valid':{'2026-01-05'}},
            40:{'observed':{'2026-01-05'},'valid':{'2026-01-05'}}}}
        row=list(daily_slot_rows(product,'FUT-04-HG'))[0]
        self.assertEqual(row['expected_contracts'],34)
        self.assertEqual(row['contracts_with_close'],1)
        self.assertEqual(row['missing_count'],33)
        self.assertNotIn('C35',row['missing_contracts'])
        self.assertIn(40,product['series'])
    def test_rare_highest_slot_and_never_observed_internal_slot_are_expected(self):
        product = {'dates': {'2026-01-05', '2026-01-06'}, 'series': {
            1: {'observed': {'2026-01-05', '2026-01-06'}, 'valid': {'2026-01-05', '2026-01-06'}},
            3: {'observed': {'2026-01-05'}, 'valid': {'2026-01-05'}}}}
        rows = list(daily_slot_rows(product))
        self.assertEqual(rows[0]['expected_contracts'], 3)
        self.assertEqual(rows[0]['missing_contracts'], 'C2')
        self.assertEqual(rows[1]['missing_contracts'], 'C2; C3')
        self.assertEqual(rows[1]['missing_count'], 2)

    def test_null_close_and_absent_row_are_distinguished(self):
        product = {'dates': {'2026-01-05', '2026-01-06'}, 'series': {
            1: {'observed': {'2026-01-05', '2026-01-06'}, 'valid': {'2026-01-06'}},
            2: {'observed': {'2026-01-06'}, 'valid': {'2026-01-06'}}}}
        rows = list(daily_slot_rows(product))
        self.assertEqual(rows[0]['missing_contracts'], 'C1; C2')
        self.assertEqual(rows[0]['null_close_contracts'], 'C1')
        self.assertEqual(rows[0]['absent_row_contracts'], 'C2')
        self.assertEqual(rows[1]['missing_count'], 0)
        self.assertEqual(rows[1]['contracts_with_close'], 2)


if __name__ == '__main__':
    unittest.main()
