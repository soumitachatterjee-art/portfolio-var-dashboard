"""Publish the latest complete-account 95% VaR snapshot to one owned MySQL table.

Default is calculation-only. --apply creates/verifies the configured table and
atomically replaces its contents. No source data or Google Sheets are changed.
"""
import argparse
from datetime import datetime, timezone
from decimal import Decimal
import hashlib
import json
from pathlib import Path
import re
import time

import mysql.connector

from account_var import AccountVarEngine, OUT, ROOT, read_json, save_json

OWNER = 'VAR account_var95 managed snapshot v1'
PRECISION = Decimal('0.000001')
FIELDS = ('account_id', 'account_name', 'var95_usd', 'volatility_usd', 'observations',
          'sample_start', 'sample_end', 'products', 'history_runs', 'positions_asof',
          'calculated_at_utc', 'calculation_run_id', 'metadata')


def table_name(value):
    if not isinstance(value, str) or not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]{0,63}', value):
        raise ValueError('Table must be a simple SQL identifier of at most 64 characters')
    return '`' + value + '`'


def load_destination(path):
    config = read_json(path)
    unknown = set(config) - {'host', 'port', 'user', 'password', 'database', 'table'}
    if unknown:
        raise ValueError('Unexpected destination settings: ' + ', '.join(sorted(unknown)))
    if any(not config.get(k) for k in ('host', 'user', 'database')):
        raise ValueError('Fill host, user and database in var_results_db.local.json')
    table = config.pop('table', 'account_var95')
    table_name(table)
    config.setdefault('port', 3306)
    return config, table


def schema_sql(table):
    name = table_name(table)
    return f'''CREATE TABLE {name} (
                account_id VARCHAR(64) NOT NULL PRIMARY KEY,
                account_name VARCHAR(255) NOT NULL,
                var95_usd DECIMAL(24,6) NOT NULL,
                volatility_usd DECIMAL(24,6) NOT NULL,
                observations SMALLINT UNSIGNED NOT NULL,
                sample_start DATE NOT NULL,
                sample_end DATE NOT NULL,
                products JSON NOT NULL,
                history_runs JSON NOT NULL,
                positions_asof DATETIME(6) NULL COMMENT 'Source DB timestamp; timezone unspecified',
                calculated_at_utc DATETIME(6) NOT NULL,
                calculation_run_id VARCHAR(36) NOT NULL,
                metadata JSON NOT NULL,
                INDEX idx_var95_account_name (account_name),
                INDEX idx_var95_calculated (calculated_at_utc)
            ) ENGINE=InnoDB COMMENT='{OWNER}' '''


def prepare_table(conn, table):
    name = table_name(table)
    q = conn.cursor()
    try:
        q.execute('SELECT ENGINE,TABLE_COMMENT FROM information_schema.TABLES '
                  'WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME=%s', (table,))
        existing = q.fetchone()
        if existing is None:
            q.execute(schema_sql(table))
            conn.commit()
        elif existing != ('InnoDB', OWNER):
            raise ValueError('Destination table is not owned by this writer; no data will be replaced')
        q.execute(f'SHOW COLUMNS FROM {name}')
        columns = q.fetchall()
        if tuple(row[0] for row in columns) != FIELDS:
            raise ValueError('Destination schema differs from the managed account VaR schema')
        q.execute(f'SHOW INDEX FROM {name} WHERE Key_name=%s', ('PRIMARY',))
        keys = q.fetchall()
        if len(keys) != 1 or keys[0][4] != 'account_id':
            raise ValueError('Destination primary key must be account_id')
    finally:
        q.close()


def db_rows(report):
    results = report['results']
    if len(results) != report['eligible_accounts']:
        raise ValueError('Eligible-account count mismatch')
    if len(results) + len(report['skipped_accounts']) != report['source_accounts']:
        raise ValueError('Account snapshot is incomplete')
    if report['source_accounts'] <= 0:
        raise ValueError('Empty input snapshot cannot replace results')
    run = report['calculation_run_id']
    calculated = datetime.fromisoformat(report['calculated_at_utc'])
    if calculated.tzinfo is None:
        raise ValueError('Calculation timestamp must specify UTC')
    calculated = calculated.astimezone(timezone.utc).replace(tzinfo=None)
    seen, rows = set(), []
    for result in results:
        aid = str(result['account_id'])
        if aid in seen or result['calculation_run_id'] != run:
            raise ValueError('Duplicate account or mixed calculation runs')
        seen.add(aid)
        var = Decimal(str(result['var95_usd'])).quantize(PRECISION)
        vol = Decimal(str(result['volatility_usd'])).quantize(PRECISION)
        if not var.is_finite() or not vol.is_finite() or var > 0 or vol < 0:
            raise ValueError('Invalid VaR/volatility result')
        if not 60 <= result['observations'] <= 252:
            raise ValueError('Invalid observation count')
        if result['sample_start'] > result['sample_end']:
            raise ValueError('Inverted sample dates')
        if not result['products'] or not result['history_runs']:
            raise ValueError('Result lacks product/source coverage')
        stamp = result['positions_asof']
        rows.append((aid, result['account_name'], var, vol, result['observations'],
                     result['sample_start'], result['sample_end'], json.dumps(result['products']),
                     json.dumps(result['history_runs']), datetime.fromisoformat(stamp) if stamp else None,
                     calculated, run, json.dumps(result['metadata'], allow_nan=False)))
    return rows


def verify_rows(actual, expected):
    """Verify exact six-decimal amounts and coverage after MySQL JSON conversion."""
    if len(actual) != len(expected):
        raise ValueError('Destination readback row count mismatch')
    by_id = {str(row[0]): row for row in expected}
    for row in actual:
        other = by_id.pop(str(row[0]), None)
        if other is None:
            raise ValueError('Unexpected account in destination')
        for i in (1, 2, 3, 4, 9, 10, 11):
            if row[i] != other[i]:
                raise ValueError('Destination value mismatch for account ' + str(row[0]))
        for i in (5, 6):
            if str(row[i]) != str(other[i]):
                raise ValueError('Destination sample date mismatch')
        for i in (7, 8):
            if json.loads(row[i]) != json.loads(other[i]):
                raise ValueError('Destination product/history coverage mismatch')
        # MySQL can change the last binary digits of JSON floating-point
        # metadata. Monetary amounts above are stored/verified as DECIMAL.
        meta = json.loads(row[12])
        expected_meta = json.loads(other[12])
        for key in ('model', 'currency', 'fx_risk_modelled', 'positions_asof_timezone'):
            if meta.get(key) != expected_meta.get(key):
                raise ValueError('Destination model metadata mismatch')


def replace_snapshot(conn, table, report):
    rows = db_rows(report)  # Validate completely before DELETE.
    name = table_name(table)
    conn.rollback()
    conn.start_transaction()
    q = conn.cursor()
    try:
        q.execute(f'SELECT calculated_at_utc FROM {name} LIMIT 1 FOR UPDATE')
        previous = q.fetchone()
        incoming = datetime.fromisoformat(report['calculated_at_utc']).astimezone(timezone.utc).replace(tzinfo=None)
        if previous and previous[0] > incoming:
            raise ValueError('A newer snapshot is already published')
        q.execute(f'DELETE FROM {name}')
        if rows:
            placeholders = ','.join(['%s'] * len(FIELDS))
            q.executemany(f'INSERT INTO {name} ({",".join(FIELDS)}) VALUES ({placeholders})', rows)
            if q.rowcount != len(rows):
                raise ValueError('Unexpected inserted row count')
        q.execute(f'SELECT {",".join(FIELDS)} FROM {name}')
        verify_rows(q.fetchall(), rows)
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        q.close()
    return len(rows)


def publish(report, config_path):
    config, table = load_destination(config_path)
    conn = mysql.connector.connect(**config, connection_timeout=15)
    q = conn.cursor()
    lock = 'var95:' + hashlib.sha256((config['database'] + '.' + table).encode()).hexdigest()[:40]
    acquired = False
    try:
        q.execute('SELECT GET_LOCK(%s,0)', (lock,))
        acquired = q.fetchone() == (1,)
        if not acquired:
            raise ValueError('Another account VaR database publication is active')
        prepare_table(conn, table)
        count = replace_snapshot(conn, table, report)
        receipt = {'database': config['database'], 'table': table, 'rows': count,
                   'calculation_run_id': report['calculation_run_id'], 'status': 'verified'}
        save_json(OUT/'publication.json', receipt)
        return receipt
    finally:
        if acquired:
            q.execute('SELECT RELEASE_LOCK(%s)', (lock,)); q.fetchone()
        q.close(); conn.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', type=Path, default=ROOT/'var_results_db.local.json')
    parser.add_argument('--apply', action='store_true')
    parser.add_argument('--loop', action='store_true')
    parser.add_argument('--interval', type=float, default=60)
    args = parser.parse_args()
    if args.interval < 1:
        parser.error('--interval must be positive')
    engine = AccountVarEngine()
    while True:
        started = time.monotonic()
        try:
            report = engine.calculate()
            receipt = publish(report, args.config) if args.apply else None
            if receipt:
                report['destination_written'] = True
                save_json(OUT/'latest.json', report)
            print(json.dumps({'calculated_at_utc': report['calculated_at_utc'],
                              'eligible_accounts': report['eligible_accounts'],
                              'skipped_accounts': len(report['skipped_accounts']),
                              'publication': receipt}, indent=2), flush=True)
        except KeyboardInterrupt:
            break
        except Exception as exc:
            if not args.loop:
                raise
            # Avoid connection exceptions containing destination usernames or
            # credentials in unattended logs. Failure never replaces data.
            print('Account VaR update failed: ' + type(exc).__name__ + '; previous snapshot retained', flush=True)
        if not args.loop:
            break
        time.sleep(max(1, args.interval-(time.monotonic()-started)))


if __name__ == '__main__':
    main()
