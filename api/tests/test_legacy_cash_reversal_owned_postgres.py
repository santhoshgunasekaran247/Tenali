"""Reversal compatibility before the cash-ledger column exists."""
from datetime import date
from decimal import Decimal
import csv
from io import StringIO
import os
import unittest
from unittest.mock import patch
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import text

import test_borrowing_gl_review_postgres as support


@unittest.skipUnless(os.environ.get("BORROWING_GL_TEST_URL"), "Use the isolated PostgreSQL runner")
class LegacyCashReversalOwnedPostgresTests(unittest.TestCase):
    revision_target = "072_purchase_gst_policy"
    session = support.BorrowingGLReviewPostgresTests.session

    @classmethod
    def setUpClass(cls):
        support.BorrowingGLReviewPostgresTests.setUpClass.__func__(cls)

    @classmethod
    def tearDownClass(cls):
        support.BorrowingGLReviewPostgresTests.tearDownClass.__func__(cls)

    def setUp(self):
        support.BorrowingGLReviewPostgresTests.setUp(self)

    def test_flag_off_legacy_transaction_reverses_without_cash_column(self):
        from app.schemas.accounts import AccountTransactionCreate, TransactionReverseCreate
        from app.services.accounts_service import AccountsService

        bank = uuid4()
        with self.engine.begin() as conn:
            self.assertFalse(conn.execute(text("""select exists (
                select 1 from information_schema.columns where table_schema='public'
                and table_name='account_transactions' and column_name='cash_gl_voucher_id'
            )""")).scalar_one())
            conn.execute(text("""insert into accounts(id,company_id,nickname,account_type)
                values(:id,:company,'Bank','bank')"""), {"id": bank, "company": self.company})
        with patch.dict(os.environ, {"TENALI_GENERAL_LEDGER_ENABLED": "", "TENALI_CASH_GL_ENABLED": ""}):
            with self.session() as db:
                created = AccountsService(db).create_transaction(str(self.company), AccountTransactionCreate(
                    from_account_id=bank, amount=Decimal("3.00"), transaction_date=date(2026, 1, 1)), commit=False)
            with self.session() as db:
                reversal = AccountsService(db).reverse_transaction(
                    str(created["id"]), str(self.company),
                    TransactionReverseCreate(transaction_date=date(2026, 1, 2)), commit=False)
                self.assertEqual(reversal["reversal_transaction"]["reversal_of_transaction_id"], created["id"])

    def test_legacy_manual_stock_adjustment_does_not_require_cash_ledger(self):
        from app.schemas.inventory import StockAdjustment
        from app.services.inventory_service import InventoryService

        product = uuid4()
        with self.engine.begin() as conn:
            conn.execute(text("""insert into products(id,company_id,portal_product_id,name)
                values(:id,:company,:portal,'Legacy stock item')"""),
                {"id": product, "company": self.company, "portal": str(uuid4())})
        with patch.dict(os.environ, {"TENALI_GENERAL_LEDGER_ENABLED": "", "TENALI_CASH_GL_ENABLED": ""}):
            with self.session() as db:
                InventoryService(db, str(self.company)).adjust_stock(
                    str(product), StockAdjustment(direction="IN", quantity=Decimal("1"), notes="Legacy stock"),
                    commit=False)
            with self.session() as db:
                self.assertEqual(db.execute(text("""select quantity from stock_balances
                    where company_id=:company and product_id=:product"""),
                    {"company": self.company, "product": product}).scalar_one(), Decimal(1))

    def test_legacy_refund_settlement_before_cash_ledger_column(self):
        from app.services.accounts_service import AccountsService
        from app.services.dashboard_service import DashboardService
        from app.services.refund_settlements import RefundSettle, RefundSettlementsService

        bank, original, reversal, refund, invoice = (uuid4() for _ in range(5))
        with self.engine.begin() as conn:
            conn.execute(text("""insert into accounts(id,company_id,nickname,account_type)
                values(:id,:company,'Bank','bank')"""), {"id": bank, "company": self.company})
            conn.execute(text("""insert into invoices
                (id,company_id,invoice_number,customer_party_id,status)
                values(:id,:company,:number,:party,'CANCELLED')"""),
                {"id": invoice, "company": self.company, "number": str(invoice), "party": self.party})
            conn.execute(text("""insert into account_transactions
                (id,company_id,to_account_id,amount,transaction_date,source_type,source_id)
                values(:id,:company,:bank,10,'2026-01-01','invoice',:invoice)"""),
                {"id": original, "company": self.company, "bank": bank, "invoice": invoice})
            conn.execute(text("""insert into account_transactions
                (id,company_id,from_account_id,amount,transaction_date,reversal_of_transaction_id)
                values(:id,:company,:bank,10,'2026-01-02',:original)"""),
                {"id": reversal, "company": self.company, "bank": bank, "original": original})
            conn.execute(text("""insert into refund_settlements
                (id,company_id,direction,document_type,document_id,party_id,
                 original_transaction_id,reversal_transaction_id,amount)
                values(:id,:company,'PAY_CUSTOMER','invoice',:document,:party,:original,:reversal,10)"""),
                {"id": refund, "company": self.company, "document": invoice, "party": self.party,
                 "original": original, "reversal": reversal})
        with self.session() as db:
            from app.services.billing_service import BillingService
            accounts = AccountsService(db)
            invoice_row = BillingService(db).list_invoices(str(self.company), invoice_id=str(invoice))["items"][0]
            self.assertIsNone(invoice_row["test_sales_gst_voucher_id"])
            self.assertIsNone(invoice_row["sales_gl_voucher_id"])
            self.assertEqual(RefundSettlementsService(db).summary_as_of(date(2026, 1, 2))["excluded_invalid_count"], 1)
            self.assertEqual(accounts.account_tally(str(self.company), as_of="2026-01-02")["total_current_balance"], 10)
            journal = accounts.list_audit_journal(str(self.company), "daily", "2026-01-01", "2026-01-03", page_size=10)
            self.assertTrue(next(item for item in journal["items"] if item["transaction_id"] == reversal)["is_pending_refund"])
            self.assertEqual(sum(bucket["total_outflow"] for bucket in journal["buckets"]), 0)
            unpaged = accounts.list_audit_journal(str(self.company), "daily", "2026-01-01", "2026-01-03")
            self.assertEqual(sum(bucket["total_outflow"] for bucket in unpaged["buckets"]), 0)
            exports = [
                accounts.export_transactions_csv(str(self.company), from_date="2026-01-01", to_date="2026-01-03"),
                accounts.export_journal_csv(str(self.company), "daily", "2026-01-01", "2026-01-03"),
            ]
            for is_journal in (False, True):
                with accounts.export_full_csv(str(self.company), journal=is_journal,
                                              from_date="2026-01-01", to_date="2026-01-03") as full:
                    exports.append(full.read())
            for export in exports:
                rows = list(csv.DictReader(StringIO(export)))
                self.assertEqual(len(rows), 2)
                self.assertEqual([row["is_pending_refund"] for row in rows
                                  if row["transaction_date"] == "2026-01-02"], ["True"])
                self.assertEqual([row["is_pending_refund"] for row in rows
                                  if row["transaction_date"] == "2026-01-01"], ["False"])
            db.info["tenant_context"].update(role="member", modules=["accounts"], store_ids=None)
            cash = DashboardService(db).summary(from_date=date(2026, 1, 1), to_date=date(2026, 1, 3))["cash_flow"]
            self.assertEqual((cash["inflow"], cash["outflow"]), (Decimal("10"), Decimal("0")))
        with self.session() as db:
            with self.assertRaises(HTTPException) as error:
                RefundSettlementsService(db).settle(
                    str(refund), RefundSettle(account_id=str(bank), settled_on=date(2026, 1, 1)), commit=False)
            self.assertEqual(error.exception.status_code, 422)
            self.assertIn("cancellation", error.exception.detail)
            self.assertEqual(db.execute(text("select status from refund_settlements where id=:id"),
                                        {"id": refund}).scalar_one(), "PENDING")
            self.assertEqual(db.execute(text("select transaction_date from account_transactions where id=:id"),
                                        {"id": reversal}).scalar_one(), date(2026, 1, 2))
        with self.session() as db:
            result = RefundSettlementsService(db).settle(
                str(refund), RefundSettle(account_id=str(bank), settled_on=date(2026, 1, 3)), commit=False)
            self.assertEqual(result["status"], "SETTLED")
        with self.session() as db:
            self.assertEqual(db.execute(text("select status,settled_on from refund_settlements where id=:id"),
                                        {"id": refund}).one(), ("SETTLED", date(2026, 1, 3)))
            self.assertEqual(db.execute(text("select transaction_date from account_transactions where id=:id"),
                                        {"id": reversal}).scalar_one(), date(2026, 1, 3))
            accounts = AccountsService(db)
            self.assertEqual(accounts.account_tally(str(self.company), as_of="2026-01-02")["total_current_balance"], 10)
            self.assertEqual(accounts.account_tally(str(self.company), as_of="2026-01-03")["total_current_balance"], 0)
            journal = accounts.list_audit_journal(str(self.company), "daily", "2026-01-01", "2026-01-03", page_size=10)
            self.assertFalse(next(item for item in journal["items"] if item["transaction_id"] == reversal)["is_pending_refund"])
            self.assertEqual(sum(bucket["total_outflow"] for bucket in journal["buckets"]), 10)

    def test_inconsistent_refund_evidence_cannot_change_a_cash_reversal(self):
        from app.services.refund_settlements import RefundSettle, RefundSettlementsService

        bank, original, other_original, reversal, refund = (uuid4() for _ in range(5))
        with self.engine.begin() as conn:
            conn.execute(text("""insert into accounts(id,company_id,nickname,account_type)
                values(:id,:company,'Bank','bank')"""), {"id": bank, "company": self.company})
            conn.execute(text("""insert into account_transactions
                (id,company_id,to_account_id,amount,transaction_date)
                values(:id,:company,:bank,10,'2026-01-01'),
                      (:other,:company,:bank,10,'2026-01-01')"""),
                {"id": original, "other": other_original, "company": self.company, "bank": bank})
            conn.execute(text("""insert into account_transactions
                (id,company_id,from_account_id,amount,transaction_date,reversal_of_transaction_id)
                values(:id,:company,:bank,10,'2026-01-02',:original)"""),
                {"id": reversal, "company": self.company, "bank": bank, "original": original})
            conn.execute(text("""insert into refund_settlements
                (id,company_id,direction,document_type,document_id,party_id,
                 original_transaction_id,reversal_transaction_id,amount)
                values(:id,:company,'PAY_CUSTOMER','invoice',:document,:party,:original,:reversal,10)"""),
                {"id": refund, "company": self.company, "document": uuid4(), "party": self.party,
                 "original": original, "reversal": reversal})
        for values in (
            {"amount": 11, "original": original, "direction": "PAY_CUSTOMER"},
            {"amount": 10, "original": other_original, "direction": "PAY_CUSTOMER"},
            {"amount": 10, "original": original, "direction": "RECEIVE_VENDOR"},
        ):
            with self.subTest(values=values):
                with self.engine.begin() as conn:
                    conn.execute(text("""update refund_settlements
                        set amount=:amount,original_transaction_id=:original,direction=:direction where id=:id"""),
                        {**values, "id": refund})
                with self.session() as db:
                    with self.assertRaises(HTTPException) as error:
                        RefundSettlementsService(db).settle(
                            str(refund), RefundSettle(account_id=str(bank), settled_on=date(2026, 1, 3)),
                            commit=False)
                    self.assertEqual(error.exception.status_code, 409)
                    self.assertEqual(db.execute(text("""select status from refund_settlements where id=:id"""),
                                                {"id": refund}).scalar_one(), "PENDING")
                    self.assertEqual(db.execute(text("""select transaction_date from account_transactions where id=:id"""),
                                                {"id": reversal}).scalar_one(), date(2026, 1, 2))

    def test_valid_vendor_refund_settles_without_ledger_linkage(self):
        from app.services.accounts_service import AccountsService
        from app.services.refund_settlements import RefundSettle, RefundSettlementsService

        bank, original, reversal, refund, purchase = (uuid4() for _ in range(5))
        with self.engine.begin() as conn:
            store = conn.execute(text("select id from stores where company_id=:company and is_default"),
                                 {"company": self.company}).scalar_one()
            conn.execute(text("""insert into accounts(id,company_id,nickname,account_type)
                values(:id,:company,'Bank','bank')"""), {"id": bank, "company": self.company})
            conn.execute(text("""insert into purchases
                (id,company_id,store_id,vendor_party_id,status,receipt_type,cancelled_at)
                values(:id,:company,:store,:party,'CANCELLED','SERVICE','2026-01-02')"""),
                {"id": purchase, "company": self.company, "store": store, "party": self.party})
            conn.execute(text("""insert into account_transactions
                (id,company_id,from_account_id,amount,transaction_date,source_type,source_id)
                values(:id,:company,:bank,10,'2026-01-01','purchase',:purchase)"""),
                {"id": original, "company": self.company, "bank": bank, "purchase": purchase})
            conn.execute(text("""insert into account_transactions
                (id,company_id,to_account_id,amount,transaction_date,reversal_of_transaction_id)
                values(:id,:company,:bank,10,'2026-01-02',:original)"""),
                {"id": reversal, "company": self.company, "bank": bank, "original": original})
            conn.execute(text("""insert into refund_settlements
                (id,company_id,direction,document_type,document_id,party_id,
                 original_transaction_id,reversal_transaction_id,amount)
                values(:id,:company,'RECEIVE_VENDOR','purchase',:document,:party,:original,:reversal,10)"""),
                {"id": refund, "company": self.company, "document": purchase, "party": self.party,
                 "original": original, "reversal": reversal})
        with self.session() as db:
            self.assertEqual(AccountsService(db).account_tally(
                str(self.company), as_of="2026-01-02")["total_current_balance"], -10)
        with self.session(actor=self.staff, role="staff") as db:
            db.info["tenant_context"].update(store_ids=[], modules=["accounts", "settlements"])
            service = RefundSettlementsService(db)
            self.assertEqual(service.summary()["vendor_amount"], 0)
            self.assertEqual(service.summary_as_of(date(2026, 1, 2))["vendor_amount"], 0)
            with self.assertRaises(HTTPException) as error:
                service.settle(str(refund), RefundSettle(account_id=str(bank), settled_on=date(2026, 1, 3)),
                               commit=False)
            self.assertEqual(error.exception.status_code, 404)
            db.info["tenant_context"]["store_ids"] = [str(store)]
            self.assertEqual(service.summary()["vendor_amount"], 10)
            self.assertEqual(service.summary_as_of(date(2026, 1, 2))["vendor_amount"], 10)
            with self.assertRaises(HTTPException) as error:
                service.settle(str(refund), RefundSettle(account_id=str(bank), settled_on=date(2026, 1, 1)),
                               commit=False)
            self.assertIn("cancellation", error.exception.detail)
            result = RefundSettlementsService(db).settle(
                str(refund), RefundSettle(account_id=str(bank), settled_on=date(2026, 1, 2)), commit=False)
            self.assertEqual(result["status"], "SETTLED")
            self.assertEqual(service.summary_as_of(date(2026, 1, 2))["vendor_amount"], 0)
        with self.session() as db:
            self.assertEqual(AccountsService(db).account_tally(
                str(self.company), as_of="2026-01-02")["total_current_balance"], 0)

    def test_refund_access_and_summary_respect_member_store_scope(self):
        from app.services.refund_settlements import RefundSettle, RefundSettlementsService

        bank, second = uuid4(), uuid4()
        refunds = []
        with self.engine.begin() as conn:
            main = conn.execute(text("select id from stores where company_id=:company and is_default"),
                                {"company": self.company}).scalar_one()
            conn.execute(text("""insert into stores(id,company_id,code,name,kind,holds_stock)
                values(:id,:company,'OTHER','Other','offline',true)"""), {"id": second, "company": self.company})
            conn.execute(text("""insert into accounts(id,company_id,nickname,account_type)
                values(:id,:company,'Bank','bank')"""), {"id": bank, "company": self.company})
            for store, amount in ((main, 10), (second, 20)):
                invoice, original, reversal, refund = (uuid4() for _ in range(4))
                conn.execute(text("""insert into invoices
                    (id,company_id,store_id,invoice_number,customer_party_id,status,cancelled_at)
                    values(:id,:company,:store,:number,:party,'CANCELLED','2026-01-02')"""),
                    {"id": invoice, "company": self.company, "store": store, "number": str(invoice), "party": self.party})
                conn.execute(text("""insert into account_transactions
                    (id,company_id,to_account_id,amount,transaction_date,source_type,source_id)
                    values(:id,:company,:bank,:amount,'2026-01-01','invoice',:invoice)"""),
                    {"id": original, "company": self.company, "bank": bank, "amount": amount, "invoice": invoice})
                conn.execute(text("""insert into account_transactions
                    (id,company_id,from_account_id,amount,transaction_date,reversal_of_transaction_id)
                    values(:id,:company,:bank,:amount,'2026-01-02',:original)"""),
                    {"id": reversal, "company": self.company, "bank": bank, "amount": amount, "original": original})
                conn.execute(text("""insert into refund_settlements
                    (id,company_id,direction,document_type,document_id,party_id,
                     original_transaction_id,reversal_transaction_id,amount)
                    values(:id,:company,'PAY_CUSTOMER','invoice',:invoice,:party,:original,:reversal,:amount)"""),
                    {"id": refund, "company": self.company, "invoice": invoice, "party": self.party,
                     "original": original, "reversal": reversal, "amount": amount})
                refunds.append(str(refund))
        with self.session(actor=self.staff, role="staff") as db:
            db.info["tenant_context"].update(store_ids=[str(main)], modules=["accounts", "settlements"])
            service = RefundSettlementsService(db)
            result = service.list()
            self.assertEqual([row["id"] for row in result["items"]], refunds[:1])
            self.assertEqual(result["summary"]["customer_amount"], 10)
            self.assertEqual(service.summary_as_of(date(2026, 1, 1))["customer_amount"], 0)
            self.assertEqual(service.summary_as_of(date(2026, 1, 2))["customer_amount"], 10)
            with db.begin_nested() as savepoint:
                db.execute(text("update refund_settlements set direction='RECEIVE_VENDOR' where id=:id"),
                           {"id": refunds[0]})
                invalid = service.summary_as_of(date(2026, 1, 2))
                self.assertEqual((invalid["vendor_count"], invalid["excluded_invalid_count"]), (0, 1))
                savepoint.rollback()
            excluded = service.list(permitted_stores=[str(second)])
            self.assertEqual(excluded["items"], [])
            self.assertEqual(excluded["summary"]["customer_amount"], 0)
            self.assertEqual(service.list(store_id=str(second))["summary"]["customer_amount"], 0)
            with self.assertRaises(HTTPException) as error:
                service.settle(refunds[1], RefundSettle(account_id=str(bank), settled_on=date(2026, 1, 3)),
                               commit=False)
            self.assertEqual(error.exception.status_code, 404)
            self.assertEqual(service.settle(refunds[0], RefundSettle(account_id=str(bank),
                             settled_on=date(2026, 1, 3)), commit=False)["status"], "SETTLED")
            self.assertEqual(service.summary_as_of(date(2026, 1, 2))["customer_amount"], 10)
            self.assertEqual(service.summary_as_of(date(2026, 1, 3))["customer_amount"], 0)
            db.info["tenant_context"]["store_ids"] = []
            self.assertEqual(service.list()["items"], [])
            self.assertEqual(service.summary()["customer_amount"], 0)
        with self.session() as db:
            result = RefundSettlementsService(db).list()
            self.assertEqual(len(result["items"]), 2)
            self.assertEqual(result["summary"]["customer_amount"], 20)
            self.assertEqual(RefundSettlementsService(db).summary_as_of(date(2026, 1, 2))["customer_amount"], 30)
            self.assertEqual(RefundSettlementsService(db).summary_as_of(date(2026, 1, 3))["customer_amount"], 20)
            with self.assertRaises(HTTPException):
                RefundSettlementsService(db).summary_as_of(date.max)

    def test_paid_business_documents_cancel_and_settle_existing_refunds(self):
        from app.schemas.billing import InvoiceCreate
        from app.schemas.collections import ReceivablePaymentCreate
        from app.schemas.purchases import PurchaseCreate
        from app.services.billing_service import BillingService
        from app.services.collections_service import CollectionsService
        from app.services.document_cancellation import Cancellation, cancel_document
        from app.services.purchases_service import PurchasesService
        from app.services.refund_settlements import RefundSettle, RefundSettlementsService

        bank = uuid4()
        with self.engine.begin() as conn:
            conn.execute(text("""insert into accounts(id,company_id,nickname,account_type)
                values(:id,:company,'Bank','bank')"""), {"id": bank, "company": self.company})
        with self.session() as db:
            invoice = BillingService(db).create_invoice(str(self.company), InvoiceCreate(
                customer_party_id=self.party, invoice_date=date.today(), subtotal="100",
                amount_received="40", account_id=bank, payment_mode="bank"), commit=False)
            purchase = PurchasesService(db).create_purchase(str(self.company), PurchaseCreate(bill_number="SUP-LCROP-198",
                vendor_party_id=self.party, purchase_date=date.today(), subtotal="100",
                amount_paid="40", account_id=bank, payment_mode="bank", receipt_type="SERVICE"), commit=False)
            receivable = db.execute(text("select id from receivables where company_id=:company and invoice_id=:invoice"),
                                    {"company": self.company, "invoice": invoice["id"]}).scalar_one()
            CollectionsService(db).collect_receivable(str(receivable), str(self.company),
                ReceivablePaymentCreate(amount=Decimal("20"), account_id=bank, payment_mode="bank",
                    payment_date=date.today(), idempotency_key=str(uuid4())), commit=False)
        for kind, document in (("invoice", invoice), ("purchase", purchase)):
            with self.subTest(kind=kind), self.session() as db:
                cancelled = cancel_document(db, str(self.company), kind, str(document["id"]),
                    Cancellation(reason="Cancellation test", reverse_payments=True), commit=False)
                self.assertEqual(len(cancelled["refunds"]), 2 if kind == "invoice" else 1)
                for refund in cancelled["refunds"]:
                    source = db.execute(text("""select t.source_type,t.source_id,s.reversal_transaction_id
                        from refund_settlements s join account_transactions t on t.id=s.original_transaction_id
                        where s.id=:refund"""), {"refund": refund["id"]}).mappings().one()
                    payment_table = {"receivable_payment": "receivable_payments",
                                     "purchase_payment": "purchase_payments"}.get(source["source_type"])
                    if payment_table:
                        db.execute(text(f"update {payment_table} set reversed_by_transaction_id=null where id=:id"),
                                   {"id": source["source_id"]})
                        with self.assertRaises(HTTPException) as error:
                            RefundSettlementsService(db).settle(
                                refund["id"], RefundSettle(account_id=str(bank)), commit=False)
                        self.assertEqual(error.exception.status_code, 409)
                        db.execute(text(f"update {payment_table} set reversed_by_transaction_id=:reversal where id=:id"),
                                   {"id": source["source_id"], "reversal": source["reversal_transaction_id"]})
                    settled = RefundSettlementsService(db).settle(
                        refund["id"], RefundSettle(account_id=str(bank)), commit=False)
                    self.assertEqual(settled["status"], "SETTLED")

    def test_refund_rejects_unrelated_document_or_party(self):
        from app.schemas.billing import InvoiceCreate
        from app.schemas.purchases import PurchaseCreate
        from app.services.billing_service import BillingService
        from app.services.document_cancellation import Cancellation, cancel_document
        from app.services.purchases_service import PurchasesService
        from app.services.refund_settlements import RefundSettle, RefundSettlementsService

        bank = uuid4()
        with self.engine.begin() as conn:
            conn.execute(text("""insert into accounts(id,company_id,nickname,account_type)
                values(:id,:company,'Bank','bank')"""), {"id": bank, "company": self.company})
        with self.session() as db:
            invoice = BillingService(db).create_invoice(str(self.company), InvoiceCreate(
                customer_party_id=self.party, invoice_date=date.today(), subtotal="100",
                amount_received="40", account_id=bank, payment_mode="bank"), commit=False)
            purchase = PurchasesService(db).create_purchase(str(self.company), PurchaseCreate(bill_number="SUP-LCROP-246",
                vendor_party_id=self.party, purchase_date=date.today(), subtotal="100",
                amount_paid="40", account_id=bank, payment_mode="bank", receipt_type="SERVICE"), commit=False)
        for kind, document in (("invoice", invoice), ("purchase", purchase)):
            with self.session() as db:
                cancelled = cancel_document(db, str(self.company), kind, str(document["id"]),
                    Cancellation(reason="Cancellation test", reverse_payments=True), commit=False)
            refund = cancelled["refunds"][0]["id"]
            other_document = uuid4()
            with self.engine.begin() as conn:
                if kind == "invoice":
                    conn.execute(text("""insert into invoices
                        (id,company_id,invoice_number,customer_party_id,status)
                        values(:id,:company,:number,:party,'CANCELLED')"""),
                        {"id": other_document, "company": self.company,
                         "number": str(other_document), "party": self.party})
                else:
                    conn.execute(text("""insert into purchases
                        (id,company_id,vendor_party_id,status,receipt_type)
                        values(:id,:company,:party,'CANCELLED','SERVICE')"""),
                        {"id": other_document, "company": self.company, "party": self.party})
            for wrong_document, wrong_party in ((other_document, self.party), (document["id"], self.other_party)):
                with self.subTest(kind=kind, wrong_document=wrong_document, wrong_party=wrong_party):
                    with self.engine.begin() as conn:
                        conn.execute(text("""update refund_settlements set document_id=:document,party_id=:party
                            where id=:refund"""),
                            {"document": wrong_document, "party": wrong_party, "refund": refund})
                    with self.session() as db:
                        with self.assertRaises(HTTPException) as error:
                            RefundSettlementsService(db).settle(
                                refund, RefundSettle(account_id=str(bank)), commit=False)
                        self.assertEqual(error.exception.status_code, 409)
                        self.assertEqual(db.execute(text("select status from refund_settlements where id=:id"),
                                                    {"id": refund}).scalar_one(), "PENDING")


@unittest.skipUnless(os.environ.get("BORROWING_GL_TEST_URL"), "Use the isolated PostgreSQL runner")
class LegacyRefundAt090PostgresTests(unittest.TestCase):
    revision_target = "090_test_service_policy_approval"
    session = support.BorrowingGLReviewPostgresTests.session
    test_paid_business_documents_cancel_and_settle_existing_refunds = (
        LegacyCashReversalOwnedPostgresTests.test_paid_business_documents_cancel_and_settle_existing_refunds
    )
    test_refund_rejects_unrelated_document_or_party = (
        LegacyCashReversalOwnedPostgresTests.test_refund_rejects_unrelated_document_or_party
    )

    @classmethod
    def setUpClass(cls):
        support.BorrowingGLReviewPostgresTests.setUpClass.__func__(cls)

    @classmethod
    def tearDownClass(cls):
        support.BorrowingGLReviewPostgresTests.tearDownClass.__func__(cls)

    def setUp(self):
        support.BorrowingGLReviewPostgresTests.setUp(self)
