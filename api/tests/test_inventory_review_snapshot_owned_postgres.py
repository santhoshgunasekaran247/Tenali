"""Inventory review snapshot safety on a runner-owned disposable cluster."""
import json
import os
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from decimal import Decimal
from queue import Queue
import time
import unittest
from uuid import uuid4

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

import test_borrowing_gl_review_postgres as support


@unittest.skipUnless(os.environ.get("BORROWING_GL_TEST_URL"), "Use the isolated PostgreSQL runner")
class InventoryReviewSnapshotTests(unittest.TestCase):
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

    def test_read_committed_review_still_records_matching_evidence(self):
        with self.session() as db:
            row = db.execute(text("""insert into inventory_transfer_reviews
                (company_id,reviewed_by,review_date,inventory_account_id,reviewed_value,notes)
                values(:company,:actor,current_date,:account,0,'Matching review')
                returning state,evidence"""),
                {"company": self.company, "actor": self.owner, "account": self.asset}).mappings().one()
            self.assertEqual(row["state"], "review_only")
            self.assertEqual(row["evidence"]["opening_event_ids"], [])
            self.assertEqual(row["evidence"]["ledger_line_ids"], [])

    def test_direct_review_rejects_stale_repeatable_read_snapshot(self):
        product = uuid4()
        with self.engine.begin() as conn:
            store = conn.execute(text("select id from stores where company_id=:company and is_default"),
                                 {"company": self.company}).scalar_one()
            conn.execute(text("""insert into products(id,company_id,portal_product_id,name)
                values(:id,:company,:portal,'Review product')"""),
                {"id": product, "company": self.company, "portal": str(product)})
        with Session(self.engine) as db:
            db.connection(execution_options={"isolation_level": "REPEATABLE READ"})
            db.execute(text("set local role tenali_runtime"))
            db.execute(text("""select set_config('app.tenant_id',:company,true),
                set_config('app.actor_user_id',:actor,true)"""),
                {"company": str(self.company), "actor": str(self.owner)})
            db.execute(text("select count(*) from stock_balances")).scalar_one()
            with self.engine.begin() as writer:
                writer.execute(text("""insert into stock_balances(company_id,store_id,product_id,quantity)
                    values(:company,:store,:product,1)"""),
                    {"company": self.company, "store": store, "product": product})
            with self.assertRaises(DBAPIError) as error:
                db.execute(text("""insert into inventory_transfer_reviews
                    (company_id,reviewed_by,review_date,inventory_account_id,reviewed_value,notes)
                    values(:company,:actor,current_date,:account,0,'Stale review')"""),
                    {"company": self.company, "actor": self.owner, "account": self.asset})
            self.assertIn("READ COMMITTED", str(error.exception))
            db.rollback()

    def test_review_waiting_for_period_lock_sees_committed_stock_change(self):
        from app.services import general_ledger
        product = uuid4()
        with self.engine.begin() as conn:
            store = conn.execute(text("select id from stores where company_id=:company and is_default"),
                                 {"company": self.company}).scalar_one()
            conn.execute(text("""insert into products(id,company_id,portal_product_id,name)
                values(:id,:company,:portal,'Review product')"""),
                {"id": product, "company": self.company, "portal": str(product)})
        ready = Queue()
        def insert_review():
            with self.session() as db:
                ready.put(db.execute(text("select pg_backend_pid()")).scalar_one())
                db.execute(text("""insert into inventory_transfer_reviews
                    (company_id,reviewed_by,review_date,inventory_account_id,reviewed_value,notes)
                    values(:company,:actor,current_date,:account,0,'Concurrent review')"""),
                    {"company": self.company, "actor": self.owner, "account": self.asset})
        with self.session() as writer:
            general_ledger.lock_ledger_period(writer, str(self.company))
            blocker = writer.execute(text("select pg_backend_pid()")).scalar_one()
            writer.execute(text("""insert into stock_balances(company_id,store_id,product_id,quantity)
                values(:company,:store,:product,1)"""),
                {"company": self.company, "store": store, "product": product})
            with ThreadPoolExecutor(max_workers=1) as pool:
                future = pool.submit(insert_review)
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
                        self.fail("Review did not wait for the period lock")
                finally:
                    writer.commit()
                with self.assertRaises(DBAPIError) as error:
                    future.result(timeout=10)
                self.assertIn("Stock quantities require explicit matching opening events", str(error.exception))

    def test_runtime_stock_writer_waits_for_review_period_lock(self):
        product = uuid4()
        with self.engine.begin() as conn:
            store = conn.execute(text("select id from stores where company_id=:company and is_default"),
                                 {"company": self.company}).scalar_one()
            conn.execute(text("""insert into products(id,company_id,portal_product_id,name)
                values(:id,:company,:portal,'Unfenced product')"""),
                {"id": product, "company": self.company, "portal": str(product)})

        ready = Queue()
        def write_stock():
            with self.session() as db:
                ready.put(db.execute(text("select pg_backend_pid()")).scalar_one())
                db.execute(text("""insert into stock_balances(company_id,store_id,product_id,quantity)
                    values(:company,:store,:product,1)"""),
                    {"company": self.company, "store": store, "product": product})

        with self.session() as reviewer:
            review = reviewer.execute(text("""insert into inventory_transfer_reviews
                (company_id,reviewed_by,review_date,inventory_account_id,reviewed_value,notes)
                values(:company,:actor,current_date,:account,0,'Concurrent runtime write')
                returning id,evidence"""),
                {"company": self.company, "actor": self.owner, "account": self.asset}).mappings().one()
            blocker = reviewer.execute(text("select pg_backend_pid()")).scalar_one()
            with ThreadPoolExecutor(max_workers=1) as pool:
                future = pool.submit(write_stock)
                pid = ready.get(timeout=8)
                try:
                    deadline = time.monotonic() + 3
                    while time.monotonic() < deadline:
                        with self.engine.connect() as observer:
                            if blocker in observer.execute(text("select pg_blocking_pids(:pid)"),
                                                           {"pid": pid}).scalar_one():
                                break
                        if future.done():
                            future.result()
                            self.fail("Direct stock write did not wait for the review lock")
                        time.sleep(0.02)
                    else:
                        self.fail("Direct stock write did not wait for the review lock")
                finally:
                    reviewer.commit()
                future.result(timeout=10)
            self.assertEqual(review["evidence"]["opening_event_ids"], [])
        with self.session() as db:
            self.assertEqual(db.execute(text("""select quantity from stock_balances
                where company_id=:company and store_id=:store and product_id=:product"""),
                {"company": self.company, "store": store, "product": product}).scalar_one(), Decimal("1"))
            self.assertEqual(db.execute(text("""select count(*) from inventory_valuation_events
                where company_id=:company"""), {"company": self.company}).scalar_one(), 0)

    def test_product_merge_and_deletion_wait_before_locking_products(self):
        from app.schemas.inventory import ProductMerge
        from app.services import general_ledger
        from app.services.inventory_service import InventoryService

        for operation in ("merge", "delete"):
            with self.subTest(operation=operation):
                draft, target = uuid4(), uuid4()
                with self.engine.begin() as conn:
                    conn.execute(text("""insert into products(id,company_id,portal_product_id,name,is_draft)
                        values(:draft,:company,:draft_code,'Draft product',true),
                              (:target,:company,:target_code,'Target product',false)"""),
                        {"draft": draft, "target": target, "company": self.company,
                         "draft_code": str(draft), "target_code": str(target)})
                    if operation == "merge":
                        store = conn.execute(text("select id from stores where company_id=:company and is_default"),
                                             {"company": self.company}).scalar_one()
                        conn.execute(text("""insert into stock_balances(company_id,store_id,product_id,quantity)
                            values(:company,:store,:draft,2)"""),
                            {"company": self.company, "store": store, "draft": draft})
                ready = Queue()
                def change():
                    with self.session() as db:
                        ready.put(db.execute(text("select pg_backend_pid()")).scalar_one())
                        service = InventoryService(db, str(self.company))
                        if operation == "merge":
                            service.merge_draft(str(draft), ProductMerge(target_product_id=target), commit=False)
                        else:
                            service.delete_product(str(draft), commit=False)

                with self.session() as reviewer:
                    general_ledger.lock_ledger_period(reviewer, str(self.company))
                    blocker = reviewer.execute(text("select pg_backend_pid()")).scalar_one()
                    with ThreadPoolExecutor(max_workers=1) as pool:
                        future = pool.submit(change)
                        pid = ready.get(timeout=8)
                        try:
                            deadline = time.monotonic() + 3
                            while time.monotonic() < deadline:
                                with self.engine.connect() as observer:
                                    if blocker in observer.execute(text("select pg_blocking_pids(:pid)"),
                                                                   {"pid": pid}).scalar_one():
                                        break
                                if future.done():
                                    future.result()
                                    self.fail(f"Product {operation} did not wait for the review lock")
                                time.sleep(0.02)
                            else:
                                self.fail(f"Product {operation} did not wait for the review lock")
                            with self.session() as observer:
                                observer.execute(text("set local lock_timeout='1s'"))
                                observer.execute(text("select id from products where id=:id for update"),
                                                 {"id": draft})
                        finally:
                            reviewer.commit()
                        future.result(timeout=10)
                with self.session() as db:
                    self.assertIsNone(db.execute(text("select id from products where id=:id"),
                                                 {"id": draft}).scalar_one_or_none())
                    if operation == "merge":
                        self.assertEqual(db.execute(text("""select quantity from stock_balances
                            where company_id=:company and product_id=:target"""),
                            {"company": self.company, "target": target}).scalar_one(), Decimal(2))

    def test_product_mutations_reject_repeatable_read_before_product_lock(self):
        from app.schemas.inventory import ProductMerge
        from app.services.inventory_service import InventoryService
        from fastapi import HTTPException

        draft, target = uuid4(), uuid4()
        with self.engine.begin() as conn:
            conn.execute(text("""insert into products(id,company_id,portal_product_id,name,is_draft)
                values(:draft,:company,:draft_code,'Draft product',true),
                      (:target,:company,:target_code,'Target product',false)"""),
                {"draft": draft, "target": target, "company": self.company,
                 "draft_code": str(draft), "target_code": str(target)})
        for operation in ("merge", "delete"):
            with self.subTest(operation=operation):
                with self.engine.connect().execution_options(isolation_level="REPEATABLE READ") as conn:
                    with Session(bind=conn) as db:
                        db.info.update(tenant_context={"company_id": str(self.company),
                                                       "user_id": str(self.owner), "role": "owner"},
                                       tenali_managed_schema=True)
                        db.execute(text("set local role tenali_runtime"))
                        db.execute(text("""select set_config('app.tenant_id',:company,true),
                            set_config('app.actor_user_id',:actor,true)"""),
                            {"company": str(self.company), "actor": str(self.owner)})
                        service = InventoryService(db, str(self.company))
                        with self.assertRaises(HTTPException) as error:
                            if operation == "merge":
                                service.merge_draft(str(draft), ProductMerge(target_product_id=target), commit=False)
                            else:
                                service.delete_product(str(draft), commit=False)
                        self.assertIn("READ COMMITTED", error.exception.detail)
                        db.rollback()

    def test_direct_runtime_updates_wait_before_stock_row_locks(self):
        from app.services import general_ledger

        product, balance, movement = uuid4(), uuid4(), uuid4()
        with self.engine.begin() as conn:
            store = conn.execute(text("select id from stores where company_id=:company and is_default"),
                                 {"company": self.company}).scalar_one()
            conn.execute(text("""insert into products(id,company_id,portal_product_id,name)
                values(:id,:company,:portal,'Stock lock product')"""),
                {"id": product, "company": self.company, "portal": str(product)})
            conn.execute(text("""insert into stock_balances(id,company_id,store_id,product_id,quantity)
                values(:id,:company,:store,:product,1)"""),
                {"id": balance, "company": self.company, "store": store, "product": product})
            conn.execute(text("""insert into stock_movements
                (id,company_id,store_id,product_id,movement_type,quantity)
                values(:id,:company,:store,:product,'ADJUSTMENT_IN',1)"""),
                {"id": movement, "company": self.company, "store": store, "product": product})

        cases = (
            ("balance update", "stock_balances", balance, "update stock_balances set quantity=quantity where id=:id"),
            ("movement update", "stock_movements", movement, "update stock_movements set quantity=quantity where id=:id"),
            ("balance delete", "stock_balances", balance, "delete from stock_balances where false"),
            ("movement delete", "stock_movements", movement, "delete from stock_movements where false"),
            ("movement insert", "stock_movements", movement, """insert into stock_movements
                (company_id,store_id,product_id,movement_type,quantity)
                values(:company,:store,:product,'ADJUSTMENT_IN',1)"""),
        )
        for label, table, row_id, statement in cases:
            with self.subTest(operation=label):
                ready = Queue()
                def update():
                    with self.session() as db:
                        ready.put(db.execute(text("select pg_backend_pid()")).scalar_one())
                        db.execute(text(statement), {"id": row_id, "company": self.company,
                                                     "store": store, "product": product})
                with self.session() as reviewer:
                    general_ledger.lock_ledger_period(reviewer, str(self.company))
                    blocker = reviewer.execute(text("select pg_backend_pid()")).scalar_one()
                    with ThreadPoolExecutor(max_workers=1) as pool:
                        future = pool.submit(update)
                        pid = ready.get(timeout=8)
                        try:
                            deadline = time.monotonic() + 3
                            while time.monotonic() < deadline:
                                with self.engine.connect() as observer:
                                    if blocker in observer.execute(text("select pg_blocking_pids(:pid)"),
                                                                   {"pid": pid}).scalar_one():
                                        break
                                if future.done():
                                    future.result()
                                    self.fail(f"{label} did not wait")
                                time.sleep(0.02)
                            else:
                                self.fail(f"{label} did not wait")
                            with self.session() as observer:
                                observer.execute(text("set local lock_timeout='1s'"))
                                observer.execute(text(f"select id from {table} where id=:id for update"),
                                                 {"id": row_id})
                        finally:
                            reviewer.commit()
                        future.result(timeout=10)

    def test_direct_runtime_stock_write_does_not_block_other_tenant(self):
        from app.services import general_ledger

        product = uuid4()
        with self.engine.begin() as conn:
            store = conn.execute(text("""insert into stores(company_id,code,name,kind,holds_stock,is_default)
                values(:company,'MAIN','Other store','offline',true,true) returning id"""),
                {"company": self.other}).scalar_one()
            conn.execute(text("""insert into products(id,company_id,portal_product_id,name)
                values(:id,:company,:portal,'Other stock product')"""),
                {"id": product, "company": self.other, "portal": str(product)})
        def write_other():
            with self.session(self.other) as db:
                db.execute(text("""insert into stock_balances(company_id,store_id,product_id,quantity)
                    values(:company,:store,:product,1)"""),
                    {"company": self.other, "store": store, "product": product})
        with self.session() as reviewer:
            general_ledger.lock_ledger_period(reviewer, str(self.company))
            with ThreadPoolExecutor(max_workers=1) as pool:
                pool.submit(write_other).result(timeout=5)

    def test_movement_attribution_waits_before_locking_movement(self):
        from app.schemas.inventory import ExternalMovementSource
        from app.services import general_ledger
        from app.services.inventory_service import InventoryService

        product, movement = uuid4(), uuid4()
        with self.engine.begin() as conn:
            store = conn.execute(text("select id from stores where company_id=:company and is_default"),
                                 {"company": self.company}).scalar_one()
            conn.execute(text("""insert into products(id,company_id,portal_product_id,name)
                values(:id,:company,:portal,'Orphan movement product')"""),
                {"id": product, "company": self.company, "portal": str(product)})
            conn.execute(text("""insert into stock_movements
                (id,company_id,store_id,product_id,movement_type,quantity,reference_type,reference_id)
                values(:id,:company,:store,:product,'SALE',1,'invoice',:source)"""),
                {"id": movement, "company": self.company, "store": store, "product": product,
                 "source": uuid4()})
        ready = Queue()
        def attribute():
            with self.session() as db:
                ready.put(db.execute(text("select pg_backend_pid()")).scalar_one())
                return InventoryService(db, str(self.company)).attribute_external_source(
                    str(movement), ExternalMovementSource(external_reference="Paper", notes="Reviewed"), commit=False)
        with self.session() as reviewer:
            general_ledger.lock_ledger_period(reviewer, str(self.company))
            blocker = reviewer.execute(text("select pg_backend_pid()")).scalar_one()
            with ThreadPoolExecutor(max_workers=1) as pool:
                future = pool.submit(attribute)
                pid = ready.get(timeout=8)
                try:
                    deadline = time.monotonic() + 3
                    while time.monotonic() < deadline:
                        with self.engine.connect() as observer:
                            if blocker in observer.execute(text("select pg_blocking_pids(:pid)"),
                                                           {"pid": pid}).scalar_one():
                                break
                        if future.done():
                            future.result()
                            self.fail("Movement attribution did not wait")
                        time.sleep(0.02)
                    else:
                        self.fail("Movement attribution did not wait")
                    with self.session() as observer:
                        observer.execute(text("set local lock_timeout='1s'"))
                        observer.execute(text("select id from stock_movements where id=:id for update"),
                                         {"id": movement})
                finally:
                    reviewer.commit()
                self.assertEqual(future.result(timeout=10)["reference_type"], "external_document")

    def test_manual_stock_transfer_and_reversal_with_runtime_fence(self):
        from app.schemas.inventory import StockAdjustment, StockTransferCreate, StockTransferLine
        from app.services.inventory_service import InventoryService

        product = uuid4()
        with self.engine.begin() as conn:
            source = conn.execute(text("select id from stores where company_id=:company and is_default"),
                                  {"company": self.company}).scalar_one()
            target = conn.execute(text("""insert into stores(company_id,code,name,kind,holds_stock)
                values(:company,'OTHER','Other','offline',true) returning id"""),
                {"company": self.company}).scalar_one()
            conn.execute(text("""insert into products(id,company_id,portal_product_id,name)
                values(:id,:company,:portal,'Fence workflow product')"""),
                {"id": product, "company": self.company, "portal": str(product)})
        with self.session() as db:
            service = InventoryService(db, str(self.company))
            service.adjust_stock(str(product), StockAdjustment(direction="IN", quantity=Decimal("3"),
                store_id=source, notes="Opening stock"), commit=False)
            transfer = service.transfer_stock(StockTransferCreate(from_store_id=source, to_store_id=target,
                notes="Transfer", lines=[StockTransferLine(product_id=product, quantity=Decimal("2"))]),
                commit=False)
            service.reverse_transfer(str(transfer["id"]), "Correction", commit=False)
        with self.session() as db:
            rows = db.execute(text("""select store_id,quantity from stock_balances
                where company_id=:company and product_id=:product"""),
                {"company": self.company, "product": product}).all()
            self.assertCountEqual(rows, [(source, Decimal("3")), (target, Decimal("0"))])
            self.assertEqual(db.execute(text("""select count(*) from stock_movements
                where company_id=:company and product_id=:product"""),
                {"company": self.company, "product": product}).scalar_one(), 5)

    def test_reviewed_transfer_deletion_with_runtime_fence(self):
        from app.schemas.inventory import StockAdjustment, StockTransferCreate, StockTransferLine
        from app.services.inventory_service import InventoryService
        from app.services.transaction_deletion import TransactionDeletionService

        product = uuid4()
        with self.engine.begin() as conn:
            source = conn.execute(text("select id from stores where company_id=:company and is_default"),
                                  {"company": self.company}).scalar_one()
            target = conn.execute(text("""insert into stores(company_id,code,name,kind,holds_stock)
                values(:company,'OTHER','Other','offline',true) returning id"""),
                {"company": self.company}).scalar_one()
            conn.execute(text("""insert into products(id,company_id,portal_product_id,name)
                values(:id,:company,:portal,'Reviewed deletion product')"""),
                {"id": product, "company": self.company, "portal": str(product)})
        with self.session() as db:
            inventory = InventoryService(db, str(self.company))
            inventory.adjust_stock(str(product), StockAdjustment(direction="IN", quantity=Decimal("3"),
                store_id=source, notes="Opening stock"), commit=False)
            transfer = inventory.transfer_stock(StockTransferCreate(from_store_id=source, to_store_id=target,
                notes="Transfer", lines=[StockTransferLine(product_id=product, quantity=Decimal("2"))]),
                commit=False)
        with self.session() as db:
            deletion = TransactionDeletionService(db, str(self.company))
            preview = deletion.preview("stock_transfer", str(transfer["id"]))
            self.assertTrue(preview["can_delete"])
            deletion.delete("stock_transfer", str(transfer["id"]), preview["token"],
                            preview["confirm_text"], "Correct transfer", commit=False)
        with self.session() as db:
            rows = db.execute(text("""select store_id,quantity from stock_balances
                where company_id=:company and product_id=:product"""),
                {"company": self.company, "product": product}).all()
            self.assertCountEqual(rows, [(source, Decimal("3")), (target, Decimal("0"))])
            self.assertEqual(db.execute(text("""select count(*) from stock_movements
                where company_id=:company and reference_id=:transfer"""),
                {"company": self.company, "transfer": transfer["id"]}).scalar_one(), 0)
            self.assertEqual(db.execute(text("""select count(*) from deleted_records
                where company_id=:company and entity_type='stock_transfers'"""),
                {"company": self.company}).scalar_one(), 1)

    def test_goods_invoice_and_cancellation_with_runtime_fence(self):
        from app.schemas.billing import InvoiceCreate, InvoiceLineCreate
        from app.schemas.inventory import StockAdjustment
        from app.services.billing_service import BillingService
        from app.services.document_cancellation import Cancellation, cancel_document
        from app.services.inventory_service import InventoryService

        product = uuid4()
        with self.engine.begin() as conn:
            store = conn.execute(text("select id from stores where company_id=:company and is_default"),
                                 {"company": self.company}).scalar_one()
            conn.execute(text("update companies set gst_registered=false,address='Test address' where id=:company"),
                         {"company": self.company})
            conn.execute(text("""insert into products(id,company_id,portal_product_id,name)
                values(:id,:company,:portal,'Goods sale product')"""),
                {"id": product, "company": self.company, "portal": str(product)})
        with self.session() as db:
            InventoryService(db, str(self.company)).adjust_stock(str(product), StockAdjustment(
                direction="IN", quantity=Decimal("3"), store_id=store, notes="Initial stock"), commit=False)
            invoice = BillingService(db).create_invoice(str(self.company), InvoiceCreate(
                customer_party_id=self.party, store_id=store, billing_address="Customer address",
                place_of_supply="29 - Karnataka", lines=[InvoiceLineCreate(
                    product_id=product, description="Goods", quantity=Decimal("2"), rate=Decimal("10"))]),
                commit=False)
        with self.session() as db:
            self.assertEqual(db.execute(text("""select quantity from stock_balances
                where company_id=:company and store_id=:store and product_id=:product"""),
                {"company": self.company, "store": store, "product": product}).scalar_one(), Decimal(1))
            cancel_document(db, str(self.company), "invoice", str(invoice["id"]),
                            Cancellation(reason="Correct sale"), commit=False)
        with self.session() as db:
            self.assertEqual(db.execute(text("""select quantity from stock_balances
                where company_id=:company and store_id=:store and product_id=:product"""),
                {"company": self.company, "store": store, "product": product}).scalar_one(), Decimal(3))

    def test_online_cod_dispatch_and_pickup_book_stock_with_runtime_fence(self):
        from fastapi import HTTPException
        from app.schemas.checkout import CollectInput, DispatchInput
        from app.schemas.inventory import StockAdjustment
        from app.services import general_ledger
        from app.services.inventory_service import InventoryService
        from app.services.shop_orders_service import collect_pickup, dispatch_order

        product, shopper, order = uuid4(), uuid4(), uuid4()
        with self.engine.begin() as conn:
            store = conn.execute(text("select id from stores where company_id=:company and is_default"),
                                 {"company": self.company}).scalar_one()
            conn.execute(text("update companies set gst_registered=false,address='Test address' where id=:company"),
                         {"company": self.company})
            online = conn.execute(text("""insert into stores
                (company_id,code,name,kind,holds_stock,fulfilment_store_id)
                values(:company,'WEB','Online','online',false,:store) returning id"""),
                {"company": self.company, "store": store}).scalar_one()
            conn.execute(text("""insert into products(id,company_id,portal_product_id,name)
                values(:id,:company,:portal,'Online product')"""),
                {"id": product, "company": self.company, "portal": str(product)})
            conn.execute(text("""insert into shopper_accounts
                (id,company_id,email,display_name,password_hash,customer_party_id)
                values(:id,:company,:email,'Shopper','test',:party)"""),
                {"id": shopper, "company": self.company, "email": f"{shopper}@example.invalid", "party": self.party})
            conn.execute(text("""insert into checkout_settings(company_id,credentials,shipping_paise,pickup_location)
                values(:company,'test',0,'Test')"""), {"company": self.company})
            conn.execute(text("""insert into shop_orders
                (id,company_id,shopper_id,request_key,request_hash,status,items,address,subtotal_paise,
                 shipping_paise,total_paise,pickup_location,payment_method,store_id,shipping_provider)
                values(:id,:company,:shopper,:key,'test','confirmed',cast(:items as jsonb),cast(:address as jsonb),
                       2000,0,2000,'Test','cod',:store,'self')"""),
                {"id": order, "company": self.company, "shopper": shopper, "key": uuid4(), "store": online,
                 "items": json.dumps([{"product_id": str(product), "variant_id": None, "name": "Online product",
                                       "quantity": 2, "unit_paise": 1000}]),
                 "address": json.dumps({"address": "Test address", "state": "Karnataka"})})
        with self.session() as db:
            InventoryService(db, str(self.company)).adjust_stock(str(product), StockAdjustment(
                direction="IN", quantity=Decimal("3"), store_id=store, notes="Initial stock"), commit=False)
        ready = Queue()
        def dispatch():
            with self.session() as db:
                ready.put(db.execute(text("select pg_backend_pid()")).scalar_one())
                return dispatch_order(db, str(self.company), str(order), DispatchInput())
        with self.session() as closer:
            general_ledger.lock_ledger_period(closer, str(self.company))
            blocker = closer.execute(text("select pg_backend_pid()")).scalar_one()
            closer.execute(text("""insert into accounting_period_locks(company_id,period_start,period_end)
                values(:company,:day,:day)"""), {"company": self.company, "day": date.today()})
            with ThreadPoolExecutor(max_workers=1) as pool:
                future = pool.submit(dispatch)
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
                        self.fail("Online dispatch did not wait for the period lock")
                    with self.session() as observer:
                        observer.execute(text("set local lock_timeout='1s'"))
                        observer.execute(text("select id from shop_orders where id=:id for update"), {"id": order})
                finally:
                    closer.commit()
                with self.assertRaises(HTTPException) as error:
                    future.result(timeout=10)
                self.assertEqual(error.exception.status_code, 409)
                self.assertIn("closed", str(error.exception.detail).lower())
        with self.session() as db:
            self.assertEqual(db.execute(text("""select quantity from stock_balances
                where company_id=:company and store_id=:store and product_id=:product"""),
                {"company": self.company, "store": store, "product": product}).scalar_one(), Decimal("3"))
            db.execute(text("update accounting_period_locks set is_active=false where company_id=:company"),
                       {"company": self.company})
        with self.session() as db:
            result = dispatch_order(db, str(self.company), str(order), DispatchInput())
            self.assertEqual(result["status"], "dispatched")
            self.assertIsNotNone(result["invoice_id"])
        with self.session() as db:
            self.assertEqual(db.execute(text("""select quantity from stock_balances
                where company_id=:company and store_id=:store and product_id=:product"""),
                {"company": self.company, "store": store, "product": product}).scalar_one(), Decimal("1"))

        pickup, account = uuid4(), uuid4()
        with self.engine.begin() as conn:
            conn.execute(text("update stores set state_code='29',allows_pickup=true where id=:store"),
                         {"store": store})
            conn.execute(text("""insert into accounts(id,company_id,nickname,account_type)
                values(:id,:company,'Pickup cash','cash')"""), {"id": account, "company": self.company})
            conn.execute(text("""insert into shop_orders
                (id,company_id,shopper_id,request_key,request_hash,status,items,address,subtotal_paise,
                 shipping_paise,total_paise,pickup_location,payment_method,store_id,pickup_store_id,fulfilment_method)
                values(:id,:company,:shopper,:key,'test','confirmed',cast(:items as jsonb),cast(:address as jsonb),
                       1000,0,1000,'Test','pay_at_pickup',:online,:store,'pickup')"""),
                {"id": pickup, "company": self.company, "shopper": shopper, "key": uuid4(), "online": online,
                 "store": store,
                 "items": json.dumps([{"product_id": str(product), "variant_id": None, "name": "Online product",
                                       "quantity": 1, "unit_paise": 1000}]),
                 "address": json.dumps({"address": "Test address", "state": "Karnataka"})})
        with self.session() as db:
            collected = collect_pickup(db, str(self.company), str(pickup),
                                       CollectInput(account_id=account, payment_mode="cash"))
            self.assertEqual(collected["status"], "collected")
            self.assertIsNotNone(collected["invoice_id"])
        with self.session() as db:
            self.assertEqual(db.execute(text("""select quantity from stock_balances
                where company_id=:company and store_id=:store and product_id=:product"""),
                {"company": self.company, "store": store, "product": product}).scalar_one(), Decimal("0"))
            self.assertEqual(db.execute(text("""select amount from account_transactions
                where company_id=:company and source_type='invoice' and source_id=:invoice"""),
                {"company": self.company, "invoice": collected["invoice_id"]}).scalar_one(), Decimal("10"))

    def test_direct_runtime_stock_writes_require_read_committed_and_tenant(self):
        for table in ("stock_balances", "stock_movements"):
            with self.subTest(table=table, isolation="repeatable read"):
                with self.engine.connect().execution_options(isolation_level="REPEATABLE READ") as conn:
                    with Session(bind=conn) as db:
                        db.execute(text("set local role tenali_runtime"))
                        db.execute(text("select set_config('app.tenant_id',:company,true)"),
                                   {"company": str(self.company)})
                        with self.assertRaises(DBAPIError) as error:
                            db.execute(text(f"update {table} set quantity=quantity where false"))
                        self.assertIn("READ COMMITTED", str(error.exception))
                        db.rollback()
            with self.subTest(table=table, isolation="missing tenant"):
                with Session(self.engine) as db:
                    db.execute(text("set local role tenali_runtime"))
                    db.execute(text("select set_config('app.tenant_id','',true)"))
                    with self.assertRaises(DBAPIError) as error:
                        db.execute(text(f"update {table} set quantity=quantity where false"))
                    self.assertIn("Tenant context required", str(error.exception))
                    db.rollback()

    def test_review_does_not_fence_subsequent_inventory_ledger_posting(self):
        from app.schemas.general_ledger import LedgerLine, VoucherCreate
        from app.services import general_ledger

        with self.session() as db:
            db.execute(text("""insert into inventory_transfer_reviews
                (company_id,reviewed_by,review_date,inventory_account_id,reviewed_value,notes)
                values(:company,:actor,current_date,:account,0,'Before subsequent posting')"""),
                {"company": self.company, "actor": self.owner, "account": self.asset})
        with self.session() as db:
            general_ledger.post_voucher(db, self.company, VoucherCreate(
                voucher_date=db.execute(text("select current_date")).scalar_one(),
                description="Unlinked inventory posting", source_type="test",
                source_id=str(uuid4()), lines=[LedgerLine(account_id=self.asset, debit="1"),
                                               LedgerLine(account_id=self.liability, credit="1")]))
        with self.session() as db:
            balance = db.execute(text("""select coalesce(sum(l.debit-l.credit),0)
                from gl_lines l join gl_vouchers v on v.company_id=l.company_id and v.id=l.voucher_id
                where l.company_id=:company and l.account_id=:account and v.posted"""),
                {"company": self.company, "account": self.asset}).scalar_one()
            self.assertEqual(balance, Decimal("1"))
            self.assertEqual(db.execute(text("""select reviewed_value from inventory_transfer_reviews
                where company_id=:company"""), {"company": self.company}).scalar_one(), Decimal("0"))

    def test_runtime_valuation_receipt_needs_no_stock_movement(self):
        from app.services import inventory_valuation as math
        from app.services import inventory_valuation_store as valuation

        product = uuid4()
        with self.engine.begin() as conn:
            store = conn.execute(text("select id from stores where company_id=:company and is_default"),
                                 {"company": self.company}).scalar_one()
            conn.execute(text("""insert into products(id,company_id,portal_product_id,name)
                values(:id,:company,:portal,'Unlinked valuation')"""),
                {"id": product, "company": self.company, "portal": str(product)})
        pool = math.Pool(self.company, store, product)
        with self.session() as db:
            day = db.execute(text("select current_date")).scalar_one()
            valuation.post_opening(db, pool, valuation.Source("test", "opening", "1"), day, "0", "0")
            valuation.post_receipt(db, pool, valuation.Source("test", "receipt", "1"), day, "1", "5")
        with self.session() as db:
            self.assertEqual(valuation.get_balance(db, pool)["quantity"], Decimal("1"))
            self.assertEqual(db.execute(text("""select count(*) from stock_movements
                where company_id=:company and product_id=:product"""),
                {"company": self.company, "product": product}).scalar_one(), 0)
            self.assertEqual(db.execute(text("""select count(*) from stock_balances
                where company_id=:company and product_id=:product"""),
                {"company": self.company, "product": product}).scalar_one(), 0)
