"""Read-only daily-close coverage audit. Does not write to MySQL or fill prices."""

import argparse
from collections import Counter
import csv
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re
from zipfile import ZipFile, ZIP_DEFLATED

import mysql.connector
from product_contract_caps import CONTRACT_CAPS, expected_max_slot


def summarize_series(calendar, observed, valid):
    """Use observed product dates, without assuming exchange trading calendars."""
    missing = [day for day in calendar if day not in valid]
    first = min(valid) if valid else None
    last = max(valid) if valid else None
    leading = sum(first is None or day < first for day in missing)
    longest = run = 0
    for day in calendar:
        run = run + 1 if day not in valid else 0
        longest = max(longest, run)
    return {
        "observed_dates": len(observed),
        "valid_close_dates": len(valid),
        "first_valid_date": first,
        "last_valid_date": last,
        "absent_row_dates": sum(day not in observed for day in calendar),
        "null_only_dates": sum(day in observed and day not in valid for day in calendar),
        "missing_value_dates": len(missing),
        "leading_unfillable_dates": leading,
        "forward_fill_candidate_dates": len(missing) - leading,
        "trailing_missing_dates": sum(last is not None and day > last for day in missing),
        "longest_missing_run_product_dates": longest,
        "missing_date_sample": missing[:10],
    }


def daily_slot_rows(product, product_code=None):
    """C1..observed maximum, limited by an explicit user-selected product cap."""
    maximum = expected_max_slot(product_code,max(product['series']))
    universe = set(range(1, maximum + 1))
    observed_by_day = {day: set() for day in product['dates']}
    valid_by_day = {day: set() for day in product['dates']}
    for slot, series in product['series'].items():
        if slot > maximum:
            continue
        for day in series['observed']:
            observed_by_day[day].add(slot)
        for day in series['valid']:
            valid_by_day[day].add(slot)
    for day in sorted(product['dates']):
        present, valid = observed_by_day[day], valid_by_day[day]
        missing = universe - valid
        yield {
            'trade_date': day, 'expected_contracts': maximum,
            'observed_contracts': len(present), 'contracts_with_close': len(valid),
            'missing_count': len(missing),
            'missing_contracts': slot_labels(missing),
            'absent_row_contracts': slot_labels(universe - present),
            'null_close_contracts': slot_labels(present - valid),
        }


def slot_labels(slots):
    return '; '.join(f'C{slot}' for slot in sorted(slots))


def export_daily_max_slots(products, global_dates, output):
    output.mkdir(parents=True, exist_ok=True)
    product_dir = output / 'per_product'
    product_dir.mkdir(exist_ok=True)
    fields = ['product_code', 'product_name', 'trade_date', 'expected_contracts',
              'observed_contracts', 'contracts_with_close', 'missing_count',
              'missing_contracts', 'absent_row_contracts', 'null_close_contracts']
    summaries, files = [], []
    total_dates = total_missing = incomplete_dates = 0
    combined = output / 'missing_contracts_by_date.csv'
    absent = output / 'whole_product_absent_dates.csv'
    with combined.open('w', newline='', encoding='utf-8-sig') as combined_file, \
            absent.open('w', newline='', encoding='utf-8-sig') as absent_file:
        writer = csv.DictWriter(combined_file, fieldnames=fields)
        writer.writeheader()
        absent_writer = csv.DictWriter(absent_file, fieldnames=['product_code', 'product_name', 'trade_date',
            'expected_contracts', 'contracts_absent', 'status'])
        absent_writer.writeheader()
        for code, product in sorted(products.items()):
            name = '; '.join(sorted(product['names']))
            maximum = expected_max_slot(code,max(product['series']))
            filename = re.sub(r'[^A-Za-z0-9_-]', '_', code)
            if filename != code:
                filename += '_' + hashlib.sha256(code.encode()).hexdigest()[:8]
            path = product_dir / (filename + '.csv')
            missing_total = missing_days = complete_days = 0
            with path.open('w', newline='', encoding='utf-8-sig') as product_file:
                product_writer = csv.DictWriter(product_file, fieldnames=fields)
                product_writer.writeheader()
                for detail in daily_slot_rows(product,code):
                    row = {'product_code': code, 'product_name': name, **detail}
                    writer.writerow(row)
                    product_writer.writerow(row)
                    total_dates += 1
                    total_missing += detail['missing_count']
                    incomplete_dates += detail['missing_count'] > 0
                    missing_total += detail['missing_count']
                    missing_days += detail['missing_count'] > 0
                    complete_days += detail['missing_count'] == 0
            first, last = min(product['dates']), max(product['dates'])
            absent_days = sorted(day for day in global_dates if first <= day <= last and day not in product['dates'])
            for day in absent_days:
                absent_writer.writerow({'product_code': code, 'product_name': name, 'trade_date': day,
                    'expected_contracts': maximum, 'contracts_absent': slot_labels(range(1, maximum+1)),
                    'status': 'No rows for product; another product has this date. Exchange calendar not applied.'})
            summaries.append({'product_code': code, 'product_name': name, 'max_contract_slot': f'C{maximum}',
                'expected_contracts_per_date': maximum, 'highest_slot_occurrence_dates': len(product['series'].get(maximum,{'observed':set()})['observed']),
                'first_date': first, 'last_date': last, 'product_dates': len(product['dates']),
                'complete_dates': complete_days, 'dates_with_missing_contracts': missing_days,
                'total_missing_contract_date_pairs': missing_total,
                'never_observed_contracts_within_max': slot_labels(set(range(1,maximum+1))-set(product['series'])),
                'whole_product_absent_dates_flagged': len(absent_days),
                'detail_file': 'per_product/' + path.name})
            files.append(path)
    summary_path = output / 'product_summary.csv'
    with summary_path.open('w', newline='', encoding='utf-8-sig') as summary_file:
        writer = csv.DictWriter(summary_file, fieldnames=list(summaries[0]))
        writer.writeheader()
        writer.writerows(summaries)
    notes = output / 'REPORT_NOTES.txt'
    notes.write_text(
        'MISSING CONTRACTS BY DATE\n'
        'Source: generic_contract_data.daily_closes, read-only consistent snapshot.\n'
        'Expected contracts: C1 through observed maximum, limited by user caps in product_contract_caps.py.\n'
        'Existing prices above a cap are preserved and excluded from missing-slot counts.\n'
        'The maximum is the highest slot number, not the largest count seen on a single date.\n'
        'Daily report: every date with any row for that product, including complete dates.\n'
        'Missing means absent row or no non-null close; these reasons are listed separately.\n'
        'Zero and negative closes count as present. Duplicate rows do not inflate distinct slot counts.\n'
        'C labels refer to rolling generic slots; identify the product by product_code.\n'
        'Current stored prices are used, including previously filled SOFR observations.\n'
        'This max-slot coverage rule is applied across all dates as requested; no expiry/listing adjustments are applied.\n'
        'Entirely absent product dates seen in other products are flagged in a separate file, only within its first/last dates.\n'
        'Those flags may include holidays or nontrading days; no exchange calendars or dates absent from every product are invented.\n'
        'No prices are inserted, updated, deleted, forward-filled, or backfilled.\n', encoding='utf-8')
    archive = output / 'missing_contracts_report.zip'
    with ZipFile(archive, 'w', compression=ZIP_DEFLATED) as bundle:
        for path in [summary_path, combined, absent, notes, *files]:
            bundle.write(path, path.relative_to(output))
    return {'products': len(summaries), 'product_date_rows': total_dates,
            'dates_with_missing_contracts': incomplete_dates,
            'missing_contract_date_pairs': total_missing, 'output': str(output.resolve()),
            'archive': str(archive.resolve())}


def audit(config, daily_output=None):
    conn = mysql.connector.connect(**config, connection_timeout=10)
    cursor = conn.cursor()
    products = {}
    total = nulls = invalid_identity = 0
    global_dates = set()
    try:
        conn.start_transaction(consistent_snapshot=True, readonly=True)
        cursor.execute(
            "SELECT trade_date, ctr_code, product_name, generic_ric, "
            "generic_number, close_value FROM daily_closes"
        )
        for day, code, name, ric, number, value in cursor:
            total += 1
            nulls += value is None
            if day is None or not code or not ric or number is None or number < 1:
                invalid_identity += 1
                continue
            day = day.isoformat()
            global_dates.add(day)
            product = products.setdefault(code, {
                "names": set(), "dates": set(), "series": {}, "rows": 0,
            })
            product["names"].add(name)
            product["dates"].add(day)
            product["rows"] += 1
            series = product["series"].setdefault(number, {
                "rics": set(), "observed": set(), "valid": set(),
                "rows": 0, "duplicate_logical_rows": 0,
                "null_rows": 0, "zero_rows": 0, "negative_rows": 0,
            })
            series["rics"].add(ric)
            series["duplicate_logical_rows"] += day in series["observed"]
            series["observed"].add(day)
            series["rows"] += 1
            series["null_rows"] += value is None
            if value is not None:
                series["valid"].add(day)
                series["zero_rows"] += value == 0
                series["negative_rows"] += value < 0
            if total % 250000 == 0:
                print(f"Read {total:,} rows...", flush=True)
    finally:
        cursor.close()
        conn.rollback()
        conn.close()

    result = []
    totals = Counter()
    for code, product in sorted(products.items()):
        calendar = sorted(product["dates"])
        slots = sorted(product["series"])
        rows = []
        for number, series in sorted(product["series"].items()):
            coverage = summarize_series(calendar, series["observed"], series["valid"])
            row = {
                "generic_number": number, "generic_rics": sorted(series["rics"]),
                **{key: series[key] for key in [
                    "rows", "duplicate_logical_rows", "null_rows", "zero_rows", "negative_rows",
                ]},
                **coverage,
            }
            rows.append(row)
            for key in ["missing_value_dates", "forward_fill_candidate_dates",
                        "leading_unfillable_dates", "duplicate_logical_rows"]:
                totals[key] += row[key]
        absent_slots = sorted(set(range(1, max(slots) + 1)) - set(slots))
        result.append({
            "ctr_code": code, "product_names": sorted(product["names"]),
            "rows": product["rows"], "observed_product_dates": len(calendar),
            "first_date": calendar[0], "last_date": calendar[-1],
            "observed_series_count": len(slots),
            "never_observed_slots_within_1_to_max": absent_slots,
            "dates_seen_in_other_products_but_absent_here_within_range": sum(
                calendar[0] <= day <= calendar[-1] and day not in product["dates"]
                for day in global_dates
            ),
            "missing_value_dates": sum(row["missing_value_dates"] for row in rows),
            "forward_fill_candidate_dates": sum(row["forward_fill_candidate_dates"] for row in rows),
            "leading_unfillable_dates": sum(row["leading_unfillable_dates"] for row in rows),
            "series": rows,
        })
    report = {
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "source": "generic_contract_data.daily_closes",
        "basis": "Each product's observed dates crossed with its observed rolling series.",
        "limitations": [
            "No exchange calendars supplied; whole-product absent dates are flagged, not classified as gaps.",
            "Never-observed slots are flagged, not invented; desired series universe requires confirmation.",
            "Forward-fill candidates include trailing gaps and long stale runs; no filling performed.",
            "Zero and negative values are counted, not automatically treated as missing.",
            "Duplicate product/slot/date rows must be resolved before filling.",
        ],
        "summary": {
            "rows": total, "products": len(result),
            "product_series": sum(len(p["series"]) for p in result),
            "first_date": min(global_dates) if global_dates else None,
            "last_date": max(global_dates) if global_dates else None,
            "null_close_rows": nulls, "invalid_identity_rows": invalid_identity,
            "products_with_never_observed_slots": sum(bool(p["never_observed_slots_within_1_to_max"]) for p in result),
            **totals,
        },
        "products": result,
    }
    if daily_output is not None:
        if not products:
            raise ValueError('No valid products found for daily coverage report')
        report['daily_max_slot_report'] = export_daily_max_slots(products, global_dates, daily_output)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=Path(__file__).with_name("historical_db.local.json"))
    parser.add_argument("--output", type=Path, default=Path("reports/historical"))
    parser.add_argument('--daily-max-slots', action='store_true',
                        help='Export each product/date against C1..the highest slot ever seen')
    args = parser.parse_args()
    config = json.loads(args.config.read_text(encoding="utf-8-sig"))
    report = audit(config, args.output / 'daily_max_slots' if args.daily_max_slots else None)
    args.output.mkdir(parents=True, exist_ok=True)
    (args.output / "coverage.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    lines = ["DAILY CLOSE COVERAGE AUDIT", report["basis"], ""]
    lines += [f"{key}: {value}" for key, value in report["summary"].items()]
    lines += ["", *report["limitations"], "", "PRODUCT COVERAGE",
              "Code | Names | Series | Product dates | Missing values | Fill candidates | Leading gaps | Never observed slots"]
    for p in report["products"]:
        lines.append(" | ".join(str(v) for v in [
            p["ctr_code"], "; ".join(p["product_names"]), p["observed_series_count"],
            p["observed_product_dates"], p["missing_value_dates"],
            p["forward_fill_candidate_dates"], p["leading_unfillable_dates"],
            p["never_observed_slots_within_1_to_max"],
        ]))
    (args.output / "coverage.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")
    details = ["CONTRACT OCCURRENCES BY PRODUCT", report["basis"],
               "Counts describe source data; no prices have been filled.", ""]
    for p in report["products"]:
        details += [p["ctr_code"] + " - " + "; ".join(p["product_names"]),
                    f"Product dates: {p['observed_product_dates']} ({p['first_date']} to {p['last_date']})",
                    "Series | RIC | Occurrences | First valid | Last valid | Missing | Fill candidates | Leading | Longest missing run"]
        for s in p["series"]:
            details.append(" | ".join(str(v) for v in [
                s["generic_number"], ",".join(s["generic_rics"]), s["observed_dates"],
                s["first_valid_date"], s["last_valid_date"], s["missing_value_dates"],
                s["forward_fill_candidate_dates"], s["leading_unfillable_dates"],
                s["longest_missing_run_product_dates"],
            ]))
        details.append("")
    (args.output / "contract_occurrences.txt").write_text("\n".join(details) + "\n", encoding="utf-8")
    print(json.dumps(report["summary"], indent=2), flush=True)
    if args.daily_max_slots:
        print(json.dumps(report['daily_max_slot_report'], indent=2), flush=True)
    print(f"Reports saved under {args.output.resolve()}", flush=True)


if __name__ == "__main__":
    main()
