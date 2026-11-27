"""Insert only absent SOFR3 observations; existing daily_closes rows are immutable.

Default: preview counts. Pass --apply to insert, save provenance and a product
snapshot, and verify every old and new row. No forward-fill is performed.
"""

import argparse
from collections import Counter
from datetime import datetime, timezone
from decimal import Decimal
import json
from pathlib import Path

import mysql.connector

from reconcile_sofr3 import PRODUCT, load_observations, reconcile


COLUMNS = "trade_date, ctr_code, product_name, generic_ric, generic_number, close_value"


def row_key(row):
    return row[0], row[3]


def serialized_row(row):
    return {
        "trade_date": row[0].isoformat(), "ctr_code": row[1],
        "product_name": row[2], "generic_ric": row[3],
        "generic_number": row[4],
        "close_value": str(row[5]) if row[5] is not None else None,
    }


def save_json(path, data):
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    temp.replace(path)


def verify_rows(before, planned, after):
    """Check prices and metadata of every original row, plus exact inserted rows."""
    if len(after) != len(before) + len(planned):
        raise ValueError("Unexpected product row count after import")
    for key, row in before.items():
        if after.get(key) != row:
            raise ValueError(f"An existing database row changed: {key}")
    for row in planned:
        if after.get(row_key(row)) != row:
            raise ValueError(f"An inserted database row does not match its source: {row_key(row)}")


def apply_missing(observations, source, config, output):
    output.mkdir(parents=True, exist_ok=True)
    run_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    record_path = output / f"import_{run_id}.json"
    backup_path = output / f"before_import_{run_id}.json"
    manifest = {
        "run_id": run_id, "source": source,
        "database": "generic_contract_data.daily_closes",
        "policy": "Insert missing rows only; preserve every existing row, including nulls and conflicts.",
        "status": "preparing", "product": PRODUCT,
    }
    conn = mysql.connector.connect(**config, connection_timeout=10)
    cursor = conn.cursor()
    committed = False
    try:
        cursor.execute(
            "SELECT ENGINE FROM information_schema.TABLES "
            "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME='daily_closes'"
        )
        if cursor.fetchone() != ("InnoDB",):
            raise ValueError("Transactional InnoDB table required")
        conn.rollback()
        conn.start_transaction(isolation_level="REPEATABLE READ")
        cursor.execute(f"SELECT {COLUMNS} FROM daily_closes WHERE ctr_code=%s FOR UPDATE", (PRODUCT,))
        original = cursor.fetchall()
        before = {row_key(row): row for row in original}
        if not before:
            raise ValueError("Target product has no existing rows; cannot validate metadata")
        names = {row[2] for row in original}
        if len(names) != 1:
            raise ValueError("Expected one product name for target product")
        name = next(iter(names))
        slots = {}
        logical = {}
        for row in original:
            ric, number = row[3:5]
            if ric in slots and slots[ric] != number:
                raise ValueError(f"Inconsistent rolling number: {ric}")
            slots[ric] = number
            logical_key = row[0], number
            if logical_key in logical:
                raise ValueError(f"Duplicate product/date/rolling-number rows: {logical_key}")
            logical[logical_key] = ric

        planned, provenance = [], []
        preserved = Counter()
        for key, item in sorted(observations.items()):
            if item["ctr_code"] != PRODUCT or not 29 <= item["generic_number"] <= 44:
                raise ValueError("Source observation outside approved product/contract range")
            if key[1] in slots and slots[key[1]] != item["generic_number"]:
                raise ValueError(f"Workbook/database rolling number mismatch: {key[1]}")
            price = Decimal(item["excel_close"])
            if key in before:
                old = before[key][5]
                status = "null" if old is None else "matching" if old == price else "conflicting"
                preserved[status] += 1
                continue
            if (key[0], item["generic_number"]) in logical:
                raise ValueError(f"Existing rolling number uses another RIC: {key}")
            planned.append((key[0], PRODUCT, name, key[1], item["generic_number"], price))
            provenance.append({**item, "action": "insert_actual_excel_close"})

        save_json(backup_path, {"run_id": run_id, "product": PRODUCT,
                               "rows": [serialized_row(row) for row in original]})
        manifest.update({
            "status": "prepared", "before_rows": len(before), "planned_inserts": len(planned),
            "existing_source_rows_preserved": dict(preserved),
            "backup": str(backup_path.resolve()), "inserted_observations": provenance,
        })
        save_json(record_path, manifest)
        statement = f"INSERT INTO daily_closes ({COLUMNS}) VALUES (%s,%s,%s,%s,%s,%s)"
        for offset in range(0, len(planned), 500):
            batch = planned[offset:offset + 500]
            cursor.executemany(statement, batch)
            if cursor.rowcount != len(batch):
                raise ValueError("Unexpected inserted row count")
        cursor.execute(f"SELECT {COLUMNS} FROM daily_closes WHERE ctr_code=%s", (PRODUCT,))
        after = {row_key(row): row for row in cursor.fetchall()}
        verify_rows(before, planned, after)
        conn.commit()
        committed = True
        manifest.update(status="committed", inserted_rows=len(planned), after_rows=len(after))
        save_json(record_path, manifest)
    except Exception as exc:
        if not committed:
            conn.rollback()
        manifest.update(status="committed_verification_pending" if committed else "rolled_back",
                        error_type=type(exc).__name__)
        save_json(record_path, manifest)
        raise
    finally:
        cursor.close()
        conn.close()

    # Confirm persistence through an independent connection after the commit.
    check = mysql.connector.connect(**config, connection_timeout=10)
    c = check.cursor()
    try:
        c.execute(f"SELECT {COLUMNS} FROM daily_closes WHERE ctr_code=%s", (PRODUCT,))
        persisted = {row_key(row): row for row in c.fetchall()}
        verify_rows(before, planned, persisted)
        manifest.update(status="verified", existing_rows_unchanged=True,
                        verified_at_utc=datetime.now(timezone.utc).isoformat())
        save_json(record_path, manifest)
    finally:
        c.close()
        check.close()
    return {key: manifest[key] for key in ["status", "before_rows", "inserted_rows", "after_rows",
                                           "existing_rows_unchanged", "existing_source_rows_preserved"]}, record_path


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workbook", type=Path, default=Path.home() / "Documents" / "numbers.xlsx")
    parser.add_argument("--config", type=Path, default=Path(__file__).with_name("historical_db.local.json"))
    parser.add_argument("--output", type=Path, default=Path("reports/historical/sofr3"))
    parser.add_argument("--apply", action="store_true", help="Insert missing rows; otherwise only preview")
    args = parser.parse_args()
    observations, source = load_observations(args.workbook)
    config = json.loads(args.config.read_text(encoding="utf-8-sig"))
    if config.get("database") != "generic_contract_data":
        raise ValueError("Expected generic_contract_data database")
    if args.apply:
        summary, record_path = apply_missing(observations, source, config, args.output)
        print(json.dumps(summary, indent=2))
        print(f"Import record: {record_path.resolve()}")
    else:
        details, _ = reconcile(observations, config)
        print(json.dumps(dict(Counter(row["status"] for row in details)), indent=2))
        print("Preview only: existing rows will be preserved, and only missing_row observations inserted.")


if __name__ == "__main__":
    main()
