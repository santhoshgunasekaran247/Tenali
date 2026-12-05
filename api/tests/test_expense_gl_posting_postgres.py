"""Restricted expense posting tests; use only the disposable PostgreSQL runner."""
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from decimal import Decimal
import os
from threading import Barrier, Event
import time
import unittest
from unittest.mock import patch
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

import test_expense_gl_review_postgres as support


@unittest.skipUnless(os.environ.get("BORROWING_GL_TEST_URL"), "Use the isolated PostgreSQL runner")
class ExpenseGLPostingPostgresTests(unittest.TestCase):
    revision_target = support.ExpenseGLReviewPostgresTests.revision_target
    session = support.ExpenseGLReviewPostgresTests.session
    approved = support.ExpenseGLReviewPostgresTests.approved
    payload = support.ExpenseGLReviewPostgresTests.payload
    draft = support.ExpenseGLReviewPostgresTests.draft

    @classmethod
    def setUpClass(cls):
        support.ExpenseGLReviewPostgresTests.setUpClass.__func__(cls)
        try:
            from alembic import command
            from alembic.config import Config
            cfg = Config(str(support.review_support.ROOT / "api" / "alembic.ini"))
            cfg.set_main_option("script_location", str(support.review_support.ROOT / "api" / "alembic"))
            if os.environ.get("DATABASE_URL") != os.environ.get("BORROWING_GL_TEST_URL"):
                raise RuntimeError("DATABASE_URL changed before migration")
            command.upgrade(cfg, "081_expense_gl_posting")
        except BaseException:
            support.ExpenseGLReviewPostgresTests.tearDownClass.__func__(cls)
            raise

    @classmethod
    def tearDownClass(cls):
        support.ExpenseGLReviewPostgresTests.tearDownClass.__func__(cls)

    def setUp(self):
        support.ExpenseGLReviewPostgresTests.setUp(self)
        with self.engine.begin() as conn:
            conn.execute(text("update accounts set is_company_account=true where id=:id"),
                         {"id": self.bank})
        flags = patch.dict(os.environ, {"TENALI_EXPENSE_GL_ENABLED": "true"})
        flags.start()
        self.addCleanup(flags.stop)

    def post(self, draft_id):
        with self.session() as db:
            return self.expense_review.post_draft(db, draft_id)

    def test_post_replay_multiple_expenses_and_exact_reversal(self):
        from app.schemas.accounts import TransactionReverseCreate
        self.approved()
        draft = self.draft(self.payload())
        self.assertTrue(draft["posting_available"])
        gate = Barrier(2, timeout=15)
        def worker(_):
            gate.wait()
            return self.post(draft["id"])
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(worker, range(2)))
        self.assertEqual(results[0]["transaction_id"], results[1]["transaction_id"])
        self.assertEqual(sorted(row["replayed"] for row in results), [False, True])
        first = results[0]
        second = self.post(self.draft(self.payload(amount=Decimal("3.00")))["id"])
        with self.session() as db:
            rows = db.execute(text("""select l.account_id,l.debit,l.credit from gl_lines l
                where l.company_id=:company and l.voucher_id=:voucher order by l.line_no"""),
                {"company": self.company, "voucher": first["voucher_id"]}).all()
            self.assertEqual(rows, [(self.expense_ledger, Decimal("10.50"), Decimal(0)),
                                    (self.cash_ledger, Decimal(0), Decimal("10.50"))])
            reversal = self.AccountsService(db).reverse_transaction(
                str(first["transaction_id"]), str(self.company),
                TransactionReverseCreate(transaction_date=date(2026, 1, 3)), commit=False)
        with self.session() as db:
            rows = db.execute(text("""select l.account_id,l.debit,l.credit from account_transactions t
                join gl_lines l on l.company_id=t.company_id and l.voucher_id=t.cash_gl_voucher_id
                where t.company_id=:company and t.id=:id order by l.line_no"""),
                {"company": self.company, "id": reversal["reversal_transaction"]["id"]}).all()
            self.assertEqual(rows, [(self.expense_ledger, Decimal(0), Decimal("10.50")),
                                    (self.cash_ledger, Decimal("10.50"), Decimal(0))])
            self.assertEqual(db.execute(text("select count(*) from expense_gl_postings")).scalar_one(), 2)
            drafts = self.expense_review.list_drafts(db, 10)["items"]
            reversed_draft = next(item for item in drafts if item["id"] == draft["id"])
            self.assertEqual(reversed_draft["transaction_id"], first["transaction_id"])
            self.assertEqual(reversed_draft["voucher_id"], first["voucher_id"])
            self.assertTrue(reversed_draft["reversed"])
        self.assertNotEqual(first["transaction_id"], second["transaction_id"])
        self.assertTrue(self.post(draft["id"])["replayed"])

    def test_missing_draft_and_off_flag_cannot_post(self):
        with self.session() as db, self.assertRaises(HTTPException) as error:
            self.expense_review.post_draft(db, uuid4())
        self.assertEqual(error.exception.status_code, 422)
        with patch.dict(os.environ, {"TENALI_EXPENSE_GL_ENABLED": ""}), self.session() as db, \
             self.assertRaises(HTTPException) as error:
            self.expense_review.post_draft(db, uuid4())
        self.assertEqual(error.exception.status_code, 404)

    def test_flag_shutdown_rejects_linked_expense_reversal_before_staging(self):
        from app.schemas.accounts import TransactionReverseCreate
        self.approved()
        posted = self.post(self.draft(self.payload())["id"])
        for flag in ("TENALI_CASH_GL_ENABLED", "TENALI_GENERAL_LEDGER_ENABLED"):
            with patch.dict(os.environ, {flag: ""}), self.session() as db:
                with self.assertRaises(HTTPException) as error:
                    self.AccountsService(db).reverse_transaction(
                        str(posted["transaction_id"]), str(self.company),
                        TransactionReverseCreate(transaction_date=date(2026, 1, 3)), commit=False)
                self.assertEqual(error.exception.status_code, 503)
                self.assertEqual(db.execute(text("""select count(*) from account_transactions
                    where company_id=:company and reversal_of_transaction_id=:id"""),
                    {"company": self.company, "id": posted["transaction_id"]}).scalar_one(), 0)

    def test_http_draft_list_and_idempotent_post(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from app.api.routes.expense_gl_review import router
        from app.dependencies import get_db

        self.approved()
        draft = self.draft(self.payload())
        app = FastAPI()
        app.include_router(router, prefix="/accounts")
        def db_override():
            with self.session() as db:
                yield db
        app.dependency_overrides[get_db] = db_override
        with TestClient(app) as client:
            page = client.get("/accounts/expense-gl/review/drafts?limit=1")
            self.assertEqual(page.status_code, 200)
            self.assertEqual(page.json()["items"][0]["id"], str(draft["id"]))
            self.assertEqual(page.json()["items"][0]["amount"], "10.50")
            self.assertIsNone(page.json()["items"][0]["transaction_id"])
            first = client.post(f"/accounts/expense-gl/review/drafts/{draft['id']}/post")
            self.assertEqual(first.status_code, 200)
            self.assertFalse(first.json()["replayed"])
            replay = client.post(f"/accounts/expense-gl/review/drafts/{draft['id']}/post")
            self.assertTrue(replay.json()["replayed"])
            self.assertEqual(first.json()["transaction_id"], replay.json()["transaction_id"])
            page = client.get("/accounts/expense-gl/review/drafts")
            self.assertEqual(page.json()["items"][0]["voucher_id"], first.json()["voucher_id"])

    def test_staff_and_other_tenant_cannot_post_reviewed_draft(self):
        self.approved()
        draft = self.draft(self.payload())
        with self.session(actor=self.staff, role="staff") as db, self.assertRaises(HTTPException) as error:
            self.expense_review.post_draft(db, draft["id"])
        self.assertEqual(error.exception.status_code, 403)
        with self.session(self.other) as db, self.assertRaises(HTTPException) as error:
            self.expense_review.post_draft(db, draft["id"])
        self.assertEqual(error.exception.status_code, 403)
        with self.session(actor=self.staff, role="owner") as db, self.assertRaises(HTTPException) as error:
            self.expense_review.post_draft(db, draft["id"])
        self.assertEqual(error.exception.status_code, 403)
        with self.session() as db:
            self.assertEqual(db.execute(text("select count(*) from expense_gl_postings")).scalar_one(), 0)

    def test_post_rechecks_active_expense_ledger(self):
        self.approved()
        draft = self.draft(self.payload())
        with self.engine.begin() as conn:
            conn.execute(text("update gl_accounts set is_active=false where id=:id"), {"id": self.expense_ledger})
        with self.assertRaises(HTTPException) as error:
            self.post(draft["id"])
        self.assertEqual(error.exception.status_code, 422)
        with self.session() as db:
            self.assertEqual(db.execute(text("select count(*) from account_transactions")).scalar_one(), 0)

    def test_database_rejects_non_company_expense_account(self):
        from app.schemas.accounts import AccountTransactionCreate
        self.approved()
        draft = self.draft(self.payload())
        with self.engine.begin() as conn:
            conn.execute(text("update accounts set is_company_account=false where id=:id"), {"id": self.bank})
        with self.assertRaises(DBAPIError):
            with self.session() as db:
                tx = self.AccountsService(db).create_transaction(str(self.company), AccountTransactionCreate(
                    from_account_id=self.bank, counterpart_ledger_account_id=self.expense_ledger,
                    amount=Decimal("10.50"), transaction_date=date(2026, 1, 2),
                    category="business_expense", description="Rent"), commit=False, reviewed_expense=True)
                db.execute(text("""insert into expense_gl_postings(company_id,draft_id,transaction_id,posted_by)
                    values(:company,:draft,:tx,:actor)"""),
                    {"company": self.company, "draft": draft["id"], "tx": tx["id"], "actor": self.owner})
        with self.session() as db:
            self.assertEqual(db.execute(text("select count(*) from account_transactions")).scalar_one(), 0)

    def test_approved_expense_ledger_rejects_unrelated_vouchers(self):
        from app.schemas.accounts import AccountTransactionCreate
        from app.schemas.general_ledger import VoucherCreate
        from app.services import general_ledger
        self.approved()
        equity = uuid4()
        with self.engine.begin() as conn:
            conn.execute(text("""insert into gl_accounts(id,company_id,code,name,account_type)
                values(:id,:company,'OTHER','Other','equity')"""),
                {"id": equity, "company": self.company})
        with self.assertRaises(DBAPIError):
            with self.session() as db:
                general_ledger.post_voucher(db, self.company, VoucherCreate(
                    voucher_date=date(2026, 1, 2), description="Unrelated",
                    source_type="manual", source_id=str(uuid4()),
                    lines=[{"account_id": self.expense_ledger, "debit": "10"},
                           {"account_id": equity, "credit": "10"}]))
        with self.assertRaises(HTTPException) as error:
            with self.session() as db:
                self.AccountsService(db).create_transaction(str(self.company), AccountTransactionCreate(
                    from_account_id=self.bank, counterpart_ledger_account_id=self.expense_ledger,
                    amount=Decimal("10"), transaction_date=date(2026, 1, 2),
                    category="other", description="Unrelated"), commit=False)
        self.assertEqual(error.exception.status_code, 422)
        with self.session(actor=self.staff, role="staff") as db:
            db.info["tenant_context"]["modules"] = ["accounts"]
            options = self.cash_gl.counterparts(db, self.company)["items"]
            self.assertNotIn(self.expense_ledger, [item["id"] for item in options])
            with self.assertRaises(HTTPException) as error:
                self.cash_gl._counterpart(db, str(self.company), self.expense_ledger)
            self.assertEqual(error.exception.status_code, 422)

    def test_stale_snapshot_cannot_post_to_newly_reserved_expense_ledger(self):
        from sqlalchemy.orm import Session
        from app.schemas.general_ledger import VoucherCreate
        from app.services import general_ledger

        equity = uuid4()
        with self.engine.begin() as conn:
            conn.execute(text("""insert into gl_accounts(id,company_id,code,name,account_type)
                values(:id,:company,'OTHER','Other','equity')"""),
                {"id": equity, "company": self.company})
        with self.engine.connect().execution_options(isolation_level="REPEATABLE READ") as conn:
            with Session(bind=conn) as db:
                db.info.update(tenant_context={"company_id": str(self.company), "user_id": str(self.owner),
                                                "role": "owner"}, tenali_managed_schema=True)
                db.execute(text("set local role tenali_runtime"))
                db.execute(text("""select set_config('app.tenant_id',:company,true),
                    set_config('app.actor_user_id',:actor,true)"""),
                    {"company": str(self.company), "actor": str(self.owner)})
                db.execute(text("select count(*) from expense_gl_category_approvals"))
                self.approved()
                with self.assertRaises(HTTPException) as error:
                    general_ledger.post_voucher(db, self.company, VoucherCreate(
                        voucher_date=date(2026, 1, 2), description="Stale reservation",
                        source_type="manual", source_id=str(uuid4()),
                        lines=[{"account_id": self.expense_ledger, "debit": "10"},
                               {"account_id": equity, "credit": "10"}]))
                self.assertEqual(error.exception.status_code, 422)
                self.assertIn("READ COMMITTED", error.exception.detail)
                db.rollback()

    def test_direct_sql_stale_snapshot_cannot_post_to_newly_reserved_ledger(self):
        equity, voucher = uuid4(), uuid4()
        with self.engine.begin() as conn:
            conn.execute(text("""insert into gl_accounts(id,company_id,code,name,account_type)
                values(:id,:company,'OTHER','Other','equity')"""),
                {"id": equity, "company": self.company})
        with self.engine.connect().execution_options(isolation_level="REPEATABLE READ") as conn:
            with conn.begin():
                conn.execute(text("""insert into gl_vouchers
                    (id,company_id,voucher_date,description,source_type,source_id,payload_hash)
                    values(:id,:company,'2026-01-02','Stale direct voucher','manual',:source,:hash)"""),
                    {"id": voucher, "company": self.company, "source": str(voucher), "hash": "a" * 64})
                conn.execute(text("""insert into gl_lines(company_id,voucher_id,line_no,account_id,debit,credit)
                    values(:company,:voucher,1,:expense,10,0),(:company,:voucher,2,:equity,0,10)"""),
                    {"company": self.company, "voucher": voucher, "expense": self.expense_ledger, "equity": equity})
                self.approved()
                with self.assertRaises(DBAPIError) as error:
                    conn.execute(text("update gl_vouchers set posted=true where id=:id"), {"id": voucher})
                self.assertEqual(error.exception.orig.sqlstate, "40001")

    def test_repeatable_read_voucher_without_reservation_still_posts(self):
        equity = uuid4()
        with self.engine.begin() as conn:
            conn.execute(text("""insert into gl_accounts(id,company_id,code,name,account_type)
                values(:id,:company,'OTHER','Other','equity')"""),
                {"id": equity, "company": self.company})
        voucher = uuid4()
        with self.engine.connect().execution_options(isolation_level="REPEATABLE READ") as conn:
            with conn.begin():
                conn.execute(text("""insert into gl_vouchers
                    (id,company_id,voucher_date,description,source_type,source_id,payload_hash)
                    values(:id,:company,'2026-01-02','Unreserved voucher','manual',:source,:hash)"""),
                    {"id": voucher, "company": self.company, "source": str(voucher), "hash": "a" * 64})
                conn.execute(text("""insert into gl_lines(company_id,voucher_id,line_no,account_id,debit,credit)
                    values(:company,:voucher,1,:expense,10,0),(:company,:voucher,2,:equity,0,10)"""),
                    {"company": self.company, "voucher": voucher, "expense": self.expense_ledger, "equity": equity})
                conn.execute(text("update gl_vouchers set posted=true where id=:id"), {"id": voucher})
        with self.engine.connect() as conn:
            self.assertTrue(conn.execute(text("select posted from gl_vouchers where id=:id"),
                                         {"id": voucher}).scalar_one())

    def test_expense_and_purchase_policies_cannot_share_a_ledger(self):
        self.approved()
        with self.assertRaises(DBAPIError):
            with self.engine.begin() as conn:
                conn.execute(text("""insert into purchase_gl_policies
                    (company_id,payable_account_id,expense_account_id,reviewed_by,active)
                    values(:company,:payable,:expense,:owner,true)"""),
                    {"company": self.company, "payable": self.liability,
                     "expense": self.expense_ledger, "owner": self.owner})

    def test_inactive_purchase_policy_cannot_be_activated_after_approval(self):
        with self.engine.begin() as conn:
            conn.execute(text("""insert into purchase_gl_policies
                (company_id,payable_account_id,expense_account_id,reviewed_by,active)
                values(:company,:payable,:expense,:owner,false)"""),
                {"company": self.company, "payable": self.liability,
                 "expense": self.expense_ledger, "owner": self.owner})
        self.approved()
        with self.assertRaisesRegex(DBAPIError, "reserved for reviewed expenses"):
            with self.engine.begin() as conn:
                conn.execute(text("update purchase_gl_policies set active=true where company_id=:company"),
                             {"company": self.company})

    def test_purchase_policy_activation_requires_read_committed(self):
        with self.assertRaisesRegex(DBAPIError, "requires read committed isolation"):
            with self.engine.connect().execution_options(isolation_level="REPEATABLE READ") as conn:
                with conn.begin():
                    conn.execute(text("""insert into purchase_gl_policies
                        (company_id,payable_account_id,expense_account_id,reviewed_by,active)
                        values(:company,:payable,:expense,:owner,true)"""),
                        {"company": self.company, "payable": self.liability,
                         "expense": self.expense_ledger, "owner": self.owner})

    def test_category_approval_rechecks_purchase_policy(self):
        with self.session() as db:
            review = self.expense_review.review_category(db, self.CategoryReviewInput(
                category="Rent", ledger_account_id=self.expense_ledger, notes="Reviewed category"))
        with self.engine.begin() as conn:
            conn.execute(text("""insert into purchase_gl_policies
                (company_id,payable_account_id,expense_account_id,reviewed_by,active)
                values(:company,:payable,:expense,:owner,true)"""),
                {"company": self.company, "payable": self.liability,
                 "expense": self.expense_ledger, "owner": self.owner})
        with self.session() as db, self.assertRaises(HTTPException) as error:
            self.expense_review.approve_category(db, review["id"])
        self.assertEqual(error.exception.status_code, 422)

    def test_purchase_activation_waits_for_expense_approval_and_rejects_conflict(self):
        with self.session() as db:
            review = self.expense_review.review_category(db, self.CategoryReviewInput(
                category="Rent", ledger_account_id=self.expense_ledger, notes="Reviewed category"))
        started = Event()
        def activate():
            started.set()
            try:
                with self.engine.begin() as conn:
                    conn.execute(text("""insert into purchase_gl_policies
                        (company_id,payable_account_id,expense_account_id,reviewed_by,active)
                        values(:company,:payable,:expense,:owner,true)"""),
                        {"company": self.company, "payable": self.liability,
                         "expense": self.expense_ledger, "owner": self.owner})
            except DBAPIError as error:
                return str(error)
            return "unexpected success"
        with ThreadPoolExecutor(max_workers=1) as pool:
            with self.session() as db:
                self.expense_review.approve_category(db, review["id"])
                future = pool.submit(activate)
                self.assertTrue(started.wait(5))
                time.sleep(0.2)
                self.assertFalse(future.done())
            self.assertIn("reserved for reviewed expenses", future.result(timeout=15))

    def test_expense_approval_waits_for_purchase_activation_and_rejects_conflict(self):
        with self.session() as db:
            review = self.expense_review.review_category(db, self.CategoryReviewInput(
                category="Rent", ledger_account_id=self.expense_ledger, notes="Reviewed category"))
        started = Event()
        def approve():
            started.set()
            try:
                with self.session() as db:
                    self.expense_review.approve_category(db, review["id"])
            except HTTPException as error:
                return error.status_code
            return 200
        with ThreadPoolExecutor(max_workers=1) as pool:
            with self.engine.begin() as conn:
                conn.execute(text("""insert into purchase_gl_policies
                    (company_id,payable_account_id,expense_account_id,reviewed_by,active)
                    values(:company,:payable,:expense,:owner,true)"""),
                    {"company": self.company, "payable": self.liability,
                     "expense": self.expense_ledger, "owner": self.owner})
                future = pool.submit(approve)
                self.assertTrue(started.wait(5))
                time.sleep(0.2)
                self.assertFalse(future.done())
            self.assertEqual(future.result(timeout=15), 422)

    def test_expense_review_rejects_purchase_policy_ledger(self):
        with self.engine.begin() as conn:
            conn.execute(text("""insert into purchase_gl_policies
                (company_id,payable_account_id,expense_account_id,reviewed_by,active)
                values(:company,:payable,:expense,:owner,true)"""),
                {"company": self.company, "payable": self.liability,
                 "expense": self.expense_ledger, "owner": self.owner})
        with self.session() as db, self.assertRaises(HTTPException) as error:
            self.expense_review.review_category(db, self.CategoryReviewInput(
                category="Rent", ledger_account_id=self.expense_ledger, notes="Overlapping policy"))
        self.assertEqual(error.exception.status_code, 422)

    def test_closed_period_rolls_back_expense_and_voucher(self):
        self.approved()
        draft = self.draft(self.payload())
        with self.engine.begin() as conn:
            conn.execute(text("""insert into accounting_period_locks(company_id,period_start,period_end)
                values (:company,'2026-01-01','2026-01-31')"""), {"company": self.company})
        with self.assertRaises(HTTPException) as error:
            self.post(draft["id"])
        self.assertEqual(error.exception.status_code, 422)
        with self.session() as db:
            for table in ("account_transactions", "gl_vouchers", "expense_gl_postings"):
                self.assertEqual(db.execute(text(f"select count(*) from {table}")).scalar_one(), 0)

    def test_expense_waits_for_period_close_then_rejects(self):
        from app.services import general_ledger
        self.approved()
        draft = self.draft(self.payload())
        started = Event()
        def post_after_close():
            started.set()
            try:
                self.post(draft["id"])
                return 200
            except HTTPException as error:
                return error.status_code
        with ThreadPoolExecutor(max_workers=1) as pool:
            with self.session() as closing:
                general_ledger.lock_ledger_period(closing, str(self.company))
                closing.execute(text("""insert into accounting_period_locks(company_id,period_start,period_end)
                    values (:company,'2026-01-01','2026-01-31')"""), {"company": self.company})
                future = pool.submit(post_after_close)
                self.assertTrue(started.wait(5))
                time.sleep(0.2)
                self.assertFalse(future.done())
            self.assertEqual(future.result(timeout=15), 422)
        with self.session() as db:
            self.assertEqual(db.execute(text("select count(*) from expense_gl_postings")).scalar_one(), 0)

    def test_expense_and_reversal_reconcile_with_borrowing(self):
        from app.schemas.accounts import TransactionReverseCreate
        from app.services import general_ledger
        self.approved()
        with self.session() as db:
            self.SettlementsService(db).create_borrowing(str(self.company), self.BorrowingEntryCreate(
                party_id=self.party, direction="borrow", amount=Decimal("100"),
                transaction_date=date(2026, 1, 1), account_id=self.bank,
                idempotency_key=str(uuid4())), commit=False)
        posted = self.post(self.draft(self.payload())["id"])
        with self.session() as db:
            sheet = general_ledger.balance_sheet(db, self.company, date(2026, 1, 2))
            pnl = general_ledger.profit_and_loss(db, self.company, date(2026, 1, 1), date(2026, 1, 2))
            self.assertEqual((sheet["asset_total"], sheet["liabilities_and_equity"],
                              sheet["unclosed_earnings"]), (Decimal("89.50"), Decimal("89.50"), Decimal("-10.50")))
            self.assertEqual(pnl["net_income"], Decimal("-10.50"))
            self.AccountsService(db).reverse_transaction(str(posted["transaction_id"]), str(self.company),
                TransactionReverseCreate(transaction_date=date(2026, 1, 3)), commit=False)
        with self.session() as db:
            sheet = general_ledger.balance_sheet(db, self.company, date(2026, 1, 3))
            pnl = general_ledger.profit_and_loss(db, self.company, date(2026, 1, 1), date(2026, 1, 3))
            self.assertEqual((sheet["asset_total"], sheet["liabilities_and_equity"],
                              sheet["unclosed_earnings"]), (Decimal("100"), Decimal("100"), Decimal(0)))
            self.assertEqual(pnl["net_income"], Decimal(0))

    def test_database_rejects_unlinked_and_forged_expense_transactions(self):
        self.approved()
        draft = self.draft(self.payload())
        with self.assertRaises(DBAPIError):
            with self.session() as db:
                db.execute(text("""insert into account_transactions
                    (company_id,from_account_id,amount,transaction_date,category,description)
                    values(:company,:account,10.50,'2026-01-02','business_expense','Rent')"""),
                    {"company": self.company, "account": self.bank})
        with self.assertRaises(DBAPIError):
            with self.session() as db:
                from app.schemas.accounts import AccountTransactionCreate
                tx = self.AccountsService(db).create_transaction(str(self.company), AccountTransactionCreate(
                    from_account_id=self.bank, counterpart_ledger_account_id=self.expense_ledger,
                    amount=Decimal("11.00"), transaction_date=date(2026, 1, 2),
                    category="business_expense", description="Rent"), commit=False, reviewed_expense=True)
                db.execute(text("""insert into expense_gl_postings(company_id,draft_id,transaction_id,posted_by)
                    values(:company,:draft,:tx,:actor)"""),
                    {"company": self.company, "draft": draft["id"], "tx": tx["id"], "actor": self.owner})
        with self.session() as db:
            self.assertEqual(db.execute(text("select count(*) from account_transactions")).scalar_one(), 0)
            self.assertEqual(db.execute(text("select count(*) from expense_gl_postings")).scalar_one(), 0)

    def test_posting_rollback_and_immutability(self):
        self.approved()
        draft = self.draft(self.payload())
        with self.session() as db:
            self.expense_review.post_draft(db, draft["id"])
            db.rollback()
        result = self.post(draft["id"])
        with self.engine.begin() as conn:
            for statement in (
                "delete from expense_gl_postings where draft_id=:draft",
                "update expense_gl_postings set posted_by=:actor where draft_id=:draft",
                "delete from account_transactions where id=:tx",
            ):
                with self.subTest(statement=statement), self.assertRaises(DBAPIError), conn.begin_nested():
                    conn.execute(text(statement), {"draft": draft["id"], "tx": result["transaction_id"],
                                                   "actor": self.owner})


if __name__ == "__main__":
    unittest.main()
