"""Opt-in PostgreSQL tests. Never use the application database."""
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
from contextlib import contextmanager
from datetime import date
from decimal import Decimal
import importlib.util
import os
from pathlib import Path
import threading
import unittest
from unittest.mock import patch
from uuid import uuid4

from alembic.migration import MigrationContext
from alembic.operations import Operations
from dotenv import dotenv_values
from fastapi import HTTPException
from sqlalchemy import create_engine, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from app.schemas.accounts import PeriodLockCreate
from app.schemas.general_ledger import LedgerAccountCreate, LedgerLine, VoucherCreate, VoucherReversal
from app.services import general_ledger as ledger
from app.services import general_ledger_interface as manual_reports
from app.services.accounts_service import AccountsService
from postgres_test_safety import validated_test_url

API_DIR = Path(__file__).resolve().parents[1]
TEST_URL_ENV = "TENALI_GL_TEST_DATABASE_URL"


class DatabaseSafetyTests(unittest.TestCase):
    def test_only_explicit_local_test_database_is_accepted(self):
        valid = "postgresql+psycopg://tester:secret@127.0.0.1:5432/tenali_gl_test"
        self.assertEqual(validated_test_url(valid, ["postgresql://u:p@db:5432/tenali"])[1], "127.0.0.1")
        for bad in (
            "postgresql+psycopg://tester@db.example:5432/tenali_test",
            "postgresql+psycopg://tester@127.0.0.1:5432/tenali",
            "postgresql+psycopg://tester@127.0.0.1:5432/tenali_test?host=remote",
            "postgresql+psycopg://tester@127.0.0.1:5432/tenali_test?hostaddr=10.0.0.1",
            "postgresql+psycopg://tester@127.0.0.1:5432/tenali_test?service=prod",
            "postgresql+psycopg://tester@127.0.0.1/tenali_test",
            "postgresql+psycopg:///tenali_test",
        ):
            with self.subTest(url=bad), self.assertRaises(ValueError):
                validated_test_url(bad, [])
        with self.assertRaises(ValueError):
            validated_test_url(valid, ["postgresql://app@elsewhere:5432/tenali_gl_test"])
        with self.assertRaises(ValueError):
            validated_test_url(valid, ["not a valid URL"])
        with self.assertRaises(ValueError):
            validated_test_url(valid, ["postgresql://app@localhost:5432/other?dbname=tenali_gl_test"])

    def test_missing_or_unsafe_url_never_constructs_engine(self):
        with patch.dict(os.environ, {}, clear=True), patch(__name__ + ".create_engine") as engine:
            with self.assertRaises(unittest.SkipTest):
                GeneralLedgerPostgresTests.setUpClass()
            engine.assert_not_called()
        with patch.dict(os.environ, {TEST_URL_ENV: "postgresql+psycopg://u@remote:5432/db_test"}, clear=True):
            with patch(__name__ + ".dotenv_values", return_value={}), patch(__name__ + ".create_engine") as engine:
                with self.assertRaises(ValueError):
                    GeneralLedgerPostgresTests.setUpClass()
                engine.assert_not_called()


class GeneralLedgerPostgresTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        raw = os.environ.get(TEST_URL_ENV)
        if not raw:
            raise unittest.SkipTest(f"{TEST_URL_ENV} is not set")
        app_env = dotenv_values(API_DIR / ".env")
        url, hostaddr = validated_test_url(raw, [os.environ.get("DATABASE_URL"), app_env.get("DATABASE_URL")])
        cls.schema = "tenali_gl_test_" + uuid4().hex
        cls.engine = create_engine(
            url,
            connect_args={"hostaddr": hostaddr, "options": f"-csearch_path={cls.schema},public -cstatement_timeout=10000"},
        )
        try:
            with cls.engine.begin() as conn:
                # The cluster role is provisioned externally, never created or altered here.
                safe_role = conn.execute(text("""
                    select not rolsuper and not rolbypassrls
                    from pg_roles where rolname='tenali_runtime'
                """)).scalar_one_or_none()
                if safe_role is not True:
                    raise RuntimeError("Provision a non-superuser, non-BYPASSRLS tenali_runtime role")
                can_set_role = conn.execute(text("""
                    select current_user <> 'tenali_runtime'
                           and pg_has_role(current_user,'tenali_runtime','MEMBER')
                """)).scalar_one()
                if not can_set_role:
                    raise RuntimeError("The test user must be a different role and a member of tenali_runtime")
                conn.exec_driver_sql(f'create schema "{cls.schema}"')
                conn.exec_driver_sql(f'grant usage on schema "{cls.schema}" to tenali_runtime')
                conn.exec_driver_sql("""
                    create table companies (id uuid primary key);
                    create table tenant_users (id uuid primary key);
                    create table accounting_period_locks (
                        id uuid primary key default gen_random_uuid(),
                        company_id uuid not null references companies(id),
                        period_start date not null, period_end date not null,
                        reason text, closed_by text, is_active boolean not null default true,
                        created_at timestamptz not null default now(), reopened_at timestamptz,
                        reopened_by text, reopen_reason text
                    );
                    create function tenali_current_company() returns uuid language sql stable as $$
                        select nullif(current_setting('app.tenant_id',true),'')::uuid
                    $$;
                    grant select,insert,update on accounting_period_locks to tenali_runtime;
                """)
                spec = importlib.util.spec_from_file_location(
                    "test_gl_migration", API_DIR / "alembic" / "versions" / "070_general_ledger.py"
                )
                migration = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(migration)
                with Operations.context(MigrationContext.configure(conn)):
                    migration.upgrade()
        except Exception:
            cls.engine.dispose()
            raise

    @classmethod
    def tearDownClass(cls):
        try:
            with cls.engine.begin() as conn:
                conn.exec_driver_sql(f'drop schema "{cls.schema}" cascade')
        finally:
            cls.engine.dispose()

    def setUp(self):
        self.company = uuid4()
        self.other = uuid4()
        with self.engine.begin() as conn:
            conn.execute(text("insert into companies(id) values (:a),(:b)"),
                         {"a": self.company, "b": self.other})
        with self.session(self.company) as db:
            self.cash = ledger.create_account(db, self.company, LedgerAccountCreate(
                code="100", name="Cash", account_type="asset"))["id"]
            self.capital = ledger.create_account(db, self.company, LedgerAccountCreate(
                code="300", name="Capital", account_type="equity"))["id"]
            self.sales = ledger.create_account(db, self.company, LedgerAccountCreate(
                code="400", name="Sales", account_type="income"))["id"]
            self.rent = ledger.create_account(db, self.company, LedgerAccountCreate(
                code="500", name="Rent", account_type="expense"))["id"]
        with self.session(self.other) as db:
            self.other_account = ledger.create_account(db, self.other, LedgerAccountCreate(
                code="100", name="Other cash", account_type="asset"))["id"]

    @contextmanager
    def session(self, company):
        with Session(self.engine) as db:
            db.info.update(tenant_context={"company_id": str(company)}, tenali_managed_schema=True)
            try:
                db.execute(text("set local role tenali_runtime"))
                db.execute(text("select set_config('app.tenant_id', :company, true)"),
                           {"company": str(company)})
                yield db
                db.commit()
            except BaseException:
                db.rollback()
                raise

    def voucher(self, source, day=date(2026, 1, 1), debit=None, credit=None, amount="100.00"):
        return VoucherCreate(voucher_date=day, description="Test posting", source_type="test",
                             source_id=source, lines=[
                                 LedgerLine(account_id=debit or self.cash, debit=amount),
                                 LedgerLine(account_id=credit or self.capital, credit=amount)])

    @contextmanager
    def pg_error(self, code):
        with self.assertRaises(DBAPIError) as error:
            yield
        self.assertEqual(getattr(error.exception.orig, "sqlstate", None), code)

    def test_borrowing_migration_accepts_runtime_schema_without_losing_constraints(self):
        spec = importlib.util.spec_from_file_location(
            "test_borrowing_migration", API_DIR / "alembic" / "versions" / "020_borrowing_source_links.py"
        )
        migration = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(migration)
        with self.engine.begin() as conn:
            fixture = conn.begin_nested()
            conn.exec_driver_sql("create table account_transactions (id uuid primary key)")
            conn.exec_driver_sql("create table borrowings (company_id uuid not null, source_transaction_id uuid)")
            conn.exec_driver_sql("""
                create unique index uq_borrowings_source_transaction
                on borrowings(company_id,source_transaction_id) where source_transaction_id is not null
            """)
            with Operations.context(MigrationContext.configure(conn)):
                migration.upgrade()
                migration.upgrade()
            source = uuid4()
            conn.execute(text("insert into account_transactions(id) values (:id)"), {"id": source})
            conn.execute(text("insert into borrowings(company_id,source_transaction_id) values (:c,:id)"),
                         {"c": self.company, "id": source})
            nested = conn.begin_nested()
            with self.assertRaises(DBAPIError):
                conn.execute(text("insert into borrowings(company_id,source_transaction_id) values (:c,:id)"),
                             {"c": self.company, "id": source})
            nested.rollback()
            nested = conn.begin_nested()
            with self.assertRaises(DBAPIError):
                conn.execute(text("insert into borrowings(company_id,source_transaction_id) values (:c,:id)"),
                             {"c": self.company, "id": uuid4()})
            nested.rollback()
            fixture.rollback()

            fixture = conn.begin_nested()
            conn.exec_driver_sql("create table account_transactions (id uuid primary key)")
            conn.exec_driver_sql("create table borrowings (company_id uuid not null)")
            with Operations.context(MigrationContext.configure(conn)):
                migration.upgrade()
            columns = conn.exec_driver_sql(
                "select attname from pg_attribute where attrelid='borrowings'::regclass and not attisdropped"
            ).scalars().all()
            self.assertIn("source_transaction_id", columns)
            fixture.rollback()

            fixture = conn.begin_nested()
            conn.exec_driver_sql("create table account_transactions (id uuid primary key)")
            conn.exec_driver_sql("create table borrowings (company_id uuid not null, source_transaction_id uuid)")
            conn.exec_driver_sql("create index uq_borrowings_source_transaction on borrowings(company_id)")
            with self.assertRaisesRegex(DBAPIError, "incompatible definition"):
                with Operations.context(MigrationContext.configure(conn)):
                    migration.upgrade()
            fixture.rollback()

    def test_manual_reports_cover_periods_and_disclose_excluded_sources(self):
        with self.session(self.company) as db:
            for source, day, debit, credit, amount in (
                ("capital", date(2026, 1, 1), self.cash, self.capital, "1000"),
                ("sale", date(2026, 1, 2), self.cash, self.sales, "100"),
                ("rent", date(2026, 1, 3), self.rent, self.cash, "20"),
            ):
                payload = self.voucher(source, day, debit, credit, amount)
                ledger.post_voucher(db, self.company, payload.model_copy(update={"source_type": "manual"}))
            ledger.post_voucher(db, self.company, self.voucher(
                "other", date(2026, 1, 4), self.cash, self.sales, "999"
            ).model_copy(update={"source_type": "invoice"}))

            periods = (
                (date(2026, 1, 2), date(2026, 1, 2), Decimal("100")),
                (date(2026, 1, 1), date(2026, 1, 7), Decimal("80")),
                (date(2026, 1, 1), date(2026, 1, 31), Decimal("80")),
                (date(2026, 1, 1), date(2026, 3, 31), Decimal("80")),
                (date(2026, 1, 1), date(2026, 6, 30), Decimal("80")),
                (date(2026, 1, 1), date(2026, 12, 31), Decimal("80")),
            )
            for start, end, expected in periods:
                with self.subTest(start=start, end=end):
                    report = manual_reports.profit_and_loss(db, str(self.company), start, end)
                    self.assertEqual(report["net_income"], expected)
                    self.assertTrue(report["scope"]["manual_only"])
                    self.assertEqual(report["scope"]["excluded_posted_voucher_count"], int(end >= date(2026, 1, 4)))
            trial = manual_reports.trial_balance(db, str(self.company), date(2026, 12, 31))
            sheet = manual_reports.balance_sheet(db, str(self.company), date(2026, 12, 31))
            self.assertEqual(trial["debit_total"], Decimal("1100"))
            self.assertEqual(trial["debit_total"], trial["credit_total"])
            self.assertEqual(sheet["asset_total"], Decimal("1080"))
            self.assertEqual(sheet["asset_total"], sheet["liabilities_and_equity"])
            self.assertEqual(sheet["scope"]["excluded_posted_source_types"], ["invoice"])
            account = manual_reports.account_ledger(
                db, str(self.company), self.cash, date(2026, 1, 2), date(2026, 1, 31), 1
            )
            self.assertEqual(account["opening_balance"], Decimal("1000"))
            self.assertEqual(account["displayed_closing_balance"], Decimal("1100"))
            self.assertTrue(account["has_more"])
            account_next = manual_reports.account_ledger(
                db, str(self.company), self.cash, date(2026, 1, 2), date(2026, 1, 31),
                1, account["next_cursor"],
            )
            self.assertEqual(account_next["displayed_closing_balance"], Decimal("1080"))
            self.assertFalse(account_next["has_more"])
            book = manual_reports.day_book(db, str(self.company), date(2026, 1, 1), date(2026, 1, 31), 2)
            self.assertTrue(book["has_more"])
            self.assertEqual(len(book["items"]), 2)
            self.assertEqual([len(voucher["lines"]) for voucher in book["items"]], [2, 2])
            self.assertEqual(book["scope"]["excluded_posted_source_types"], ["invoice"])
            book_next = manual_reports.day_book(
                db, str(self.company), date(2026, 1, 1), date(2026, 1, 31), 2, book["next_cursor"]
            )
            self.assertEqual(len(book_next["items"]), 1)
            self.assertFalse(book_next["has_more"])

    def test_replay_conflict_and_concurrent_posting(self):
        payload = self.voucher("same")
        started = threading.Event()
        with self.session(self.company) as first:
            one = ledger.post_voucher(first, self.company, payload)

            def retry():
                with self.session(self.company) as second:
                    started.set()
                    return ledger.post_voucher(second, self.company, payload)

            with ThreadPoolExecutor(max_workers=1) as pool:
                future = pool.submit(retry)
                try:
                    self.assertTrue(started.wait(5))
                    with self.assertRaises(FutureTimeout):
                        future.result(timeout=0.25)
                finally:
                    first.commit()
                two = future.result(timeout=10)
        self.assertFalse(one["replayed"])
        self.assertEqual(two, {"id": one["id"], "replayed": True})
        negative_zero = payload.model_copy(update={"lines": [
            LedgerLine(account_id=self.cash, debit="100", credit="-0.00"),
            LedgerLine(account_id=self.capital, debit="-0.00", credit="100"),
        ]})
        with self.session(self.company) as db:
            self.assertEqual(ledger.post_voucher(db, self.company, negative_zero),
                             {"id": one["id"], "replayed": True})
        with self.assertRaises(HTTPException) as exc, self.session(self.company) as db:
            ledger.post_voucher(db, self.company, self.voucher("same", amount="101"))
        self.assertEqual(exc.exception.status_code, 409)
        with self.session(self.company) as db:
            self.assertEqual(db.execute(text("select count(*) from gl_vouchers where posted")).scalar_one(), 1)

    def test_rls_and_tenant_foreign_keys(self):
        with self.session(self.company) as db:
            voucher = ledger.post_voucher(db, self.company, self.voucher("tenant"))
        with self.session(self.other) as db:
            self.assertEqual(len(ledger.list_accounts(db, self.other)), 1)
            self.assertEqual(db.execute(text("select count(*) from gl_vouchers")).scalar_one(), 0)
            self.assertEqual(db.execute(text("select count(*) from gl_lines")).scalar_one(), 0)
        with Session(self.engine) as db:
            db.execute(text("set local role tenali_runtime"))
            self.assertEqual(db.execute(text("select count(*) from gl_accounts")).scalar_one(), 0)
        with self.assertRaises(HTTPException), self.session(self.company) as db:
            ledger.post_voucher(db, self.company, self.voucher("foreign", debit=self.other_account))
        with self.pg_error("P0001"), self.session(self.other) as db:
            db.execute(text("""
                insert into gl_lines(company_id,voucher_id,line_no,account_id,debit,credit)
                values (:company,:voucher,99,:account,1,0)
            """), {"company": self.other, "voucher": voucher["id"], "account": self.other_account})
        with self.pg_error("42501"), self.session(self.other) as db:
            db.execute(text("""
                insert into gl_accounts(company_id,code,name,account_type)
                values (:company,'x','Wrong tenant','asset')
            """), {"company": self.company})
        with self.pg_error("23503"), self.session(self.company) as db:
            draft = db.execute(text("""
                insert into gl_vouchers(company_id,voucher_date,description,source_type,source_id,payload_hash)
                values (:c,'2026-01-01','draft','test','foreign-account',:hash) returning id
            """), {"c": self.company, "hash": "a" * 64}).scalar_one()
            db.execute(text("""
                insert into gl_lines(company_id,voucher_id,line_no,account_id,debit,credit)
                values (:c,:id,1,:account,1,0)
            """), {"c": self.company, "id": draft, "account": self.other_account})

    def test_database_guards_balance_money_and_immutability(self):
        with self.pg_error("P0001"), self.session(self.company) as db:
            db.execute(text("""
                insert into gl_vouchers(company_id,voucher_date,description,source_type,source_id,payload_hash,posted)
                values (:c,'2026-01-01','bad','test','bad',:hash,true)
            """), {"c": self.company, "hash": "a" * 64})
        with self.pg_error("P0001"), self.session(self.company) as db:
            ident = db.execute(text("""
                insert into gl_vouchers(company_id,voucher_date,description,source_type,source_id,payload_hash)
                values (:c,'2026-01-01','bad','test','bad',:hash) returning id
            """), {"c": self.company, "hash": "a" * 64}).scalar_one()
            db.execute(text("""
                insert into gl_lines(company_id,voucher_id,line_no,account_id,debit,credit)
                values (:c,:id,1,:account,10,0),(:c,:id,2,:account,0,9)
            """), {"c": self.company, "id": ident, "account": self.cash})
            db.execute(text("update gl_vouchers set posted=true where id=:id"), {"id": ident})
        with self.pg_error("23514"), self.session(self.company) as db:
            ident = db.execute(text("""
                insert into gl_vouchers(company_id,voucher_date,description,source_type,source_id,payload_hash)
                values (:c,'2026-01-01','bad','test','nan',:hash) returning id
            """), {"c": self.company, "hash": "a" * 64}).scalar_one()
            db.execute(text("""
                insert into gl_lines(company_id,voucher_id,line_no,account_id,debit,credit)
                values (:c,:id,1,:account,'NaN'::numeric,0)
            """), {"c": self.company, "id": ident, "account": self.cash})
        with self.session(self.company) as db:
            voucher = ledger.post_voucher(db, self.company, self.voucher("immutable"))
        with self.pg_error("23505"), self.session(self.company) as db:
            db.execute(text("""
                insert into gl_vouchers(company_id,voucher_date,description,source_type,source_id,payload_hash)
                values (:c,'2026-01-01','duplicate','test','immutable',:hash)
            """), {"c": self.company, "hash": "a" * 64})
        for statement in (
            "update gl_vouchers set description='altered' where id=:id",
            "update gl_lines set debit=2 where voucher_id=:id",
            "insert into gl_lines(company_id,voucher_id,line_no,account_id,debit,credit) values (:c,:id,3,:account,1,0)",
        ):
            with self.subTest(statement=statement), self.pg_error("P0001"), self.session(self.company) as db:
                db.execute(text(statement), {"id": voucher["id"], "c": self.company, "account": self.cash})
        with self.pg_error("P0001"), self.session(self.company) as db:
            db.execute(text("update gl_accounts set account_type='income' where id=:id"), {"id": self.cash})
        with self.session(self.company) as db:
            db.execute(text("update gl_accounts set is_active=false where id=:id"), {"id": self.cash})
        with self.assertRaises(HTTPException) as exc, self.session(self.company) as db:
            ledger.post_voucher(db, self.company, self.voucher("inactive"))
        self.assertEqual(exc.exception.status_code, 422)

    def test_reversal_validation_and_duplicate(self):
        with self.session(self.company) as db:
            original = ledger.post_voucher(db, self.company, self.voucher("original"))["id"]
        reversal = VoucherReversal(voucher_date=date(2026, 1, 2), description="Reverse",
                                   source_type="test", source_id="reverse")
        with self.session(self.company) as db:
            reversed_id = ledger.reverse_voucher(db, self.company, original, reversal)["id"]
        with self.session(self.company) as db:
            self.assertTrue(ledger.reverse_voucher(db, self.company, original, reversal)["replayed"])
            self.assertEqual(ledger.trial_balance(db, self.company, date(2026, 1, 2))["debit_total"], Decimal(0))
        for target, payload in (
            (original, reversal.model_copy(update={"source_id": "different"})),
            (reversed_id, reversal.model_copy(update={"source_id": "reverse-again"})),
        ):
            with self.assertRaises(HTTPException), self.session(self.company) as db:
                ledger.reverse_voucher(db, self.company, target, payload)
        with self.pg_error("P0001"), self.session(self.company) as db:
            ident = db.execute(text("""
                insert into gl_vouchers(company_id,voucher_date,description,source_type,source_id,payload_hash,reversal_of)
                values (:c,'2026-01-03','bad reverse','test','bad-reverse',:hash,:original) returning id
            """), {"c": self.company, "hash": "a" * 64, "original": reversed_id}).scalar_one()
            db.execute(text("""
                insert into gl_lines(company_id,voucher_id,line_no,account_id,debit,credit)
                values (:c,:id,1,:cash,100,0),(:c,:id,2,:capital,0,100)
            """), {"c": self.company, "id": ident, "cash": self.cash, "capital": self.capital})
            db.execute(text("update gl_vouchers set posted=true where id=:id"), {"id": ident})
        with self.session(self.company) as db:
            second = ledger.post_voucher(db, self.company, self.voucher("second-original"))["id"]
        with self.pg_error("P0001"), self.session(self.company) as db:
            ident = db.execute(text("""
                insert into gl_vouchers(company_id,voucher_date,description,source_type,source_id,payload_hash,reversal_of)
                values (:c,'2026-01-03','bad reverse','test','bad-inversion',:hash,:original) returning id
            """), {"c": self.company, "hash": "a" * 64, "original": second}).scalar_one()
            db.execute(text("""
                insert into gl_lines(company_id,voucher_id,line_no,account_id,debit,credit)
                values (:c,:id,1,:cash,0,99),(:c,:id,2,:capital,99,0)
            """), {"c": self.company, "id": ident, "cash": self.cash, "capital": self.capital})
            db.execute(text("update gl_vouchers set posted=true where id=:id"), {"id": ident})

    def test_closing_period_serializes_against_posting(self):
        started = threading.Event()
        with self.session(self.company) as posting:
            ledger.post_voucher(posting, self.company, self.voucher("before-close"))

            def close():
                with self.session(self.company) as db:
                    started.set()
                    return AccountsService(db).close_period(str(self.company), PeriodLockCreate(
                        period_start=date(2026, 1, 1), period_end=date(2026, 1, 31)))

            with ThreadPoolExecutor(max_workers=1) as pool:
                future = pool.submit(close)
                try:
                    self.assertTrue(started.wait(5))
                    with self.assertRaises(FutureTimeout):
                        future.result(timeout=0.25)
                finally:
                    posting.commit()
                future.result(timeout=10)
        with self.assertRaises(HTTPException) as exc, self.session(self.company) as db:
            ledger.post_voucher(db, self.company, self.voucher("after-close"))
        self.assertEqual(exc.exception.status_code, 422)
        with self.pg_error("P0001"), self.session(self.company) as db:
            ident = db.execute(text("""
                insert into gl_vouchers(company_id,voucher_date,description,source_type,source_id,payload_hash)
                values (:c,'2026-01-01','closed','test','closed-direct',:hash) returning id
            """), {"c": self.company, "hash": "a" * 64}).scalar_one()
            db.execute(text("""
                insert into gl_lines(company_id,voucher_id,line_no,account_id,debit,credit)
                values (:c,:id,1,:cash,100,0),(:c,:id,2,:capital,0,100)
            """), {"c": self.company, "id": ident, "cash": self.cash, "capital": self.capital})
            db.execute(text("update gl_vouchers set posted=true where id=:id"), {"id": ident})

    def test_post_waits_for_period_close_then_rejects(self):
        started = threading.Event()
        with self.session(self.company) as closing:
            ledger.lock_ledger_period(closing, str(self.company))
            closing.execute(text("""
                insert into accounting_period_locks(company_id,period_start,period_end)
                values (:company,'2026-01-01','2026-01-31')
            """), {"company": self.company})

            def post():
                with self.session(self.company) as db:
                    started.set()
                    return ledger.post_voucher(db, self.company, self.voucher("closing-race"))

            with ThreadPoolExecutor(max_workers=1) as pool:
                future = pool.submit(post)
                try:
                    self.assertTrue(started.wait(5))
                    with self.assertRaises(FutureTimeout):
                        future.result(timeout=0.25)
                finally:
                    closing.commit()
                with self.assertRaises(HTTPException) as exc:
                    future.result(timeout=10)
                self.assertEqual(exc.exception.status_code, 422)

    def test_report_dates_and_unposted_exclusion(self):
        with self.session(self.company) as db:
            ledger.post_voucher(db, self.company, self.voucher("capital", date(2026, 1, 1)))
            ledger.post_voucher(db, self.company, self.voucher("sale", date(2026, 2, 1),
                                credit=self.sales, amount="30"))
            ledger.post_voucher(db, self.company, self.voucher("rent", date(2026, 2, 28),
                                debit=self.rent, credit=self.cash, amount="10"))
            ledger.post_voucher(db, self.company, self.voucher("later", date(2026, 3, 1),
                                credit=self.sales, amount="50"))
            draft = db.execute(text("""
                insert into gl_vouchers(company_id,voucher_date,description,source_type,source_id,payload_hash)
                values (:c,'2026-02-01','draft','test','draft',:hash) returning id
            """), {"c": self.company, "hash": "a" * 64}).scalar_one()
            db.execute(text("""
                insert into gl_lines(company_id,voucher_id,line_no,account_id,debit,credit)
                values (:c,:id,1,:cash,1000,0),(:c,:id,2,:sales,0,1000)
            """), {"c": self.company, "id": draft, "cash": self.cash, "sales": self.sales})
        with self.session(self.company) as db:
            jan = ledger.trial_balance(db, self.company, date(2026, 1, 31))
            self.assertEqual(jan["debit_total"], Decimal("100"))
            feb = ledger.profit_and_loss(db, self.company, date(2026, 2, 1), date(2026, 2, 28))
            self.assertEqual(feb["net_income"], Decimal("20"))
            sheet = ledger.balance_sheet(db, self.company, date(2026, 2, 28))
            self.assertEqual(sheet["asset_total"], Decimal("120"))
            self.assertEqual(sheet["liabilities_and_equity"], Decimal("120"))
