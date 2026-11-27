from datetime import date
import unittest

import numpy as np

from cross_product_var import calibration, portfolio_metrics, attach_reference_prices, current_reference_mapping
from cross_product_sheets import tables


class NoSofrMapping:
    def lookup(self, day, ric):
        return None


class CrossProductVarTests(unittest.TestCase):
    def test_sofr_uses_25_dollars_per_basis_point(self):
        factors = [{"product": "SOFR3", "price_bpv": 25.0}]
        metrics = portfolio_metrics(np.array([1000.0]), np.array([[25.0 ** 2]]), factors)
        self.assertAlmostEqual(metrics["sofr_volatility"], 25000.0)
        self.assertAlmostEqual(metrics["sofr_price_bpv"], 25000.0)
        self.assertAlmostEqual(metrics["combined_var95"], -1.645 * 25000)

    def test_joint_covariance_includes_hedging_between_products(self):
        factors = [{"product": "FF", "price_bpv": 41.67}, {"product": "SOFR3", "price_bpv": 25.0}]
        metrics = portfolio_metrics(np.array([100.0, -100.0]), np.array([[1.0, 0.5], [0.5, 1.0]]), factors)
        self.assertAlmostEqual(metrics["ff_volatility"], 100.0)
        self.assertAlmostEqual(metrics["sofr_volatility"], 100.0)
        self.assertAlmostEqual(metrics["combined_volatility"], 100.0)
        self.assertAlmostEqual(metrics["product_pnl_correlation"], -0.5)
        self.assertGreater(metrics["diversification95"], 0)

    def test_zero_exposure_has_zero_var_and_no_invented_correlation(self):
        factors = [{"product": "FF", "price_bpv": 41.67}, {"product": "SOFR3", "price_bpv": 25.0}]
        metrics = portfolio_metrics(np.zeros(2), np.eye(2), factors)
        self.assertEqual(metrics["combined_var95"], 0)
        self.assertIsNone(metrics["product_pnl_correlation"])

    def test_fed_funds_roll_uses_previous_price_of_same_physical_contract(self):
        a, b, c = date(2026, 1, 29), date(2026, 1, 30), date(2026, 2, 2)
        days = {a, b, c}
        history = {"dates": {"FF": days, "SOFR3": days}, "prices": {
            "FF": {(a, "FFc1"): 95.0, (b, "FFc1"): 95.01, (b, "FFc2"): 94.50, (c, "FFc1"): 94.52},
            "SOFR3": {}}, "sofr_mapping": NoSofrMapping()}
        factors = [{"product": "FF", "generic_ric": "FFc1", "price_bpv": 41.67}]
        covariance, matrix, observations, quality = calibration(history, factors, 252, 2)
        np.testing.assert_allclose(matrix[:, 0], [41.67, 83.34], atol=1e-8)
        self.assertEqual(observations[-1]["previous_date"], "2026-01-30")
        self.assertEqual(quality["observations"], 2)

    def test_log_returns_compare_same_contract_across_month_roll(self):
        a, b, c = date(2026, 1, 29), date(2026, 1, 30), date(2026, 2, 2)
        days = {a,b,c}
        history = {"dates": {"FF":days,"SOFR3":days}, "prices": {"FF": {
            (a,"FFc1"):95., (b,"FFc1"):95.01, (b,"FFc2"):94.50, (c,"FFc1"):94.52}, "SOFR3":{}},
            "sofr_mapping":NoSofrMapping()}
        factors = [{"product":"FF","generic_ric":"FFc1","price_bpv":41.67,"log_sensitivity":94.52*4167}]
        cov, matrix, observations, _ = calibration(history,factors,252,2,return_method="log_return")
        expected = np.log([95.01/95.,94.52/94.50])
        np.testing.assert_allclose([o['log_returns'][0] for o in observations],expected)
        np.testing.assert_allclose(matrix[:,0],expected*94.52*4167)
        self.assertAlmostEqual(cov[0,0],np.var(expected*94.52*4167,ddof=1))

    def test_log_return_excludes_zero_and_negative_closes(self):
        days = [date(2026,1,i) for i in (5,6,7,8,9)]
        history = {"dates":{"FF":set(days),"SOFR3":set(days)},"prices": {
            "FF":{(d,"FFc1"):p for d,p in zip(days,[0.,-1.,95.,95.1,95.2])},"SOFR3":{}},
            "sofr_mapping":NoSofrMapping()}
        f=[{"product":"FF","generic_ric":"FFc1","price_bpv":41.67,"log_sensitivity":95.2*4167}]
        _,_,obs,q=calibration(history,f,252,2,return_method="log_return")
        self.assertEqual(len(obs),2)
        self.assertEqual(q['rejected_pairs']['nonpositive paired close (log undefined)'],2)

    def test_reference_close_tracks_held_expiry_in_historical_slot(self):
        history={"prices":{"FF":{(date(2026,10,27),'FFc1'):97.,(date(2026,10,27),'FFc2'):96.5,
                                  (date(2026,10,26),'FFc2'):96.4},"SOFR3":{}},"sofr_mapping":NoSofrMapping()}
        factors=[{"product":"FF","series":"NOV26","generic_ric":"FFc1","price_bpv":41.67}]
        attach_reference_prices(history,factors)
        self.assertEqual(factors[0]['reference_price'],96.5)
        self.assertEqual(factors[0]['reference_ric'],'FFc2')
        self.assertEqual(factors[0]['reference_date'],'2026-10-27')
        self.assertAlmostEqual(factors[0]['log_sensitivity'],96.5*4167)

    def test_insufficient_shared_history_is_rejected(self):
        days = {date(2026, 1, 29), date(2026, 1, 30)}
        history = {"dates": {"FF": days, "SOFR3": days}, "prices": {"FF": {}, "SOFR3": {}},
                   "sofr_mapping": NoSofrMapping()}
        with self.assertRaises(ValueError):
            calibration(history, [{"product": "FF", "generic_ric": "FFc1", "price_bpv": 41.67}], 252, 60)


class CurrentReferenceTests(unittest.TestCase):
    def reference_rows(self):
        from contract_reference import add_months, contract_dates
        today = date(2026, 11, 16)
        rows = []
        for slot in range(1,36):
            y,m = add_months(2026,11,slot-1)
            rows.append({'Instrument':f'FFc{slot}', 'CONTR_MNTH':date(y,m,1).strftime('%b').upper()+str(y)[-1],
                         'EXPIR_DATE':date(y,m,28).isoformat()})
        # Independent fixture: current quarterly months plus seven serials,
        # including the added MAY27 reference that this test exercises.
        quarters={add_months(2026,9,3*i) for i in range(39)}
        serials={(2026,8),(2026,10),(2026,11),(2027,1),(2027,2),(2027,4),(2027,5)}
        contracts=sorted(quarters | serials)[:45]
        for slot,(y,m) in enumerate(contracts,1):
            rows.append({'Instrument':f'SRAc{slot}', 'CONTR_MNTH':date(y,m,1).strftime('%b').upper()+str(y)[-1],
                         'EXPIR_DATE':contract_dates(y,m)[1].isoformat()})
        return rows

    def test_provider_serial_addition_does_not_block_mapping(self):
        mapping = current_reference_mapping(self.reference_rows(), date(2026,11,16))
        self.assertEqual(mapping['SOFR3']['MAY27'],'SRAc10')
        self.assertEqual(mapping['SOFR3']['JUN27'],'SRAc11')
        self.assertEqual(mapping['FF']['NOV26'],'FFc1')

    def test_provider_month_and_expiry_must_agree(self):
        rows = self.reference_rows()
        rows[44]['CONTR_MNTH']='JUN7'
        with self.assertRaisesRegex(ValueError,'month-label|month label'):
            current_reference_mapping(rows,date(2026,11,16))

    def test_duplicate_provider_instruments_are_rejected(self):
        rows = self.reference_rows()
        rows[-1] = rows[-2]
        with self.assertRaisesRegex(ValueError,'duplicate'):
            current_reference_mapping(rows,date(2026,11,16))


if __name__ == "__main__":
    unittest.main()
