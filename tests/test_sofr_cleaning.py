"""Run with: python -m unittest discover -s tests -v (no database writes)."""

from datetime import date
from decimal import Decimal
import unittest

from clean_sofr3_by_expiry import ContractMap, build_plan
from generate_sofr_contract_map import chain, contract_dates, generate


def interval(ric, start, end, identity, expiry="2026-01-10"):
    return {"generic_ric": ric, "start_date": start, "end_date": end,
            "contract_id": identity, "expiry_date": expiry}


def row(day, slot, price):
    return (date(2026, 1, day), "FUT-9C-CM", "SOFR", f"SRAc{slot}", slot, Decimal(price))


class ListingCalendarTests(unittest.TestCase):
    def test_quarterly_only_history_before_serial_introduction(self):
        old = chain(date(2020, 1, 2))
        self.assertEqual(len(old), 39)
        self.assertTrue(all(item[1] in (3, 6, 9, 12) for item in old))
        expanded = chain(date(2022, 7, 25))
        self.assertEqual(len(expanded), 45)
        self.assertEqual([item[:2] for item in expanded[:5]],
                         [(2022, 5), (2022, 6), (2022, 7), (2022, 8), (2022, 9)])

    def test_2023_listing_changes_and_tail_reduction(self):
        self.assertEqual(len(chain(date(2023, 3, 20))), 47)
        self.assertEqual(len(chain(date(2023, 6, 20))), 47)
        self.assertEqual(len(chain(date(2023, 6, 21))), 46)
        self.assertEqual(len(chain(date(2023, 9, 20))), 45)

    def test_provider_observed_roll_switch(self):
        self.assertEqual(chain(date(2020, 3, 17))[0][:2], (2019, 12))
        self.assertEqual(chain(date(2020, 3, 18))[0][:2], (2020, 3))

    def test_juneteenth_separates_last_trade_and_final_settlement(self):
        self.assertEqual(contract_dates(2024, 3), (date(2024, 6, 18), date(2024, 6, 20)))
        self.assertEqual(contract_dates(2030, 3), (date(2030, 6, 18), date(2030, 6, 20)))

    def test_uncertain_listing_window_and_unlisted_slots_have_no_identity(self):
        mapping = ContractMap(generate(date(2023, 3, 10), date(2023, 3, 28)))
        self.assertIsNone(mapping.lookup(date(2023, 3, 17), "SRAc1"))
        self.assertIsNotNone(mapping.lookup(date(2023, 3, 28), "SRAc1"))
        old = ContractMap(generate(date(2020, 1, 2), date(2020, 1, 3)))
        self.assertIsNone(old.lookup(date(2020, 1, 2), "SRAc40"))


class ActualContractFillTests(unittest.TestCase):
    def setUp(self):
        self.parts = [
            interval("SRAc1", "2026-01-01", "2026-01-01", "A"),
            interval("SRAc1", "2026-01-02", "2026-01-03", "B"),
            interval("SRAc2", "2026-01-01", "2026-01-01", "B"),
            interval("SRAc2", "2026-01-02", "2026-01-03", "C"),
            interval("SRAc3", "2026-01-01", "2026-01-03", "D"),
        ]
        self.mapping = self.make_mapping(self.parts)
        self.rows = [row(1, 1, "95"), row(1, 2, "96"), row(2, 3, "0"), row(3, 1, "97")]

    def make_mapping(self, parts):
        return ContractMap({"product": "FUT-9C-CM", "source": "Synthetic test reference", "intervals": parts})

    def test_follows_physical_contract_across_generic_slot_change(self):
        plan, _ = build_plan(self.rows, self.mapping)
        filled = next(item for item in plan if item["row"][:1] == (date(2026, 1, 2),)
                      and item["row"][3] == "SRAc1")
        self.assertEqual(filled["row"][5], Decimal("96"))
        self.assertEqual(filled["source_row"][3], "SRAc2")
        self.assertEqual(filled["contract_id"], "B")

    def test_preserves_actual_prices_and_never_backfills(self):
        plan, _ = build_plan(self.rows, self.mapping)
        keys = {(item["row"][0], item["row"][3]) for item in plan}
        self.assertNotIn((date(2026, 1, 1), "SRAc3"), keys)
        self.assertNotIn((date(2026, 1, 2), "SRAc2"), keys)
        self.assertNotIn((date(2026, 1, 3), "SRAc1"), keys)
        self.assertEqual(next(item["row"][5] for item in plan if item["row"][3] == "SRAc3"), 0)

    def test_missing_identity_cannot_be_assumed_from_same_generic(self):
        partial = self.make_mapping(self.parts[:2])
        plan, _ = build_plan(self.rows, partial)
        self.assertEqual(plan, [])

    def test_synthetic_rows_do_not_replace_actual_source_date(self):
        mapping = self.make_mapping([
            interval("SRAc1", "2026-01-01", "2026-01-03", "A"),
            interval("SRAc2", "2026-01-01", "2026-01-03", "B"),
        ])
        rows = [row(1, 1, "95"), row(2, 1, "95"), row(3, 2, "96")]
        plan, _ = build_plan(rows, mapping, {(date(2026, 1, 2), "SRAc1")})
        source = next(item["source_row"] for item in plan if item["row"][3] == "SRAc1")
        self.assertEqual(source[0], date(2026, 1, 1))

    def test_ambiguous_mapping_and_mapping_past_expiry_are_rejected(self):
        with self.assertRaises(ValueError):
            self.make_mapping(self.parts + [self.parts[0]])
        with self.assertRaises(ValueError):
            self.make_mapping([interval("SRAc1", "2026-01-01", "2026-01-03", "A", "2026-01-02")])

    def test_backfill_uses_next_actual_price_of_same_contract(self):
        plan, _ = build_plan(self.rows, self.mapping, direction="backward")
        by_key = {(item["row"][0], item["row"][3]): item for item in plan}
        filled = by_key[(date(2026, 1, 2), "SRAc1")]
        self.assertEqual(filled["row"][5], Decimal("97"))
        self.assertEqual(filled["source_row"][0], date(2026, 1, 3))
        self.assertNotIn((date(2026, 1, 1), "SRAc2"), by_key)
        missing_old_slot_rows = [item for item in self.rows if item[3] != "SRAc2"] + [row(2, 2, "98")]
        cross_slot_plan, _ = build_plan(missing_old_slot_rows, self.mapping, direction="backward")
        moved = next(item for item in cross_slot_plan if item["row"][0] == date(2026, 1, 1)
                     and item["row"][3] == "SRAc2")
        self.assertEqual(moved["source_row"][3], "SRAc1")
        self.assertEqual(moved["contract_id"], "B")
        self.assertNotIn((date(2026, 1, 3), "SRAc3"), by_key)

    def test_backfill_does_not_use_synthetic_prices_or_cross_expiries(self):
        mapping = self.make_mapping([
            interval("SRAc1", "2026-01-01", "2026-01-03", "A"),
            interval("SRAc2", "2026-01-01", "2026-01-03", "B"),
        ])
        rows = [row(1, 2, "90"), row(2, 1, "95"), row(3, 1, "96")]
        plan, _ = build_plan(rows, mapping, {(date(2026, 1, 2), "SRAc1")}, direction="backward")
        filled = next(item for item in plan if item["row"][3] == "SRAc1")
        self.assertEqual(filled["source_row"][0], date(2026, 1, 3))
        self.assertFalse(any(item["row"][3] == "SRAc2" for item in plan))


if __name__ == "__main__":
    unittest.main()
