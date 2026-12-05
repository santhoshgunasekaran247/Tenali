"""Mixed experimental postings, not a complete or statutory accounting test."""
from datetime import date
from decimal import Decimal
from concurrent.futures import ThreadPoolExecutor
import os
from threading import Event
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from uuid import uuid4

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

import test_borrowing_gl_postgres as borrowing_tests


@unittest.skipUnless(os.environ.get("BORROWING_GL_TEST_URL"), "Run via run_mixed_gl_isolated.py")
class MixedGLPostgresTests(unittest.TestCase):
    session = borrowing_tests.BorrowingGLPostingPostgresTests.session
    payload = borrowing_tests.BorrowingGLPostingPostgresTests.payload
    create = borrowing_tests.BorrowingGLPostingPostgresTests.create

    @classmethod
    def setUpClass(cls):
        borrowing_tests.BorrowingGLPostingPostgresTests.setUpClass.__func__(cls)
        try:
            from alembic import command
            from alembic.config import Config
            root = borrowing_tests.support.ROOT
            cfg = Config(str(root / "api" / "alembic.ini"))
            cfg.set_main_option("script_location", str(root / "api" / "alembic"))
            if os.environ.get("DATABASE_URL") != os.environ.get("BORROWING_GL_TEST_URL"):
                raise RuntimeError("DATABASE_URL changed before migration")
            command.upgrade(cfg, "082_purchase_gl_reviewer_actor")
            if getattr(cls, "legacy_retry_fixture", True):
                # Subclasses that later run revision 091 through Alembic set this False.
                from schema_support import apply_purchase_retry_migration
                apply_purchase_retry_migration(cls.engine)
        except BaseException:
            borrowing_tests.BorrowingGLPostingPostgresTests.tearDownClass.__func__(cls)
            raise

    @classmethod
    def tearDownClass(cls):
        borrowing_tests.BorrowingGLPostingPostgresTests.tearDownClass.__func__(cls)

    def setUp(self):
        borrowing_tests.BorrowingGLPostingPostgresTests.setUp(self)

    def test_stale_invoice_snapshot_cannot_bypass_sales_activation(self):
        ar, income = uuid4(), uuid4()
        with self.engine.begin() as conn:
            store = conn.execute(text("select id from stores where company_id=:company"),
                                 {"company": self.company}).scalar_one()
            conn.execute(text("""insert into gl_accounts(id,company_id,code,name,account_type)
                values(:ar,:company,'AR','Receivable','asset'),(:income,:company,'REV','Revenue','income')"""),
                {"ar": ar, "income": income, "company": self.company})
        with self.engine.connect().execution_options(isolation_level="REPEATABLE READ") as stale:
            with stale.begin():
                stale.execute(text("select id from companies where id=:company"), {"company": self.company})
                with self.engine.begin() as conn:
                    conn.execute(text("""insert into sales_gl_policies
                        (company_id,receivable_account_id,revenue_account_id,reviewed_by,service_only,zero_tax_only,active)
                        values(:company,:ar,:income,:owner,true,true,true)"""),
                        {"company": self.company, "ar": ar, "income": income, "owner": self.owner})
                with self.assertRaises(DBAPIError) as error:
                    stale.execute(text("""insert into invoices
                        (company_id,store_id,invoice_number,customer_party_id,invoice_date,subtotal,total)
                        values(:company,:store,:number,:party,'2026-01-02',10,10)"""),
                        {"company": self.company, "store": store, "number": str(uuid4()), "party": self.party})
                    stale.commit()
                self.assertEqual(error.exception.orig.sqlstate, "40001")

    def test_invoice_waiting_for_sales_activation_cannot_bypass_policy(self):
        ar, income = uuid4(), uuid4()
        with self.engine.begin() as conn:
            store = conn.execute(text("select id from stores where company_id=:company"),
                                 {"company": self.company}).scalar_one()
            conn.execute(text("""insert into gl_accounts(id,company_id,code,name,account_type)
                values(:ar,:company,'AR','Receivable','asset'),(:income,:company,'REV','Revenue','income')"""),
                {"ar": ar, "income": income, "company": self.company})
        started = Event()
        def insert_invoice():
            started.set()
            try:
                with self.engine.begin() as conn:
                    conn.execute(text("""insert into invoices
                        (company_id,store_id,invoice_number,customer_party_id,invoice_date,subtotal,total)
                        values(:company,:store,:number,:party,'2026-01-02',10,10)"""),
                        {"company": self.company, "store": store, "number": str(uuid4()), "party": self.party})
            except DBAPIError as error:
                return str(error)
            return "unexpected success"
        with ThreadPoolExecutor(max_workers=1) as pool:
            with self.engine.begin() as conn:
                conn.execute(text("""insert into sales_gl_policies
                    (company_id,receivable_account_id,revenue_account_id,reviewed_by,service_only,zero_tax_only,active)
                    values(:company,:ar,:income,:owner,true,true,true)"""),
                    {"company": self.company, "ar": ar, "income": income, "owner": self.owner})
                future = pool.submit(insert_invoice)
                self.assertTrue(started.wait(5))
                time.sleep(0.2)
                self.assertFalse(future.done())
            self.assertIn("Active sales ledger requires an invoice voucher", future.result(timeout=15))

    def test_mixed_postings_reversals_and_period_reconciliation(self):
        from app.schemas.accounts import AccountTransactionCreate, TransactionReverseCreate
        from app.schemas.billing import InvoiceCreate, InvoiceLineCreate
        from app.schemas.purchases import PurchaseCreate
        from app.services.billing_service import BillingService
        from app.services.purchases_service import PurchasesService
        from app.services.document_cancellation import Cancellation, cancel_document
        from app.services import general_ledger as gl, general_ledger_interface as manual_reports

        ar, income, payable, expense, other_asset, other_equity = [uuid4() for _ in range(6)]
        with self.engine.begin() as db:
            store = db.execute(text("select id from stores where company_id=:c"), {"c": self.company}).scalar_one()
            db.execute(text("update companies set gst_registered=false,address='Seller address' where id=:c"),
                       {"c": self.company})
            db.execute(text("""insert into gl_accounts(id,company_id,code,name,account_type) values
                (:ar,:c,'AR','Receivable','asset'),(:income,:c,'REV','Revenue','income'),
                (:ap,:c,'AP','Payable','liability'),(:exp,:c,'EXP','Service','expense'),
                (:oa,:o,'OA','Other asset','asset'),(:oe,:o,'OE','Other equity','equity')"""),
                {"ar": ar, "income": income, "ap": payable, "exp": expense, "oa": other_asset,
                 "oe": other_equity, "c": self.company, "o": self.other})
            db.execute(text("""insert into sales_gl_policies(company_id,receivable_account_id,revenue_account_id,
                reviewed_by,service_only,zero_tax_only,active) values(:c,:ar,:inc,:u,true,true,true)"""),
                {"c": self.company, "ar": ar, "inc": income, "u": self.owner})
            db.execute(text("""insert into purchase_gl_policies(company_id,payable_account_id,expense_account_id,
                reviewed_by,active) values(:c,:ap,:exp,:u,true)"""),
                {"c": self.company, "ap": payable, "exp": expense, "u": self.owner})
            db.execute(text("insert into hsn_masters(company_id,code,description,gst_rate) values(:c,'9983','Service',0)"),
                       {"c": self.company})
        flags = {"TENALI_SALES_GL_ENABLED": "true", "TENALI_PURCHASE_GL_ENABLED": "true",
                 "TENALI_PURCHASE_GST_REVIEW_ENABLED": ""}
        with patch.dict(os.environ, flags):
            self.create(self.payload("borrow", "100", transaction_date=date(2026, 1, 1)))
            with self.session() as db:
                cash = self.AccountsService(db).create_transaction(str(self.company), AccountTransactionCreate(
                    to_account_id=self.bank, counterpart_ledger_account_id=income,
                    amount=Decimal("10"), transaction_date=date(2026, 1, 2)), commit=False)
            with self.session() as db:
                sale = BillingService(db).create_invoice(str(self.company), InvoiceCreate(
                    customer_party_id=self.party, store_id=store, invoice_date=date(2026, 3, 31),
                    idempotency_key=str(uuid4()), sales_gl_service_attestation=True,
                    billing_address="Customer address", place_of_supply="29 - Karnataka",
                    lines=[InvoiceLineCreate(description="Consulting", quantity=1, rate=Decimal("40"))]),
                    commit=False)
            with self.session() as db:
                purchase = PurchasesService(db).create_purchase(str(self.company), PurchaseCreate(bill_number="SUP-MGP-148",
                    vendor_party_id=self.party, store_id=store, purchase_date=date(2026, 6, 30),
                    receipt_type="SERVICE", purchase_gl_service_attestation=True, idempotency_key=str(uuid4()),
                    lines=[{"description": "Consulting", "hsn": "9983", "quantity": "1", "rate": "25"}]),
                    commit=False)
            self.create(self.payload("repay", "30", transaction_date=date(2026, 9, 30)))
            with self.session() as db:
                cancel_document(db, str(self.company), "invoice", str(sale["id"]),
                                Cancellation(reason="Void", cancellation_date=date(2026, 12, 31)), commit=False)
            with self.session() as db:
                cancel_document(db, str(self.company), "purchase", str(purchase["id"]),
                                Cancellation(reason="Void", cancellation_date=date(2026, 12, 31)), commit=False)
            with self.session() as db:
                self.AccountsService(db).reverse_transaction(str(cash["id"]), str(self.company),
                    TransactionReverseCreate(transaction_date=date(2026, 12, 31)), commit=False)

        from app.schemas.general_ledger import VoucherCreate
        with self.session(self.other) as db:
            gl.post_voucher(db, self.other, VoucherCreate(voucher_date=date(2026, 1, 1),
                description="Other tenant", source_type="manual", source_id=str(uuid4()),
                lines=[{"account_id": other_asset, "debit": "999"},
                       {"account_id": other_equity, "credit": "999"}]))

        snapshots = [
            (date(2026, 1, 1), "100", "100", "100", "0"),
            (date(2026, 1, 2), "110", "110", "110", "10"),
            (date(2026, 1, 7), "110", "110", "110", "10"),
            (date(2026, 1, 31), "110", "110", "110", "10"),
            (date(2026, 3, 31), "150", "150", "150", "50"),
            (date(2026, 6, 30), "175", "175", "150", "25"),
            (date(2026, 9, 30), "205", "145", "120", "25"),
            (date(2026, 12, 31), "280", "70", "70", "0"),
        ]
        with self.session() as db:
            for day, gross, net, assets, earnings in snapshots:
                with self.subTest(day=day):
                    trial = gl.trial_balance(db, self.company, day)
                    sheet = gl.balance_sheet(db, self.company, day)
                    self.assertEqual(sum(r["debit"] for r in trial["items"]), Decimal(gross))
                    self.assertEqual(sum(r["credit"] for r in trial["items"]), Decimal(gross))
                    self.assertEqual((trial["debit_total"], trial["credit_total"]),
                                     (Decimal(net), Decimal(net)))
                    self.assertEqual((sheet["asset_total"], sheet["liabilities_and_equity"],
                                      sheet["unclosed_earnings"]),
                                     (Decimal(assets), Decimal(assets), Decimal(earnings)))
                    self.assertEqual(gl.profit_and_loss(db, self.company, date(2026, 1, 1), day)["net_income"],
                                     Decimal(earnings))
            self.assertEqual(db.execute(text("select count(*) from gl_vouchers where company_id=:c"),
                                        {"c": self.other}).scalar_one(), 0)
            scoped = manual_reports.trial_balance(db, str(self.company), date(2026, 12, 31))
            self.assertEqual(scoped["debit_total"], Decimal(0))
            self.assertEqual(scoped["scope"]["excluded_posted_voucher_count"], 8)
            recon = manual_reports.trial_balance(db, str(self.company), date(2026, 12, 31), all_posted=True)
            self.assertEqual((recon["debit_total"], recon["credit_total"]), (Decimal(70), Decimal(70)))
            self.assertFalse(recon["scope"]["manual_only"])
            self.assertEqual(recon["scope"]["included_posted_voucher_count"], 8)
            self.assertEqual(recon["scope"]["excluded_posted_voucher_count"], 0)
            self.assertIn("account_transaction", recon["scope"]["included_posted_source_types"])
            self.assertIn("not a complete financial statement", recon["scope"]["limitation"])
            sheet = manual_reports.balance_sheet(db, str(self.company), date(2026, 12, 31), all_posted=True)
            self.assertEqual((sheet["asset_total"], sheet["liabilities_and_equity"]), (Decimal(70), Decimal(70)))
            pnl = manual_reports.profit_and_loss(db, str(self.company), date(2026, 4, 1),
                                                 date(2027, 3, 31), all_posted=True)
            self.assertEqual(pnl["net_income"], Decimal(-50))
            entry = manual_reports.account_ledger(db, str(self.company), self.cash_ledger,
                date(2026, 1, 2), date(2026, 12, 31), limit=1, all_posted=True)
            self.assertEqual(entry["opening_balance"], Decimal(100))
            self.assertEqual(entry["displayed_closing_balance"], Decimal(110))
            self.assertEqual(entry["items"][0]["source_type"], "account_transaction")
            self.assertTrue(entry["has_more"])
            while entry["has_more"]:
                entry = manual_reports.account_ledger(db, str(self.company), self.cash_ledger,
                    date(2026, 1, 2), date(2026, 12, 31), limit=1,
                    cursor=entry["next_cursor"], all_posted=True)
            self.assertEqual(entry["displayed_closing_balance"], Decimal(70))
            book = manual_reports.day_book(db, str(self.company), date(2026, 1, 1),
                                          date(2026, 12, 31), limit=20, all_posted=True)
            self.assertEqual(len(book["items"]), 8)
            self.assertTrue(all(len(voucher["lines"]) == 2 for voucher in book["items"]))
            self.assertIn("sales_invoice", {voucher["source_type"] for voucher in book["items"]})
            for start, end, result in [
                (date(2026, 1, 2), date(2026, 1, 2), "10"),
                (date(2026, 1, 1), date(2026, 1, 7), "10"),
                (date(2026, 3, 1), date(2026, 3, 31), "40"),
                (date(2026, 1, 1), date(2026, 3, 31), "50"),
                (date(2026, 4, 1), date(2026, 6, 30), "-25"),
                (date(2026, 7, 1), date(2026, 9, 30), "0"),
                (date(2026, 10, 1), date(2026, 12, 31), "-25"),
                (date(2026, 1, 1), date(2026, 6, 30), "25"),
                (date(2026, 7, 1), date(2026, 12, 31), "-25"),
                (date(2026, 1, 1), date(2026, 12, 31), "0"),
                (date(2026, 4, 1), date(2026, 9, 30), "-25"),
                (date(2026, 10, 1), date(2027, 3, 31), "-25"),
                (date(2026, 4, 1), date(2027, 3, 31), "-50"),
            ]:
                with self.subTest(start=start, end=end):
                    self.assertEqual(gl.profit_and_loss(db, self.company, start, end)["net_income"],
                                     Decimal(result))
            for day, debit_account, credit_account, amount in [
                (date(2026, 1, 1), self.cash_ledger, self.liability, "100"),
                (date(2026, 1, 2), self.cash_ledger, income, "10"),
                (date(2026, 3, 31), ar, income, "40"),
                (date(2026, 6, 30), expense, payable, "25"),
                (date(2026, 9, 30), self.liability, self.cash_ledger, "30"),
            ]:
                rows = db.execute(text("""select l.account_id,l.debit,l.credit from gl_vouchers v
                    join gl_lines l on l.company_id=v.company_id and l.voucher_id=v.id
                    where v.company_id=:c and v.voucher_date=:day order by l.line_no"""),
                    {"c": self.company, "day": day}).all()
                self.assertEqual(rows, [(debit_account, Decimal(amount), Decimal(0)),
                                        (credit_account, Decimal(0), Decimal(amount))])
            pairs = db.execute(text("""select v.id,v.reversal_of from gl_vouchers v
                where v.company_id=:c and v.reversal_of is not null"""), {"c": self.company}).all()
            self.assertEqual(len(pairs), 3)
            for reversal, original in pairs:
                lines = db.execute(text("select account_id,debit,credit from gl_lines where voucher_id=:id order by line_no"),
                                   {"id": original}).all()
                reversed_lines = db.execute(text("select account_id,credit,debit from gl_lines where voucher_id=:id order by line_no"),
                                            {"id": reversal}).all()
                self.assertEqual(lines, reversed_lines)
        with self.session(self.other) as db:
            other_trial = gl.trial_balance(db, self.other, date(2026, 12, 31))
            self.assertEqual((other_trial["debit_total"], other_trial["credit_total"]),
                             (Decimal("999"), Decimal("999")))
            self.assertEqual(db.execute(text("select count(*) from gl_vouchers where company_id=:c"),
                                        {"c": self.company}).scalar_one(), 0)
        from app.api.routes.general_ledger import get_trial_balance
        from sqlalchemy.orm import Session
        identity = {"company_id": str(self.company), "user_id": str(self.owner), "role": "owner"}
        request = SimpleNamespace(state=SimpleNamespace(tenant=identity))
        with patch.dict(os.environ, {"TENALI_GL_RECONCILIATION_ENABLED": "true"}), Session(self.engine) as db:
            db.info["tenant_context"] = identity
            response = get_trial_balance(date(2026, 12, 31), request, db, "all_posted")
            self.assertEqual((response["debit_total"], response["credit_total"]), ("70.00", "70.00"))
            self.assertEqual(response["scope"]["included_posted_voucher_count"], 8)
