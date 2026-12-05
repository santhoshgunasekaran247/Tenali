"""Manual stock adjustment compatibility before the GL migrations."""
from decimal import Decimal
from datetime import date
import json
import os
import unittest
from unittest.mock import patch
from uuid import uuid4

from sqlalchemy import text

import test_borrowing_gl_review_postgres as support


@unittest.skipUnless(os.environ.get("BORROWING_GL_TEST_URL"), "Use the isolated PostgreSQL runner")
class LegacyInventoryPeriodOwnedPostgresTests(unittest.TestCase):
    revision_target = "069_ai_upload_limit"
    session = support.BorrowingGLReviewPostgresTests.session

    @classmethod
    def setUpClass(cls):
        support.BorrowingGLReviewPostgresTests.setUpClass.__func__(cls)

    @classmethod
    def tearDownClass(cls):
        support.BorrowingGLReviewPostgresTests.tearDownClass.__func__(cls)

    def test_manual_stock_adjustment_before_general_ledger_migration(self):
        from app.schemas.inventory import StockAdjustment
        from app.services.inventory_service import InventoryService

        self.company, self.owner, product = uuid4(), uuid4(), uuid4()
        with self.engine.begin() as conn:
            conn.execute(text("insert into companies(id,company_name) values(:id,'Legacy inventory')"),
                         {"id": self.company})
            conn.execute(text("""insert into tenant_users(id,company_id,email,display_name,password_hash)
                values(:id,:company,:email,'Owner','test')"""),
                {"id": self.owner, "company": self.company, "email": f"{self.owner}@example.invalid"})
            conn.execute(text("""insert into tenant_memberships(company_id,user_id,role,is_active)
                values(:company,:user,'owner',true)"""), {"company": self.company, "user": self.owner})
            conn.execute(text("""insert into stores(company_id,code,name,kind,holds_stock,is_default)
                values(:company,'MAIN','Main','offline',true,true)"""), {"company": self.company})
            conn.execute(text("""insert into products(id,company_id,portal_product_id,name)
                values(:id,:company,:portal,'Legacy stock item')"""),
                {"id": product, "company": self.company, "portal": str(uuid4())})
            self.assertIsNone(conn.execute(text("select to_regclass('public.gl_accounts')")).scalar_one())
        with self.session() as db:
            InventoryService(db, str(self.company)).adjust_stock(
                str(product), StockAdjustment(direction="IN", quantity=Decimal("1"), notes="Legacy stock"),
                commit=False)
        with self.session() as db:
            self.assertEqual(db.execute(text("""select quantity from stock_balances
                where company_id=:company and product_id=:product"""),
                {"company": self.company, "product": product}).scalar_one(), Decimal(1))

    def test_collection_before_general_ledger_migration(self):
        from app.schemas.collections import ReceivablePaymentCreate
        from app.services.collections_service import CollectionsService

        self.company, self.owner, party, bank, receivable = (uuid4() for _ in range(5))
        with self.engine.begin() as conn:
            conn.execute(text("insert into companies(id,company_name) values(:id,'Legacy collection')"),
                         {"id": self.company})
            conn.execute(text("""insert into tenant_users(id,company_id,email,display_name,password_hash)
                values(:id,:company,:email,'Owner','test')"""),
                {"id": self.owner, "company": self.company, "email": f"{self.owner}@example.invalid"})
            conn.execute(text("""insert into tenant_memberships(company_id,user_id,role,is_active)
                values(:company,:user,'owner',true)"""), {"company": self.company, "user": self.owner})
            store = conn.execute(text("""insert into stores(company_id,code,name,kind,holds_stock,is_default)
                values(:company,'MAIN','Main','offline',true,true) returning id"""),
                {"company": self.company}).scalar_one()
            conn.execute(text("""insert into parties(id,company_id,party_type,legal_name)
                values(:id,:company,'customer','Customer')"""), {"id": party, "company": self.company})
            conn.execute(text("""insert into accounts(id,company_id,nickname,account_type)
                values(:id,:company,'Bank','bank')"""), {"id": bank, "company": self.company})
            conn.execute(text("""insert into receivables(id,company_id,party_id,amount_due,store_id)
                values(:id,:company,:party,100,:store)"""),
                {"id": receivable, "company": self.company, "party": party, "store": store})
            self.assertIsNone(conn.execute(text("select to_regclass('public.gl_accounts')")).scalar_one())
        with patch.dict(os.environ, {"TENALI_GENERAL_LEDGER_ENABLED": "", "TENALI_CASH_GL_ENABLED": "",
                                     "TENALI_SALES_GL_ENABLED": "", "TENALI_SALES_COLLECTION_GL_ENABLED": ""}):
            with self.session() as db:
                payment = CollectionsService(db).collect_receivable(str(receivable), str(self.company),
                    ReceivablePaymentCreate(amount=Decimal("10"), account_id=bank, payment_mode="bank",
                        payment_date=date(2026, 1, 2), idempotency_key="legacy-collection-test"), commit=False)
            with self.session() as db:
                self.assertEqual(db.execute(text("""select amount_received from receivables
                    where company_id=:company and id=:receivable"""),
                    {"company": self.company, "receivable": receivable}).scalar_one(), Decimal(10))
                self.assertIsNotNone(payment["id"])

    def test_purchase_payment_before_general_ledger_migration(self):
        from app.schemas.purchases import PurchasePaymentCreate
        from app.services.purchases_service import PurchasesService

        self.company, self.owner, party, bank, purchase = (uuid4() for _ in range(5))
        with self.engine.begin() as conn:
            conn.execute(text("insert into companies(id,company_name) values(:id,'Legacy purchase')"),
                         {"id": self.company})
            conn.execute(text("""insert into tenant_users(id,company_id,email,display_name,password_hash)
                values(:id,:company,:email,'Owner','test')"""),
                {"id": self.owner, "company": self.company, "email": f"{self.owner}@example.invalid"})
            conn.execute(text("""insert into tenant_memberships(company_id,user_id,role,is_active)
                values(:company,:user,'owner',true)"""), {"company": self.company, "user": self.owner})
            conn.execute(text("""insert into stores(company_id,code,name,kind,holds_stock,is_default)
                values(:company,'MAIN','Main','offline',true,true)"""), {"company": self.company})
            conn.execute(text("""insert into parties(id,company_id,party_type,legal_name)
                values(:id,:company,'vendor','Vendor')"""), {"id": party, "company": self.company})
            conn.execute(text("""insert into accounts(id,company_id,nickname,account_type)
                values(:id,:company,'Bank','bank')"""), {"id": bank, "company": self.company})
            conn.execute(text("""insert into purchases(id,company_id,vendor_party_id,purchase_date,subtotal,total)
                values(:id,:company,:party,'2026-01-01',100,100)"""),
                {"id": purchase, "company": self.company, "party": party})
            self.assertIsNone(conn.execute(text("select to_regclass('public.gl_accounts')")).scalar_one())
        with patch.dict(os.environ, {"TENALI_GENERAL_LEDGER_ENABLED": "", "TENALI_CASH_GL_ENABLED": "",
                                     "TENALI_PURCHASE_GL_ENABLED": "", "TENALI_PURCHASE_PAYMENT_GL_ENABLED": ""}):
            with self.session() as db:
                PurchasesService(db).add_purchase_payment(str(purchase), str(self.company),
                    PurchasePaymentCreate(amount=Decimal("10"), account_id=bank, payment_mode="bank",
                        payment_date=date(2026, 1, 2), idempotency_key="legacy-purchase-test"), commit=False)
            with self.session() as db:
                self.assertEqual(db.execute(text("""select amount_paid from purchases
                    where company_id=:company and id=:purchase"""),
                    {"company": self.company, "purchase": purchase}).scalar_one(), Decimal(10))

    def test_document_cancellations_before_general_ledger_migration(self):
        from app.services.document_cancellation import Cancellation, cancel_document

        self.company, self.owner, party = uuid4(), uuid4(), uuid4()
        invoices, purchases = [uuid4(), uuid4()], [uuid4(), uuid4()]
        with self.engine.begin() as conn:
            conn.execute(text("insert into companies(id,company_name) values(:id,'Legacy cancellation')"),
                         {"id": self.company})
            conn.execute(text("""insert into tenant_users(id,company_id,email,display_name,password_hash)
                values(:id,:company,:email,'Owner','test')"""),
                {"id": self.owner, "company": self.company, "email": f"{self.owner}@example.invalid"})
            conn.execute(text("""insert into tenant_memberships(company_id,user_id,role,is_active)
                values(:company,:user,'owner',true)"""), {"company": self.company, "user": self.owner})
            store = conn.execute(text("""insert into stores(company_id,code,name,kind,holds_stock,is_default)
                values(:company,'MAIN','Main','offline',true,true) returning id"""),
                {"company": self.company}).scalar_one()
            conn.execute(text("""insert into parties(id,company_id,party_type,legal_name)
                values(:id,:company,'customer_vendor','Party')"""), {"id": party, "company": self.company})
            for invoice, gst in zip(invoices, (0, 18)):
                conn.execute(text("""insert into invoices
                    (id,company_id,store_id,customer_party_id,invoice_number,invoice_date,subtotal,gst_total,total)
                    values(:id,:company,:store,:party,:number,current_date,100,:gst,100+:gst)"""),
                    {"id": invoice, "company": self.company, "store": store, "party": party,
                     "number": invoice.hex, "gst": gst})
            for purchase, receipt, gst in zip(purchases, ("PRODUCT", "SERVICE"), (0, 18)):
                conn.execute(text("""insert into purchases
                    (id,company_id,store_id,vendor_party_id,purchase_date,subtotal,gst_total,total,receipt_type)
                    values(:id,:company,:store,:party,current_date,100,:gst,100+:gst,:receipt)"""),
                    {"id": purchase, "company": self.company, "store": store, "party": party,
                     "gst": gst, "receipt": receipt})
            self.assertIsNone(conn.execute(text("select to_regclass('public.gl_accounts')")).scalar_one())
        with patch.dict(os.environ, {"TENALI_SALES_GL_ENABLED": "", "TENALI_PURCHASE_GL_ENABLED": ""}):
            for kind, table, ids in (("invoice", "invoices", invoices), ("purchase", "purchases", purchases)):
                for identity in ids:
                    with self.subTest(kind=kind, identity=identity), self.session() as db:
                        result = cancel_document(db, str(self.company), kind, str(identity),
                                                 Cancellation(reason="Legacy cancellation"), commit=False)
                        self.assertEqual(result["status"], "CANCELLED")
                        self.assertEqual(db.execute(text(f"select status from {table} where id=:id"),
                                                    {"id": identity}).scalar_one(), "CANCELLED")

    def test_purchase_receipt_before_general_ledger_migration(self):
        from app.schemas.purchases import PurchaseReceiptConfirm
        from app.services.purchases_service import PurchasesService

        self.company, self.owner, party, product, purchase = (uuid4() for _ in range(5))
        with self.engine.begin() as conn:
            conn.execute(text("insert into companies(id,company_name) values(:id,'Legacy receipt')"),
                         {"id": self.company})
            conn.execute(text("""insert into tenant_users(id,company_id,email,display_name,password_hash)
                values(:id,:company,:email,'Owner','test')"""),
                {"id": self.owner, "company": self.company, "email": f"{self.owner}@example.invalid"})
            conn.execute(text("""insert into tenant_memberships(company_id,user_id,role,is_active)
                values(:company,:user,'owner',true)"""), {"company": self.company, "user": self.owner})
            store = conn.execute(text("""insert into stores(company_id,code,name,kind,holds_stock,is_default)
                values(:company,'MAIN','Main','offline',true,true) returning id"""),
                {"company": self.company}).scalar_one()
            conn.execute(text("""insert into parties(id,company_id,party_type,legal_name)
                values(:id,:company,'vendor','Vendor')"""), {"id": party, "company": self.company})
            conn.execute(text("""insert into products(id,company_id,portal_product_id,name)
                values(:id,:company,:portal,'Legacy stock item')"""),
                {"id": product, "company": self.company, "portal": str(product)})
            conn.execute(text("""insert into purchases
                (id,company_id,store_id,vendor_party_id,purchase_date,subtotal,total,receipt_type,line_items)
                values(:id,:company,:store,:party,:day,10,10,'PRODUCT',cast(:lines as jsonb))"""),
                {"id": purchase, "company": self.company, "store": store, "party": party, "day": date.today(),
                 "lines": json.dumps([{"product_id": str(product), "variant_id": None, "quantity": "1"}])})
            self.assertIsNone(conn.execute(text("select to_regclass('public.gl_accounts')")).scalar_one())
        with self.session() as db:
            PurchasesService(db).confirm_purchase_receipt(
                str(purchase), str(self.company), PurchaseReceiptConfirm(), commit=False)
        with self.session() as db:
            self.assertEqual(db.execute(text("""select quantity from stock_balances
                where company_id=:company and product_id=:product"""),
                {"company": self.company, "product": product}).scalar_one(), Decimal(1))

    def test_product_merge_and_deletion_before_general_ledger_migration(self):
        from app.schemas.inventory import ExternalMovementSource, ProductMerge
        from app.services.inventory_service import InventoryService

        self.company, self.owner, draft, target, unused, movement = (uuid4() for _ in range(6))
        with self.engine.begin() as conn:
            conn.execute(text("insert into companies(id,company_name) values(:id,'Legacy merge')"),
                         {"id": self.company})
            conn.execute(text("""insert into tenant_users(id,company_id,email,display_name,password_hash)
                values(:id,:company,:email,'Owner','test')"""),
                {"id": self.owner, "company": self.company, "email": f"{self.owner}@example.invalid"})
            conn.execute(text("""insert into tenant_memberships(company_id,user_id,role,is_active)
                values(:company,:user,'owner',true)"""), {"company": self.company, "user": self.owner})
            store = conn.execute(text("""insert into stores(company_id,code,name,kind,holds_stock,is_default)
                values(:company,'MAIN','Main','offline',true,true) returning id"""),
                {"company": self.company}).scalar_one()
            for product, is_draft in ((draft, True), (target, False), (unused, False)):
                conn.execute(text("""insert into products(id,company_id,portal_product_id,name,is_draft)
                    values(:id,:company,:portal,'Legacy product',:draft)"""),
                    {"id": product, "company": self.company, "portal": str(product), "draft": is_draft})
            conn.execute(text("""insert into stock_balances(company_id,store_id,product_id,quantity)
                values(:company,:store,:draft,3),(:company,:store,:target,2)"""),
                {"company": self.company, "store": store, "draft": draft, "target": target})
            conn.execute(text("""insert into stock_movements
                (id,company_id,store_id,product_id,movement_type,quantity,reference_type,reference_id)
                values(:id,:company,:store,:target,'SALE',1,'invoice',:source)"""),
                {"id": movement, "company": self.company, "store": store, "target": target, "source": uuid4()})
            self.assertIsNone(conn.execute(text("select to_regclass('public.gl_accounts')")).scalar_one())
        with self.session() as db:
            service = InventoryService(db, str(self.company))
            service.merge_draft(str(draft), ProductMerge(target_product_id=target), commit=False)
            service.delete_product(str(unused), commit=False)
            service.attribute_external_source(str(movement),
                ExternalMovementSource(external_reference="Paper", notes="Reviewed"), commit=False)
        with self.session() as db:
            self.assertEqual(db.execute(text("""select quantity from stock_balances
                where company_id=:company and product_id=:product"""),
                {"company": self.company, "product": target}).scalar_one(), Decimal(5))
            self.assertEqual(db.execute(text("""select count(*) from products
                where company_id=:company and id in (:draft,:unused)"""),
                {"company": self.company, "draft": draft, "unused": unused}).scalar_one(), 0)
            self.assertEqual(db.execute(text("select reference_type from stock_movements where id=:id"),
                                        {"id": movement}).scalar_one(), "external_document")

    def test_stock_transfer_before_general_ledger_migration(self):
        from app.schemas.inventory import StockTransferCreate, StockTransferLine
        from app.services.inventory_service import InventoryService

        self.company, self.owner, product = uuid4(), uuid4(), uuid4()
        with self.engine.begin() as conn:
            conn.execute(text("insert into companies(id,company_name) values(:id,'Legacy transfer')"),
                         {"id": self.company})
            conn.execute(text("""insert into tenant_users(id,company_id,email,display_name,password_hash)
                values(:id,:company,:email,'Owner','test')"""),
                {"id": self.owner, "company": self.company, "email": f"{self.owner}@example.invalid"})
            conn.execute(text("""insert into tenant_memberships(company_id,user_id,role,is_active)
                values(:company,:user,'owner',true)"""), {"company": self.company, "user": self.owner})
            source = conn.execute(text("""insert into stores(company_id,code,name,kind,holds_stock,is_default)
                values(:company,'MAIN','Main','offline',true,true) returning id"""),
                {"company": self.company}).scalar_one()
            target = conn.execute(text("""insert into stores(company_id,code,name,kind,holds_stock)
                values(:company,'OTHER','Other','offline',true) returning id"""),
                {"company": self.company}).scalar_one()
            conn.execute(text("""insert into products(id,company_id,portal_product_id,name)
                values(:id,:company,:portal,'Legacy stock item')"""),
                {"id": product, "company": self.company, "portal": str(uuid4())})
            conn.execute(text("""insert into stock_balances(company_id,store_id,product_id,quantity)
                values(:company,:store,:product,2)"""),
                {"company": self.company, "store": source, "product": product})
            self.assertIsNone(conn.execute(text("select to_regclass('public.gl_accounts')")).scalar_one())
        with self.session() as db:
            InventoryService(db, str(self.company)).transfer_stock(
                StockTransferCreate(from_store_id=source, to_store_id=target, notes="Legacy transfer",
                    lines=[StockTransferLine(product_id=product, quantity=Decimal("1"))]), commit=False)
        with self.session() as db:
            self.assertEqual(db.execute(text("""select quantity from stock_balances
                where company_id=:company and store_id=:store and product_id=:product"""),
                {"company": self.company, "store": target, "product": product}).scalar_one(), Decimal(1))

    def test_financial_writes_before_general_ledger_migration(self):
        from app.schemas.accounts import AccountTransactionCreate, BusinessPaymentCreate, TransactionReverseCreate
        from app.schemas.billing import InvoiceCreate
        from app.schemas.purchases import PurchaseCreate
        from app.schemas.settlements import BorrowingEntryCreate
        from app.services.accounts_service import AccountsService
        from app.services.billing_service import BillingService
        from app.services.purchases_service import PurchasesService
        from app.services.settlements_service import SettlementsService

        self.company, self.owner, party, bank = (uuid4() for _ in range(4))
        with self.engine.begin() as conn:
            conn.execute(text("insert into companies(id,company_name) values(:id,'Legacy cash')"),
                         {"id": self.company})
            conn.execute(text("""insert into tenant_users(id,company_id,email,display_name,password_hash)
                values(:id,:company,:email,'Owner','test')"""),
                {"id": self.owner, "company": self.company, "email": f"{self.owner}@example.invalid"})
            conn.execute(text("""insert into tenant_memberships(company_id,user_id,role,is_active)
                values(:company,:user,'owner',true)"""), {"company": self.company, "user": self.owner})
            conn.execute(text("""insert into stores(company_id,code,name,kind,holds_stock,is_default)
                values(:company,'MAIN','Main','offline',true,true)"""), {"company": self.company})
            conn.execute(text("""insert into parties(id,company_id,party_type,legal_name)
                values(:id,:company,'customer_vendor','Party')"""), {"id": party, "company": self.company})
            conn.execute(text("""insert into accounts(id,company_id,nickname,account_type)
                values(:id,:company,'Bank','bank')"""), {"id": bank, "company": self.company})
            self.assertIsNone(conn.execute(text("select to_regclass('public.gl_accounts')")).scalar_one())
        with patch.dict(os.environ, {"TENALI_GENERAL_LEDGER_ENABLED": "", "TENALI_CASH_GL_ENABLED": "",
                                     "TENALI_BORROWING_GL_ENABLED": "", "TENALI_SALES_GL_ENABLED": "",
                                     "TENALI_PURCHASE_GL_ENABLED": ""}):
            with self.session() as db:
                accounts = AccountsService(db)
                original = accounts.create_transaction(str(self.company), AccountTransactionCreate(
                    to_account_id=bank, amount=Decimal("10"), transaction_date=date(2026, 1, 2)), commit=False)
                accounts.reverse_transaction(str(original["id"]), str(self.company),
                    TransactionReverseCreate(transaction_date=date(2026, 1, 2)), commit=False)
                accounts.create_business_payment(str(self.company), BusinessPaymentCreate(
                    from_account_id=bank, amount=Decimal("10"), purpose="expense", create_borrowing=False,
                    transaction_date=date(2026, 1, 2), idempotency_key="legacy-business-payment"), commit=False)
                SettlementsService(db).create_borrowing(str(self.company), BorrowingEntryCreate(
                    party_id=party, direction="borrow", amount=Decimal("10"),
                    transaction_date=date(2026, 1, 2), create_account_transaction=False), commit=False)
                BillingService(db).create_invoice(str(self.company), InvoiceCreate(
                    customer_party_id=party, invoice_date=date(2026, 1, 2), subtotal=Decimal("10"),
                    idempotency_key="legacy-invoice"), commit=False)
                PurchasesService(db).create_purchase(str(self.company), PurchaseCreate(bill_number="SUP-LIPOP-325",
                    vendor_party_id=party, purchase_date=date(2026, 1, 2), subtotal=Decimal("10"),
                    receipt_type="SERVICE", idempotency_key="legacy-purchase"), commit=False)
            with self.session() as db:
                self.assertEqual(db.execute(text("select count(*) from account_transactions where company_id=:company"),
                                            {"company": self.company}).scalar_one(), 3)
                self.assertEqual(db.execute(text("select count(*) from borrowings where company_id=:company"),
                                            {"company": self.company}).scalar_one(), 1)
                self.assertEqual(db.execute(text("select count(*) from invoices where company_id=:company"),
                                            {"company": self.company}).scalar_one(), 1)
                self.assertEqual(db.execute(text("select count(*) from purchases where company_id=:company"),
                                            {"company": self.company}).scalar_one(), 1)
