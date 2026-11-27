"""Reconstruct dated SOFR generic identities from historical listing/roll rules.

No prices or MySQL rows are changed. Listing-change windows and dates between
last trade and settlement are deliberately unmapped. Provider reference/history
snapshots validate current mappings and selected historical roll boundaries.
"""

import argparse
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from functools import lru_cache
import json
from pathlib import Path

import mysql.connector
from pandas.tseries.holiday import GoodFriday, USFederalHolidayCalendar

from clean_sofr3_by_expiry import ContractMap
from import_sofr3_missing import save_json
from reconcile_sofr3 import PRODUCT


SOURCES = [
    "https://www.cmegroup.com/notices/ser/2019/08/SER-8440.pdf",
    "https://www.cmegroup.com/content/dam/cmegroup/notices/ser/2022/07/SER-9008.pdf",
    "https://www.cmegroup.com/notices/ser/2023/02/SER-9146.pdf",
    "https://www.cmegroup.com/notices/ser/2023/03/SER-9164.pdf",
    "https://www.cmegroup.com/education/articles-and-reports/understanding-sofr-futures",
]
SERIAL_INTRO = date(2022, 7, 25)
SERIAL_EXPANSION = date(2023, 3, 20)
CHANGE_WINDOWS = [(day - timedelta(days=7), day + timedelta(days=7))
                  for day in [SERIAL_INTRO, SERIAL_EXPANSION]]
MONTH_CODES = "FGHJKMNQUVXZ"


class ReferenceCalendar(USFederalHolidayCalendar):
    rules = USFederalHolidayCalendar.rules + [GoodFriday]


@lru_cache(maxsize=None)
def holidays(year):
    return {item.date() for item in ReferenceCalendar().holidays(
        start=f"{year}-01-01", end=f"{year}-12-31")}


def business_day(day):
    return day.weekday() < 5 and day not in holidays(day.year)


def add_months(year, month, count):
    absolute = year * 12 + month - 1 + count
    return absolute // 12, absolute % 12 + 1


@lru_cache(maxsize=None)
def contract_dates(year, month):
    """Contract name denotes the reference-quarter START; expiry is 3 months later."""
    y, m = add_months(year, month, 3)
    first = date(y, m, 1)
    third_wednesday = first + timedelta(days=(2 - first.weekday()) % 7 + 14)
    settlement = third_wednesday
    while not business_day(settlement):
        settlement += timedelta(days=1)
    last_trade = third_wednesday - timedelta(days=1)
    while not business_day(last_trade):
        last_trade -= timedelta(days=1)
    return last_trade, settlement


def chain(day):
    """Chronological provider slots; actual serial/quarterly counts are date-effective."""
    if day < date(2019, 9, 30):
        raise ValueError("Listing history before 2019-09-30 is not implemented")
    serial_count = 0 if day < SERIAL_INTRO else 4 if day < SERIAL_EXPANSION else 6
    if day < SERIAL_INTRO:
        quarterly_count = 39
    elif day < contract_dates(2023, 3)[1]:
        quarterly_count = 41
    elif day < contract_dates(2023, 6)[1]:
        quarterly_count = 40
    else:
        quarterly_count = 39
    quarterlies, serials = [], []
    y, m = add_months(day.year, day.month, -4)
    for _ in range(160):
        last_trade, settlement = contract_dates(y, m)
        if day < settlement:
            target = quarterlies if m in (3, 6, 9, 12) else serials
            limit = quarterly_count if target is quarterlies else serial_count
            if len(target) < limit:
                target.append((y, m, last_trade, settlement))
        if len(quarterlies) == quarterly_count and len(serials) == serial_count:
            break
        y, m = add_months(y, m, 1)
    else:
        raise ValueError("Unable to construct the complete listing")
    return sorted(quarterlies + serials)


def uncertain_window(day):
    return any(start <= day <= end for start, end in CHANGE_WINDOWS)


def validate_cached_provider(directory, as_of):
    """Price matches are spot checks of identities, not verification of every date."""
    path = directory / "provider_current_contracts.json"
    current = json.loads(path.read_text(encoding="utf-8"))
    expected = chain(as_of)
    current_checks = 0
    for item in current:
        slot = int(item["Instrument"][4:])
        y, m, _, settlement = expected[slot - 1]
        expiry = date.fromisoformat(str(item["EXPIR_DATE"])[:10])
        label = item["CONTR_MNTH"]
        if expiry != settlement or label[:3].upper() != date(y, m, 1).strftime("%b").upper() or label[3:] != str(y)[-1]:
            raise ValueError(f"Current provider identity mismatch at SRAc{slot}")
        current_checks += 1
    if current_checks < 44:
        raise ValueError("Provider snapshot must cover all 44 stored generics")
    matches, mismatches, skipped = [], [], 0
    checked_days = set()
    files = sorted(set(directory.glob("provider_dated_check_*.json")) |
                   set(directory.glob("provider_boundary_*.json")) |
                   set(directory.glob("provider_extended_*.json")) |
                   set(directory.glob("provider_roll_check_*.json")))
    for file in files:
        table = json.loads(file.read_text(encoding="utf-8"))
        for timestamp, values in zip(table["index"], table["data"]):
            day = date.fromisoformat(timestamp[:10])
            if uncertain_window(day):
                skipped += 1
                continue
            contracts = chain(day)
            prices = dict(zip(table["columns"], values))
            for ric, value in prices.items():
                if not ric.startswith("SRAc") or value is None:
                    continue
                slot = int(ric[4:])
                if slot > len(contracts):
                    continue
                y, m, last_trade, _ = contracts[slot - 1]
                if day > last_trade:
                    continue
                code = MONTH_CODES[m - 1]
                dated = [f"SRA{code}{y % 10}^{y // 10 % 10}",
                         f"SRA{code}{y % 100:02d}^{y // 10 % 10}",
                         f"SRA{code}{y % 100:02d}"]
                alternatives = [(symbol, prices[symbol]) for symbol in dated if prices.get(symbol) is not None]
                if not alternatives:
                    continue
                target = Decimal(str(value))
                evidence = {"date": day.isoformat(), "generic_ric": ric,
                            "contract_id": f"CME:SR3:{y}-{m:02d}",
                            "generic_price": str(value), "source_file": file.name}
                if any(abs(target - Decimal(str(price))) <= Decimal("0.0000001") for _, price in alternatives):
                    matches.append(evidence)
                    checked_days.add(day.isoformat())
                else:
                    mismatches.append({**evidence, "dated_prices": alternatives})
    validation = {"snapshot_as_of": as_of.isoformat(), "current_generic_checks": current_checks,
                  "historical_price_identity_matches": len(matches),
                  "historical_dates_checked": len(checked_days),
                  "historical_mismatches": mismatches,
                  "listing_transition_rows_excluded": skipped, "matches": matches}
    if mismatches or len(matches) < 15:
        save_json(directory / "mapping_validation.json", validation)
        raise ValueError(f"Provider validation failed: {len(mismatches)} mismatches, {len(matches)} matches")
    return validation


def generate(start, end):
    intervals, previous = [], {}
    unmapped = Counter()
    day = start
    while day <= end:
        if uncertain_window(day):
            unmapped["listing_change_window_days"] += 1
            previous = {}
            day += timedelta(days=1)
            continue
        contracts = chain(day)
        for slot in range(1, 45):
            if slot > len(contracts):
                unmapped["not_listed_slot_dates"] += 1
                previous.pop(slot, None)
                continue
            y, m, last_trade, settlement = contracts[slot - 1]
            if day > last_trade:
                unmapped["post_last_trade_pre_roll_slot_dates"] += 1
                previous.pop(slot, None)
                continue
            identity = f"CME:SR3:{y}-{m:02d}"
            old = previous.get(slot)
            if old is not None and old["contract_id"] == identity and old["end_date"] == (day - timedelta(days=1)).isoformat():
                old["end_date"] = day.isoformat()
            else:
                item = {"generic_ric": f"SRAc{slot}", "start_date": day.isoformat(),
                        "end_date": day.isoformat(), "contract_id": identity,
                        "expiry_date": last_trade.isoformat(), "provider_expiry_date": settlement.isoformat()}
                intervals.append(item)
                previous[slot] = item
        day += timedelta(days=1)
    result = {
        "product": PRODUCT, "method": "historical_rules_provider_spot_checked",
        "source": "CME listing history and expiry rules; current LSEG contract metadata and dated-price spot checks",
        "source_urls": SOURCES, "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "coverage_start": start.isoformat(), "coverage_end": end.isoformat(),
        "assumptions": [
            "Generics follow chronological reference-month order including listed serials.",
            "Provider roll is on the final settlement date, as checked against historical dated-price samples.",
            "Settlement uses the third Wednesday three months after the named month, advanced over reference-calendar holidays.",
            "expiry_date is last trading day; provider_expiry_date is the provider's final settlement date.",
            "Current and sampled historical checks do not prove every historical generic identity.",
            "A seven-calendar-day exclusion on either side of the 2022/2023 serial-listing changes avoids provider transition timing differences.",
        ],
        "unmapped_summary": dict(unmapped), "intervals": intervals,
    }
    ContractMap(result)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=Path(__file__).with_name("historical_db.local.json"))
    parser.add_argument("--output", type=Path, default=Path(__file__).with_name("historical_contract_map.local.json"))
    parser.add_argument("--evidence", type=Path, default=Path("reports/historical/sofr3"))
    parser.add_argument("--snapshot-date", type=date.fromisoformat,
                        help="Date of a legacy saved LSEG snapshot; normally read from refreshed metadata")
    args = parser.parse_args()
    snapshot_date = args.snapshot_date
    if snapshot_date is None:
        snapshot_date = date.fromisoformat(json.loads(
            (args.evidence / "provider_current_snapshot.json").read_text(encoding="utf-8"))["as_of"])
    validation = validate_cached_provider(args.evidence, snapshot_date)
    config = json.loads(args.config.read_text(encoding="utf-8-sig"))
    conn = mysql.connector.connect(**config, connection_timeout=10)
    c = conn.cursor()
    try:
        c.execute("SELECT MIN(trade_date),MAX(trade_date) FROM daily_closes WHERE ctr_code=%s", (PRODUCT,))
        first, last = c.fetchone()
    finally:
        c.close()
        conn.close()
    result = generate(first, max(last, snapshot_date))
    result["validation_summary"] = {key: value for key, value in validation.items() if key != "matches"}
    save_json(args.evidence / "mapping_validation.json", validation)
    if args.output.exists():
        previous = json.loads(args.output.read_text(encoding="utf-8-sig"))
        if previous.get("intervals") and previous.get("method") != result["method"]:
            raise ValueError("Output contains manually supplied mappings; choose a separate output path")
    save_json(args.output, result)
    current_slots = {date(y, m, 1).strftime("%b%y").upper(): slot
                     for slot, (y, m, _, _) in enumerate(chain(snapshot_date), 1)}
    save_json(args.evidence / f"current_expiry_slots_{snapshot_date.isoformat()}.json", current_slots)
    print(json.dumps({"intervals": len(result["intervals"]), "first_date": first.isoformat(),
                      "end_date": result["coverage_end"], **result["validation_summary"],
                      "unmapped_summary": result["unmapped_summary"]}, indent=2))


if __name__ == "__main__":
    main()
