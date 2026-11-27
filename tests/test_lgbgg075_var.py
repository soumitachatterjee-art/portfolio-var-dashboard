import unittest
import numpy as np
from lgbgg075_var import metrics


class AccountRiskTests(unittest.TestCase):
    def test_cross_product_hedge_uses_joint_pnl(self):
        move = np.array([-2., -1., 0., 1., 2.])
        matrix = np.column_stack([move, move, move])
        r = metrics(matrix, np.array([1., -2., 1.]), ['ESTR', 'EURIBOR', 'SONIA'])
        self.assertAlmostEqual(r['combined_volatility'], 0)
        self.assertGreater(-sum(s['var95'] for s in r['standalone'].values()), 0)

    def test_dollar_conversion_is_linear(self):
        matrix = np.array([[1., 3., -1.], [-2., 1., 4.], [4., -3., 2.], [0., 2., -2.]])
        q = np.array([3., -2., 1.])
        groups = ['ESTR', 'EURIBOR', 'SONIA']
        r = metrics(matrix, q, groups)
        self.assertAlmostEqual(r['combined_var95'], -1.645*np.std(matrix@q, ddof=1))
        doubled = metrics(matrix*2, q, groups)
        self.assertAlmostEqual(doubled['combined_var95'], 2*r['combined_var95'])
        self.assertAlmostEqual(r['combined_var99']/r['combined_var95'], 2.326/1.645)

    def test_closed_product_is_zero_with_undefined_correlation(self):
        r=metrics(np.array([[-1.],[0.],[1.]]),np.array([2.]),['ESTR'])
        self.assertEqual(r['standalone']['SONIA']['var95'],0)
        self.assertIsNone(r['product_correlation'][0][2])


if __name__ == '__main__':
    unittest.main()
