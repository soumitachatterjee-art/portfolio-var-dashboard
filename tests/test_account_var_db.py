from copy import deepcopy
from datetime import datetime
from decimal import Decimal
import unittest
from unittest.mock import Mock

from account_var_db import db_rows, prepare_table, replace_snapshot, table_name


def report(aid='1',time='2026-12-07T12:00:00+00:00'):
    row={'account_id':aid,'account_name':'TEST'+aid,'var95_usd':-123.4567891,'volatility_usd':75.049720,
         'observations':252,'sample_start':'2025-11-10','sample_end':'2026-11-23',
         'products':['FF'],'history_runs':{'FF':'base'},'positions_asof':None,'calculated_at_utc':time,
         'calculation_run_id':'00000000-0000-0000-0000-000000000001',
         'metadata':{'model':'log','currency':'USD','fx_risk_modelled':False,'positions_asof_timezone':'source_database_unspecified'}}
    return {'results':[row],'eligible_accounts':1,'source_accounts':1,'skipped_accounts':[],
            'calculated_at_utc':time,'calculation_run_id':row['calculation_run_id']}


class FakeCursor:
    def __init__(self,conn):self.conn=conn;self.result=[];self.rowcount=0
    def execute(self,sql,params=None):
        if sql.startswith('SELECT calculated_at_utc'):
            self.result=[(self.conn.working[0][10],)] if self.conn.working else []
        elif sql.startswith('DELETE'):self.conn.working=[]
        elif sql.startswith('SELECT'):self.result=list(self.conn.working)
    def fetchone(self):return self.result[0] if self.result else None
    def fetchall(self):return self.result
    def executemany(self,sql,rows):
        if self.conn.fail:raise RuntimeError('Simulated insert failure')
        self.conn.working=list(rows);self.rowcount=len(rows)
    def close(self):pass


class FakeConnection:
    def __init__(self,rows,fail=False):self.rows=list(rows);self.working=list(rows);self.fail=fail
    def cursor(self):return FakeCursor(self)
    def rollback(self):self.working=list(self.rows)
    def start_transaction(self):pass
    def commit(self):self.rows=list(self.working)


class AccountDatabaseTests(unittest.TestCase):
    def test_money_is_numeric_decimal_and_not_formatted_text(self):
        rows=db_rows(report())
        self.assertEqual(rows[0][2],Decimal('-123.456789'))

    def test_unsafe_table_name_is_rejected(self):
        for value in ['x; DROP TABLE x','schema.table','`table`','']:
            with self.assertRaises(ValueError):table_name(value)

    def test_duplicate_or_partial_batch_is_rejected_before_delete(self):
        r=report();r['source_accounts']=2
        conn=Mock()
        with self.assertRaises(ValueError):replace_snapshot(conn,'account_var95',r)
        conn.cursor.assert_not_called()
        r=report();r['results']*=2;r['eligible_accounts']=2;r['source_accounts']=2
        with self.assertRaises(ValueError):db_rows(r)

    def test_transaction_replaces_snapshot_and_removes_old_accounts(self):
        old=db_rows(report('old',time='2026-12-07T11:00:00+00:00'))
        conn=FakeConnection(old)
        replace_snapshot(conn,'account_var95',report('new'))
        self.assertEqual([r[0] for r in conn.rows],['new'])

    def test_failed_insert_keeps_previous_snapshot(self):
        old=db_rows(report('old',time='2026-12-07T11:00:00+00:00'))
        conn=FakeConnection(old,fail=True)
        with self.assertRaises(RuntimeError):replace_snapshot(conn,'account_var95',report('new'))
        self.assertEqual(conn.rows,old)

    def test_older_calculation_cannot_overwrite_newer_snapshot(self):
        old=db_rows(report('old',time='2026-12-07T13:00:00+00:00'))
        conn=FakeConnection(old)
        with self.assertRaisesRegex(ValueError,'newer snapshot'):replace_snapshot(conn,'account_var95',report('new'))
        self.assertEqual(conn.rows,old)

    def test_writer_refuses_unowned_existing_table(self):
        conn=Mock();q=conn.cursor.return_value;q.fetchone.return_value=('InnoDB','unrelated project table')
        with self.assertRaisesRegex(ValueError,'not owned'):prepare_table(conn,'account_var95')
        self.assertFalse(any('DELETE' in str(call) for call in q.execute.call_args_list))


if __name__=='__main__':unittest.main()
