import unittest
from datetime import date
import numpy as np
from cross_product_var import calibration,attach_reference_prices


class VerifiedHistoryRiskTests(unittest.TestCase):
    def history(self):
        a,b,c=date(2026,1,29),date(2026,1,30),date(2026,2,2)
        jan,feb=date(2026,1,30),date(2026,2,27)
        return {'dates':{'FF':{a,b,c}},'prices':{'FF':{
            (a,'FFc1'):95.,(b,'FFc1'):95.01,(b,'FFc2'):94.5,(c,'FFc1'):94.52}},
            'expiry_maps':{'FF':{(a,'FFc1'):jan,(b,'FFc1'):jan,(b,'FFc2'):feb,(c,'FFc1'):feb}},
            'expiry_inverse':{'FF':{a:{jan:'FFc1'},b:{jan:'FFc1',feb:'FFc2'},c:{feb:'FFc1'}}}}

    def test_stored_expiries_pair_same_contract_across_roll(self):
        history=self.history();sensitivity=94.52*4167
        factors=[{'product':'FF','generic_ric':'FFc1','price_bpv':41.67,'log_sensitivity':sensitivity}]
        cov,matrix,obs,_=calibration(history,factors,252,2,return_method='log_return')
        expected=np.log([95.01/95.,94.52/94.5])
        np.testing.assert_allclose(matrix[:,0],expected*sensitivity)
        self.assertAlmostEqual(cov[0,0],np.var(expected*sensitivity,ddof=1))

    def test_missing_expiry_is_not_guessed_from_month_number(self):
        history=self.history();history['expiry_inverse']['FF'][date(2026,1,30)].pop(date(2026,2,27))
        factors=[{'product':'FF','generic_ric':'FFc1','price_bpv':41.67,'log_sensitivity':94.52*4167}]
        with self.assertRaisesRegex(ValueError,'Only 1 aligned'):calibration(history,factors,252,2,return_method='log_return')

    def test_reference_close_uses_held_expiry_not_current_generic_in_past(self):
        history=self.history()
        factors=[{'product':'FF','series':'FEB26','generic_ric':'FFc2','current_expiry':'2026-02-27','price_bpv':41.67,'point_value':4167.}]
        attach_reference_prices(history,factors)
        self.assertEqual(factors[0]['reference_ric'],'FFc1')
        self.assertAlmostEqual(factors[0]['reference_price'],94.52)
        self.assertAlmostEqual(factors[0]['log_sensitivity'],94.52*4167)


if __name__=='__main__':unittest.main()
