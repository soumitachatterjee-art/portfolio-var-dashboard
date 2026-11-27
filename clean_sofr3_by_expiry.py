"""SOFR cleaning using dated underlying-contract identities, never slot alone.

Preview by default. --mapping must identify each generic's actual dated contract
over explicit historical intervals. --rollback-unverified retracts only the
legacy slot-only synthetic rows recorded in this project's audit files.
"""

import argparse
from bisect import bisect_right
from collections import Counter, defaultdict
from datetime import date, datetime, timezone
from decimal import Decimal
import hashlib
import json
from pathlib import Path
import re

import mysql.connector

from import_sofr3_missing import COLUMNS, row_key, save_json, serialized_row
from reconcile_sofr3 import PRODUCT


def restored_row(item):
    return (date.fromisoformat(item["trade_date"]), item["ctr_code"], item["product_name"],
            item["generic_ric"], item["generic_number"],
            Decimal(item["close_value"]) if item["close_value"] is not None else None)


class ContractMap:
    def __init__(self, data):
        if data.get("product") != PRODUCT or not data.get("source") or not data.get("intervals"):
            raise ValueError("Mapping requires the SOFR product, a reference source, and historical intervals")
        self.intervals = defaultdict(list)
        identities = {}
        for item in data["intervals"]:
            ric, identity = item["generic_ric"], item["contract_id"]
            if not re.fullmatch(r"SRAc(?:[1-9]|[1-3][0-9]|4[0-4])", ric) or not identity.strip():
                raise ValueError("Invalid generic RIC or empty actual contract identity")
            start, end, expiry = [date.fromisoformat(item[key]) for key in ["start_date", "end_date", "expiry_date"]]
            if not start <= end <= expiry:
                raise ValueError("Mapping intervals must end on or before the actual expiry")
            if identity in identities and identities[identity] != expiry:
                raise ValueError("Actual contract identity has inconsistent expiry dates")
            identities[identity] = expiry
            self.intervals[ric].append((start, end, identity, expiry))
        self.starts = {}
        for ric, intervals in self.intervals.items():
            intervals.sort()
            if any(a[1] >= b[0] for a, b in zip(intervals, intervals[1:])):
                raise ValueError(f"Overlapping mapping intervals for {ric}")
            self.starts[ric] = [item[0] for item in intervals]

    def lookup(self, day, ric):
        index = bisect_right(self.starts.get(ric, []), day) - 1
        if index < 0:
            return None
        item = self.intervals[ric][index]
        return (item[2], item[3]) if day <= item[1] else None


def build_plan(rows, mapping, synthetic_keys=None, direction="forward"):
    if direction not in ("forward", "backward"):
        raise ValueError("Fill direction must be forward or backward")
    synthetic_keys = synthetic_keys or set()
    original = {row_key(row): row for row in rows}
    if not rows or len(original) != len(rows) or {row[1] for row in rows} != {PRODUCT}:
        raise ValueError("Nonempty unique SOFR rows required")
    names = {row[2] for row in rows}
    if len(names) != 1:
        raise ValueError("Product metadata is inconsistent")
    name = next(iter(names))
    calendar = sorted({row[0] for row in rows}, reverse=direction == "backward")
    rics = sorted({row[3] for row in rows}, key=lambda ric: int(ric[4:]))
    if any(ric != f"SRAc{row[4]}" for row in rows for ric in [row[3]]):
        raise ValueError("Generic RIC/number mismatch")
    last_observed = {}
    plan, counts = [], Counter()
    for day in calendar:
        identities = {}
        for ric in rics:
            identity = mapping.lookup(day, ric)
            if identity:
                if identity[0] in identities:
                    raise ValueError(f"Actual contract maps to multiple slots on {day}")
                identities[identity[0]] = ric
        for ric in rics:
            old = original.get((day, ric))
            identity = mapping.lookup(day, ric)
            if old is not None and old[5] is not None:
                if (day, ric) in synthetic_keys:
                    counts["existing_verified_synthetic_rows_preserved"] += 1
                    continue
                counts["actual_prices_without_mapping"] += identity is None
                if identity:
                    last_observed[identity[0]] = old
                continue
            if identity is None:
                counts["gaps_without_target_identity"] += 1
                continue
            source = last_observed.get(identity[0])
            if source is None:
                missing_reason = ("gaps_without_earlier_same_contract_price" if direction == "forward"
                                  else "gaps_without_later_same_contract_price")
                counts[missing_reason] += 1
                continue
            correct_date_order = source[0] < day if direction == "forward" else source[0] > day
            if not correct_date_order or mapping.lookup(source[0], source[3]) != identity:
                raise ValueError("Source/target actual contract identities do not agree")
            row = (day, PRODUCT, name, ric, int(ric[4:]), source[5])
            plan.append({"row": row, "source_row": source, "contract_id": identity[0],
                         "expiry_date": identity[1],
                         "action": "insert_missing_row" if old is None else "fill_null_close"})
            counts["verified_same_contract_fills"] += 1
            counts["fills_from_different_generic_slot"] += source[3] != ric
        # Filled rows never become observations; use only the nearest actual price.
    return plan, dict(counts)


def fill_record_paths(output):
    return sorted(set(output.glob("forward_fill_*.json")) | set(output.glob("back_fill_*.json")))


def legacy_records(output):
    records = []
    for path in sorted(output.glob("forward_fill_*.json")):
        record = json.loads(path.read_text(encoding="utf-8"))
        if record.get("reverted_at_utc") or record.get("method") == "same_actual_contract":
            continue
        if record.get("status") != "verified":
            raise ValueError(f"Unverified historical write record requires review: {path.name}")
        records.append((path, record))
    return records


def run(config, output, mapping_path=None, rollback=False, apply=False, direction="forward"):
    mapping = None
    mapping_source = None
    if mapping_path:
        raw = mapping_path.read_bytes()
        mapping = ContractMap(json.loads(raw.decode("utf-8-sig")))
        mapping_data = json.loads(raw.decode("utf-8-sig"))
        mapping_source = {"path": str(mapping_path.resolve()), "sha256": hashlib.sha256(raw).hexdigest(),
                          "method": mapping_data.get("method", "supplied_reference"),
                          "validation_summary": mapping_data.get("validation_summary")}
    legacy = legacy_records(output)
    if legacy and not rollback:
        raise ValueError("First retract legacy slot-only fills using --rollback-unverified")
    conn = mysql.connector.connect(**config, connection_timeout=10)
    c = conn.cursor()
    record = None
    committed = False
    record_path = None
    try:
        c.execute("SELECT ENGINE FROM information_schema.TABLES WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME='daily_closes'")
        if c.fetchone() != ("InnoDB",):
            raise ValueError("Transactional InnoDB table required")
        conn.rollback()
        conn.start_transaction(isolation_level="REPEATABLE READ", readonly=not apply)
        lock = " FOR UPDATE" if apply else ""
        c.execute(f"SELECT {COLUMNS} FROM daily_closes WHERE ctr_code=%s{lock}", (PRODUCT,))
        before = {row_key(row): row for row in c.fetchall()}
        if not before:
            raise ValueError("SOFR data not found")
        expected = dict(before)
        deletions, restorations = {}, {}
        if rollback:
            for _, old_record in legacy:
                baseline = {row_key(row): row for row in [restored_row(item) for item in
                            json.loads(Path(old_record["backup"]).read_text(encoding="utf-8"))["rows"]]}
                for item in old_record["filled_observations"]:
                    filled = restored_row(item)
                    key = row_key(filled)
                    if key not in expected:
                        continue
                    if expected[key] != filled:
                        raise ValueError(f"Recorded synthetic row changed since fill; preserving it for review: {key}")
                    if key in baseline:
                        if baseline[key][5] is not None:
                            raise ValueError("Legacy fill record unexpectedly replaced an actual price")
                        restorations[key] = baseline[key]
                        expected[key] = baseline[key]
                    else:
                        deletions[key] = filled
                        del expected[key]
        synthetic_keys = set()
        if mapping:
            for path in fill_record_paths(output):
                prior = json.loads(path.read_text(encoding="utf-8"))
                if (prior.get("status") != "verified" or prior.get("reverted_at_utc")
                        or prior.get("method") != "same_actual_contract"):
                    continue
                for item in prior["filled_observations"]:
                    filled = restored_row(item)
                    key = row_key(filled)
                    if expected.get(key) != filled:
                        continue
                    identity = (item["contract_id"], date.fromisoformat(item["expiry_date"]))
                    if mapping.lookup(filled[0], filled[3]) != identity:
                        raise ValueError("Provided mapping conflicts with a previously verified synthetic observation")
                    synthetic_keys.add(key)
        plan, counts = build_plan(list(expected.values()), mapping, synthetic_keys, direction) if mapping else ([], {})
        summary = {"product": PRODUCT, "direction": direction, "before_rows": len(before),
                   "legacy_synthetic_rows_to_remove": len(deletions),
                   "legacy_nulls_to_restore": len(restorations),
                   "new_verified_fills": len(plan), **counts}
        if not apply:
            return {"status": "preview", **summary}, None
        output.mkdir(parents=True, exist_ok=True)
        run_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
        prefix = "retract_slot_fills" if rollback else "forward_fill" if direction == "forward" else "back_fill"
        record_path = output / f"{prefix}_{run_id}.json"
        backup_path = output / f"before_{prefix}_{run_id}.json"
        save_json(backup_path, {"run_id": run_id, "rows": [serialized_row(row) for row in before.values()]})
        if mapping:
            mapping_snapshot = output / f"mapping_used_{run_id}.json"
            save_json(mapping_snapshot, mapping_data)
            mapping_source["snapshot"] = str(mapping_snapshot.resolve())
        record = {"status": "prepared", "method": "same_actual_contract", "direction": direction, "run_id": run_id,
                  "summary": summary, "mapping_source": mapping_source,
                  "backup": str(backup_path.resolve()),
                  "retracted_records": [str(path.resolve()) for path, _ in legacy] if rollback else [],
                  "removed_synthetic_rows": [serialized_row(row) for row in deletions.values()],
                  "filled_observations": [{**serialized_row(item["row"]), "action": item["action"],
                      "source_date": item["source_row"][0].isoformat(), "source_generic_ric": item["source_row"][3],
                      "contract_id": item["contract_id"], "expiry_date": item["expiry_date"].isoformat()}
                      for item in plan]}
        save_json(record_path, record)
        for key, row in sorted(deletions.items()):
            c.execute("DELETE FROM daily_closes WHERE trade_date=%s AND generic_ric=%s AND ctr_code=%s AND close_value=%s",
                      (row[0], row[3], PRODUCT, row[5]))
            if c.rowcount != 1:
                raise ValueError("Synthetic row changed during retraction")
        for row in restorations.values():
            c.execute("UPDATE daily_closes SET close_value=NULL WHERE trade_date=%s AND generic_ric=%s AND ctr_code=%s",
                      (row[0], row[3], PRODUCT))
            if c.rowcount != 1:
                raise ValueError("Unexpected null restoration count")
        for item in plan:
            row = item["row"]
            if item["action"] == "insert_missing_row":
                c.execute(f"INSERT INTO daily_closes ({COLUMNS}) VALUES (%s,%s,%s,%s,%s,%s)", row)
            else:
                c.execute("UPDATE daily_closes SET close_value=%s WHERE trade_date=%s AND generic_ric=%s AND ctr_code=%s AND close_value IS NULL",
                          (row[5], row[0], row[3], PRODUCT))
            if c.rowcount != 1:
                raise ValueError("Unexpected fill write count")
            expected[row_key(row)] = row
        c.execute(f"SELECT {COLUMNS} FROM daily_closes WHERE ctr_code=%s", (PRODUCT,))
        if {row_key(row): row for row in c.fetchall()} != expected:
            raise ValueError("Unexpected changes to SOFR rows")
        conn.commit()
        committed = True
        record.update(status="committed", after_rows=len(expected))
        save_json(record_path, record)
    except Exception as exc:
        if not committed:
            conn.rollback()
        if record:
            record.update(status="committed_verification_pending" if committed else "rolled_back", error_type=type(exc).__name__)
            save_json(record_path, record)
        raise
    finally:
        conn.rollback()
        c.close()
        conn.close()

    check = mysql.connector.connect(**config, connection_timeout=10)
    c = check.cursor()
    try:
        c.execute(f"SELECT {COLUMNS} FROM daily_closes WHERE ctr_code=%s", (PRODUCT,))
        if {row_key(row): row for row in c.fetchall()} != expected:
            raise ValueError("Post-commit SOFR verification failed")
        now = datetime.now(timezone.utc).isoformat()
        record.update(status="verified", verified_at_utc=now, original_actual_prices_preserved=True)
        save_json(record_path, record)
        if rollback:
            for path, old_record in legacy:
                old_record.update(reverted_at_utc=now, retraction_record=str(record_path.resolve()))
                save_json(path, old_record)
        summary.update(after_rows=len(expected), original_actual_prices_preserved=True)
        lines = ["SOFR SAME-ACTUAL-CONTRACT CLEANING", "Existing actual prices are preserved."]
        lines += [f"{key}: {value}" for key, value in summary.items()]
        if not mapping:
            lines += ["Historical expiry mapping unavailable. No new synthetic prices inserted.",
                      "Next: supply a dated generic-to-actual-contract mapping; preview before applying."]
        (output / "cleaning_status.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")
        return {"status": "verified", **summary}, record_path
    finally:
        c.close()
        check.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--mapping", type=Path, help="Historical generic-to-actual-contract mapping JSON")
    mode.add_argument("--rollback-unverified", action="store_true", help="Retract recorded legacy slot-only fills")
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--direction", choices=["forward", "backward"], default="forward",
                        help="Use the earlier actual price (forward) or later actual price (backward)")
    parser.add_argument("--config", type=Path, default=Path(__file__).with_name("historical_db.local.json"))
    parser.add_argument("--output", type=Path, default=Path("reports/historical/sofr3"))
    args = parser.parse_args()
    config = json.loads(args.config.read_text(encoding="utf-8-sig"))
    if config.get("database") != "generic_contract_data":
        raise ValueError("Expected generic_contract_data database")
    summary, path = run(config, args.output, args.mapping, args.rollback_unverified, args.apply, args.direction)
    print(json.dumps(summary, indent=2))
    if path:
        print(f"Audit record: {path.resolve()}")


if __name__ == "__main__":
    main()
