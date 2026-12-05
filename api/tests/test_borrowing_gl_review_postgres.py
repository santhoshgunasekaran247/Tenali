"""Review-only tests, restricted to the runner-owned disposable PostgreSQL cluster."""
from contextlib import contextmanager
from datetime import date
from decimal import Decimal
import os
from pathlib import Path
import re
import unittest
from unittest.mock import patch
from uuid import uuid4

import dotenv
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

ROOT = Path(__file__).resolve().parents[2]
RAW = os.environ.get("BORROWING_GL_TEST_URL")


def install_single_login_gate(engine):
    """The API always runs with the revision-110 reviewer gate; apply it at older test revisions too."""
    import importlib.util
    path = ROOT / "api" / "alembic" / "versions" / "110_single_login_reviewer_gate.py"
    spec = importlib.util.spec_from_file_location("single_login_gate_110", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    with engine.begin() as conn:
        if conn.execute(text("select to_regprocedure('public.tenali_reviewer_gate_proof(uuid,uuid)') is not null")).scalar_one():
            conn.exec_driver_sql(module.SINGLE_LOGIN_GATE_SQL)


@unittest.skipUnless(RAW, "Run with run_borrowing_gl_isolated.py")
class BorrowingGLReviewPostgresTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if RAW != os.environ.get("DATABASE_URL"):
            raise RuntimeError("DATABASE_URL must equal the dedicated test URL")
        url = make_url(RAW)
        data = Path(os.environ.get("BORROWING_GL_TEST_DATA", "")).resolve()
        token = os.environ.get("BORROWING_GL_TEST_TOKEN", "")
        cluster = data.parent
        if (url.drivername != "postgresql+psycopg" or url.host != "127.0.0.1"
                or url.username != "borrowing_test" or not url.password or url.database != "borrowing_gl_test"
                or url.query or str(url.port) != os.environ.get("BORROWING_GL_TEST_PORT")
                or data.name != "data" or cluster.parent != ROOT
                or not re.fullmatch(r"\.borrowing-gl-test-[a-f0-9]{32}", cluster.name)
                or not re.fullmatch(r"[a-f0-9]{48}", token)
                or not (cluster / "owner.token").is_file()
                or (cluster / "owner.token").read_text(encoding="ascii") != token
                or any(name.upper().startswith("PG") for name in os.environ)):
            raise RuntimeError("Refusing non-disposable database configuration")
        cls.dotenv_patch = patch.object(dotenv, "load_dotenv", return_value=False)
        cls.dotenv_patch.start()
        try:
            cls.engine = create_engine(url, connect_args={"hostaddr": "127.0.0.1", "sslmode": "disable",
                                                           "options": "-cstatement_timeout=15000"})
            with cls.engine.connect() as conn:
                live = conn.execute(text("""select current_user, current_database(), host(inet_server_addr()),
                    inet_server_port(), current_setting('data_directory'), current_setting('server_version_num')""")).one()
                if (live[0] != url.username or live[1] != url.database or live[2] != "127.0.0.1"
                        or live[3] != url.port or Path(live[4]).resolve() != data
                        or not 170000 <= int(live[5]) < 180000):
                    raise RuntimeError("Connected server does not match the disposable PostgreSQL 17 cluster")
            from alembic import command
            from alembic.config import Config
            cfg = Config(str(ROOT / "api" / "alembic.ini"))
            cfg.set_main_option("script_location", str(ROOT / "api" / "alembic"))
            if os.environ.get("DATABASE_URL") != RAW:
                raise RuntimeError("DATABASE_URL changed before migration")
            revision_target = getattr(cls, "revision_target", "077_borrowing_gl_review")
            command.upgrade(cfg, revision_target)
            with cls.engine.connect() as conn:
                revision = conn.execute(text("select version_num from alembic_version")).scalar_one()
                safe = conn.execute(text("""select not rolsuper and not rolbypassrls and not rolcanlogin
                    from pg_roles where rolname='tenali_runtime'""")).scalar_one()
                if revision != revision_target or not safe:
                    raise RuntimeError("Unexpected revision or unsafe runtime role")
            if not getattr(cls, "legacy_reviewer_proof", False):
                install_single_login_gate(cls.engine)
            from app.services import borrowing_gl_plan, borrowing_gl_review, manual_cash_posting_plan
            cls.plan, cls.review, cls.manual = borrowing_gl_plan, borrowing_gl_review, manual_cash_posting_plan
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
        self.company, self.other, self.owner, self.staff, self.party, self.other_party, self.asset, self.liability = (
            uuid4() for _ in range(8)
        )
        with self.engine.begin() as conn:
            conn.execute(text("insert into companies(id,company_name) values(:a,'Review tenant'),(:b,'Other tenant')"),
                         {"a": self.company, "b": self.other})
            for user, role in ((self.owner, "owner"), (self.staff, "staff")):
                conn.execute(text("""insert into tenant_users(id,company_id,email,display_name,password_hash)
                    values(:id,:company,:email,'Test reviewer','test')"""),
                    {"id": user, "company": self.company, "email": f"{user}@example.invalid"})
                conn.execute(text("""insert into tenant_memberships(company_id,user_id,role,is_active)
                    values(:company,:user,:role,true)"""), {"company": self.company, "user": user, "role": role})
            conn.execute(text("""insert into parties(id,company_id,party_type,legal_name)
                values(:p,:c,'customer_vendor','Party'),(:q,:o,'customer','Other')"""),
                {"p": self.party, "c": self.company, "q": self.other_party, "o": self.other})
            conn.execute(text("""insert into gl_accounts(id,company_id,code,name,account_type)
                values(:a,:c,'A','Party asset','asset'),(:l,:c,'L','Party liability','liability')"""),
                {"a": self.asset, "l": self.liability, "c": self.company})
            conn.execute(text("""insert into stores(company_id,code,name,kind,holds_stock,is_default)
                values(:c,'MAIN','Main','offline',true,true)"""), {"c": self.company})

    @contextmanager
    def session(self, company=None, actor=None, role="owner"):
        company, actor = company or self.company, actor or self.owner
        with Session(self.engine) as db:
            db.info.update(tenant_context={"company_id": str(company), "user_id": str(actor), "role": role},
                           tenali_managed_schema=True)
            try:
                db.execute(text("set local role tenali_runtime"))
                db.execute(text("""select set_config('app.tenant_id',:company,true),
                    set_config('app.actor_user_id',:actor,true)"""),
                    {"company": str(company), "actor": str(actor)})
                yield db
                db.commit()
            except BaseException:
                db.rollback()
                raise

    def test_explicit_reviews_support_four_non_posting_plans(self):
        with self.session() as db:
            asset = self.review.record_review(db, self.party, self.asset, "asset", "Reviewed lending selection")
            liability = self.review.record_review(db, self.party, self.liability, "liability", "Reviewed borrowing selection")
            for item in (asset, liability):
                self.assertEqual(item["state"], "review_only")
                self.assertEqual(item["reviewed_by"], self.owner)
            cash_gl = self.manual.LedgerAccount(uuid4(), self.company, "asset", True)
            cash = self.manual.MappedAccount(uuid4(), self.company, "bank", True, None, cash_gl)
            for direction, row, debit, credit in (
                ("borrow", liability, cash_gl.id, self.liability),
                ("repay", liability, self.liability, cash_gl.id),
                ("lend", asset, self.asset, cash_gl.id),
                ("collect", asset, cash_gl.id, self.asset),
            ):
                selected = self.plan.PartyLedgerSelection(
                    row["company_id"], row["party_id"], row["side"],
                    self.manual.LedgerAccount(row["ledger_account_id"], row["company_id"], row["side"], True))
                voucher = self.plan.plan_borrowing_voucher(company_id=self.company, party_id=self.party,
                    source_id=uuid4(), direction=direction, voucher_date=date(2026, 1, 1),
                    description="Plan only", amount=Decimal("10.50"), cash_account=cash, selection=selected)
                self.assertEqual([(line.account_id, line.debit, line.credit) for line in voucher.lines],
                                 [(debit, Decimal("10.50"), 0), (credit, 0, Decimal("10.50"))])
            self.assertEqual(db.execute(text("select count(*) from gl_vouchers")).scalar_one(), 0)
            self.assertEqual(db.execute(text("select count(*) from borrowings")).scalar_one(), 0)

    def test_tenant_isolation_and_actual_owner_authorization(self):
        from fastapi import HTTPException
        with self.session() as db:
            self.review.record_review(db, self.party, self.asset, "asset", "Tenant review")
            with self.assertRaises(HTTPException):
                self.review.record_review(db, self.other_party, self.asset, "asset", "Wrong party")
            with self.assertRaises(HTTPException):
                self.review.record_review(db, self.party, self.asset, "liability", "Wrong classification")
        with self.session(self.other) as db:
            self.assertEqual(db.execute(text("select count(*) from borrowing_gl_reviews")).scalar_one(), 0)
            with self.assertRaises(HTTPException):
                self.review.list_reviews(db)
        # An application-role claim cannot bypass the database's actual membership check.
        with self.session(actor=self.staff) as db:
            self.assertEqual(db.execute(text("select count(*) from borrowing_gl_reviews")).scalar_one(), 0)
            with self.assertRaises(HTTPException) as error:
                self.review.record_review(db, self.party, self.asset, "asset", "Not an owner")
            self.assertEqual(error.exception.status_code, 403)

    def test_review_is_immutable_non_activating_and_transactional(self):
        with self.session() as db:
            result = self.review.record_review(db, self.party, self.asset, "asset", "Rollback review")
            db.rollback()
        with self.session() as db:
            self.assertEqual(self.review.list_reviews(db), [])
            result = self.review.record_review(db, self.party, self.asset, "asset", "Recorded review")
            with self.assertRaises(DBAPIError):
                with db.begin_nested():
                    db.execute(text("update borrowing_gl_reviews set state='active' where id=:id"), {"id": result["id"]})
            with self.assertRaises(DBAPIError):
                with db.begin_nested():
                    db.execute(text("delete from borrowing_gl_reviews where id=:id"), {"id": result["id"]})
            with self.assertRaises(DBAPIError):
                with db.begin_nested():
                    db.execute(text("""insert into borrowing_gl_reviews
                        (company_id,party_id,ledger_account_id,side,reviewed_by,notes,state)
                        values(:c,:p,:a,'asset',:u,'test','active')"""),
                        {"c": self.company, "p": self.party, "a": self.asset, "u": self.owner})
        with self.engine.begin() as conn:
            with self.assertRaises(DBAPIError):
                with conn.begin_nested():
                    conn.execute(text("update borrowing_gl_reviews set notes='changed' where id=:id"), {"id": result["id"]})

    def test_rejects_preexisting_borrowing_or_mapped_cash(self):
        from fastapi import HTTPException
        account = uuid4()
        with self.session() as db:
            db.execute(text("insert into accounts(id,company_id,nickname,account_type) values(:a,:c,'Bank','bank')"),
                       {"a": account, "c": self.company})
            db.execute(text("insert into cash_gl_mappings(company_id,account_id,ledger_account_id) values(:c,:a,:g)"),
                       {"a": account, "c": self.company, "g": self.asset})
            with self.assertRaises(HTTPException):
                self.review.record_review(db, self.party, self.asset, "asset", "Cash ledger is not a party ledger")
            db.execute(text("""insert into borrowings(company_id,party_id,direction,amount,transaction_date)
                values(:c,:p,'borrow',1,current_date)"""), {"c": self.company, "p": self.party})
            with self.assertRaises(HTTPException):
                self.review.record_review(db, self.party, self.liability, "liability", "History needs reconciliation")

    def test_posted_ledger_activity_is_not_accepted_as_zero_opening(self):
        from fastapi import HTTPException
        from app.schemas.general_ledger import LedgerLine, VoucherCreate
        from app.services import general_ledger

        with self.session() as db:
            general_ledger.post_voucher(db, self.company, VoucherCreate(
                voucher_date=date(2026, 1, 1), description="Prior activity", source_type="test",
                source_id=str(uuid4()), lines=[LedgerLine(account_id=self.asset, debit="1"),
                                               LedgerLine(account_id=self.liability, credit="1")]))
            with self.assertRaises(HTTPException):
                self.review.record_review(db, self.party, self.asset, "asset", "Existing ledger activity")

    def test_review_does_not_bypass_cash_source_guard(self):
        with self.session() as db:
            self.review.record_review(db, self.party, self.liability, "liability", "Review only")
        with self.engine.begin() as conn:
            conn.execute(text("update companies set cash_gl_active=true where id=:c"), {"c": self.company})
        borrowing = uuid4()
        with self.assertRaises(DBAPIError):
            with self.session() as db:
                db.execute(text("""insert into borrowings(id,company_id,party_id,direction,amount,transaction_date)
                    values(:id,:c,:p,'borrow',1,current_date)"""),
                    {"id": borrowing, "c": self.company, "p": self.party})
                db.execute(text("""insert into account_transactions(company_id,amount,payment_mode,
                    transaction_date,source_type,source_id) values(:c,1,'cash',current_date,'borrowing',:id)"""),
                    {"c": self.company, "id": borrowing})
        with self.engine.connect() as conn:
            self.assertEqual(conn.execute(text("select count(*) from borrowings where id=:id"),
                                          {"id": borrowing}).scalar_one(), 0)


if __name__ == "__main__":
    unittest.main()
