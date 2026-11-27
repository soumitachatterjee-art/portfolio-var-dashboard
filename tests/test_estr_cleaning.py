from datetime import date, timedelta
from decimal import Decimal
import unittest

from clean_estr_history import plan


class EstrCleaningTests(unittest.TestCase):
    def fixture(self):
        days = []
        day = date(2023, 5, 17)
        while len(days) < 50:
            if day.weekday() < 5:
                days.append(day)
            day += timedelta(days=1)
        raw = {f'physical{i}': {'prices': []} for i in range(1, 32)}
        mapping = []
        for n, day in enumerate(days):
            for slot in range(1, 32):
                actual = f'physical{slot}'
                mapping.append({'trade_date': str(day), 'actual_ric': actual,
                                'generic_ric': f'EON3c{slot}', 'generic_number': slot,
                                'expiry_date': str(date(2027, 1, 1) + timedelta(days=slot)),
                                'mapping_method': 'test_fixture'})
                if not (n == 45 and slot == 2):
                    price = Decimal('90') + Decimal(slot) / 10 + Decimal(n) / 100
                    raw[actual]['prices'].append([str(day), str(price)])
        return raw, mapping, days

    def test_reuses_spread_rules_and_preserves_settlements(self):
        raw, mapping, days = self.fixture()
        records, summary, gaps = plan(raw, mapping, 'test', 'a' * 64)
        self.assertEqual(summary['actual_rows'], 1549)
        estimates = [r for r in records if r[7] == 'spread_estimate']
        self.assertEqual(len(estimates), 1)
        self.assertEqual(estimates[0][1], days[45])
        self.assertEqual(estimates[0][6], Decimal('90.65'))
        self.assertTrue(all(r[9] == 'SETTLE' for r in records if r[7] == 'actual'))
        self.assertEqual(gaps, [])

    def test_early_period_rejected(self):
        raw, mapping, _ = self.fixture()
        mapping[0]['trade_date'] = '2023-05-16'
        with self.assertRaisesRegex(ValueError, 'excluded early period'):
            plan(raw, mapping, 'test', 'a' * 64)


if __name__ == '__main__':
    unittest.main()
