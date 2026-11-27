from datetime import date,timedelta
import unittest
from evaluate_spread_fill import evaluate

class RollingMap:
 def lookup(self,day,ric):
  shift=day>=date(2026,1,13)
  identity=int(ric[2:])+int(shift)
  return (f'EXPIRY-{identity}',date(2027,identity,28))

class ExpiryAwareComparisonTests(unittest.TestCase):
 def prices(self):
  result={}
  for i in range(16):
   day=date(2026,1,5)+timedelta(days=i)
   shift=day>=date(2026,1,13)
   result[day]={slot:90+5*(slot+int(shift))+i*.1 for slot in range(1,5)}
  return {'TEST':result}
 def evaluate(self,prices):
  return evaluate(prices,{'TEST':RollingMap()},products={'TEST':'Test'},targets={'TEST':(2,)},prefixes={'TEST':'Tc'},samples=100,window=5,minimum=2)
 def test_forward_fill_follows_expiry_into_new_slot(self):
  cases,_=self.evaluate(self.prices())
  rolled=next(c for c in cases if c['date']=='2026-01-13')
  self.assertEqual(rolled['target'],'C2')
  self.assertEqual(rolled['ffill_source_slot'],'C3')
  self.assertEqual(rolled['actual_contract'],rolled['ffill_source_contract'])
  self.assertAlmostEqual(rolled['forward_fill'],105.7)
  self.assertNotAlmostEqual(rolled['forward_fill'],100.7)
 def test_masked_close_cannot_change_its_own_estimate(self):
  prices=self.prices();before,_=self.evaluate(prices)
  last=max(prices['TEST']);prices['TEST'][last][2]=999
  after,_=self.evaluate(prices)
  self.assertEqual(before[-1]['spread_estimate'],after[-1]['spread_estimate'])
  self.assertEqual(before[-1]['forward_fill'],after[-1]['forward_fill'])
  self.assertEqual(before[:-1],after[:-1])
 def test_spread_history_follows_the_same_dated_pair(self):
  cases,_=self.evaluate(self.prices())
  rolled=next(c for c in cases if c['date']=='2026-01-13')
  self.assertAlmostEqual(rolled['left_spread_median'],5.)
  self.assertAlmostEqual(rolled['right_spread_median'],-5.)
  self.assertAlmostEqual(rolled['spread_estimate'],rolled['actual'])
  self.assertLess(rolled['history_last_date'],rolled['date'])

if __name__=='__main__':unittest.main()
