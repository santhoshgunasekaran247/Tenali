"""PostgreSQL integration tests restricted to the agent's disposable cluster."""
from contextlib import contextmanager
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
from datetime import date
from decimal import Decimal
import os
from pathlib import Path
import subprocess
from threading import Barrier, Event
import unittest
from unittest.mock import patch
from urllib.parse import urlparse
from uuid import uuid4


ROOT = Path(__file__).resolve().parents[2]
CLUSTER = ROOT / ".cash_gl_pg17_validation"


@unittest.skipUnless(os.getenv("TENALI_CASH_GL_DISPOSABLE_TEST") == "1", "Disposable cash GL database not requested")
class CashGLPostgresTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        raw = os.environ.get("DATABASE_URL", "")
        url = urlparse(raw)
        port_file = CLUSTER / "port.txt"
        if (url.scheme != "postgresql+psycopg" or url.hostname != "127.0.0.1"
                or url.username != "cash_gl_test_admin" or url.password or url.query
                or url.path != "/tenali_cash_gl_disposable_test" or not port_file.is_file()
                or str(url.port) != port_file.read_text().strip()
                or any(name.upper().startswith("PG") for name in os.environ)):
            raise RuntimeError("Refusing non-disposable database configuration")
        status = subprocess.run([str(CLUSTER / "pgsql" / "bin" / "pg_ctl.exe"),
                                 "-D", str(CLUSTER / "data"), "status"],
                                capture_output=True, text=True, timeout=10)
        if status.returncode != 0:
            raise RuntimeError("Disposable PostgreSQL cluster is not running")
        import dotenv
        cls.dotenv_patch = patch.object(dotenv, "load_dotenv", return_value=False)
        cls.dotenv_patch.start()
        try:
            from sqlalchemy import create_engine, text
            from app.services import cash_gl, general_ledger
            from app.services.accounts_service import AccountsService
            cls.text, cls.cash_gl, cls.ledger, cls.accounts = staticmethod(text), cash_gl, general_ledger, AccountsService
            cls.engine = create_engine(raw, connect_args={"hostaddr": "127.0.0.1", "sslmode": "disable",
                                                           "connect_timeout": 5})
            with cls.engine.connect() as conn:
                directory = Path(conn.exec_driver_sql("show data_directory").scalar_one()).resolve()
                version = int(conn.exec_driver_sql("show server_version_num").scalar_one())
                revision = conn.exec_driver_sql("select version_num from alembic_version").scalar_one()
                safe = conn.exec_driver_sql("""select not rolsuper and not rolbypassrls and not rolcanlogin
                    from pg_roles where rolname='tenali_runtime'""").scalar_one()
                if directory != (CLUSTER / "data").resolve() or not 170000 <= version < 180000:
                    raise RuntimeError("Connected server is not the disposable PostgreSQL 17 cluster")
                if revision != "073_cash_gl_mapping" or not safe:
                    raise RuntimeError("Expected migration 073 and a non-superuser runtime role")
        except BaseException:
            if hasattr(cls, "engine"):
                cls.engine.dispose()
            cls.dotenv_patch.stop()
            raise

    @classmethod
    def tearDownClass(cls):
        cls.engine.dispose()
        cls.dotenv_patch.stop()

    def setUp(self):
        self.company = uuid4()
        self.flags = patch.dict(os.environ, {
            "TENALI_GENERAL_LEDGER_ENABLED": "true", "TENALI_CASH_GL_ENABLED": "true",
            "TENALI_CASH_GL_TEST_COMPANY_IDS": str(self.company),
        })
        self.flags.start()
        self.addCleanup(self.flags.stop)
        with self.engine.begin() as conn:
            conn.execute(self.text("insert into companies(id,company_name) values(:id,'Disposable cash GL test')"),
                         {"id": self.company})
            conn.execute(self.text("""insert into stores(company_id,code,name,kind,holds_stock,is_default)
                values(:id,'MAIN','Main','offline',true,true)"""), {"id": self.company})

    @contextmanager
    def tenant(self, company=None):
        from sqlalchemy.orm import Session
        company = company or self.company
        db = Session(self.engine)
        db.info.update(tenant_context={"company_id": str(company), "role": "owner", "user_id": None},
                       tenali_managed_schema=True)
        try:
            db.execute(self.text("set local role tenali_runtime"))
            db.execute(self.text("""select set_config('app.tenant_id',:company,true),
                set_config('app.actor_user_id','',true)"""), {"company": str(company)})
            yield db
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    def provision(self):
        from app.schemas.accounts import AccountCreate
        from app.schemas.general_ledger import LedgerAccountCreate
        with self.tenant() as db:
            service = self.accounts(db)
            bank = service.create_account(str(self.company), AccountCreate(nickname="Bank", account_type="bank"),
                                          commit=False)["id"]
            cash = service.create_account(str(self.company), AccountCreate(nickname="Cash", account_type="cash"),
                                          commit=False)["id"]
            bank_gl = self.ledger.create_account(db, self.company,
                LedgerAccountCreate(code="100", name="Bank GL", account_type="asset"))["id"]
            cash_gl = self.ledger.create_account(db, self.company,
                LedgerAccountCreate(code="101", name="Cash GL", account_type="asset"))["id"]
            expense_gl = self.ledger.create_account(db, self.company,
                LedgerAccountCreate(code="500", name="Expense GL", account_type="expense"))["id"]
            self.cash_gl.set_mapping(db, self.company, bank, bank_gl)
            self.cash_gl.set_mapping(db, self.company, cash, cash_gl)
            self.cash_gl.activate(db, self.company, "NEW TEST TENANT")
        return bank, cash, bank_gl, cash_gl, expense_gl

    def transaction(self, **values):
        from app.schemas.accounts import AccountTransactionCreate
        with self.tenant() as db:
            return self.accounts(db).create_transaction(str(self.company), AccountTransactionCreate(
                amount=Decimal("12.34"), transaction_date=date(2026, 1, 1), **values), commit=False)

    def test_posting_reversal_and_duplicate_retry(self):
        from app.schemas.accounts import TransactionReverseCreate
        bank, cash, bank_gl, cash_gl, expense = self.provision()
        outflow = self.transaction(from_account_id=bank, counterpart_ledger_account_id=expense)
        inflow = self.transaction(to_account_id=bank, counterpart_ledger_account_id=expense)
        transfer = self.transaction(from_account_id=bank, to_account_id=cash)
        expected = [(outflow, expense, bank_gl), (inflow, bank_gl, expense), (transfer, cash_gl, bank_gl)]
        with self.tenant() as db:
            for tx, debit, credit in expected:
                rows = db.execute(self.text("""select l.account_id,l.debit,l.credit from account_transactions t
                    join gl_lines l on l.company_id=t.company_id and l.voucher_id=t.cash_gl_voucher_id
                    where t.company_id=:company and t.id=:id order by l.line_no"""),
                    {"company": self.company, "id": tx["id"]}).mappings().all()
                self.assertEqual([(r["account_id"], r["debit"], r["credit"]) for r in rows],
                                 [(debit, Decimal("12.34"), Decimal("0")), (credit, Decimal("0"), Decimal("12.34"))])
        payload = TransactionReverseCreate(transaction_date=date(2026, 1, 2), notes="Undo")
        with self.tenant() as db:
            result = self.accounts(db).reverse_transaction(str(outflow["id"]), str(self.company), payload, commit=False)
        with self.tenant() as db:
            retry = self.accounts(db).reverse_transaction(str(outflow["id"]), str(self.company), payload, commit=False)
            self.assertEqual(retry["reversal_transaction"]["id"], result["reversal_transaction"]["id"])
            rows = db.execute(self.text("""select v.reversal_of,l.account_id,l.debit,l.credit
                from account_transactions t join gl_vouchers v on v.company_id=t.company_id and v.id=t.cash_gl_voucher_id
                join gl_lines l on l.company_id=v.company_id and l.voucher_id=v.id
                where t.id=:id and t.company_id=:company order by l.line_no"""),
                {"id": result["reversal_transaction"]["id"], "company": self.company}).mappings().all()
            self.assertIsNotNone(rows[0]["reversal_of"])
            self.assertEqual([(r["account_id"], r["debit"], r["credit"]) for r in rows],
                             [(expense, Decimal(0), Decimal("12.34")), (bank_gl, Decimal("12.34"), Decimal(0))])
            self.cash_gl.set_mapping(db, self.company, bank, bank_gl)

    def test_deferred_and_immutable_guards_and_disabled_flag(self):
        from fastapi import HTTPException
        from sqlalchemy.exc import IntegrityError
        from app.schemas.accounts import AccountTransactionCreate
        bank, _, bank_gl, _, expense = self.provision()
        with self.assertRaises(HTTPException):
            self.transaction(from_account_id=bank)
        with self.assertRaises(IntegrityError):
            with self.tenant() as db:
                db.execute(self.text("""insert into account_transactions(company_id,from_account_id,amount,transaction_date)
                    values(:company,:account,10,'2026-01-01')"""), {"company": self.company, "account": bank})
        with self.assertRaises(IntegrityError):
            with self.tenant() as db:
                db.execute(self.text("""insert into account_transactions(company_id,from_account_id,amount,transaction_date,source_type)
                    values(:company,:account,10,'2026-01-01','purchase_payment')"""),
                    {"company": self.company, "account": bank})
        tx = self.transaction(from_account_id=bank, counterpart_ledger_account_id=expense)
        for sql in ("update account_transactions set amount=99 where id=:id",
                    "delete from account_transactions where id=:id"):
            with self.subTest(sql=sql), self.assertRaises(IntegrityError):
                with self.tenant() as db:
                    db.execute(self.text(sql), {"id": tx["id"]})
        with patch.dict(os.environ, {"TENALI_CASH_GL_ENABLED": ""}), self.assertRaises(IntegrityError):
            with self.tenant() as db:
                self.accounts(db).create_transaction(str(self.company), AccountTransactionCreate(
                    from_account_id=bank, amount=Decimal("1.00"), transaction_date=date(2026, 1, 1)), commit=False)
        with self.tenant() as db:
            count = db.execute(self.text("select count(*) from account_transactions where company_id=:company"),
                               {"company": self.company}).scalar_one()
            self.assertEqual(count, 1)

    def test_concurrent_reversal_is_idempotent(self):
        from app.schemas.accounts import TransactionReverseCreate
        bank, _, _, _, expense = self.provision()
        tx = self.transaction(from_account_id=bank, counterpart_ledger_account_id=expense)
        barrier = Barrier(2)
        def reverse():
            with self.tenant() as db:
                barrier.wait(timeout=10)
                return self.accounts(db).reverse_transaction(str(tx["id"]), str(self.company),
                    TransactionReverseCreate(transaction_date=date(2026, 1, 2), notes="Undo"), commit=False)
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(reverse) for _ in range(2)]
            results = [future.result(timeout=30) for future in futures]
        self.assertEqual(results[0]["reversal_transaction"]["id"], results[1]["reversal_transaction"]["id"])

    def test_closed_period_and_reopen(self):
        from fastapi import HTTPException
        from app.schemas.accounts import PeriodLockCreate, PeriodLockReopen
        bank, _, _, _, expense = self.provision()
        with self.tenant() as db:
            closed = self.accounts(db).close_period(str(self.company), PeriodLockCreate(
                period_start=date(2026, 1, 1), period_end=date(2026, 1, 31)))
        with self.assertRaises(HTTPException) as error:
            self.transaction(from_account_id=bank, counterpart_ledger_account_id=expense)
        self.assertIn("closed", error.exception.detail.lower())
        with self.tenant() as db:
            self.accounts(db).reopen_period(str(closed["id"]), str(self.company), PeriodLockReopen())
        self.transaction(from_account_id=bank, counterpart_ledger_account_id=expense)

    def test_close_waits_for_inflight_post_and_reopen_waits_for_period_lock(self):
        from app.schemas.accounts import AccountTransactionCreate, PeriodLockCreate, PeriodLockReopen
        bank, _, _, _, expense = self.provision()
        posted, release, closing = Event(), Event(), Event()
        def post():
            with self.tenant() as db:
                self.accounts(db).create_transaction(str(self.company), AccountTransactionCreate(
                    from_account_id=bank, counterpart_ledger_account_id=expense, amount=Decimal("3"),
                    transaction_date=date(2026, 1, 1)), commit=False)
                posted.set()
                if not release.wait(10):
                    raise TimeoutError("Posting test release not signalled")
        def close():
            with self.tenant() as db:
                closing.set()
                return self.accounts(db).close_period(str(self.company), PeriodLockCreate(
                    period_start=date(2026, 1, 1), period_end=date(2026, 1, 31)))
        with ThreadPoolExecutor(max_workers=2) as pool:
            writer = pool.submit(post)
            self.assertTrue(posted.wait(10))
            closer = pool.submit(close)
            self.assertTrue(closing.wait(10))
            try:
                with self.assertRaises(FutureTimeout):
                    closer.result(timeout=0.3)
            finally:
                release.set()
            writer.result(timeout=10)
            lock_id = closer.result(timeout=10)["id"]
        held, unlock, reopening = Event(), Event(), Event()
        def hold_period():
            with self.tenant() as db:
                self.ledger.lock_ledger_period(db, str(self.company))
                held.set()
                if not unlock.wait(10):
                    raise TimeoutError("Period test release not signalled")
        def reopen():
            with self.tenant() as db:
                reopening.set()
                return self.accounts(db).reopen_period(str(lock_id), str(self.company), PeriodLockReopen())
        with ThreadPoolExecutor(max_workers=2) as pool:
            holder = pool.submit(hold_period)
            self.assertTrue(held.wait(10))
            reopener = pool.submit(reopen)
            self.assertTrue(reopening.wait(10))
            try:
                with self.assertRaises(FutureTimeout):
                    reopener.result(timeout=0.3)
            finally:
                unlock.set()
            holder.result(timeout=10)
            self.assertFalse(reopener.result(timeout=10)["is_active"])

    def test_mapped_ledger_rejects_manual_vouchers_and_remapping(self):
        from fastapi import HTTPException
        from sqlalchemy.exc import IntegrityError
        from app.schemas.general_ledger import LedgerAccountCreate, LedgerLine, VoucherCreate
        bank, _, bank_gl, _, expense = self.provision()
        self.transaction(from_account_id=bank, counterpart_ledger_account_id=expense)
        with self.assertRaises(IntegrityError):
            with self.tenant() as db:
                self.ledger.post_voucher(db, self.company, VoucherCreate(
                    voucher_date=date(2026, 1, 2), description="Forbidden direct cash",
                    source_type="manual", source_id="manual-1",
                    lines=[LedgerLine(account_id=bank_gl, debit=Decimal("1")),
                           LedgerLine(account_id=expense, credit=Decimal("1"))]))
        with self.tenant() as db:
            new_gl = self.ledger.create_account(db, self.company,
                LedgerAccountCreate(code="102", name="New bank GL", account_type="asset"))["id"]
        with self.assertRaises(HTTPException):
            with self.tenant() as db:
                self.cash_gl.set_mapping(db, self.company, bank, new_gl)
        with self.assertRaises(IntegrityError):
            with self.tenant() as db:
                db.execute(self.text("""update cash_gl_mappings set ledger_account_id=:ledger
                    where company_id=:company and account_id=:account"""),
                    {"ledger": new_gl, "company": self.company, "account": bank})
        with self.assertRaises(IntegrityError):
            with self.tenant() as db:
                self.ledger.post_voucher(db, self.company, VoucherCreate(
                    voucher_date=date(2026, 1, 2), description="Unlinked fake cash voucher",
                    source_type="account_transaction", source_id=str(uuid4()),
                    lines=[LedgerLine(account_id=new_gl, debit=Decimal("1")),
                           LedgerLine(account_id=expense, credit=Decimal("1"))]))

    def test_activation_rejects_history_and_invalid_mappings(self):
        from fastapi import HTTPException
        from app.schemas.accounts import AccountCreate, AccountTransactionCreate
        from app.schemas.general_ledger import LedgerAccountCreate
        with self.tenant() as db:
            service = self.accounts(db)
            card = service.create_account(str(self.company), AccountCreate(nickname="Card", account_type="card"),
                                          commit=False)["id"]
            bank = service.create_account(str(self.company), AccountCreate(nickname="Bank", account_type="bank"),
                                          commit=False)["id"]
            asset = self.ledger.create_account(db, self.company,
                LedgerAccountCreate(code="100", name="Cash asset", account_type="asset"))["id"]
            liability = self.ledger.create_account(db, self.company,
                LedgerAccountCreate(code="200", name="Card liability", account_type="liability"))["id"]
        for account, ledger in ((card, asset), (bank, liability)):
            with self.subTest(account=account), self.assertRaises(HTTPException):
                with self.tenant() as db:
                    self.cash_gl.set_mapping(db, self.company, account, ledger)
        with patch.dict(os.environ, {"TENALI_CASH_GL_ENABLED": ""}):
            with self.tenant() as db:
                self.accounts(db).create_transaction(str(self.company), AccountTransactionCreate(
                    from_account_id=bank, amount=Decimal("1"), transaction_date=date(2026, 1, 1)), commit=False)
        with self.assertRaises(HTTPException) as error:
            with self.tenant() as db:
                self.cash_gl.activate(db, self.company, "NEW TEST TENANT")
        self.assertIn("before this company records any sale", error.exception.detail)

    def test_tenant_isolation_for_mappings(self):
        from fastapi import HTTPException
        from app.schemas.accounts import AccountCreate
        from app.schemas.general_ledger import LedgerAccountCreate
        other = uuid4()
        with self.engine.begin() as conn:
            conn.execute(self.text("insert into companies(id,company_name) values(:id,'Other tenant')"), {"id": other})
        with self.tenant(other) as db:
            foreign = self.ledger.create_account(db, other,
                LedgerAccountCreate(code="100", name="Foreign asset", account_type="asset"))["id"]
        with self.tenant() as db:
            bank = self.accounts(db).create_account(str(self.company),
                AccountCreate(nickname="Bank", account_type="bank"), commit=False)["id"]
        with self.assertRaises(HTTPException) as error:
            with self.tenant() as db:
                self.cash_gl.set_mapping(db, self.company, bank, foreign)
        self.assertEqual(error.exception.status_code, 422)
        with self.tenant() as db:
            self.assertIsNone(db.execute(self.text("select id from gl_accounts where id=:id"),
                                         {"id": foreign}).scalar_one_or_none())

    def test_activation_waits_for_inflight_legacy_write(self):
        from fastapi import HTTPException
        from app.schemas.accounts import AccountCreate
        with self.tenant() as db:
            bank = self.accounts(db).create_account(str(self.company),
                AccountCreate(nickname="Bank", account_type="bank"), commit=False)["id"]
        inserted, release, activating = Event(), Event(), Event()
        def legacy_write():
            with self.tenant() as db:
                db.execute(self.text("""insert into account_transactions(company_id,from_account_id,amount,transaction_date)
                    values(:company,:account,10,'2026-01-01')"""), {"company": self.company, "account": bank})
                inserted.set()
                if not release.wait(10):
                    raise TimeoutError("Activation test release not signalled")
        def activate():
            with self.tenant() as db:
                activating.set()
                return self.cash_gl.activate(db, self.company, "NEW TEST TENANT")
        with ThreadPoolExecutor(max_workers=2) as pool:
            writer = pool.submit(legacy_write)
            self.assertTrue(inserted.wait(10))
            activator = pool.submit(activate)
            self.assertTrue(activating.wait(10))
            try:
                with self.assertRaises(FutureTimeout):
                    activator.result(timeout=0.3)
            finally:
                release.set()
            writer.result(timeout=10)
            with self.assertRaises(HTTPException) as error:
                activator.result(timeout=10)
            self.assertIn("before this company records any sale", error.exception.detail)
