"""Real migrations and committed concurrency, restricted to our disposable cluster."""
import os
import hashlib
import secrets
import unittest
from unittest.mock import patch
from uuid import uuid4
from datetime import date
from decimal import Decimal
from concurrent.futures import ThreadPoolExecutor, TimeoutError
from threading import Event
from pathlib import Path

RAW = os.environ.get("PURCHASE_GL_TEST_DATABASE_URL")
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session
from sqlalchemy.exc import DBAPIError
from fastapi import HTTPException
from purchase_gl_test_support import prepare_database

API = Path(__file__).resolve().parents[1]


@unittest.skipUnless(RAW, "Use run_purchase_gl_isolated.py to provision a dedicated cluster")
class PurchasePostgresTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.engine = prepare_database(cls._migrate_and_load)
        try:
            cls.reviewer_login = "purchase_review_" + uuid4().hex
            password = secrets.token_hex(24)
            with cls.engine.begin() as conn:
                conn.execute(text(f"create role {cls.reviewer_login} login noinherit nosuperuser "
                                  f"nocreatedb nocreaterole nobypassrls password '{password}'"))
                conn.execute(text(f"grant tenali_runtime to {cls.reviewer_login}"))
                conn.execute(text(f"alter role {cls.reviewer_login} set log_parameter_max_length=0"))
                conn.execute(text(f"alter role {cls.reviewer_login} set log_parameter_max_length_on_error=0"))
                conn.execute(text(f"alter role {cls.reviewer_login} set log_statement='all'"))
            cls.reviewer_engine = create_engine(
                cls.engine.url.set(username=cls.reviewer_login, password=password),
                connect_args={"hostaddr": "127.0.0.1", "sslmode": "disable"},
                hide_parameters=True,
            )
        except BaseException:
            cls.engine.dispose()
            raise

    @classmethod
    def _migrate_and_load(cls, engine):
        from alembic import command
        from alembic.config import Config
        global PurchaseCreate, PurchasePaymentCreate, VoucherCreate, LedgerLine, VoucherReversal, PeriodLockCreate
        global PurchasesService, Cancellation, cancel_document, AccountsService, general_ledger, general_ledger_interface
        from app.schemas.purchases import PurchaseCreate, PurchasePaymentCreate
        from app.schemas.general_ledger import VoucherCreate, LedgerLine, VoucherReversal
        from app.schemas.accounts import PeriodLockCreate
        from app.services.purchases_service import PurchasesService
        from app.services.document_cancellation import Cancellation, cancel_document
        from app.services.accounts_service import AccountsService
        from app.services import general_ledger
        from app.services import general_ledger_interface
        from app.core import database

        cfg = Config(str(API / "alembic.ini"))
        cfg.set_main_option("script_location", str(API / "alembic"))
        command.upgrade(cfg, "091_purchase_retry_integrity")
        with engine.connect() as db:
            assert db.execute(text("select version_num from alembic_version")).scalar_one() == "091_purchase_retry_integrity"
            assert db.execute(text("select rolsuper or rolbypassrls from pg_roles where rolname='tenali_runtime'")).scalar_one() is False

    @classmethod
    def tearDownClass(cls):
        cls.reviewer_engine.dispose()
        with cls.engine.begin() as conn:
            conn.execute(text(f"drop role {cls.reviewer_login}"))
        cls.engine.dispose()

    def setUp(self):
        self.company, self.other, self.user, self.vendor, self.store, self.ap, self.expense, self.cash = [uuid4() for _ in range(8)]
        self.cookie = secrets.token_urlsafe(48)
        digest = hashlib.sha256(self.cookie.encode("utf-8")).hexdigest()
        with self.engine.begin() as db:
            db.execute(text("insert into companies(id,company_name) values(:c,'Company'),(:o,'Other')"),
                       {"c": self.company, "o": self.other})
            db.execute(text("""insert into tenant_users(id,company_id,email,display_name,password_hash)
                values(:u,:c,:email,'Reviewer','test-password-hash')"""), {"u": self.user, "c": self.company, "email": f"{self.user}@example.invalid"})
            db.execute(text("insert into tenant_memberships(company_id,user_id,role) values(:c,:u,'owner')"),
                       {"c": self.company, "u": self.user})
            db.execute(text("""insert into tenant_sessions(token_hash,user_id,company_id,expires_at)
                values(:digest,:user,:company,clock_timestamp()+interval '1 hour')"""),
                {"digest": digest, "user": self.user, "company": self.company})
            db.execute(text("insert into parties(id,company_id,legal_name,party_type) values(:v,:c,'Vendor','vendor')"),
                       {"v": self.vendor, "c": self.company})
            db.execute(text("""insert into stores(id,company_id,code,invoice_code,name,kind,holds_stock,is_default)
                values(:s,:c,'MAIN','01','Main','offline',true,true)"""), {"s": self.store, "c": self.company})
            db.execute(text("insert into hsn_masters(company_id,code,description,gst_rate) values(:c,'9983','Service',0)"),
                       {"c": self.company})
            db.execute(text("insert into accounts(id,company_id,nickname,account_type) values(:a,:c,'Test cash','cash')"),
                       {"a": self.cash, "c": self.company})
            db.execute(text("""insert into gl_accounts(id,company_id,code,name,account_type)
                values(:a,:c,'AP','Payable','liability'),(:b,:c,'EXP','Consulting','expense')"""),
                       {"a": self.ap, "b": self.expense, "c": self.company})
            db.execute(text("""insert into purchase_gl_policies(company_id,payable_account_id,expense_account_id,reviewed_by,active)
                values(:c,:a,:b,:u,true)"""), {"c": self.company, "a": self.ap, "b": self.expense, "u": self.user})
        flag = patch.dict(os.environ, {"TENALI_PURCHASE_GL_ENABLED": "true", "TENALI_PURCHASE_GST_REVIEW_ENABLED": ""})
        flag.start()
        self.addCleanup(flag.stop)

    def session(self):
        db = Session(self.reviewer_engine)
        db.info.update(tenant_context={"company_id": str(self.company), "user_id": str(self.user), "role": "owner"},
                       tenali_managed_schema=True, reviewer_proof_required=True, reviewer_cookie=self.cookie)
        db.execute(text("set local role tenali_runtime"))
        db.execute(text("""select set_config('app.tenant_id',:c,true),
            set_config('app.actor_user_id',:u,true)"""), {"c": str(self.company), "u": str(self.user)})
        return db

    def payload(self, key=None, **changes):
        key = key or str(uuid4())
        values = dict(vendor_party_id=self.vendor, store_id=self.store, purchase_date=date(2026, 1, 1),
                      receipt_type="SERVICE", purchase_gl_service_attestation=True,
                      idempotency_key=key, bill_number=key,
                      lines=[{"description": "Consulting", "hsn": "9983", "quantity": "1", "rate": "100.01"}])
        values.update(changes)
        return PurchaseCreate(**values)

    def create(self, payload=None):
        with self.session() as db:
            return PurchasesService(db).create_purchase(str(self.company), payload or self.payload())

    def link(self, purchase):
        with self.engine.connect() as db:
            return db.execute(text("select purchase_gl_voucher_id from purchases where id=:id"),
                              {"id": purchase["id"]}).scalar_one()

    def test_post_and_concurrent_idempotent_retry(self):
        key = str(uuid4())
        with ThreadPoolExecutor(max_workers=2) as pool:
            result = list(pool.map(lambda _: self.create(self.payload(key)), range(2)))
        self.assertEqual(str(result[0]["id"]), str(result[1]["id"]))
        self.assertEqual(str(result[0]["purchase_gl_voucher_id"]), str(self.link(result[0])))
        with self.engine.connect() as db:
            rows = db.execute(text("""select account_id,debit,credit from gl_lines where voucher_id=:v order by line_no"""),
                              {"v": self.link(result[0])}).all()
            self.assertEqual(rows, [(self.expense, Decimal("100.01"), Decimal("0")), (self.ap, Decimal("0"), Decimal("100.01"))])
            self.assertEqual(db.execute(text("select count(*) from gl_vouchers where company_id=:c"),
                                       {"c": self.company}).scalar_one(), 1)
        with self.assertRaises(HTTPException) as error:
            self.create(self.payload(key, notes="changed"))
        self.assertEqual(error.exception.status_code, 409)

    def test_transaction_rollback_keeps_purchase_and_voucher_atomic(self):
        with self.session() as db:
            row = PurchasesService(db).create_purchase(str(self.company), self.payload(), commit=False)
            with self.engine.connect() as observer:
                self.assertEqual(observer.execute(text("select count(*) from purchases where id=:id"), {"id": row["id"]}).scalar_one(), 0)
            db.rollback()
        with self.engine.connect() as db:
            self.assertEqual(db.execute(text("select count(*) from gl_vouchers where company_id=:c"), {"c": self.company}).scalar_one(), 0)

    def test_exact_cancellation_and_concurrent_replay_even_when_flag_off(self):
        purchase = self.create()
        target = self.link(purchase)
        payload = Cancellation(reason="Service voided", cancellation_date=date(2026, 1, 2))
        with self.session() as db, self.assertRaises(HTTPException) as error:
            cancel_document(db, str(self.company), "purchase", str(purchase["id"]),
                            payload.model_copy(update={"reverse_payments": True}))
        self.assertEqual(error.exception.status_code, 422)
        with patch.dict(os.environ, {"TENALI_PURCHASE_GL_ENABLED": ""}):
            def cancel(_):
                with self.session() as db:
                    return cancel_document(db, str(self.company), "purchase", str(purchase["id"]), payload)
            with ThreadPoolExecutor(max_workers=2) as pool:
                results = list(pool.map(cancel, range(2)))
            self.assertTrue(all(row["status"] == "CANCELLED" for row in results))
        with self.engine.connect() as db:
            reversal = db.execute(text("select id from gl_vouchers where reversal_of=:v"), {"v": target}).scalar_one()
            original = db.execute(text("select account_id,debit,credit from gl_lines where voucher_id=:v order by line_no"), {"v": target}).all()
            reverse = db.execute(text("select account_id,credit,debit from gl_lines where voucher_id=:v order by line_no"), {"v": reversal}).all()
            self.assertEqual(original, reverse)
        with self.session() as db, self.assertRaises(HTTPException) as error:
            cancel_document(db, str(self.company), "purchase", str(purchase["id"]), Cancellation(reason="changed", cancellation_date=date(2026, 1, 2)))
        self.assertEqual(error.exception.status_code, 409)

    def test_closed_period_blocks_posting_and_cancellation(self):
        purchase = self.create()
        with self.session() as db:
            AccountsService(db).close_period(str(self.company), PeriodLockCreate(
                period_start=date(2026, 1, 1), period_end=date(2026, 1, 31), reason="Closed"))
        with self.assertRaises(HTTPException):
            self.create()
        with self.session() as db, self.assertRaises(HTTPException):
            cancel_document(db, str(self.company), "purchase", str(purchase["id"]),
                            Cancellation(reason="void", cancellation_date=date(2026, 1, 2)))

    def test_no_policy_and_unsupported_explicit_requests_rejected(self):
        with self.engine.begin() as db:
            db.execute(text("insert into parties(company_id,legal_name,party_type) values(:c,'Vendor','vendor')"), {"c": self.other})
        with self.session() as db, self.assertRaises(HTTPException):
            db.info["tenant_context"]["company_id"] = str(self.other)
            db.execute(text("select set_config('app.tenant_id',:c,true)"), {"c": str(self.other)})
            PurchasesService(db).create_purchase(str(self.other), self.payload())
        for changes in ({"amount_paid": "1"}, {"received_now": True}, {"receipt_type": "PRODUCT"},
                        {"payment_mode": "bank"}, {"purchase_gl_service_attestation": False}):
            with self.subTest(changes=changes), self.assertRaises(HTTPException):
                self.create(self.payload(**changes))

    def test_active_policy_blocks_new_ordinary_purchases_even_when_flag_off(self):
        legacy = PurchaseCreate(**self.payload().model_dump(exclude={"purchase_gl_service_attestation"}))
        with patch.dict(os.environ, {"TENALI_PURCHASE_GL_ENABLED": ""}):
            with self.assertRaises(HTTPException) as error:
                self.create(legacy)
            self.assertEqual(error.exception.status_code, 422)
            with self.session() as db, self.assertRaises(DBAPIError) as error:
                db.execute(text("""insert into purchases(company_id,vendor_party_id,subtotal,total,receipt_type,bill_number)
                    values(:c,:v,100,100,'SERVICE','RAW-1')"""), {"c": self.company, "v": self.vendor})
                db.commit()
            self.assertIn("Active purchase policy", str(error.exception))
            with self.assertRaises(HTTPException):
                self.create(self.payload())
        with self.engine.connect() as db:
            self.assertEqual(db.execute(text("select count(*) from gl_vouchers where company_id=:c"), {"c": self.company}).scalar_one(), 0)

    def test_database_policy_guard_cannot_be_shadowed_by_a_temporary_table(self):
        with self.session() as db:
            db.execute(text("create temporary table purchase_gl_policies(company_id uuid,active boolean)"))
            with self.assertRaises(DBAPIError) as error:
                db.execute(text("""insert into purchases(company_id,vendor_party_id,subtotal,total,receipt_type,bill_number)
                    values(:c,:v,100,100,'SERVICE','RAW-2')"""), {"c": self.company, "v": self.vendor})
                db.commit()
            self.assertIn("Active purchase policy", str(error.exception))

    def test_no_active_policy_preserves_legacy_creation_and_cancellation(self):
        vendor, store, other_owner = uuid4(), uuid4(), uuid4()
        with self.engine.begin() as db:
            db.execute(text("""insert into tenant_users(id,company_id,email,display_name,password_hash)
                values(:u,:c,:email,'Other owner','test-password-hash')"""),
                {"u": other_owner, "c": self.other, "email": f"{other_owner}@example.invalid"})
            db.execute(text("insert into tenant_memberships(company_id,user_id,role) values(:c,:u,'owner')"),
                       {"c": self.other, "u": other_owner})
            db.execute(text("insert into parties(id,company_id,legal_name,party_type) values(:v,:c,'Vendor','vendor')"),
                       {"v": vendor, "c": self.other})
            db.execute(text("""insert into stores(id,company_id,code,invoice_code,name,kind,holds_stock,is_default)
                values(:s,:c,'MAIN','01','Main','offline',true,true)"""), {"s": store, "c": self.other})
            db.execute(text("insert into hsn_masters(company_id,code,description,gst_rate) values(:c,'9983','Service',0)"),
                       {"c": self.other})
        legacy = PurchaseCreate(**self.payload().model_dump(exclude={"purchase_gl_service_attestation"}))
        legacy.vendor_party_id, legacy.store_id = vendor, store
        with patch.dict(os.environ, {"TENALI_PURCHASE_GL_ENABLED": ""}), self.session() as db:
            db.info["tenant_context"]["company_id"] = str(self.other)
            db.info["tenant_context"]["user_id"] = str(other_owner)
            db.execute(text("""select set_config('app.tenant_id',:c,true),
                set_config('app.actor_user_id',:u,true)"""), {"c": str(self.other), "u": str(other_owner)})
            purchase = PurchasesService(db).create_purchase(str(self.other), legacy, commit=False)
            self.assertIsNone(db.execute(text("select purchase_gl_voucher_id from purchases where id=:p"), {"p": purchase["id"]}).scalar_one())
            cancel_document(db, str(self.other), "purchase", str(purchase["id"]),
                            Cancellation(reason="Legacy void", cancellation_date=date(2026, 1, 2)), commit=False)
            db.commit()

    def test_stale_repeatable_read_cannot_miss_policy_activation(self):
        vendor, user, payable, expense = [uuid4() for _ in range(4)]
        with self.engine.begin() as db:
            db.execute(text("insert into parties(id,company_id,legal_name,party_type) values(:v,:c,'Vendor','vendor')"),
                       {"v": vendor, "c": self.other})
            db.execute(text("""insert into tenant_users(id,company_id,email,display_name,password_hash)
                values(:u,:c,:email,'Reviewer','test-password-hash')"""),
                       {"u": user, "c": self.other, "email": f"{user}@example.invalid"})
            db.execute(text("insert into tenant_memberships(company_id,user_id,role) values(:c,:u,'owner')"),
                       {"c": self.other, "u": user})
            db.execute(text("""insert into gl_accounts(id,company_id,code,name,account_type)
                values(:a,:c,'AP','Payable','liability'),(:b,:c,'EXP','Expense','expense')"""),
                       {"a": payable, "b": expense, "c": self.other})
        with self.engine.connect().execution_options(isolation_level="REPEATABLE READ") as stale:
            stale.execute(text("set local role tenali_runtime"))
            stale.execute(text("select set_config('app.tenant_id',:c,true)"), {"c": str(self.other)})
            self.assertEqual(stale.execute(text("select count(*) from purchase_gl_policies where company_id=:c"),
                                           {"c": self.other}).scalar_one(), 0)
            with self.engine.begin() as db:
                db.execute(text("""insert into purchase_gl_policies(company_id,payable_account_id,expense_account_id,reviewed_by,active)
                    values(:c,:a,:b,:u,true)"""), {"c": self.other, "a": payable, "b": expense, "u": user})
            with self.assertRaises(DBAPIError) as error:
                stale.execute(text("""insert into purchases(company_id,vendor_party_id,subtotal,total,receipt_type,bill_number)
                    values(:c,:v,100,100,'SERVICE','RAW-3')"""), {"c": self.other, "v": vendor})
                stale.commit()
            # The duplicate guard now refuses stale snapshots before the policy cutover check is reached.
            self.assertEqual(error.exception.orig.sqlstate, "23514")
            self.assertIn("read committed", str(error.exception).lower())

    def test_database_guards_outlive_flags_and_reject_direct_mutations(self):
        purchase = self.create()
        mutations = [
            "update purchases set total=total+1 where id=:id",
            "update purchases set receipt_status='RECEIVED' where id=:id",
            "update purchases set purchase_gl_voucher_id=null where id=:id",
            "update purchases set status='CANCELLED',cancelled_at='2026-01-02',cancellation_reason='raw' where id=:id",
            "delete from purchases where id=:id",
            "insert into purchase_payments(company_id,purchase_id,account_id,amount,payment_mode) values(:c,:id,:a,1,'cash')",
            "insert into account_transactions(company_id,source_type,source_id,from_account_id,amount) values(:c,'purchase',:id,:a,1)",
            "insert into stock_movements(company_id,product_id,movement_type,quantity,reference_type,reference_id,store_id) values(:c,:a,'PURCHASE',1,'purchase_receipt',:id,:s)",
        ]
        with patch.dict(os.environ, {"TENALI_PURCHASE_GL_ENABLED": ""}):
            with self.session() as db, self.assertRaises(HTTPException) as error:
                PurchasesService(db).add_purchase_payment(str(purchase["id"]), str(self.company),
                    PurchasePaymentCreate(amount="1", account_id=self.cash, payment_mode="cash", idempotency_key=str(uuid4())))
            self.assertEqual(error.exception.status_code, 422)
            for sql in mutations:
                with self.subTest(sql=sql), self.session() as db, self.assertRaises(DBAPIError) as error:
                    db.execute(text(sql), {"id": purchase["id"], "c": self.company, "a": self.cash, "s": self.store})
                    db.commit()
                self.assertIn("ledger-linked", str(error.exception).lower())
        with self.session() as db, self.assertRaises(DBAPIError):
            general_ledger.reverse_voucher(db, str(self.company), self.link(purchase), VoucherReversal(
                voucher_date=date(2026, 1, 2), description="Manual bypass", source_type="manual", source_id=str(uuid4())))
            db.commit()

    def test_deferred_guard_rejects_missing_link_and_orphan_posting(self):
        from app.services.reviewer_session_proof import authorize_scoped_reviewer

        with self.session() as db, self.assertRaises(DBAPIError):
            authorize_scoped_reviewer(db, self.company, self.user)
            db.execute(text("""insert into purchases(company_id,vendor_party_id,purchase_date,subtotal,total,receipt_type,
                purchase_gl_service_attested,purchase_gl_reviewed_by,bill_number,line_items) values(:c,:v,'2026-01-01',100,100,'SERVICE',true,:u,'RAW-4',
                '[{"quantity":"1","rate":"100","taxable":"100","gst_amount":"0","gst_rate":"0"}]')"""), {"c": self.company, "v": self.vendor, "u": self.user})
            db.commit()
        with self.session() as db, self.assertRaises(DBAPIError):
            general_ledger.post_voucher(db, str(self.company), VoucherCreate(
                voucher_date=date(2026, 1, 1), description="Orphan", source_type="purchase_service", source_id=str(uuid4()),
                lines=[LedgerLine(account_id=self.expense, debit="1"), LedgerLine(account_id=self.ap, credit="1")]))
            db.commit()

    def test_deferred_guard_rejects_balanced_but_wrong_source_amount_or_status(self):
        from app.services.reviewer_session_proof import authorize_scoped_reviewer

        for amount, status in (("99.99", "POSTED"), ("100.01", "CANCELLED")):
            with self.subTest(amount=amount, status=status), self.session() as db, self.assertRaises(DBAPIError) as error:
                authorize_scoped_reviewer(db, self.company, self.user)
                purchase = db.execute(text("""insert into purchases(company_id,vendor_party_id,purchase_date,subtotal,total,receipt_type,
                    purchase_gl_service_attested,purchase_gl_reviewed_by,bill_number,line_items,status)
                    values(:c,:p,'2026-01-01',100.01,100.01,'SERVICE',true,:u,'RAW-5',
                    '[{"quantity":"1","rate":"100.01","taxable":"100.01","gst_amount":"0","gst_rate":"0"}]',:status)
                    returning id"""), {"c": self.company, "p": self.vendor, "u": self.user, "status": status}).scalar_one()
                voucher = general_ledger.post_voucher(db, str(self.company), VoucherCreate(
                    voucher_date=date(2026, 1, 1), description="Wrong source", source_type="purchase_service", source_id=str(purchase),
                    lines=[LedgerLine(account_id=self.expense, debit=amount), LedgerLine(account_id=self.ap, credit=amount)]))
                db.execute(text("update purchases set purchase_gl_voucher_id=:v where id=:p"),
                           {"v": voucher["id"], "p": purchase})
                db.commit()
            self.assertIn("Invalid reviewed service purchase", str(error.exception))

    def test_runtime_cannot_approve_policy_and_reports_disclose_scope(self):
        with self.session() as db, self.assertRaises(DBAPIError):
            db.execute(text("update purchase_gl_policies set active=false where company_id=:c"), {"c": self.company})
        self.create()
        with self.session() as db:
            report = general_ledger_interface.trial_balance(db, str(self.company), date(2026, 1, 31))
            self.assertEqual(report["debit_total"], Decimal("0"))
            self.assertIn("purchase_service", report["scope"]["excluded_posted_source_types"])
        with self.session() as db, self.assertRaises(DBAPIError) as error:
            db.execute(text("""insert into purchases(company_id,vendor_party_id,receipt_type,purchase_gl_service_attested,bill_number)
                values(:c,:p,'SERVICE',true,'RAW-6')"""), {"c": self.company, "p": self.vendor})
        self.assertIn("requires tenant owner or administrator review", str(error.exception))

    def test_period_close_waits_for_atomic_cancellation(self):
        purchase = self.create()
        started = Event()
        with self.session() as db, ThreadPoolExecutor(max_workers=1) as pool:
            general_ledger.lock_ledger_period(db, str(self.company))
            def close():
                with self.session() as worker:
                    started.set()
                    return AccountsService(worker).close_period(str(self.company), PeriodLockCreate(
                        period_start=date(2026, 1, 1), period_end=date(2026, 1, 31), reason="After cancellation"))
            future = pool.submit(close)
            try:
                self.assertTrue(started.wait(3))
                with self.assertRaises(TimeoutError):
                    future.result(timeout=0.2)
                cancel_document(db, str(self.company), "purchase", str(purchase["id"]),
                                Cancellation(reason="void", cancellation_date=date(2026, 1, 2)), commit=False)
                db.commit()
                self.assertIsNotNone(future.result(timeout=5))
            finally:
                db.rollback()

    def test_payment_racing_cancellation_is_blocked_after_flag_shutdown(self):
        purchase = self.create()
        started = Event()
        with patch.dict(os.environ, {"TENALI_PURCHASE_GL_ENABLED": ""}), self.session() as db, ThreadPoolExecutor(max_workers=1) as pool:
            cancel_document(db, str(self.company), "purchase", str(purchase["id"]),
                            Cancellation(reason="void", cancellation_date=date(2026, 1, 2)), commit=False)
            def pay():
                with self.session() as worker:
                    started.set()
                    try:
                        worker.execute(text("""insert into purchase_payments(company_id,purchase_id,account_id,amount,payment_mode)
                            values(:c,:p,:a,1,'cash')"""), {"c": self.company, "p": purchase["id"], "a": self.cash})
                        worker.commit()
                    except DBAPIError as error:
                        return str(error)
                    raise AssertionError("A payment must not bypass the linked purchase guard")
            future = pool.submit(pay)
            try:
                self.assertTrue(started.wait(3))
                with self.assertRaises(TimeoutError):
                    future.result(timeout=0.2)
                db.commit()
                self.assertIn("ledger-linked", future.result(timeout=5).lower())
            finally:
                db.rollback()


if __name__ == "__main__":
    unittest.main()
