"""Review-only evidence tests; run only on a fresh disposable loopback cluster."""
from contextlib import contextmanager
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
import os
from pathlib import Path
import unittest
import threading
from uuid import uuid4

from dotenv import dotenv_values
from fastapi import HTTPException
from sqlalchemy import create_engine, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from test_general_ledger_postgres import validated_test_url
from app.schemas.general_ledger import LedgerAccountCreate, LedgerLine, VoucherCreate
from app.services import general_ledger as ledger
from app.services import inventory_transfer_review as review
from app.services import inventory_valuation as math
from app.services import inventory_valuation_store as valuation

API_DIR = Path(__file__).resolve().parents[1]
URL_ENV = "TENALI_INVENTORY_REVIEW_TEST_DATABASE_URL"


class InventoryReviewPostgresTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if os.environ.get("TENALI_INVENTORY_REVIEW_EXPERIMENT") != "1":
            raise unittest.SkipTest("Explicit disposable review experiment opt-in required")
        raw = os.environ.get(URL_ENV)
        if not raw:
            raise unittest.SkipTest(f"{URL_ENV} is not set")
        app_env = dotenv_values(API_DIR / ".env")
        url, hostaddr = validated_test_url(raw, [os.environ.get("DATABASE_URL"), app_env.get("DATABASE_URL")])
        cls.engine = create_engine(url, connect_args={"hostaddr": hostaddr, "options": "-cstatement_timeout=15000"})
        try:
            with cls.engine.connect() as conn:
                safe = conn.execute(text("""select not rolsuper and not rolbypassrls from pg_roles
                    where rolname='tenali_runtime'""")).scalar_one_or_none()
                member = conn.execute(text("""select current_user <> 'tenali_runtime'
                    and pg_has_role(current_user,'tenali_runtime','MEMBER')""")).scalar_one()
                if safe is not True or not member:
                    raise RuntimeError("Dedicated test user needs non-superuser tenali_runtime membership")
                if conn.execute(text("select count(*) from companies")).scalar_one() != 0:
                    raise RuntimeError("Review tests require a freshly migrated database with no companies")
        except BaseException:
            cls.engine.dispose()
            raise

    @classmethod
    def tearDownClass(cls):
        cls.engine.dispose()

    def setUp(self):
        self.company, self.other, self.actor, self.product, self.store = (uuid4() for _ in range(5))
        with self.engine.begin() as conn:
            conn.execute(text("""insert into companies(id,company_name,gst_registered)
                values(:a,'Review test',false),(:b,'Other tenant',false)"""), {"a": self.company, "b": self.other})
            conn.execute(text("""insert into tenant_users(id,company_id,email,display_name,password_hash)
                values(:id,:company,:email,'Test reviewer','x')"""),
                {"id": self.actor, "company": self.company, "email": f"{uuid4()}@example.invalid"})
            conn.execute(text("""insert into tenant_memberships(company_id,user_id,role,is_active)
                values(:company,:actor,'owner',true)"""), {"company": self.company, "actor": self.actor})
            conn.execute(text("""insert into products(id,company_id,portal_product_id,name)
                values(:id,:company,:portal,'Test product')"""),
                {"id": self.product, "company": self.company, "portal": str(uuid4())})
            conn.execute(text("""insert into stores(id,company_id,code,name,kind,holds_stock,is_default)
                values(:id,:company,'ONE','Store','warehouse',true,true)"""),
                {"id": self.store, "company": self.company})
            conn.execute(text("""insert into stock_balances(company_id,store_id,product_id,quantity)
                values(:company,:store,:product,3)"""),
                {"company": self.company, "store": self.store, "product": self.product})
        self.pool = math.Pool(self.company, self.store, self.product)
        with self.session(self.company) as db:
            self.day = db.execute(text("select current_date")).scalar_one()
            opening = valuation.post_opening(db, self.pool, valuation.Source("opening", "one", "1"),
                                             self.day, "3", "10")
            self.opening_event_id = str(opening["events"][0]["id"])
            self.asset = ledger.create_account(db, self.company,
                LedgerAccountCreate(code="100", name="Inventory", account_type="asset"))["id"]
            self.equity = ledger.create_account(db, self.company,
                LedgerAccountCreate(code="300", name="Opening equity", account_type="equity"))["id"]
            ledger.post_voucher(db, self.company, VoucherCreate(
                voucher_date=self.day, description="Reviewed opening", source_type="test", source_id="opening",
                lines=[LedgerLine(account_id=self.asset, debit="10"), LedgerLine(account_id=self.equity, credit="10")]))

    @contextmanager
    def session(self, company, role="owner"):
        with Session(self.engine) as db:
            db.info.update(tenant_context={"company_id": str(company), "user_id": str(self.actor), "role": role},
                           tenali_managed_schema=True)
            try:
                db.execute(text("set local role tenali_runtime"))
                db.execute(text("""select set_config('app.tenant_id',:company,true),
                    set_config('app.actor_user_id',:actor,true)"""),
                    {"company": str(company), "actor": str(self.actor)})
                yield db
                db.commit()
            except BaseException:
                db.rollback()
                raise

    def test_review_persists_evidence_and_cannot_activate_or_mutate(self):
        with self.session(self.company) as db:
            result = review.record_review(db, self.company, self.asset, "10.00", "Reviewed evidence")
            self.assertEqual(result["state"], "review_only")
            self.assertEqual(result["reviewed_value"], Decimal("10.00"))
            self.assertEqual(result["evidence"]["opening_event_ids"], [self.opening_event_id])
            self.assertEqual(len(result["evidence"]["ledger_line_ids"]), 1)
            for statement in (
                "update inventory_transfer_reviews set state='active'",
                "delete from inventory_transfer_reviews",
            ):
                with self.assertRaises(DBAPIError):
                    with db.begin_nested():
                        db.execute(text(statement))
            with self.assertRaises(DBAPIError):
                with db.begin_nested():
                    db.execute(text("""insert into inventory_transfer_reviews
                        (company_id,reviewed_by,review_date,inventory_account_id,reviewed_value,notes,state)
                        values(:company,:actor,current_date,:account,10,'test','active')"""),
                        {"company": self.company, "actor": self.actor, "account": self.asset})
        with self.session(self.other) as db:
            self.assertEqual(db.execute(text("select count(*) from inventory_transfer_reviews")).scalar_one(), 0)
            with self.assertRaises(HTTPException):
                review.list_reviews(db, self.company)
        with self.engine.begin() as conn:
            for statement in (
                "update inventory_transfer_reviews set notes='changed' where id=:id",
                "delete from inventory_transfer_reviews where id=:id",
            ):
                with self.assertRaises(DBAPIError):
                    with conn.begin_nested():
                        conn.execute(text(statement), {"id": result["id"]})

    def test_rejects_mismatched_quantity_and_ledger_value(self):
        with self.session(self.company) as db:
            with self.assertRaises(DBAPIError):
                review.record_review(db, self.company, self.asset, "11", "Incorrect value")
            db.execute(text("""update stock_balances set quantity=4 where company_id=:company
                and store_id=:store and product_id=:product"""),
                {"company": self.company, "store": self.store, "product": self.product})
            with self.assertRaises(DBAPIError):
                review.record_review(db, self.company, self.asset, "10", "Quantity mismatch")
            self.assertEqual(review.list_reviews(db, self.company), [])

    def test_requires_actual_tenant_owner_and_current_database_date(self):
        with self.session(self.company, role="staff") as db:
            with self.assertRaises(HTTPException) as error:
                review.record_review(db, self.company, self.asset, "10", "Not authorized")
            self.assertEqual(error.exception.status_code, 403)
        with self.session(self.other) as db:
            with self.assertRaises(DBAPIError):
                with db.begin_nested():
                    db.execute(text("""insert into inventory_transfer_reviews
                        (company_id,reviewed_by,review_date,inventory_account_id,reviewed_value,notes)
                        values(:company,:actor,current_date,:account,10,'test')"""),
                        {"company": self.other, "actor": self.actor, "account": self.asset})
        with self.session(self.company) as db:
            with self.assertRaises(DBAPIError):
                with db.begin_nested():
                    db.execute(text("""insert into inventory_transfer_reviews
                        (company_id,reviewed_by,review_date,inventory_account_id,reviewed_value,notes)
                        values(:company,:actor,current_date-1,:account,10,'test')"""),
                        {"company": self.company, "actor": self.actor, "account": self.asset})

    def test_inventory_ledger_balance_mismatch_is_rejected(self):
        with self.session(self.company) as db:
            ledger.post_voucher(db, self.company, VoucherCreate(
                voucher_date=self.day, description="Other opening", source_type="test", source_id="other",
                lines=[LedgerLine(account_id=self.asset, debit="1"),
                       LedgerLine(account_id=self.equity, credit="1")]))
            with self.assertRaises(DBAPIError):
                review.record_review(db, self.company, self.asset, "10", "Unreconciled ledger")

    def test_unopened_stock_and_fractional_money_cannot_be_reviewed(self):
        extra_product = uuid4()
        with self.engine.begin() as conn:
            conn.execute(text("""insert into products(id,company_id,portal_product_id,name)
                values(:id,:company,:portal,'Unopened')"""),
                {"id": extra_product, "company": self.company, "portal": str(uuid4())})
            conn.execute(text("""insert into stock_balances(company_id,store_id,product_id,quantity)
                values(:company,:store,:product,1)"""),
                {"company": self.company, "store": self.store, "product": extra_product})
        with self.session(self.company) as db:
            with self.assertRaises(DBAPIError):
                review.record_review(db, self.company, self.asset, "10", "Missing opening")
            with self.assertRaises(HTTPException):
                review.record_review(db, self.company, self.asset, "10.001", "Invalid precision")

    def test_database_constructs_evidence_and_timestamp(self):
        with self.session(self.company) as db:
            result = db.execute(text("""insert into inventory_transfer_reviews
                (company_id,reviewed_by,review_date,inventory_account_id,reviewed_value,notes,evidence,created_at)
                values(:company,:actor,current_date,:account,10,'test','{}'::jsonb,'2000-01-01'::timestamptz)
                returning evidence,created_at"""),
                {"company": self.company, "actor": self.actor, "account": self.asset}).mappings().one()
            self.assertEqual(result["evidence"]["opening_event_ids"], [self.opening_event_id])
            self.assertNotEqual(result["created_at"].year, 2000)

    def test_review_only_is_not_activation_during_concurrent_stock_write(self):
        with self.session(self.company) as db:
            review.record_review(db, self.company, self.asset, "10", "Snapshot")
        barrier = threading.Barrier(2)

        def attempted_activation():
            with self.session(self.company) as db:
                barrier.wait(timeout=8)
                try:
                    with db.begin_nested():
                        db.execute(text("""insert into inventory_transfer_reviews
                            (company_id,reviewed_by,review_date,inventory_account_id,reviewed_value,notes,state)
                            values(:company,:actor,current_date,:account,10,'test','active')"""),
                            {"company": self.company, "actor": self.actor, "account": self.asset})
                except DBAPIError:
                    return "rejected"
                return "accepted"

        def legacy_stock_write():
            with self.session(self.company) as db:
                barrier.wait(timeout=8)
                db.execute(text("""update stock_balances set quantity=4 where company_id=:company
                    and store_id=:store and product_id=:product"""),
                    {"company": self.company, "store": self.store, "product": self.product})

        with ThreadPoolExecutor(max_workers=2) as executor:
            activation = executor.submit(attempted_activation)
            stock = executor.submit(legacy_stock_write)
            self.assertEqual(activation.result(timeout=12), "rejected")
            stock.result(timeout=12)
        with self.session(self.company) as db:
            self.assertEqual([item["state"] for item in review.list_reviews(db, self.company)], ["review_only"])
            self.assertEqual(db.execute(text("""select quantity from stock_balances where company_id=:company
                and store_id=:store and product_id=:product"""),
                {"company": self.company, "store": self.store, "product": self.product}).scalar_one(), Decimal("4"))
