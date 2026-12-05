"""Isolated experimental posted-voucher reconciliation, not statutory accounts.

Run only with run_borrowing_gl_isolated.main and this filename. The shared
fixture verifies the runner-owned PostgreSQL cluster before importing the app
or migrating, and prevents dotenv from loading. No goods, GST, inventory,
historical opening balances, or completeness of operational posting is claimed.
Trial balances and balance sheets are cumulative as-of snapshots; P&L is
inclusive of the stated start and end dates.
"""
from datetime import date
from decimal import Decimal
import os
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from uuid import uuid4

from sqlalchemy import text
from sqlalchemy.orm import Session

import test_mixed_gl_postgres as support


@unittest.skipUnless(os.environ.get("BORROWING_GL_TEST_URL"), "Use the owned isolated PostgreSQL runner")
class AccountantPeriodReportsOwnedPostgresTests(unittest.TestCase):
    session = support.MixedGLPostgresTests.session
    payload = support.MixedGLPostgresTests.payload
    create = support.MixedGLPostgresTests.create

    @classmethod
    def setUpClass(cls):
        support.MixedGLPostgresTests.setUpClass.__func__(cls)
        try:
            from alembic import command
            from alembic.config import Config
            root = support.borrowing_tests.support.ROOT
            if os.environ.get("DATABASE_URL") != os.environ.get("BORROWING_GL_TEST_URL"):
                raise RuntimeError("DATABASE_URL changed before migration")
            cfg = Config(str(root / "api" / "alembic.ini"))
            cfg.set_main_option("script_location", str(root / "api" / "alembic"))
            command.upgrade(cfg, "085_inventory_runtime_fence")
            with cls.engine.connect() as conn:
                if conn.execute(text("select version_num from alembic_version")).scalar_one() != \
                        "085_inventory_runtime_fence":
                    raise RuntimeError("Unexpected migration revision")
        except BaseException:
            support.MixedGLPostgresTests.tearDownClass.__func__(cls)
            raise

    @classmethod
    def tearDownClass(cls):
        support.MixedGLPostgresTests.tearDownClass.__func__(cls)

    def setUp(self):
        support.borrowing_tests.support.BorrowingGLReviewPostgresTests.setUp(self)
        self.bank, self.cash_ledger, self.cash_account, self.cash_asset = [uuid4() for _ in range(4)]
        flags = patch.dict(os.environ, {
            "TENALI_GENERAL_LEDGER_ENABLED": "true", "TENALI_CASH_GL_ENABLED": "true",
            "TENALI_BORROWING_GL_ENABLED": "true", "TENALI_BORROWING_GL_REVIEW_ENABLED": "true",
            "TENALI_CASH_GL_TEST_COMPANY_IDS": str(self.company),
            "TENALI_BORROWING_GL_TEST_COMPANY_IDS": str(self.company),
        })
        flags.start()
        self.addCleanup(flags.stop)
        with self.engine.begin() as conn:
            conn.execute(text("""insert into accounts(id,company_id,nickname,account_type) values
                (:bank,:c,'Bank','bank'),(:cash,:c,'Cash','cash')"""),
                {"bank": self.bank, "cash": self.cash_account, "c": self.company})
            conn.execute(text("""insert into gl_accounts(id,company_id,code,name,account_type) values
                (:bank,:c,'BANK','Bank','asset'),(:cash,:c,'CASH','Cash','asset')"""),
                {"bank": self.cash_ledger, "cash": self.cash_asset, "c": self.company})
            conn.execute(text("insert into borrowing_gl_test_allowlist(company_id,reason) values(:c,'Owned test')"),
                         {"c": self.company})
        with self.session() as db:
            self.cash_gl.set_mapping(db, self.company, self.bank, self.cash_ledger)
            self.cash_gl.set_mapping(db, self.company, self.cash_account, self.cash_asset)
            self.cash_gl.activate(db, self.company, "NEW TEST TENANT")
            for side, ledger in (("asset", self.asset), ("liability", self.liability)):
                reviewed = self.review.record_review(db, self.party, ledger, side, "Explicit test mapping")
                self.borrowing_gl.add_mapping(db, self.company, reviewed["id"])
            self.borrowing_gl.activate(db, self.company, "NEW TEST TENANT")

    def test_posted_workflows_periods_and_scope_for_two_tenants(self):
        from app.schemas.accounts import AccountTransactionCreate, TransactionReverseCreate
        from app.schemas.billing import InvoiceCreate, InvoiceLineCreate
        from app.schemas.collections import ReceivablePaymentCreate
        from app.schemas.general_ledger import VoucherCreate
        from app.schemas.purchases import PurchaseCreate, PurchasePaymentCreate
        from app.services.billing_service import BillingService
        from app.services.collections_service import CollectionsService
        from app.services.purchases_service import PurchasesService
        from app.services import general_ledger as gl, general_ledger_interface as reports
        from app.api.routes.expense_gl_review import CategoryReviewInput, DraftReviewInput
        from app.services import expense_gl_review

        ar, income, payable, expense, rent, capital_asset, equity, other_asset, other_equity = [
            uuid4() for _ in range(9)
        ]
        flags = {
            "TENALI_SALES_GL_ENABLED": "true", "TENALI_SALES_COLLECTION_GL_ENABLED": "true",
            "TENALI_SALES_COLLECTION_GL_TEST_COMPANY_IDS": str(self.company),
            "TENALI_PURCHASE_GL_ENABLED": "true", "TENALI_PURCHASE_GST_REVIEW_ENABLED": "",
            "TENALI_PURCHASE_PAYMENT_GL_ENABLED": "true",
            "TENALI_PURCHASE_PAYMENT_GL_TEST_COMPANY_IDS": str(self.company),
            "TENALI_EXPENSE_GL_REVIEW_ENABLED": "true", "TENALI_EXPENSE_GL_ENABLED": "true",
            "TENALI_EXPENSE_GL_TEST_COMPANY_IDS": str(self.company),
        }
        with self.engine.begin() as conn:
            store = conn.execute(text("select id from stores where company_id=:c"),
                                 {"c": self.company}).scalar_one()
            conn.execute(text("update companies set gst_registered=false,address='Seller address' where id=:c"),
                         {"c": self.company})
            conn.execute(text("update accounts set is_company_account=true where id=:id"), {"id": self.bank})
            conn.execute(text("""insert into gl_accounts(id,company_id,code,name,account_type) values
                (:ar,:c,'AR','Receivable','asset'),(:inc,:c,'REV','Revenue','income'),
                (:ap,:c,'AP','Payable','liability'),(:exp,:c,'EXP','Service expense','expense'),
                (:rent,:c,'RENT','Rent','expense'),(:capital,:c,'CAP','Capital asset','asset'),
                (:eq,:c,'EQ','Equity','equity'),
                (:oa,:o,'OA','Other asset','asset'),(:oe,:o,'OE','Other equity','equity')"""),
                {"ar": ar, "inc": income, "ap": payable, "exp": expense, "rent": rent,
                 "capital": capital_asset, "eq": equity, "oa": other_asset, "oe": other_equity,
                 "c": self.company, "o": self.other})
            conn.execute(text("""insert into sales_gl_policies(company_id,receivable_account_id,revenue_account_id,
                reviewed_by,service_only,zero_tax_only,active) values(:c,:ar,:inc,:u,true,true,true)"""),
                {"c": self.company, "ar": ar, "inc": income, "u": self.owner})
            conn.execute(text("""insert into purchase_gl_policies(company_id,payable_account_id,expense_account_id,
                reviewed_by,active) values(:c,:ap,:exp,:u,true)"""),
                {"c": self.company, "ap": payable, "exp": expense, "u": self.owner})
            conn.execute(text("insert into hsn_masters(company_id,code,description,gst_rate) values(:c,'9983','Service',0)"),
                         {"c": self.company})
            for table in ("sales_collection_gl_test_allowlist", "purchase_payment_gl_test_allowlist",
                          "expense_gl_test_allowlist"):
                conn.execute(text(f"insert into {table}(company_id,reason) values(:c,'Owned test')"),
                             {"c": self.company})

        def manual(company, day, debit, credit, amount):
            with self.session(company) as db:
                gl.post_voucher(db, company, VoucherCreate(
                    voucher_date=day, description="Synthetic manual capital", source_type="manual",
                    source_id=str(uuid4()), lines=[{"account_id": debit, "debit": amount},
                                                    {"account_id": credit, "credit": amount}]))

        with patch.dict(os.environ, flags):
            manual(self.company, date(2026, 3, 31), capital_asset, equity, "20")
            manual(self.other, date(2026, 4, 1), other_asset, other_equity, "999")
            self.create(self.payload("borrow", "100", transaction_date=date(2026, 4, 1)))
            with self.session() as db:
                cash = self.AccountsService(db).create_transaction(str(self.company), AccountTransactionCreate(
                    to_account_id=self.bank, counterpart_ledger_account_id=income,
                    amount=Decimal("10"), transaction_date=date(2026, 4, 1)), commit=False)
            with self.session() as db:
                invoice = BillingService(db).create_invoice(str(self.company), InvoiceCreate(
                    customer_party_id=self.party, store_id=store, invoice_date=date(2026, 4, 2),
                    idempotency_key=str(uuid4()), sales_gl_service_attestation=True,
                    billing_address="Customer address", place_of_supply="29 - Karnataka",
                    lines=[InvoiceLineCreate(description="Consulting", quantity=1, rate=Decimal("40"))]),
                    commit=False)
            with self.session() as db:
                receivable = db.execute(text("select id from receivables where invoice_id=:id"),
                                        {"id": invoice["id"]}).scalar_one()
                CollectionsService(db).collect_receivable(str(receivable), str(self.company),
                    ReceivablePaymentCreate(amount=Decimal("15"), account_id=self.bank, payment_mode="bank",
                                            payment_date=date(2026, 4, 3), idempotency_key=str(uuid4())),
                    commit=False)
            with self.session() as db:
                purchase = PurchasesService(db).create_purchase(str(self.company), PurchaseCreate(bill_number="SUP-APROP-166",
                    vendor_party_id=self.party, store_id=store, purchase_date=date(2026, 4, 6),
                    receipt_type="SERVICE", purchase_gl_service_attestation=True, idempotency_key=str(uuid4()),
                    lines=[{"description": "Consulting", "hsn": "9983", "quantity": "1", "rate": "25"}]),
                    commit=False)
            with self.session() as db:
                PurchasesService(db).add_purchase_payment(str(purchase["id"]), str(self.company),
                    PurchasePaymentCreate(amount=Decimal("10"), account_id=self.bank, payment_mode="bank",
                                          payment_date=date(2026, 4, 7), idempotency_key=str(uuid4())),
                    commit=False)
            with self.session() as db:
                self.AccountsService(db).create_transaction(str(self.company), AccountTransactionCreate(
                    from_account_id=self.bank, to_account_id=self.cash_account, amount=Decimal("6"),
                    transaction_date=date(2026, 4, 8)), commit=False)
            with self.session() as db:
                review = expense_gl_review.review_category(db, CategoryReviewInput(
                    category="Rent", ledger_account_id=rent, notes="Synthetic reviewed category"))
                expense_gl_review.approve_category(db, review["id"])
                draft = expense_gl_review.review_draft(db, DraftReviewInput(
                    category="Rent", account_id=self.bank, amount=Decimal("5"),
                    expense_date=date(2026, 4, 30), description="Rent",
                    zero_tax_confirmation="ZERO TAX", idempotency_key=str(uuid4())))
                expense_gl_review.post_draft(db, draft["id"])
            self.create(self.payload("lend", "20", transaction_date=date(2026, 6, 30)))
            self.create(self.payload("collect", "7", transaction_date=date(2026, 9, 30)))
            self.create(self.payload("repay", "30", transaction_date=date(2026, 10, 1)))
            with self.session() as db:
                self.AccountsService(db).reverse_transaction(str(cash["id"]), str(self.company),
                    TransactionReverseCreate(transaction_date=date(2027, 3, 31)), commit=False)
            manual(self.company, date(2027, 4, 1), capital_asset, equity, "9")

        # Account-level independently specified journal evidence, including the reversal.
        entries = [
            (date(2026, 3, 31), capital_asset, equity, "20"),
            (date(2026, 4, 2), ar, income, "40"),
            (date(2026, 4, 3), self.cash_ledger, ar, "15"),
            (date(2026, 4, 6), expense, payable, "25"),
            (date(2026, 4, 7), payable, self.cash_ledger, "10"),
            (date(2026, 4, 8), self.cash_asset, self.cash_ledger, "6"),
            (date(2026, 4, 30), rent, self.cash_ledger, "5"),
            (date(2026, 6, 30), self.asset, self.cash_ledger, "20"),
            (date(2026, 9, 30), self.cash_ledger, self.asset, "7"),
            (date(2026, 10, 1), self.liability, self.cash_ledger, "30"),
            (date(2027, 3, 31), income, self.cash_ledger, "10"),
            (date(2027, 4, 1), capital_asset, equity, "9"),
        ]
        with self.session() as db:
            for day, debit, credit, amount in entries:
                with self.subTest(journal_date=day):
                    rows = db.execute(text("""select l.account_id,l.debit,l.credit from gl_vouchers v
                        join gl_lines l on l.company_id=v.company_id and l.voucher_id=v.id
                        where v.company_id=:c and v.voucher_date=:day order by l.line_no"""),
                        {"c": self.company, "day": day}).all()
                    self.assertCountEqual(rows, [(debit, Decimal(amount), 0), (credit, 0, Decimal(amount))])
            rows = db.execute(text("""select l.account_id,l.debit,l.credit from gl_vouchers v
                join gl_lines l on l.company_id=v.company_id and l.voucher_id=v.id
                where v.company_id=:c and v.voucher_date='2026-04-01'"""), {"c": self.company}).all()
            self.assertCountEqual(rows, [(self.cash_ledger, Decimal(100), 0),
                                         (self.liability, 0, Decimal(100)),
                                         (self.cash_ledger, Decimal(10), 0), (income, 0, Decimal(10))])

            # Financial-year periods, with a Monday-starting week. All values
            # are expected independently, not computed from the report results.
            periods = [
                ("daily", date(2026, 4, 1), date(2026, 4, 1), "10", "130", "130", "10", 2, 2),
                ("weekly", date(2026, 3, 30), date(2026, 4, 5), "50", "170", "170", "50", 4, 5),
                ("monthly", date(2026, 4, 1), date(2026, 4, 30), "20", "185", "155", "20", 8, 8),
                ("quarterly", date(2026, 4, 1), date(2026, 6, 30), "20", "185", "155", "20", 9, 9),
                ("half-yearly", date(2026, 4, 1), date(2026, 9, 30), "20", "185", "155", "20", 10, 10),
                ("annual", date(2026, 4, 1), date(2027, 3, 31), "10", "145", "115", "10", 12, 12),
            ]
            for label, start, end, net, trial_total, assets, earnings, count, pnl_count in periods:
                with self.subTest(period=label):
                    trial = reports.trial_balance(db, str(self.company), end, all_posted=True)
                    sheet = reports.balance_sheet(db, str(self.company), end, all_posted=True)
                    pnl = reports.profit_and_loss(db, str(self.company), start, end, all_posted=True)
                    self.assertEqual((trial["debit_total"], trial["credit_total"]),
                                     (Decimal(trial_total), Decimal(trial_total)))
                    self.assertEqual((sheet["asset_total"], sheet["liabilities_and_equity"],
                                      sheet["unclosed_earnings"]),
                                     (Decimal(assets), Decimal(assets), Decimal(earnings)))
                    self.assertEqual(pnl["net_income"], Decimal(net))
                    for report, expected_count in ((trial, count + 1), (sheet, count + 1), (pnl, pnl_count)):
                        scope = report["scope"]
                        self.assertFalse(scope["manual_only"])
                        self.assertEqual(scope["included_source_type"], "all_posted")
                        self.assertEqual(scope["included_posted_voucher_count"], expected_count)
                        self.assertEqual(scope["excluded_posted_voucher_count"], 0)
                        self.assertIn("not a complete financial statement", scope["limitation"])
                    manual_trial = reports.trial_balance(db, str(self.company), end)
                    manual_sheet = reports.balance_sheet(db, str(self.company), end)
                    manual_pnl = reports.profit_and_loss(db, str(self.company), start, end)
                    self.assertEqual((manual_trial["debit_total"], manual_trial["credit_total"]),
                                     (Decimal(20), Decimal(20)))
                    self.assertEqual((manual_sheet["asset_total"], manual_sheet["liabilities_and_equity"],
                                      manual_pnl["net_income"]), (Decimal(20), Decimal(20), Decimal(0)))
                    for report in (manual_trial, manual_sheet, manual_pnl):
                        scope = report["scope"]
                        self.assertTrue(scope["manual_only"])
                        self.assertEqual(scope["included_source_type"], "manual")
                        self.assertIn("Operational sources", scope["limitation"])
                        self.assertEqual(scope["excluded_posted_voucher_count"], count)
                        self.assertIn("account_transaction", scope["excluded_posted_source_types"])

            annual = reports.profit_and_loss(db, str(self.company), date(2026, 4, 1),
                                             date(2027, 3, 31), all_posted=True)
            self.assertEqual((annual["income_total"], annual["expense_total"]), (Decimal(40), Decimal(30)))
            self.assertEqual(set(annual["scope"]["included_posted_source_types"]),
                             {"account_transaction", "sales_invoice", "purchase_service"})
            yearly_trial = reports.trial_balance(db, str(self.company), date(2027, 3, 31), all_posted=True)
            self.assertEqual(set(yearly_trial["scope"]["included_posted_source_types"]),
                             {"manual", "account_transaction", "sales_invoice", "purchase_service"})
            self.assertEqual(db.execute(text("select count(*) from gl_vouchers where company_id=:c"),
                                        {"c": self.other}).scalar_one(), 0)
        with self.session(self.other) as db:
            other = reports.trial_balance(db, str(self.other), date(2027, 3, 31), all_posted=True)
            other_sheet = reports.balance_sheet(db, str(self.other), date(2027, 3, 31), all_posted=True)
            other_pnl = reports.profit_and_loss(db, str(self.other), date(2026, 4, 1),
                                                date(2027, 3, 31), all_posted=True)
            self.assertEqual((other["debit_total"], other["credit_total"]), (Decimal(999), Decimal(999)))
            self.assertEqual((other_sheet["asset_total"], other_sheet["liabilities_and_equity"],
                              other_pnl["net_income"]), (Decimal(999), Decimal(999), Decimal(0)))
            for report in (other, other_sheet, other_pnl):
                self.assertEqual(report["scope"]["included_posted_voucher_count"], 1)
                self.assertEqual(report["scope"]["included_posted_source_types"], ["manual"])
                self.assertIn("not a complete financial statement", report["scope"]["limitation"])
            self.assertEqual(db.execute(text("select count(*) from gl_vouchers where company_id=:c"),
                                        {"c": self.company}).scalar_one(), 0)

        # Exercise the actual report route's encoding and all-posted access gate.
        from fastapi import HTTPException
        from app.api.routes.general_ledger import get_trial_balance, get_profit_and_loss, get_balance_sheet
        identity = {"company_id": str(self.company), "user_id": str(self.owner), "role": "owner"}
        request = SimpleNamespace(state=SimpleNamespace(tenant=identity))
        with patch.dict(os.environ, {"TENALI_GL_RECONCILIATION_ENABLED": ""}), Session(self.engine) as db:
            with self.assertRaises(HTTPException) as error:
                get_trial_balance(date(2027, 3, 31), request, db, "all_posted")
            self.assertEqual(error.exception.status_code, 404)
        with patch.dict(os.environ, {"TENALI_GL_RECONCILIATION_ENABLED": "true"}):
            with Session(self.engine) as db:
                db.info["tenant_context"] = identity
                result = get_trial_balance(date(2027, 3, 31), request, db, "all_posted")
                self.assertEqual((result["debit_total"], result["credit_total"]), ("145.00", "145.00"))
                self.assertEqual(result["scope"]["included_posted_voucher_count"], 13)
            with Session(self.engine) as db:
                db.info["tenant_context"] = identity
                result = get_profit_and_loss(date(2026, 4, 1), date(2027, 3, 31), request, db, "all_posted")
                self.assertEqual(result["net_income"], "10.00")
                self.assertEqual(result["scope"]["included_posted_voucher_count"], 12)
            with Session(self.engine) as db:
                db.info["tenant_context"] = identity
                result = get_balance_sheet(date(2027, 3, 31), request, db, "all_posted")
                self.assertEqual((result["asset_total"], result["liabilities_and_equity"]), ("115.00", "115.00"))
                self.assertEqual(result["scope"]["included_posted_voucher_count"], 13)
            self.assertIn("not a complete financial statement", result["scope"]["limitation"])
