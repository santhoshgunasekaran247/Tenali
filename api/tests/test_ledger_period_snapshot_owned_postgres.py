"""Ledger posting and reversal isolation on a runner-owned cluster."""
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from decimal import Decimal
import os
from queue import Queue
import time
import unittest
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

import test_borrowing_gl_review_postgres as support


@unittest.skipUnless(os.environ.get("BORROWING_GL_TEST_URL"), "Use the isolated PostgreSQL runner")
class LedgerPeriodSnapshotTests(unittest.TestCase):
    revision_target = "084_purchase_gl_payments"
    session = support.BorrowingGLReviewPostgresTests.session
    day = date(2026, 1, 2)

    @classmethod
    def setUpClass(cls):
        support.BorrowingGLReviewPostgresTests.setUpClass.__func__(cls)

    @classmethod
    def tearDownClass(cls):
        support.BorrowingGLReviewPostgresTests.tearDownClass.__func__(cls)

    def setUp(self):
        support.BorrowingGLReviewPostgresTests.setUp(self)

    def test_http_report_keeps_one_snapshot_during_concurrent_posting(self):
        from app.api.routes.general_ledger import _run_report
        from app.schemas.general_ledger import VoucherCreate
        from app.services import general_ledger, general_ledger_interface

        payload = VoucherCreate(voucher_date=self.day, description="Concurrent posting",
            source_type="test", source_id=str(uuid4()),
            lines=[{"account_id": self.asset, "debit": "10"},
                   {"account_id": self.liability, "credit": "10"}])
        with Session(self.engine) as reader:
            reader.info.update(tenant_context={"company_id": str(self.company),
                                               "user_id": str(self.owner), "role": "owner"},
                               tenali_managed_schema=True)

            def report_after_post():
                self.assertEqual(reader.execute(text("show transaction_isolation")).scalar_one(),
                                 "repeatable read")
                self.assertEqual(reader.execute(text("select count(*) from gl_vouchers")).scalar_one(), 0)
                with self.session() as writer:
                    general_ledger.post_voucher(writer, str(self.company), payload)
                return general_ledger_interface.trial_balance(
                    reader, str(self.company), self.day, all_posted=True)

            report = _run_report(reader, report_after_post)
            self.assertEqual(report["scope"]["included_posted_voucher_count"], 0)
            self.assertEqual(Decimal(report["debit_total"]), Decimal("0"))
            self.assertEqual(Decimal(report["credit_total"]), Decimal("0"))
        with self.session() as db:
            current = general_ledger_interface.trial_balance(db, str(self.company), self.day, all_posted=True)
            self.assertEqual(current["scope"]["included_posted_voucher_count"], 1)
            self.assertEqual(current["debit_total"], 10)
            self.assertEqual(current["credit_total"], 10)

    def test_post_and_reversal_reject_stale_repeatable_read_snapshot(self):
        from app.schemas.accounts import PeriodLockCreate
        from app.schemas.general_ledger import VoucherCreate, VoucherReversal
        from app.services import general_ledger
        from app.services.accounts_service import AccountsService

        payload = VoucherCreate(voucher_date=self.day, description="Opening",
            source_type="test", source_id="original",
            lines=[{"account_id": self.asset, "debit": "10"},
                   {"account_id": self.liability, "credit": "10"}])
        with self.session() as db:
            original = general_ledger.post_voucher(db, str(self.company), payload)
        with Session(self.engine) as db:
            db.connection(execution_options={"isolation_level": "REPEATABLE READ"})
            db.info.update(tenant_context={"company_id": str(self.company), "user_id": str(self.owner),
                                           "role": "owner"}, tenali_managed_schema=True)
            db.execute(text("set local role tenali_runtime"))
            db.execute(text("""select set_config('app.tenant_id',:company,true),
                set_config('app.actor_user_id',:actor,true)"""),
                {"company": str(self.company), "actor": str(self.owner)})
            db.execute(text("select count(*) from accounting_period_locks")).scalar_one()
            with self.session() as closer:
                AccountsService(closer).close_period(str(self.company),
                    PeriodLockCreate(period_start=self.day, period_end=self.day))
            for operation in ("post", "reverse"):
                with self.subTest(operation=operation):
                    with self.assertRaises(HTTPException) as error:
                        if operation == "post":
                            general_ledger.post_voucher(db, str(self.company),
                                payload.model_copy(update={"source_id": "new"}))
                        else:
                            general_ledger.reverse_voucher(db, str(self.company), original["id"],
                                VoucherReversal(voucher_date=self.day, description="Reverse",
                                                source_type="test_reverse", source_id="reverse"))
                    self.assertEqual(error.exception.status_code, 422)
                    self.assertIn("READ COMMITTED", error.exception.detail)
            db.rollback()

    def test_direct_runtime_post_waits_for_period_close(self):
        from app.services import general_ledger
        ready = Queue()
        voucher = uuid4()
        def direct_post():
            with self.session() as db:
                ready.put(db.execute(text("select pg_backend_pid()")).scalar_one())
                db.execute(text("""insert into gl_vouchers
                    (id,company_id,voucher_date,description,source_type,source_id,payload_hash)
                    values(:id,:company,:day,'Direct posting','test',:source,:hash)"""),
                    {"id": voucher, "company": self.company, "day": self.day,
                     "source": str(voucher), "hash": "a" * 64})
                db.execute(text("""insert into gl_lines(company_id,voucher_id,line_no,account_id,debit,credit)
                    values(:company,:voucher,1,:asset,10,0),(:company,:voucher,2,:liability,0,10)"""),
                    {"company": self.company, "voucher": voucher, "asset": self.asset, "liability": self.liability})
                db.execute(text("update gl_vouchers set posted=true where id=:id"), {"id": voucher})
        with self.session() as closer:
            general_ledger.lock_ledger_period(closer, str(self.company))
            blocker = closer.execute(text("select pg_backend_pid()")).scalar_one()
            closer.execute(text("""insert into accounting_period_locks(company_id,period_start,period_end,is_active)
                values(:company,:day,:day,true)"""), {"company": self.company, "day": self.day})
            with ThreadPoolExecutor(max_workers=1) as pool:
                future = pool.submit(direct_post)
                pid = ready.get(timeout=8)
                try:
                    deadline = time.monotonic() + 3
                    while time.monotonic() < deadline:
                        with self.engine.connect() as observer:
                            if blocker in observer.execute(text("select pg_blocking_pids(:pid)"),
                                                           {"pid": pid}).scalar_one():
                                break
                        time.sleep(0.02)
                    else:
                        self.fail("Direct posting did not wait for period close")
                finally:
                    closer.commit()
                with self.assertRaises(DBAPIError) as error:
                    future.result(timeout=10)
                self.assertIn("Accounting period is closed", str(error.exception))
        with self.session() as db:
            self.assertEqual(db.execute(text("select count(*) from gl_vouchers where id=:id"),
                                        {"id": voucher}).scalar_one(), 0)

    def test_direct_runtime_post_rejects_stale_snapshot(self):
        from app.schemas.accounts import PeriodLockCreate
        from app.services.accounts_service import AccountsService
        voucher = uuid4()
        with Session(self.engine) as db:
            db.connection(execution_options={"isolation_level": "REPEATABLE READ"})
            db.execute(text("set local role tenali_runtime"))
            db.execute(text("""select set_config('app.tenant_id',:company,true),
                set_config('app.actor_user_id',:actor,true)"""),
                {"company": str(self.company), "actor": str(self.owner)})
            db.execute(text("select count(*) from accounting_period_locks")).scalar_one()
            with self.session() as closer:
                AccountsService(closer).close_period(str(self.company),
                    PeriodLockCreate(period_start=self.day, period_end=self.day))
            with self.assertRaises(DBAPIError) as error:
                db.execute(text("""insert into gl_vouchers
                    (id,company_id,voucher_date,description,source_type,source_id,payload_hash)
                    values(:id,:company,:day,'Direct posting','test',:source,:hash)"""),
                    {"id": voucher, "company": self.company, "day": self.day,
                     "source": str(voucher), "hash": "a" * 64})
                db.execute(text("""insert into gl_lines(company_id,voucher_id,line_no,account_id,debit,credit)
                    values(:company,:voucher,1,:asset,10,0),(:company,:voucher,2,:liability,0,10)"""),
                    {"company": self.company, "voucher": voucher, "asset": self.asset, "liability": self.liability})
                db.execute(text("update gl_vouchers set posted=true where id=:id"), {"id": voucher})
            self.assertIn("READ COMMITTED", str(error.exception))
            db.rollback()

    def test_direct_runtime_update_waits_before_locking_voucher(self):
        from app.services import general_ledger
        voucher = uuid4()
        with self.session() as db:
            db.execute(text("""insert into gl_vouchers
                (id,company_id,voucher_date,description,source_type,source_id,payload_hash)
                values(:id,:company,:day,'Direct draft','test',:source,:hash)"""),
                {"id": voucher, "company": self.company, "day": self.day,
                 "source": str(voucher), "hash": "a" * 64})
            db.execute(text("""insert into gl_lines(company_id,voucher_id,line_no,account_id,debit,credit)
                values(:company,:voucher,1,:asset,10,0),(:company,:voucher,2,:liability,0,10)"""),
                {"company": self.company, "voucher": voucher, "asset": self.asset, "liability": self.liability})
        ready = Queue()
        def direct_post():
            with self.session() as db:
                ready.put(db.execute(text("select pg_backend_pid()")).scalar_one())
                db.execute(text("update gl_vouchers set posted=true where id=:id"), {"id": voucher})
        with self.session() as closer:
            general_ledger.lock_ledger_period(closer, str(self.company))
            blocker = closer.execute(text("select pg_backend_pid()")).scalar_one()
            closer.execute(text("""insert into accounting_period_locks(company_id,period_start,period_end,is_active)
                values(:company,:day,:day,true)"""), {"company": self.company, "day": self.day})
            with ThreadPoolExecutor(max_workers=1) as pool:
                future = pool.submit(direct_post)
                pid = ready.get(timeout=8)
                try:
                    deadline = time.monotonic() + 3
                    while time.monotonic() < deadline:
                        with self.engine.connect() as observer:
                            if blocker in observer.execute(text("select pg_blocking_pids(:pid)"),
                                                           {"pid": pid}).scalar_one():
                                break
                        time.sleep(0.02)
                    else:
                        self.fail("Direct update did not wait for period close")
                    with self.session() as observer:
                        observer.execute(text("set local lock_timeout='1s'"))
                        observer.execute(text("select id from gl_vouchers where id=:id for update"), {"id": voucher})
                finally:
                    closer.commit()
                with self.assertRaises(DBAPIError) as error:
                    future.result(timeout=10)
                self.assertIn("Accounting period is closed", str(error.exception))

    def test_direct_runtime_period_change_rejects_repeatable_read(self):
        with Session(self.engine) as db:
            db.connection(execution_options={"isolation_level": "REPEATABLE READ"})
            db.execute(text("set local role tenali_runtime"))
            db.execute(text("select set_config('app.tenant_id',:company,true)"),
                       {"company": str(self.company)})
            with self.assertRaises(DBAPIError) as error:
                db.execute(text("""insert into accounting_period_locks(company_id,period_start,period_end)
                    values(:company,:day,:day)"""), {"company": self.company, "day": self.day})
            self.assertIn("READ COMMITTED", str(error.exception))
            db.rollback()

    def test_close_and_reopen_require_read_committed(self):
        from app.schemas.accounts import PeriodLockCreate, PeriodLockReopen
        from app.services.accounts_service import AccountsService
        with self.session() as db:
            closed = AccountsService(db).close_period(str(self.company),
                PeriodLockCreate(period_start=self.day, period_end=self.day))
        with Session(self.engine) as db:
            db.connection(execution_options={"isolation_level": "REPEATABLE READ"})
            db.info.update(tenant_context={"company_id": str(self.company), "user_id": str(self.owner),
                                           "role": "owner"}, tenali_managed_schema=True)
            db.execute(text("set local role tenali_runtime"))
            db.execute(text("""select set_config('app.tenant_id',:company,true),
                set_config('app.actor_user_id',:actor,true)"""),
                {"company": str(self.company), "actor": str(self.owner)})
            for action in ("close", "reopen"):
                with self.subTest(action=action):
                    with self.assertRaises(HTTPException) as error:
                        if action == "close":
                            AccountsService(db).close_period(str(self.company),
                                PeriodLockCreate(period_start=self.day, period_end=self.day))
                        else:
                            AccountsService(db).reopen_period(str(closed["id"]), str(self.company), PeriodLockReopen())
                    self.assertEqual(error.exception.status_code, 422)
                    self.assertIn("READ COMMITTED", error.exception.detail)
            db.rollback()

    def test_direct_runtime_close_waits_for_inflight_ledger_write(self):
        ready = Queue()
        voucher = uuid4()
        def direct_close():
            with self.session() as db:
                ready.put(db.execute(text("select pg_backend_pid()")).scalar_one())
                db.execute(text("""insert into accounting_period_locks(company_id,period_start,period_end)
                    values(:company,:day,:day)"""), {"company": self.company, "day": self.day})
        with self.session() as writer:
            writer.execute(text("""insert into gl_vouchers
                (id,company_id,voucher_date,description,source_type,source_id,payload_hash)
                values(:id,:company,:day,'Direct posting','test',:source,:hash)"""),
                {"id": voucher, "company": self.company, "day": self.day,
                 "source": str(voucher), "hash": "a" * 64})
            writer.execute(text("""insert into gl_lines(company_id,voucher_id,line_no,account_id,debit,credit)
                values(:company,:voucher,1,:asset,10,0),(:company,:voucher,2,:liability,0,10)"""),
                {"company": self.company, "voucher": voucher, "asset": self.asset, "liability": self.liability})
            writer.execute(text("update gl_vouchers set posted=true where id=:id"), {"id": voucher})
            blocker = writer.execute(text("select pg_backend_pid()")).scalar_one()
            with ThreadPoolExecutor(max_workers=1) as pool:
                future = pool.submit(direct_close)
                pid = ready.get(timeout=8)
                try:
                    deadline = time.monotonic() + 3
                    while time.monotonic() < deadline:
                        with self.engine.connect() as observer:
                            if blocker in observer.execute(text("select pg_blocking_pids(:pid)"),
                                                           {"pid": pid}).scalar_one():
                                break
                        time.sleep(0.02)
                    else:
                        self.fail("Direct close did not wait for the ledger writer")
                finally:
                    writer.commit()
                future.result(timeout=10)

    def test_other_tenant_writes_do_not_wait_for_period_lock(self):
        from app.services import general_ledger
        other_asset, other_liability = uuid4(), uuid4()
        with self.engine.begin() as conn:
            conn.execute(text("""insert into gl_accounts(id,company_id,code,name,account_type)
                values(:asset,:company,'A','Asset','asset'),(:liability,:company,'L','Liability','liability')"""),
                {"company": self.other, "asset": other_asset, "liability": other_liability})
        voucher = uuid4()
        def other_post():
            with self.session(self.other) as db:
                db.execute(text("""insert into gl_vouchers
                    (id,company_id,voucher_date,description,source_type,source_id,payload_hash)
                    values(:id,:company,:day,'Other tenant','test',:source,:hash)"""),
                    {"id": voucher, "company": self.other, "day": self.day,
                     "source": str(voucher), "hash": "a" * 64})
                db.execute(text("""insert into gl_lines(company_id,voucher_id,line_no,account_id,debit,credit)
                    values(:company,:voucher,1,:asset,10,0),(:company,:voucher,2,:liability,0,10)"""),
                    {"company": self.other, "voucher": voucher, "asset": other_asset, "liability": other_liability})
                db.execute(text("update gl_vouchers set posted=true where id=:id"), {"id": voucher})
        with self.session() as holder:
            general_ledger.lock_ledger_period(holder, str(self.company))
            with ThreadPoolExecutor(max_workers=1) as pool:
                pool.submit(other_post).result(timeout=5)
        with self.session(self.other) as db:
            self.assertTrue(db.execute(text("select posted from gl_vouchers where id=:id"),
                                       {"id": voucher}).scalar_one())
