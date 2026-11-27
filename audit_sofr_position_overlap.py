"""Audit actual-price overlap for held SOFR futures without modifying databases.

Without --mapping, coverage uses the project's held-expiry chronological mapping
and is explicitly provisional. --mapping accepts a verified JSON object such as
{"AUG26": 1, "SEP26": 2, ...}, keyed by product_series with generic numbers.
"""

import argparse
from collections import Counter, defaultdict
from datetime import datetime, timezone
from decimal import Decimal
import json
from pathlib import Path

import mysql.connector

from var_config import DB_HOST, DB_USER, DB_PASS, DB_NAME
from clean_sofr3_by_expiry import fill_record_paths


MONTHS = {month: i for i, month in enumerate(
    ["JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"], 1)}


def month_key(series):
    if len(series) != 5 or series[:3] not in MONTHS or not series[3:].isdigit():
        raise ValueError(f"Unrecognized expiry label: {series}")
    return 2000 + int(series[3:]), MONTHS[series[:3]]


def overlap(calendar, observed, required):
    prices = [day for day in calendar if required <= observed[day]]
    pairs = [(previous, today) for previous, today in zip(calendar, calendar[1:])
             if required <= observed[previous] and required <= observed[today]]
    return {
        "complete_price_dates": len(prices), "complete_daily_change_pairs": len(pairs),
        "first_change_date": pairs[0][1] if pairs else None,
        "last_change_date": pairs[-1][1] if pairs else None,
        "daily_changes_by_year": dict(sorted(Counter(day[:4] for _, day in pairs).items())),
        "price_dates": prices, "daily_change_date_pairs": pairs,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=Path(__file__).with_name("historical_db.local.json"))
    parser.add_argument("--mapping", type=Path, help="Verified expiry-to-generic-number mapping")
    parser.add_argument("--output", type=Path, default=Path("reports/historical/sofr3"))
    args = parser.parse_args()

    conn = mysql.connector.connect(host=DB_HOST, user=DB_USER, password=DB_PASS,
                                   database=DB_NAME, connection_timeout=10)
    c = conn.cursor(dictionary=True)
    try:
        conn.start_transaction(consistent_snapshot=True, readonly=True)
        c.execute("SELECT product_name, product_series, SUM(open_position) AS net_position, "
                  "SUM(ABS(open_position)) AS gross_position, COUNT(DISTINCT account_id) AS accounts, "
                  "MAX(source_updated_at) AS last_update "
                  "FROM positions_current WHERE product_name IN ('3 Month SOFR','STS_3 Month SOFR') "
                  "AND product_type='F' AND is_deleted=0 AND is_aggregator=0 AND open_position<>0 "
                  "GROUP BY product_name,product_series")
        positions = c.fetchall()
    finally:
        c.close()
        conn.rollback()
        conn.close()
    held = defaultdict(lambda: {"net_position": Decimal(0), "gross_position": Decimal(0), "aliases": set()})
    for row in positions:
        data = held[row["product_series"]]
        data["net_position"] += row["net_position"]
        data["gross_position"] += row["gross_position"]
        data["aliases"].add(row["product_name"])
    if not held:
        raise ValueError("No held SOFR futures found")
    ordered = sorted(held, key=month_key)
    mapping = (json.loads(args.mapping.read_text(encoding="utf-8-sig")) if args.mapping
               else {series: i for i, series in enumerate(ordered, 1)})
    if not set(ordered) <= set(mapping):
        raise ValueError("Mapping omits held expiries")
    if any(type(mapping[series]) is not int or not 1 <= mapping[series] <= 44 for series in ordered):
        raise ValueError("Invalid generic slot")
    if len({mapping[series] for series in ordered}) != len(ordered):
        raise ValueError("Different held expiries mapped to the same generic")

    config = json.loads(args.config.read_text(encoding="utf-8-sig"))
    conn = mysql.connector.connect(**config, connection_timeout=10)
    c = conn.cursor()
    try:
        conn.start_transaction(consistent_snapshot=True, readonly=True)
        c.execute("SELECT trade_date,generic_ric,generic_number,close_value "
                  "FROM daily_closes WHERE ctr_code=%s", ("FUT-9C-CM",))
        history = c.fetchall()
    finally:
        c.close()
        conn.rollback()
        conn.close()
    fills = {}
    provenance_files = []
    for path in fill_record_paths(args.output):
        record = json.loads(path.read_text(encoding="utf-8"))
        if record.get("status") != "verified":
            raise ValueError(f"Unverified forward-fill audit record: {path.name}")
        provenance_files.append(str(path.resolve()))
        if record.get("reverted_at_utc"):
            continue
        for item in record["filled_observations"]:
            fills[(item["trade_date"], item["generic_ric"])] = Decimal(item["close_value"])
    if not provenance_files:
        raise ValueError("Forward-fill provenance required to identify synthetic observations")
    calendar = sorted({row[0].isoformat() for row in history})
    actual = defaultdict(set)
    excluded = corrected_since_fill = 0
    for day, ric, number, price in history:
        key = day.isoformat(), ric
        if key in fills and price == fills[key]:
            excluded += 1
            continue
        if key in fills:
            corrected_since_fill += 1
        if price is not None:
            actual[key[0]].add(number)
    required = {mapping[series] for series in ordered}
    coverage = overlap(calendar, actual, required)
    details = []
    for series in ordered:
        slot = mapping[series]
        single = overlap(calendar, actual, {slot})
        details.append({
            "product_series": series, "generic_ric": f"SRAc{slot}",
            "net_position": str(held[series]["net_position"]),
            "gross_position": str(held[series]["gross_position"]),
            "included_aliases": sorted(held[series]["aliases"]),
            **{key: single[key] for key in ["complete_price_dates", "complete_daily_change_pairs", "first_change_date", "last_change_date"]},
        })
    summary = {
        "held_expiries": len(ordered), "earliest_held_expiry": ordered[0],
        "latest_held_expiry": ordered[-1], "synthetic_rows_excluded": excluded,
        "rows_changed_since_fill_record": corrected_since_fill,
        "historical_first_date": calendar[0], "historical_last_date": calendar[-1],
        "complete_price_dates": coverage["complete_price_dates"],
        "usable_daily_changes": coverage["complete_daily_change_pairs"],
        "first_usable_change": coverage["first_change_date"],
        "last_usable_change": coverage["last_change_date"],
        "mapping_verified": bool(args.mapping),
    }
    report = {
        "generated_at_utc": datetime.now(timezone.utc).isoformat(), "summary": summary,
        "mapping_basis": "Supplied mapping file" if args.mapping else
            "PROVISIONAL: chronological rank among held expiries only, matching existing project logic; provider rank unverified.",
        "scope": "Stellar 3 Month SOFR plus verified STS alias; nondeleted, nonaggregator futures with nonzero account positions. Options excluded.",
        "history_basis": "Actual MySQL observations, including imported Excel prices, excluding recorded synthetic fills; adjacent observed SOFR dates, not a validated exchange calendar. Roll transitions not yet removed.",
        "fill_audit_files": provenance_files, "held_contracts": details, "coverage": coverage,
    }
    args.output.mkdir(parents=True, exist_ok=True)
    (args.output / "held_position_overlap.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    lines = ["SOFR HELD-POSITION ACTUAL-DATA COVERAGE", report["mapping_basis"], report["scope"], report["history_basis"], ""]
    lines += [f"{key}: {value}" for key, value in summary.items()]
    lines += ["", "Held expiry | Generic slot | Net position | Actual price dates | Actual daily changes"]
    for row in details:
        lines.append(" | ".join(str(row[key]) for key in ["product_series", "generic_ric", "net_position", "complete_price_dates", "complete_daily_change_pairs"]))
    lines += ["", "Joint daily changes by year:", str(coverage["daily_changes_by_year"])]
    (args.output / "held_position_overlap.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(json.dumps(summary, indent=2))
    print(report["mapping_basis"])


if __name__ == "__main__":
    main()
