"""Goods receipt period locking on a runner-owned disposable cluster."""
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from decimal import Decimal
import json
import os
from queue import Queue
import time
import unittest
from unittest.mock import patch
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.orm import Session

import test_borrowing_gl_review_postgres as support


@unittest.skipUnless(os.environ.get("BORROWING_GL_TEST_URL"), "Use the isolated PostgreSQL runner")
class PurchaseReceiptPeriodTests(unittest.TestCase):
    revision_target = "085_inventory_runtime_fence"
    session = support.BorrowingGLReviewPostgresTests.session

    @classmethod
    def setUpClass(cls):
        support.BorrowingGLReviewPostgresTests.setUpClass.__func__(cls)

    @classmethod
    def tearDownClass(cls):
        support.BorrowingGLReviewPostgresTests.tearDownClass.__func__(cls)

    def setUp(self):
        support.BorrowingGLReviewPostgresTests.setUp(self)
        self.product, self.purchase = uuid4(), uuid4()
        with self.engine.begin() as conn:
            store = conn.execute(text("select id from stores where company_id=:company and is_default"),
                                 {"company": self.company}).scalar_one()
            conn.execute(text("""insert into products(id,company_id,portal_product_id,name)
                values(:id,:company,:portal,'Receipt item')"""),
                {"id": self.product, "company": self.company, "portal": str(self.product)})
            conn.execute(text("""insert into purchases
                (id,company_id,store_id,vendor_party_id,purchase_date,subtotal,total,receipt_type,line_items)
                values(:id,:company,:store,:vendor,:day,10,10,'PRODUCT',cast(:lines as jsonb))"""),
                {"id": self.purchase, "company": self.company, "store": store, "vendor": self.party,
                 "day": date.today(), "lines": json.dumps([{"product_id": str(self.product),
                                                             "variant_id": None, "quantity": "1"}])})

    def receive(self, db):
        from app.schemas.purchases import PurchaseReceiptConfirm
        from app.services.purchases_service import PurchasesService
        return PurchasesService(db).confirm_purchase_receipt(
            str(self.purchase), str(self.company), PurchaseReceiptConfirm(), commit=False)

    def wait_blocked(self, pid, blocker):
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            with self.engine.connect() as observer:
                if blocker in observer.execute(text("select pg_blocking_pids(:pid)"),
                                               {"pid": pid}).scalar_one():
                    return
            time.sleep(0.02)
        self.fail("Expected receipt or period close to wait")

    def close_today(self, db):
        from app.services import general_ledger
        general_ledger.lock_ledger_period(db, str(self.company))
        db.execute(text("""insert into accounting_period_locks(company_id,period_start,period_end)
            values(:company,:day,:day)"""), {"company": self.company, "day": date.today()})

    def test_receipt_waits_before_locking_purchase_and_rejects_close(self):
        from app.services import general_ledger
        ready = Queue()
        def receive():
            with self.session() as db:
                ready.put(db.execute(text("select pg_backend_pid()")).scalar_one())
                self.receive(db)
        with self.session() as closer:
            general_ledger.lock_ledger_period(closer, str(self.company))
            blocker = closer.execute(text("select pg_backend_pid()")).scalar_one()
            closer.execute(text("""insert into accounting_period_locks(company_id,period_start,period_end)
                values(:company,:day,:day)"""), {"company": self.company, "day": date.today()})
            with ThreadPoolExecutor(max_workers=1) as pool:
                future = pool.submit(receive)
                pid = ready.get(timeout=8)
                try:
                    self.wait_blocked(pid, blocker)
                    with self.session() as observer:
                        observer.execute(text("set local lock_timeout='1s'"))
                        observer.execute(text("select id from purchases where id=:id for update"),
                                         {"id": self.purchase})
                finally:
                    closer.commit()
                with self.assertRaises(HTTPException) as error:
                    future.result(timeout=10)
                self.assertEqual(error.exception.status_code, 422)
                self.assertIn("closed", error.exception.detail.lower())
        with self.session() as db:
            self.assertEqual(db.execute(text("""select count(*) from stock_movements
                where company_id=:company and reference_type='purchase_receipt' and reference_id=:id"""),
                {"company": self.company, "id": self.purchase}).scalar_one(), 0)

    def test_close_waits_for_receipt_and_retry_does_not_duplicate_stock(self):
        ready = Queue()
        def close():
            with self.session() as db:
                ready.put(db.execute(text("select pg_backend_pid()")).scalar_one())
                self.close_today(db)

        with self.session() as writer:
            self.receive(writer)
            blocker = writer.execute(text("select pg_backend_pid()")).scalar_one()
            with ThreadPoolExecutor(max_workers=1) as pool:
                future = pool.submit(close)
                try:
                    self.wait_blocked(ready.get(timeout=8), blocker)
                finally:
                    writer.commit()
                future.result(timeout=10)

        with self.session() as db:
            self.receive(db)
            count = db.execute(text("""select count(*) from stock_movements
                where company_id=:company and reference_type='purchase_receipt' and reference_id=:id"""),
                {"company": self.company, "id": self.purchase}).scalar_one()
            self.assertEqual(count, 1)

    def test_service_receipt_does_not_book_stock_in_closed_period(self):
        with self.engine.begin() as conn:
            conn.execute(text("update purchases set receipt_type='SERVICE' where id=:id"),
                         {"id": self.purchase})
        with self.session() as db:
            self.close_today(db)
        with self.session() as db:
            self.receive(db)
            self.assertEqual(db.execute(text("""select count(*) from stock_movements
                where company_id=:company and reference_type='purchase_receipt' and reference_id=:id"""),
                {"company": self.company, "id": self.purchase}).scalar_one(), 0)

    def test_repeatable_read_is_rejected(self):
        with self.engine.connect().execution_options(isolation_level="REPEATABLE READ") as conn:
            with Session(bind=conn) as db:
                db.info.update(tenant_context={"company_id": str(self.company), "user_id": str(self.owner),
                                               "role": "owner"}, tenali_managed_schema=True)
                db.execute(text("set local role tenali_runtime"))
                db.execute(text("""select set_config('app.tenant_id',:company,true),
                    set_config('app.actor_user_id',:actor,true)"""),
                    {"company": str(self.company), "actor": str(self.owner)})
                with self.assertRaises(HTTPException) as error:
                    self.receive(db)
                self.assertIn("READ COMMITTED", error.exception.detail)
                db.rollback()

    def test_immediate_goods_receipt_checks_stock_booking_date(self):
        from app.schemas.billing import InvoiceLineCreate
        from app.schemas.purchases import PurchaseCreate
        from app.services.purchases_service import PurchasesService

        with self.engine.begin() as conn:
            conn.execute(text("""insert into hsn_masters(company_id,code,description,gst_rate)
                values(:company,'1001','Goods',0)"""), {"company": self.company})
            conn.execute(text("update products set hsn_code='1001' where id=:id"), {"id": self.product})
            conn.execute(text("""insert into vendor_contributions(vendor_id,product_id,buying_price,is_active)
                values(:vendor,:product,10,true)"""), {"vendor": self.party, "product": self.product})
        with self.session() as db:
            self.close_today(db)
        payload = PurchaseCreate(bill_number="SUP-PRPOP-167", vendor_party_id=self.party, purchase_date=date.today() + timedelta(days=1),
                                 received_now=True, lines=[InvoiceLineCreate(
                                     product_id=self.product, description="Goods", quantity=1, rate=Decimal("10"))])
        with self.assertRaises(HTTPException) as error:
            with self.session() as db:
                PurchasesService(db).create_purchase(str(self.company), payload, commit=False)
        self.assertIn("closed", error.exception.detail.lower())
        with self.session() as db:
            self.assertEqual(db.execute(text("select count(*) from stock_movements where company_id=:company"),
                                        {"company": self.company}).scalar_one(), 0)
            self.assertEqual(db.execute(text("select count(*) from purchases where company_id=:company"),
                                        {"company": self.company}).scalar_one(), 1)
            db.execute(text("update accounting_period_locks set is_active=false where company_id=:company"),
                       {"company": self.company})
        with self.session() as db:
            purchase = PurchasesService(db).create_purchase(str(self.company), payload, commit=False)
            self.assertEqual(purchase["receipt_status"], "RECEIVED")
            self.assertEqual(db.execute(text("select count(*) from stock_movements where company_id=:company"),
                                        {"company": self.company}).scalar_one(), 1)

    def test_duplicate_bill_rejects_before_any_purchase_side_effects(self):
        from app.schemas.purchases import PurchaseCreate
        from app.services.purchases_service import PurchasesService

        with self.engine.begin() as conn:
            conn.execute(text("update purchases set bill_number=' INV-001 ' where id=:id"), {"id": self.purchase})
            conn.execute(text("""insert into hsn_masters(company_id,code,description,gst_rate)
                values(:company,'1001','Goods',0)"""), {"company": self.company})
        payload = PurchaseCreate(vendor_party_id=self.party, bill_number="inv-001", received_now=True,
                                 lines=[{"new_product": True, "description": "New item", "hsn": "1001",
                                         "quantity": 1, "rate": "10"}])
        with self.session() as db:
            with self.assertRaises(HTTPException) as error:
                PurchasesService(db).create_purchase(str(self.company), payload, commit=False)
            self.assertEqual(error.exception.status_code, 409)
            self.assertIn("Duplicate purchase", error.exception.detail)
            existing_name = payload.model_copy(deep=True)
            existing_name.lines[0].description = "Receipt item"
            with self.assertRaises(HTTPException) as error:
                PurchasesService(db).create_purchase(str(self.company), existing_name, commit=False)
            self.assertIn("Duplicate purchase", error.exception.detail)
            service = PurchasesService(db)
            actual_check = service._reject_duplicate
            with patch.object(service, "_reject_duplicate") as check:
                # The second check must also roll back staged draft products if it detects a match.
                check.side_effect = lambda *args: None if check.call_count == 1 else actual_check(*args)
                with self.assertRaises(HTTPException):
                    service.create_purchase(str(self.company), payload, commit=False)
            self.assertTrue(payload.lines[0].new_product)
            self.assertIsNone(payload.lines[0].product_id)
            for table, expected in (("purchases", 1), ("products", 1), ("stock_movements", 0),
                                    ("purchase_payments", 0), ("account_transactions", 0)):
                self.assertEqual(db.execute(text(f"select count(*) from {table} where company_id=:company"),
                                            {"company": self.company}).scalar_one(), expected)

    def test_duplicate_matches_vendor_code_amount_and_bill_with_tenant_scope(self):
        from app.schemas.purchases import PurchaseCreate
        from app.services.purchases_service import PurchasesService

        same_vendor, other_vendor, other_owner = uuid4(), uuid4(), uuid4()
        with self.engine.begin() as conn:
            conn.execute(text("update purchases set bill_number='BILL-1' where id=:id"), {"id": self.purchase})
            conn.execute(text("""insert into parties(id,company_id,party_type,legal_name)
                values(:same,:company,'vendor',' party '),(:other,:company,'vendor','Different')"""),
                {"same": same_vendor, "other": other_vendor, "company": self.company})
            conn.execute(text("update parties set legal_name='Party' where id=:id"), {"id": self.other_party})
            conn.execute(text("""insert into stores(company_id,code,name,kind,holds_stock,is_default)
                values(:company,'MAIN','Main','offline',true,true)"""), {"company": self.other})
            conn.execute(text("""insert into tenant_users(id,company_id,email,display_name,password_hash)
                values(:id,:company,:email,'Other owner','test')"""),
                {"id": other_owner, "company": self.other, "email": f"{other_owner}@example.invalid"})

        def purchase(db, company, vendor, bill, total):
            return PurchasesService(db).create_purchase(str(company), PurchaseCreate(
                vendor_party_id=vendor, bill_number=bill, subtotal=total, receipt_type="SERVICE"), commit=False)

        with self.session() as db:
            with self.assertRaises(HTTPException) as error:
                purchase(db, self.company, self.party, " bill-1 ", "10")
            self.assertEqual(error.exception.status_code, 409)
            purchase(db, self.company, same_vendor, " bill-1 ", "10")
            purchase(db, self.company, self.party, "BILL-1", "11")
            purchase(db, self.company, self.party, "BILL-2", "10")
            purchase(db, self.company, other_vendor, "BILL-1", "10")
            for blank in (None, "  "):
                with self.assertRaises(HTTPException) as unnumbered:
                    purchase(db, self.company, self.party, blank, "10")
                self.assertEqual(unnumbered.exception.status_code, 422)
        with self.session(self.other, actor=other_owner) as db:
            purchase(db, self.other, self.other_party, "BILL-1", "10")

    def test_concurrent_matching_purchases_only_post_once(self):
        from app.schemas.purchases import PurchaseCreate
        from app.services.purchases_service import PurchasesService

        def payload():
            return PurchaseCreate(vendor_party_id=self.party, bill_number="RACE-1", subtotal="20",
                                  receipt_type="SERVICE")

        ready = Queue()
        def submit():
            with self.session() as db:
                ready.put(db.execute(text("select pg_backend_pid()")).scalar_one())
                PurchasesService(db).create_purchase(str(self.company), payload(), commit=False)

        with self.session() as writer:
            PurchasesService(writer).create_purchase(str(self.company), payload(), commit=False)
            blocker = writer.execute(text("select pg_backend_pid()")).scalar_one()
            with ThreadPoolExecutor(max_workers=1) as pool:
                future = pool.submit(submit)
                try:
                    self.wait_blocked(ready.get(timeout=8), blocker)
                finally:
                    writer.commit()
                with self.assertRaises(HTTPException) as error:
                    future.result(timeout=10)
                self.assertEqual(error.exception.status_code, 409)
        with self.session() as db:
            self.assertEqual(db.execute(text("""select count(*) from purchases
                where company_id=:company and bill_number='RACE-1'"""),
                {"company": self.company}).scalar_one(), 1)

    def test_ai_duplicate_purchase_and_bundle_leave_no_business_writes(self):
        from app.ai.business_writes import apply_action

        with self.engine.begin() as conn:
            conn.execute(text("update parties set legal_name=' Party ' where id=:id"), {"id": self.party})
            conn.execute(text("update purchases set bill_number='AI-BILL' where id=:id"), {"id": self.purchase})
            conn.execute(text("""insert into hsn_masters(company_id,code,description,gst_rate)
                values(:company,'1001','Goods',0)"""), {"company": self.company})
        purchase = {"vendor_party_id": str(self.party), "bill_number": " ai-bill ",
                    "subtotal": "10", "receipt_type": "SERVICE"}
        bundle_purchase = {"vendor_party_id": str(self.party), "bill_number": "AI-BILL", "received_now": True,
                           "lines": [{"new_product": True, "description": "Bundle item",
                                      "hsn": "1001", "quantity": "1", "rate": "10"}]}
        with self.session() as db:
            initial_parties = db.execute(text("select count(*) from parties where company_id=:company"),
                                         {"company": self.company}).scalar_one()
            operations = (
                ("purchase_create", purchase, None),
                ("purchase_bundle_create", {"vendor_name": "Party", "product_name": "Bundle item"},
                 {"vendor_to_create": False, "purchase_payload": bundle_purchase}),
            )
            for action, values, preview in operations:
                with self.subTest(action=action), self.assertRaises(HTTPException) as error:
                    with db.begin_nested():
                        apply_action(db, str(self.company), action, None, values,
                                     f"duplicate-{action}", preview)
                self.assertEqual(error.exception.status_code, 409)
                self.assertIn("Duplicate purchase", error.exception.detail)
            for table, expected in (("parties", initial_parties), ("purchases", 1), ("products", 1),
                                    ("stock_movements", 0), ("purchase_payments", 0),
                                    ("account_transactions", 0)):
                self.assertEqual(db.execute(text(f"select count(*) from {table} where company_id=:company"),
                                            {"company": self.company}).scalar_one(), expected)

    def test_ai_bundle_bill_number_survives_review_and_blocks_duplicate(self):
        from app.ai.business_writes import apply_action, purchase_bundle_preview

        with self.engine.begin() as conn:
            conn.execute(text("update purchases set bill_number='BUNDLE-1' where id=:id"), {"id": self.purchase})
            conn.execute(text("""insert into hsn_masters(company_id,code,description,gst_rate)
                values(:company,'1001','Goods',0)"""), {"company": self.company})
            store = conn.execute(text("select id from stores where company_id=:company and is_default"),
                                 {"company": self.company}).scalar_one()
        values = {"vendor_name": "Party", "vendor_party_id": str(self.party), "product_name": "New bundle item",
                  "bill_number": " bundle-1 ", "quantity": "1", "rate": "10", "hsn": "1001",
                  "store_id": str(store), "purchase_date": date.today().isoformat(),
                  "price_includes_gst": False, "fully_paid": False, "received_now": True}
        with self.session() as db:
            draft_id = str(uuid4())
            normalized, review = purchase_bundle_preview(db, str(self.company), values, draft_id)
            self.assertEqual(normalized["store_id"], str(store))
            self.assertEqual(normalized["vendor_party_id"], str(self.party))
            self.assertEqual(purchase_bundle_preview(db, str(self.company), normalized, draft_id)[0], normalized)
            named = {**values, "vendor_party_id": None, "store_id": None, "store_name": "Main"}
            normalized_named, named_review = purchase_bundle_preview(db, str(self.company), named, draft_id)
            self.assertIsNone(normalized_named["store_id"])
            self.assertIsNone(normalized_named["vendor_party_id"])
            self.assertEqual(named_review["purchase_payload"]["store_id"], str(store))
            self.assertEqual(named_review["purchase_payload"]["vendor_party_id"], str(self.party))
            self.assertEqual(purchase_bundle_preview(db, str(self.company), normalized_named, draft_id)[0],
                            normalized_named)
            self.assertEqual(review["purchase_payload"]["bill_number"], "bundle-1")
            with self.assertRaises(HTTPException) as error, db.begin_nested():
                apply_action(db, str(self.company), "purchase_bundle_create", None, normalized,
                             "duplicate-bundle-review", review)
            self.assertEqual(error.exception.status_code, 409)
            self.assertIn("Duplicate purchase", error.exception.detail)
            self.assertEqual(db.execute(text("select count(*) from products where company_id=:company"),
                                        {"company": self.company}).scalar_one(), 1)
            self.assertEqual(db.execute(text("select count(*) from stock_movements where company_id=:company"),
                                        {"company": self.company}).scalar_one(), 0)

    def test_vendor_rename_does_not_change_purchase_identity(self):
        from app.schemas.parties import PartyUpdate
        from app.services.bulk_import import BulkImport
        from app.services.parties_service import PartiesService

        other_vendor, other_purchase = uuid4(), uuid4()
        with self.engine.begin() as conn:
            conn.execute(text("update purchases set bill_number='BILL-1' where id=:id"), {"id": self.purchase})
            conn.execute(text("""insert into parties(id,company_id,party_type,legal_name)
                values(:id,:company,'vendor','Different')"""), {"id": other_vendor, "company": self.company})
            conn.execute(text("""insert into purchases
                (id,company_id,vendor_party_id,bill_number,subtotal,total,receipt_type)
                values(:id,:company,:vendor,' bill-1 ',10,10,'SERVICE')"""),
                {"id": other_purchase, "company": self.company, "vendor": other_vendor})
        with self.session() as db:
            PartiesService(db).update(str(other_vendor), PartyUpdate(legal_name="party"),
                                      str(self.company), commit=False)
            self.assertEqual(db.execute(text("select legal_name from parties where id=:id"),
                                        {"id": other_vendor}).scalar_one(), "party")
            BulkImport(db, str(self.company)).apply_row(
                "parties", {"id": str(other_vendor), "legal_name": "Party"})
            PartiesService(db).update(str(other_vendor), PartyUpdate(legal_name="Unique"),
                                      str(self.company), commit=False)

    def test_vendor_code_can_be_found_in_contacts(self):
        from app.services.parties_service import PartiesService

        with self.session() as db:
            results = PartiesService(db).list(str(self.company), search=str(self.party))["items"]
            self.assertEqual([row["id"] for row in results], [self.party])

    def test_vendor_rename_does_not_prevent_other_vendor_purchase(self):
        from app.schemas.parties import PartyUpdate
        from app.schemas.purchases import PurchaseCreate
        from app.services.parties_service import PartiesService
        from app.services.purchases_service import PurchasesService

        vendors = [uuid4(), uuid4()]
        with self.engine.begin() as conn:
            for vendor, bill in zip(vendors, ("RENAME-1", "RENAME-2")):
                conn.execute(text("""insert into parties(id,company_id,party_type,legal_name)
                    values(:id,:company,'vendor',:name)"""),
                    {"id": vendor, "company": self.company, "name": str(vendor)})
                conn.execute(text("""insert into purchases
                    (company_id,vendor_party_id,bill_number,subtotal,total,receipt_type)
                    values(:company,:vendor,:bill,10,10,'SERVICE')"""),
                    {"company": self.company, "vendor": vendor, "bill": bill})

        def purchase(db, bill):
            PurchasesService(db).create_purchase(str(self.company), PurchaseCreate(
                vendor_party_id=self.party, bill_number=bill, subtotal="10", receipt_type="SERVICE"), commit=False)

        def rename(db, vendor):
            PartiesService(db).update(str(vendor), PartyUpdate(legal_name="Party"), str(self.company), commit=False)

        with self.session() as db:
            purchase(db, "RENAME-1")
            rename(db, vendors[0])
            rename(db, vendors[1])
            purchase(db, "RENAME-2")
