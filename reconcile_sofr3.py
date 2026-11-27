"""Read-only reconciliation of numbers.xlsx/SOFR3 with daily_closes.

Saved workbook values are read; the Refinitiv add-in is not executed.
No source workbook or MySQL rows are changed.
"""

import argparse
from collections import Counter
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation
import hashlib
from io import BytesIO
import json
from pathlib import Path
import re

import mysql.connector
import openpyxl
from openpyxl.utils import get_column_letter

PRODUCT = "FUT-9C-CM"
PRECISION = Decimal("0.00000001")


def load_observations(path):
    content = path.read_bytes()
    workbook = openpyxl.load_workbook(BytesIO(content), read_only=True, data_only=True)
    try:
        sheet = workbook["SOFR3"]
        rows = list(sheet.values)
        headers, fields = rows[1:3]
        observations = {}
        duplicate_count = 0
        pairs = []
        for col, ric in enumerate(headers):
            if fields[col] != "Timestamp":
                continue
            match = re.fullmatch(r"SRAc(\d+)", str(ric))
            if (not match or col + 1 >= len(headers)
                    or headers[col + 1] != ric or fields[col + 1] != "CLOSE"):
                raise ValueError(f"Unexpected date/close headers at column {col + 1}")
            number = int(match.group(1))
            if not 29 <= number <= 44:
                raise ValueError(f"Unexpected series in SOFR3 supplement: {ric}")
            pairs.append(ric)
            for row_number, row in enumerate(rows[3:], 4):
                day, value = row[col:col + 2]
                if day is None and value is None:
                    continue
                if isinstance(day, datetime):
                    if day.time().isoformat() != "00:00:00":
                        raise ValueError(f"Non-daily timestamp at row {row_number}, {ric}")
                    day = day.date()
                if not isinstance(day, date) or isinstance(value, bool) or not isinstance(value, (int, float, Decimal)):
                    raise ValueError(f"Invalid cached date/price at row {row_number}, {ric}")
                try:
                    price = Decimal(str(value)).quantize(PRECISION)
                except InvalidOperation as exc:
                    raise ValueError(f"Invalid numeric price at row {row_number}, {ric}") from exc
                if not price.is_finite() or abs(price) >= Decimal("1e12"):
                    raise ValueError(f"Price outside database precision at row {row_number}, {ric}")
                key = (day, ric)
                cells = f"{get_column_letter(col + 1)}{row_number}:{get_column_letter(col + 2)}{row_number}"
                if key in observations:
                    if observations[key]["excel_close"] != str(price):
                        raise ValueError(f"Conflicting workbook duplicates: {day}, {ric}")
                    observations[key]["source_cells"].append(cells)
                    duplicate_count += 1
                else:
                    observations[key] = {
                        "trade_date": day.isoformat(), "ctr_code": PRODUCT,
                        "generic_ric": ric, "generic_number": number,
                        "excel_close": str(price), "source_cells": [cells],
                    }
        if not observations:
            raise ValueError("No valid observations found in SOFR3")
        return observations, {
            "workbook": str(path.resolve()), "sheet": "SOFR3",
            "sha256": hashlib.sha256(content).hexdigest(),
            "paired_column_series": pairs,
            "identical_duplicate_observations": duplicate_count,
        }
    finally:
        workbook.close()


def reconcile(observations, config):
    conn = mysql.connector.connect(**config, connection_timeout=10)
    cursor = conn.cursor()
    try:
        conn.start_transaction(consistent_snapshot=True, readonly=True)
        rics = sorted({key[1] for key in observations})
        placeholders = ",".join(["%s"] * len(rics))
        cursor.execute(
            "SELECT trade_date, ctr_code, product_name, generic_ric, generic_number, close_value "
            f"FROM daily_closes WHERE ctr_code=%s OR generic_ric IN ({placeholders})",
            [PRODUCT, *rics],
        )
        records = cursor.fetchall()
        existing = {}
        slots = {}
        names = set()
        for day, code, name, ric, number, value in records:
            if code != PRODUCT:
                raise ValueError(f"RIC belongs to a different product: {ric}, {code}")
            if ric in slots and slots[ric] != number:
                raise ValueError(f"RIC has inconsistent rolling numbers: {ric}")
            slots[ric] = number
            names.add(name)
            existing[(day, ric)] = value
        if len(names) != 1:
            raise ValueError(f"Expected one product name for {PRODUCT}, found {len(names)}")
        name = next(iter(names))
        database_counts = Counter(key[1] for key in existing)
        details = []
        per_series = {}
        for key, observation in sorted(observations.items()):
            if key[1] in slots and slots[key[1]] != observation["generic_number"]:
                raise ValueError(f"Workbook/database rolling number mismatch: {key[1]}")
            old = existing.get(key)
            incoming = Decimal(observation["excel_close"])
            status = ("missing_row" if key not in existing else "null_database_close" if old is None
                      else "matching" if old == incoming else "conflict")
            item = {**observation, "product_name": name, "status": status,
                    "database_close": str(old) if old is not None else None,
                    "difference_excel_minus_database": str(incoming - old) if old is not None else None}
            details.append(item)
            stats = per_series.setdefault(key[1], {
                "generic_ric": key[1], "generic_number": observation["generic_number"],
                "database_observations_before": database_counts[key[1]],
                "first_excel_date": key[0].isoformat(), "last_excel_date": key[0].isoformat(),
                "excel_observations": 0, "missing_row": 0, "null_database_close": 0,
                "matching": 0, "conflict": 0,
            })
            stats["last_excel_date"] = key[0].isoformat()
            stats["excel_observations"] += 1
            stats[status] += 1
        return details, sorted(per_series.values(), key=lambda item: item["generic_number"])
    finally:
        cursor.close()
        conn.rollback()
        conn.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workbook", type=Path, default=Path.home() / "Documents" / "numbers.xlsx")
    parser.add_argument("--config", type=Path, default=Path(__file__).with_name("historical_db.local.json"))
    parser.add_argument("--output", type=Path, default=Path("reports/historical/sofr3"))
    args = parser.parse_args()
    observations, source = load_observations(args.workbook)
    details, series = reconcile(observations, json.loads(args.config.read_text(encoding="utf-8-sig")))
    counts = Counter(row["status"] for row in details)
    summary = {"product": PRODUCT, "unique_excel_observations": len(details),
               "series": len(series), **dict(counts),
               "identical_duplicate_observations": source["identical_duplicate_observations"]}
    report = {"generated_at_utc": datetime.now(timezone.utc).isoformat(), "source": source,
              "database": "generic_contract_data.daily_closes", "summary": summary,
              "policy": "Read-only reconciliation; no source priority selected and no forward-fill performed.",
              "series": series, "observations": details}
    args.output.mkdir(parents=True, exist_ok=True)
    (args.output / "reconciliation.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    lines = ["SOFR 3M WORKBOOK RECONCILIATION", report["policy"], ""]
    lines += [f"{key}: {value}" for key, value in summary.items()]
    lines += ["", "Series | Excel observations | DB observations | Missing rows | Matching | Conflicting | Excel first / last"]
    for s in series:
        lines.append(" | ".join(str(v) for v in [
            s["generic_ric"], s["excel_observations"], s["database_observations_before"],
            s["missing_row"], s["matching"], s["conflict"],
            s["first_excel_date"] + " / " + s["last_excel_date"],
        ]))
    (args.output / "reconciliation.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")
    conflicts = ["SOFR 3M PRICE CONFLICTS", "Date | Series | Database | Excel | Excel minus database | Excel cells"]
    for item in details:
        if item["status"] == "conflict":
            conflicts.append(" | ".join(str(item[key]) for key in [
                "trade_date", "generic_ric", "database_close", "excel_close",
                "difference_excel_minus_database", "source_cells",
            ]))
    (args.output / "price_conflicts.txt").write_text("\n".join(conflicts) + "\n", encoding="utf-8")
    print(json.dumps(summary, indent=2))
    print(f"Reports saved under {args.output.resolve()}")


if __name__ == "__main__":
    main()
