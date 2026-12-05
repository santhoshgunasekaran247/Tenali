"""Committed borrowing GL tests, only on the owned disposable PostgreSQL cluster."""
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from decimal import Decimal
import os
import time
import unittest
from threading import Barrier, Event
from unittest.mock import patch
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

import test_borrowing_gl_review_postgres as support

RAW = os.environ.get("BORROWING_GL_TEST_URL")
DAY = date(2026, 1, 2)


@unittest.skipUnless(RAW, "Run with run_borrowing_gl_posting_isolated.py")
class BorrowingGLPostingPostgresTests(unittest.TestCase):
    session = support.BorrowingGLReviewPostgresTests.session
    revision_target = "078_borrowing_gl_posting"

    @classmethod
    def setUpClass(cls):
        support.BorrowingGLReviewPostgresTests.setUpClass.__func__(cls)
        try:
            from alembic import command
            from alembic.config import Config
            cfg = Config(str(support.ROOT / "api" / "alembic.ini"))
            cfg.set_main_option("script_location", str(support.ROOT / "api" / "alembic"))
            if os.environ.get("DATABASE_URL") != RAW:
                raise RuntimeError("DATABASE_URL changed before migration")
            command.upgrade(cfg, cls.revision_target)
            with cls.engine.connect() as conn:
                if conn.execute(text("select version_num from alembic_version")).scalar_one() != cls.revision_target:
                    raise RuntimeError(f"Expected migration {cls.revision_target}")
            from app.services import borrowing_gl, cash_gl
            from app.services.settlements_service import SettlementsService
            from app.services.accounts_service import AccountsService
            from app.schemas.settlements import BorrowingEntryCreate
            from app.schemas.accounts import TransactionReverseCreate
            cls.borrowing_gl, cls.cash_gl = borrowing_gl, cash_gl
            cls.SettlementsService, cls.AccountsService = SettlementsService, AccountsService
            cls.BorrowingEntryCreate, cls.TransactionReverseCreate = BorrowingEntryCreate, TransactionReverseCreate
        except BaseException:
            support.BorrowingGLReviewPostgresTests.tearDownClass.__func__(cls)
            raise

    @classmethod
    def tearDownClass(cls):
        support.BorrowingGLReviewPostgresTests.tearDownClass.__func__(cls)

    def setUp(self):
        support.BorrowingGLReviewPostgresTests.setUp(self)
        self.bank, self.cash_ledger = uuid4(), uuid4()
        flags = patch.dict(os.environ, {
            "TENALI_GENERAL_LEDGER_ENABLED": "true", "TENALI_CASH_GL_ENABLED": "true",
            "TENALI_BORROWING_GL_ENABLED": "true", "TENALI_BORROWING_GL_REVIEW_ENABLED": "true",
            "TENALI_CASH_GL_TEST_COMPANY_IDS": str(self.company),
            "TENALI_BORROWING_GL_TEST_COMPANY_IDS": str(self.company),
        })
        flags.start()
        self.addCleanup(flags.stop)
        with self.engine.begin() as conn:
            conn.execute(text("insert into accounts(id,company_id,nickname,account_type) values(:a,:c,'Bank','bank')"),
                         {"a": self.bank, "c": self.company})
            conn.execute(text("""insert into gl_accounts(id,company_id,code,name,account_type)
                values(:id,:company,'BANK','Bank','asset')"""), {"id": self.cash_ledger, "company": self.company})
            conn.execute(text("insert into borrowing_gl_test_allowlist(company_id,reason) values(:c,'Disposable test')"),
                         {"c": self.company})
        with self.session() as db:
            self.cash_gl.set_mapping(db, self.company, self.bank, self.cash_ledger)
            self.cash_gl.activate(db, self.company, "NEW TEST TENANT")
            for side, ledger in (("asset", self.asset), ("liability", self.liability)):
                reviewed = self.review.record_review(db, self.party, ledger, side, "Explicit test mapping")
                self.borrowing_gl.add_mapping(db, self.company, reviewed["id"])
            self.borrowing_gl.activate(db, self.company, "NEW TEST TENANT")

    def payload(self, direction="borrow", amount="100", key=None, **changes):
        values = dict(party_id=self.party, direction=direction, amount=Decimal(amount), transaction_date=DAY,
                      account_id=self.bank, idempotency_key=key or str(uuid4()))
        values.update(changes)
        return self.BorrowingEntryCreate(**values)

    def create(self, payload):
        with self.session() as db:
            return self.SettlementsService(db).create_borrowing(str(self.company), payload, commit=False)

    def transaction_id(self, borrowing_id):
        with self.engine.connect() as conn:
            return conn.execute(text("select source_transaction_id from borrowings where id=:id"),
                                {"id": borrowing_id}).scalar_one()

    def reverse(self, borrowing_id):
        transaction = self.transaction_id(borrowing_id)
        with self.session() as db:
            return self.AccountsService(db).reverse_transaction(
                str(transaction), str(self.company), self.TransactionReverseCreate(transaction_date=DAY), commit=False)

    def test_cash_mapping_reports_frozen_after_borrowing_activation(self):
        from app.api.routes.cash_gl import MappingInput, map_account

        other = uuid4()
        with self.engine.begin() as conn:
            conn.execute(text("""insert into gl_accounts(id,company_id,code,name,account_type)
                values(:id,:company,'BANK2','Bank 2','asset')"""), {"id": other, "company": self.company})
        with self.session() as db:
            with self.assertRaises(HTTPException) as error:
                map_account(self.bank, MappingInput(ledger_account_id=other), db)
            self.assertEqual(error.exception.status_code, 409)
            self.assertIn("frozen", error.exception.detail.lower())
        with self.session() as db:
            self.assertEqual(db.execute(text("""select ledger_account_id from cash_gl_mappings
                where company_id=:company and account_id=:account"""),
                {"company": self.company, "account": self.bank}).scalar_one(), self.cash_ledger)

    def test_four_directions_and_exact_reversals(self):
        cases = [
            ("borrow", "100", self.cash_ledger, self.liability),
            ("repay", "30", self.liability, self.cash_ledger),
            ("lend", "50", self.asset, self.cash_ledger),
            ("collect", "20", self.cash_ledger, self.asset),
        ]
        created = []
        for direction, amount, debit, credit in cases:
            result = self.create(self.payload(direction, amount))
            created.append(result["id"])
            with self.engine.connect() as conn:
                lines = conn.execute(text("""select l.account_id,l.debit,l.credit from borrowings b
                    join account_transactions t on t.id=b.source_transaction_id and t.company_id=b.company_id
                    join gl_lines l on l.voucher_id=t.cash_gl_voucher_id and l.company_id=t.company_id
                    where b.id=:id order by l.line_no"""), {"id": result["id"]}).all()
                self.assertEqual(lines, [(debit, Decimal(amount), 0), (credit, 0, Decimal(amount))])
        with self.assertRaises(HTTPException):
            self.reverse(created[0])
        for index in (1, 0, 3, 2):
            outcome = self.reverse(created[index])
            with self.engine.connect() as conn:
                rows = conn.execute(text("""select v.reversal_of,l.account_id,l.debit,l.credit
                    from account_transactions t join gl_vouchers v on v.id=t.cash_gl_voucher_id
                    join gl_lines l on l.voucher_id=v.id where t.id=:id order by l.line_no"""),
                    {"id": outcome["reversal_transaction"]["id"]}).all()
                original = conn.execute(text("""select t.cash_gl_voucher_id,l.account_id,l.credit,l.debit
                    from borrowings b join account_transactions t on t.id=b.source_transaction_id
                    join gl_lines l on l.voucher_id=t.cash_gl_voucher_id
                    where b.id=:id order by l.line_no"""), {"id": created[index]}).all()
                self.assertEqual(rows, original)

    def test_concurrent_repayment_cap_and_replay(self):
        self.create(self.payload())
        gate = Barrier(2, timeout=15)
        def repay(_):
            gate.wait()
            try:
                self.create(self.payload("repay", "60"))
                return 201
            except HTTPException as error:
                return error.status_code
        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertEqual(sorted(pool.map(repay, range(2))), [201, 422])
        key = str(uuid4())
        payload = self.payload("lend", "25", key)
        gate = Barrier(2, timeout=15)
        def replay(_):
            gate.wait()
            return self.create(payload)
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(replay, range(2)))
        self.assertEqual(str(results[0]["id"]), str(results[1]["id"]))
        with self.engine.connect() as conn:
            self.assertEqual(conn.execute(text("""select count(*) from borrowings
                where company_id=:company and borrowing_gl_key=:key"""),
                {"company": self.company, "key": key}).scalar_one(), 1)
        with self.assertRaises(HTTPException) as error:
            self.create(self.payload("lend", "26", key))
        self.assertEqual(error.exception.status_code, 409)

    def test_concurrent_collections_are_capped(self):
        self.create(self.payload("lend", "100"))
        gate = Barrier(2, timeout=15)
        def collect(_):
            gate.wait()
            try:
                self.create(self.payload("collect", "60"))
                return 201
            except HTTPException as error:
                return error.status_code
        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertEqual(sorted(pool.map(collect, range(2))), [201, 422])

    def test_concurrent_reversal_replays_exactly_once(self):
        original = self.create(self.payload())
        gate = Barrier(2, timeout=15)
        def reverse(_):
            gate.wait()
            return self.reverse(original["id"])
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(reverse, range(2)))
        self.assertEqual(str(results[0]["reversal_transaction"]["id"]),
                         str(results[1]["reversal_transaction"]["id"]))
        with self.engine.connect() as conn:
            self.assertEqual(conn.execute(text("""select count(*) from account_transactions
                where company_id=:c and reversal_of_transaction_id=:t"""),
                {"c": self.company, "t": self.transaction_id(original["id"])}).scalar_one(), 1)

    def test_rollback_restores_balance_and_no_source_or_voucher(self):
        payload = self.payload()
        with self.session() as db:
            result = self.SettlementsService(db).create_borrowing(str(self.company), payload, commit=False)
            db.rollback()
        with self.engine.connect() as conn:
            self.assertEqual(conn.execute(text("select count(*) from borrowings where id=:id"),
                                          {"id": result["id"]}).scalar_one(), 0)
            self.assertEqual(conn.execute(text("select count(*) from gl_vouchers where company_id=:c"),
                                          {"c": self.company}).scalar_one(), 0)
            self.assertEqual(conn.execute(text("""select balance from borrowing_gl_balances
                where company_id=:c and party_id=:p and side='liability'"""),
                {"c": self.company, "p": self.party}).scalar_one(), 0)

    def test_failed_voucher_post_rolls_back_borrowing_and_cap(self):
        with patch.object(self.borrowing_gl.general_ledger, "post_voucher",
                          side_effect=HTTPException(422, "Forced voucher failure")):
            with self.assertRaises(HTTPException):
                self.create(self.payload())
        with self.engine.connect() as conn:
            self.assertEqual(conn.execute(text("select count(*) from borrowings where company_id=:c"),
                                          {"c": self.company}).scalar_one(), 0)
            self.assertEqual(conn.execute(text("select count(*) from account_transactions where company_id=:c"),
                                          {"c": self.company}).scalar_one(), 0)
            self.assertEqual(conn.execute(text("""select balance from borrowing_gl_balances
                where company_id=:c and party_id=:p and side='liability'"""),
                {"c": self.company, "p": self.party}).scalar_one(), 0)

    def test_flags_off_and_direct_mutations_fail_closed(self):
        payload = self.payload()
        result = self.create(payload)
        source = self.transaction_id(result["id"])
        with patch.dict(os.environ, {"TENALI_BORROWING_GL_ENABLED": ""}):
            with self.assertRaises(HTTPException) as error:
                self.create(self.payload())
            self.assertEqual(error.exception.status_code, 503)
            with self.assertRaises(HTTPException):
                self.reverse(result["id"])
        with patch.dict(os.environ, {"TENALI_BORROWING_GL_ENABLED": "", "TENALI_CASH_GL_ENABLED": ""}):
            with self.assertRaises(HTTPException) as error:
                self.reverse(result["id"])
            self.assertEqual(error.exception.status_code, 503)
        with self.session() as db:
            for statement, values in (
                ("delete from borrowings where id=:id", {"id": result["id"]}),
                ("update borrowings set amount=1 where id=:id", {"id": result["id"]}),
                ("delete from account_transactions where id=:id", {"id": source}),
                ("update companies set borrowing_gl_active=false where id=:id", {"id": self.company}),
                ("update accounts set account_type='card' where id=:id", {"id": self.bank}),
                ("update gl_accounts set is_active=false where id=:id", {"id": self.liability}),
                ("update borrowing_gl_balances set balance=0 where company_id=:id", {"id": self.company}),
                ("delete from posting_requests where operation='borrowing_gl' and request_key=:id",
                 {"id": payload.idempotency_key}),
                ("update posting_requests set response='{}'::jsonb where operation='borrowing_gl' and request_key=:id",
                 {"id": payload.idempotency_key}),
            ):
                with self.subTest(statement=statement), self.assertRaises(DBAPIError):
                    with db.begin_nested():
                        db.execute(text(statement), values)
        with self.engine.begin() as conn:
            for statement in (
                "delete from borrowing_gl_activation where company_id=:id",
                "update borrowing_gl_mappings set ledger_account_id=ledger_account_id where company_id=:id",
                "delete from borrowing_gl_mappings where company_id=:id",
            ):
                with self.subTest(statement=statement), self.assertRaises(DBAPIError):
                    with conn.begin_nested():
                        conn.execute(text(statement), {"id": self.company})

    def test_removed_test_allowlist_fails_closed(self):
        original = self.create(self.payload())
        with patch.dict(os.environ, {"TENALI_BORROWING_GL_TEST_COMPANY_IDS": ""}):
            with self.assertRaises(HTTPException) as error:
                self.create(self.payload())
            self.assertEqual(error.exception.status_code, 503)
            with self.assertRaises(HTTPException) as error:
                self.reverse(original["id"])
            self.assertEqual(error.exception.status_code, 503)
        with self.engine.begin() as conn:
            conn.execute(text("delete from borrowing_gl_test_allowlist where company_id=:c"),
                         {"c": self.company})
        with self.assertRaises(HTTPException) as error:
            self.create(self.payload())
        self.assertEqual(error.exception.status_code, 503)
        with self.assertRaises(HTTPException) as error:
            self.reverse(original["id"])
        self.assertEqual(error.exception.status_code, 503)

    def test_business_payment_and_deletion_paths_remain_blocked_with_flags_off(self):
        from app.schemas.accounts import BusinessPaymentCreate
        from app.services.transaction_deletion import TransactionDeletionService
        original = self.create(self.payload())
        source = self.transaction_id(original["id"])
        payment = BusinessPaymentCreate(from_account_id=self.bank, amount=Decimal("1"),
                                        purpose="expense", transaction_date=DAY)
        with self.session() as db, self.assertRaises(HTTPException) as error:
            self.AccountsService(db).create_business_payment(str(self.company), payment, commit=False)
        self.assertEqual(error.exception.status_code, 422)
        with patch.dict(os.environ, {"TENALI_BORROWING_GL_ENABLED": "", "TENALI_CASH_GL_ENABLED": ""}):
            with self.session() as db, self.assertRaises(HTTPException) as error:
                self.AccountsService(db).create_business_payment(str(self.company), payment, commit=False)
            self.assertEqual(error.exception.status_code, 503)
            with self.session() as db:
                deletion = TransactionDeletionService(db, str(self.company))
                for kind, record in (("account_transaction", str(source)), ("all", None)):
                    preview = deletion.preview(kind, record, cascade=True)
                    self.assertTrue(preview["blockers"], kind)

    def test_tenant_isolation_and_backdating_fail(self):
        with self.assertRaises(HTTPException):
            self.create(self.payload(party_id=self.other_party))
        self.create(self.payload())
        with self.assertRaises(HTTPException):
            self.create(self.payload("borrow", "10", transaction_date=date(2026, 1, 1)))

    def test_staff_cannot_spoof_admin_for_configuration(self):
        with self.session(actor=self.staff, role="owner") as db:
            for operation in (lambda: self.borrowing_gl.status(db, self.company),
                              lambda: self.borrowing_gl.activate(db, self.company, "NEW TEST TENANT")):
                with self.assertRaises(HTTPException) as error:
                    operation()
                self.assertEqual(error.exception.status_code, 403)

    def test_database_rejects_unlinked_source_and_manual_party_voucher(self):
        from app.schemas.general_ledger import LedgerLine, VoucherCreate
        from app.services import general_ledger

        with self.session() as db:
            with self.assertRaises(DBAPIError):
                with db.begin_nested():
                    db.execute(text("""insert into borrowings(company_id,party_id,direction,amount,
                        transaction_date,account_id,borrowing_gl_key,borrowing_gl_hash)
                        values(:c,:p,'borrow',1,:day,:account,:key,:hash)"""),
                        {"c": self.company, "p": self.party, "day": DAY, "account": self.bank,
                         "key": str(uuid4()), "hash": "a" * 64})
                    db.execute(text("set constraints all immediate"))
            with self.assertRaises(DBAPIError):
                with db.begin_nested():
                    general_ledger.post_voucher(db, self.company, VoucherCreate(
                        voucher_date=DAY, description="Not a borrowing", source_type="manual",
                        source_id=str(uuid4()), lines=[LedgerLine(account_id=self.liability, debit="1"),
                                                       LedgerLine(account_id=self.cash_ledger, credit="1")]))
        with self.engine.connect() as conn:
            self.assertEqual(conn.execute(text("""select balance from borrowing_gl_balances
                where company_id=:c and party_id=:p and side='liability'"""),
                {"c": self.company, "p": self.party}).scalar_one(), 0)

    def test_database_enforces_cap_and_reserves_party_ledgers(self):
        self.create(self.payload())
        with self.session() as db:
            with self.assertRaises(DBAPIError) as error:
                with db.begin_nested():
                    db.execute(text("""insert into borrowings(company_id,party_id,direction,amount,
                        transaction_date,account_id,borrowing_gl_key,borrowing_gl_hash)
                        values(:c,:p,'repay',101,:day,:account,:key,:hash)"""),
                        {"c": self.company, "p": self.party, "day": DAY, "account": self.bank,
                         "key": str(uuid4()), "hash": "b" * 64})
            self.assertIn("cap exceeded", error.exception.orig.diag.message_primary)
            for name in (self.asset, self.liability):
                with self.assertRaises(HTTPException) as error:
                    self.cash_gl._counterpart(db, str(self.company), name)
                self.assertIn("reserved", error.exception.detail)
            choice_ids = {row["id"] for row in self.cash_gl.counterparts(db, self.company)["items"]}
            self.assertNotIn(self.liability, choice_ids)
            self.assertNotIn(self.asset, choice_ids)
        with patch.dict(os.environ, {"TENALI_BORROWING_GL_ENABLED": ""}):
            with self.session() as db, self.assertRaises(HTTPException):
                self.cash_gl._counterpart(db, str(self.company), self.liability)

    def test_requires_idempotency_and_explicit_cash_transaction(self):
        with self.assertRaises(HTTPException) as error:
            self.create(self.payload(idempotency_key=None))
        self.assertEqual(error.exception.status_code, 422)
        with self.assertRaises(HTTPException) as error:
            self.create(self.payload(create_account_transaction=False))
        self.assertEqual(error.exception.status_code, 422)

    def test_large_decimal_amount_remains_exact_on_post_and_retry(self):
        payload = self.payload(amount="999999999999.99")
        original = self.create(payload)
        replay = self.create(payload)
        self.assertEqual(str(original["id"]), str(replay["id"]))
        self.assertEqual(Decimal(str(replay["amount"])), Decimal("999999999999.99"))
        with self.engine.connect() as conn:
            amount = conn.execute(text("""select b.amount from borrowings b where b.id=:id"""),
                                  {"id": original["id"]}).scalar_one()
            self.assertEqual(amount, Decimal("999999999999.99"))

    def test_manual_cash_posting_and_reversal_still_work(self):
        from app.schemas.accounts import AccountTransactionCreate
        expense = uuid4()
        with self.engine.begin() as conn:
            conn.execute(text("""insert into gl_accounts(id,company_id,code,name,account_type)
                values(:id,:company,'EX','Expense','expense')"""), {"id": expense, "company": self.company})
        with self.session() as db:
            result = self.AccountsService(db).create_transaction(str(self.company), AccountTransactionCreate(
                from_account_id=self.bank, counterpart_ledger_account_id=expense,
                amount=Decimal("3.00"), transaction_date=DAY), commit=False)
        with self.session() as db:
            reversal = self.AccountsService(db).reverse_transaction(
                str(result["id"]), str(self.company), self.TransactionReverseCreate(transaction_date=DAY), commit=False)
            self.assertIsNotNone(reversal["reversal_transaction"]["id"])

    def test_flag_shutdown_rejects_linked_manual_and_borrowing_reversals_before_staging(self):
        from app.schemas.accounts import AccountTransactionCreate
        expense = uuid4()
        with self.engine.begin() as conn:
            conn.execute(text("""insert into gl_accounts(id,company_id,code,name,account_type)
                values(:id,:company,'EX','Expense','expense')"""), {"id": expense, "company": self.company})
        with self.session() as db:
            manual = self.AccountsService(db).create_transaction(str(self.company), AccountTransactionCreate(
                from_account_id=self.bank, counterpart_ledger_account_id=expense,
                amount=Decimal("3.00"), transaction_date=DAY), commit=False)
        borrowing = self.create(self.payload())
        transactions = [manual["id"], self.transaction_id(borrowing["id"])]
        for flag in ("TENALI_CASH_GL_ENABLED", "TENALI_GENERAL_LEDGER_ENABLED"):
            with patch.dict(os.environ, {flag: ""}):
                for transaction in transactions:
                    with self.session() as db:
                        with self.assertRaises(HTTPException) as error:
                            self.AccountsService(db).reverse_transaction(
                                str(transaction), str(self.company),
                                self.TransactionReverseCreate(transaction_date=DAY), commit=False)
                        self.assertEqual(error.exception.status_code, 503)
                        self.assertEqual(db.execute(text("""select count(*) from account_transactions
                            where company_id=:company and reversal_of_transaction_id=:id"""),
                            {"company": self.company, "id": transaction}).scalar_one(), 0)

    def test_legacy_borrowing_and_reversal_when_flags_are_off(self):
        company, actor, party, bank = (uuid4() for _ in range(4))
        with self.engine.begin() as conn:
            conn.execute(text("insert into companies(id,company_name) values(:id,'Legacy tenant')"), {"id": company})
            conn.execute(text("""insert into tenant_users(id,company_id,email,display_name,password_hash)
                values(:id,:c,:email,'Legacy owner','test')"""),
                {"id": actor, "c": company, "email": f"{actor}@example.invalid"})
            conn.execute(text("insert into tenant_memberships(company_id,user_id,role) values(:c,:u,'owner')"),
                         {"c": company, "u": actor})
            conn.execute(text("insert into parties(id,company_id,party_type,legal_name) values(:p,:c,'vendor','Party')"),
                         {"p": party, "c": company})
            conn.execute(text("""insert into stores(company_id,code,name,kind,holds_stock,is_default)
                values(:c,'MAIN','Main','offline',true,true)"""), {"c": company})
            conn.execute(text("insert into accounts(id,company_id,nickname,account_type) values(:a,:c,'Bank','bank')"),
                         {"a": bank, "c": company})
        with patch.dict(os.environ, {"TENALI_BORROWING_GL_ENABLED": "", "TENALI_CASH_GL_ENABLED": ""}):
            with self.session(company, actor) as db:
                result = self.SettlementsService(db).create_borrowing(str(company), self.BorrowingEntryCreate(
                    party_id=party, direction="borrow", amount=Decimal("10"), account_id=bank,
                    transaction_date=DAY), commit=False)
            with self.session(company, actor) as db:
                source = db.execute(text("select source_transaction_id from borrowings where id=:id"),
                                    {"id": result["id"]}).scalar_one()
                reversal = self.AccountsService(db).reverse_transaction(
                    str(source), str(company), self.TransactionReverseCreate(transaction_date=DAY), commit=False)
                self.assertIsNotNone(reversal["reversal_transaction"]["id"])
        with self.engine.connect() as conn:
            self.assertEqual(conn.execute(text("select count(*) from gl_vouchers where company_id=:c"),
                                          {"c": company}).scalar_one(), 0)

    def test_close_waits_for_post_and_then_blocks_new_entries(self):
        from app.schemas.accounts import PeriodLockCreate, PeriodLockReopen

        started = Event()
        def close():
            with self.session() as db:
                started.set()
                return self.AccountsService(db).close_period(
                    str(self.company), PeriodLockCreate(period_start=DAY, period_end=DAY))
        with ThreadPoolExecutor(max_workers=1) as pool:
            with self.session() as db:
                self.SettlementsService(db).create_borrowing(str(self.company), self.payload(), commit=False)
                future = pool.submit(close)
                self.assertTrue(started.wait(5))
                self.assertFalse(future.done())
            period = future.result(timeout=15)
        with self.assertRaises(HTTPException):
            self.create(self.payload())
        with self.session() as db:
            self.AccountsService(db).reopen_period(str(period["id"]), str(self.company), PeriodLockReopen())
        self.create(self.payload())

    def test_direct_period_write_waits_for_post(self):
        started = Event()
        def direct_close():
            with self.session() as db:
                started.set()
                db.execute(text("""insert into accounting_period_locks(company_id,period_start,period_end)
                    values(:c,:day,:day)"""), {"c": self.company, "day": DAY})
        with ThreadPoolExecutor(max_workers=1) as pool:
            with self.session() as db:
                self.SettlementsService(db).create_borrowing(str(self.company), self.payload(), commit=False)
                future = pool.submit(direct_close)
                self.assertTrue(started.wait(5))
                time.sleep(0.1)
                self.assertFalse(future.done())
            future.result(timeout=15)
        with self.assertRaises(HTTPException):
            self.create(self.payload())

    def pending_tenant(self, *, allowlisted=True):
        company, actor, party, bank, bank_gl, liability = (uuid4() for _ in range(6))
        with self.engine.begin() as conn:
            conn.execute(text("insert into companies(id,company_name) values(:c,'Pending test')"), {"c": company})
            conn.execute(text("""insert into tenant_users(id,company_id,email,display_name,password_hash)
                values(:u,:c,:email,'Test owner','test')"""),
                {"u": actor, "c": company, "email": f"{actor}@example.invalid"})
            conn.execute(text("insert into tenant_memberships(company_id,user_id,role) values(:c,:u,'owner')"),
                         {"c": company, "u": actor})
            conn.execute(text("insert into parties(id,company_id,party_type,legal_name) values(:p,:c,'vendor','Party')"),
                         {"p": party, "c": company})
            conn.execute(text("""insert into stores(company_id,code,name,kind,holds_stock,is_default)
                values(:c,'MAIN','Main','offline',true,true)"""), {"c": company})
            conn.execute(text("insert into accounts(id,company_id,nickname,account_type) values(:a,:c,'Bank','bank')"),
                         {"a": bank, "c": company})
            conn.execute(text("""insert into gl_accounts(id,company_id,code,name,account_type)
                values(:a,:c,'A','Bank','asset'),(:l,:c,'L','Liability','liability')"""),
                {"a": bank_gl, "l": liability, "c": company})
            if allowlisted:
                conn.execute(text("insert into borrowing_gl_test_allowlist(company_id,reason) values(:c,'Test only')"),
                             {"c": company})
        with patch.dict(os.environ, {"TENALI_CASH_GL_TEST_COMPANY_IDS": str(company),
                                    "TENALI_BORROWING_GL_TEST_COMPANY_IDS": str(company)}):
            with self.session(company, actor) as db:
                self.cash_gl.set_mapping(db, company, bank, bank_gl)
                self.cash_gl.activate(db, company, "NEW TEST TENANT")
                reviewed = self.review.record_review(db, party, liability, "liability", "Test review")
                self.borrowing_gl.add_mapping(db, company, reviewed["id"])
        return company, actor, party, bank

    def test_activation_waits_for_legacy_write_and_rejects_history(self):
        company, actor, party, _ = self.pending_tenant()
        started = Event()
        def activate():
            try:
                with self.session(company, actor) as db:
                    started.set()
                    self.borrowing_gl.activate(db, company, "NEW TEST TENANT")
                return 200
            except HTTPException as error:
                return error.status_code
        with patch.dict(os.environ, {"TENALI_BORROWING_GL_TEST_COMPANY_IDS": str(company)}):
            with ThreadPoolExecutor(max_workers=1) as pool:
                with self.session(company, actor) as db:
                    db.execute(text("""insert into borrowings(company_id,party_id,direction,amount,transaction_date)
                        values(:c,:p,'borrow',1,:day)"""), {"c": company, "p": party, "day": DAY})
                    future = pool.submit(activate)
                    self.assertTrue(started.wait(5))
                    time.sleep(0.1)
                    self.assertFalse(future.done())
                self.assertEqual(future.result(timeout=15), 422)
        with self.engine.connect() as conn:
            self.assertFalse(conn.execute(text("select borrowing_gl_active from companies where id=:id"),
                                          {"id": company}).scalar_one())

    def test_activation_rejects_archived_borrowing_history(self):
        company, actor, party, _ = self.pending_tenant()
        with patch.dict(os.environ, {"TENALI_BORROWING_GL_TEST_COMPANY_IDS": str(company)}):
            with self.session(company, actor) as db:
                borrowing = db.execute(text("""insert into borrowings(company_id,party_id,direction,amount,transaction_date)
                    values(:c,:p,'borrow',1,:day) returning id"""),
                    {"c": company, "p": party, "day": DAY}).scalar_one()
                batch = db.execute(text("""insert into transaction_deletions(company_id,kind,label,reason,summary,deleted_by)
                    values(:c,'account_transaction','test','test','{}'::jsonb,:actor) returning id"""),
                    {"c": company, "actor": actor}).scalar_one()
                db.execute(text("select set_config('app.deletion_batch',:id,true)"), {"id": str(batch)})
                db.execute(text("delete from borrowings where id=:id"), {"id": borrowing})
            with self.session(company, actor) as db:
                with self.assertRaises(HTTPException) as error:
                    self.borrowing_gl.activate(db, company, "NEW TEST TENANT")
                self.assertEqual(error.exception.status_code, 422)

    def test_activation_invalidates_stale_repeatable_read_and_requires_allowlist(self):
        company, actor, party, _ = self.pending_tenant()
        with patch.dict(os.environ, {"TENALI_BORROWING_GL_TEST_COMPANY_IDS": str(company)}):
            with self.engine.connect() as writer:
                transaction = writer.begin()
                writer.exec_driver_sql("set transaction isolation level repeatable read")
                writer.exec_driver_sql("set local role tenali_runtime")
                writer.execute(text("""select set_config('app.tenant_id',:company,true),
                    set_config('app.actor_user_id',:actor,true)"""),
                    {"company": str(company), "actor": str(actor)})
                writer.execute(text("select borrowing_gl_active from companies where id=:id"), {"id": company}).scalar_one()
                with self.session(company, actor) as db:
                    self.borrowing_gl.activate(db, company, "NEW TEST TENANT")
                with self.assertRaises(DBAPIError):
                    writer.execute(text("""insert into borrowings(company_id,party_id,direction,amount,transaction_date)
                        values(:c,:p,'borrow',1,:day)"""), {"c": company, "p": party, "day": DAY})
                transaction.rollback()
        other, other_actor, _, _ = self.pending_tenant(allowlisted=False)
        with patch.dict(os.environ, {"TENALI_BORROWING_GL_TEST_COMPANY_IDS": str(other)}):
            with self.session(other, other_actor) as db:
                with self.assertRaises(HTTPException) as error:
                    self.borrowing_gl.activate(db, other, "NEW TEST TENANT")
                self.assertEqual(error.exception.status_code, 403)
                with self.assertRaises(DBAPIError):
                    with db.begin_nested():
                        db.execute(text("update companies set borrowing_gl_active=true where id=:id"), {"id": other})


if __name__ == "__main__":
    unittest.main()
