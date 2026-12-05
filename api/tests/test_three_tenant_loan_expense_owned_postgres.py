"""Three-tenant synthetic GL reconciliation, not complete or statutory accounts."""
from datetime import date
from decimal import Decimal
import os
import unittest
from unittest.mock import patch
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import text

import test_borrowing_gl_postgres as borrowing_support
import test_mixed_gl_postgres as mixed_support


@unittest.skipUnless(os.environ.get("BORROWING_GL_TEST_URL"), "Use the owned isolated PostgreSQL runner")
class ThreeTenantLoanExpenseOwnedPostgresTests(unittest.TestCase):
    session = borrowing_support.BorrowingGLPostingPostgresTests.session

    @classmethod
    def setUpClass(cls):
        mixed_support.MixedGLPostgresTests.setUpClass.__func__(cls)
        try:
            from alembic import command
            from alembic.config import Config

            root = borrowing_support.support.ROOT
            if os.environ.get("DATABASE_URL") != os.environ.get("BORROWING_GL_TEST_URL"):
                raise RuntimeError("DATABASE_URL changed before migration")
            cfg = Config(str(root / "api" / "alembic.ini"))
            cfg.set_main_option("script_location", str(root / "api" / "alembic"))
            command.upgrade(cfg, "085_inventory_runtime_fence")
            with cls.engine.connect() as conn:
                revision = conn.execute(text("select version_num from alembic_version")).scalar_one()
                if revision != "085_inventory_runtime_fence":
                    raise RuntimeError("Unexpected migration revision")

            from app.api.routes.expense_gl_review import CategoryReviewInput, DraftReviewInput
            from app.services import expense_gl_review, general_ledger_interface
            from app.services.billing_service import BillingService
            from app.services.collections_service import CollectionsService
            from app.services.settlements_service import SettlementsService
            from app.schemas.settlements import BorrowingEntryCreate

            cls.CategoryReviewInput = CategoryReviewInput
            cls.DraftReviewInput = DraftReviewInput
            cls.expense_review = expense_gl_review
            cls.reports = general_ledger_interface
            cls.BillingService = BillingService
            cls.CollectionsService = CollectionsService
            cls.SettlementsService = SettlementsService
            cls.BorrowingEntryCreate = BorrowingEntryCreate
        except BaseException:
            mixed_support.MixedGLPostgresTests.tearDownClass.__func__(cls)
            raise

    @classmethod
    def tearDownClass(cls):
        mixed_support.MixedGLPostgresTests.tearDownClass.__func__(cls)

    def setUp(self):
        borrowing_support.BorrowingGLPostingPostgresTests.setUp(self)
        self.second_owner, self.third_company, self.third_owner, self.third_party = (
            uuid4(), uuid4(), uuid4(), uuid4()
        )
        self.tenants = [
            {"company": self.company, "owner": self.owner, "party": self.party,
             "bank": self.bank, "cash": self.cash_ledger,
             "asset": self.asset, "liability": self.liability},
            {"company": self.other, "owner": self.second_owner, "party": self.other_party,
             "bank": uuid4(), "cash": uuid4(), "asset": uuid4(), "liability": uuid4()},
            {"company": self.third_company, "owner": self.third_owner, "party": self.third_party,
             "bank": uuid4(), "cash": uuid4(), "asset": uuid4(), "liability": uuid4()},
        ]
        tenant_ids = ",".join(str(item["company"]) for item in self.tenants)
        flags = patch.dict(os.environ, {
            "TENALI_GENERAL_LEDGER_ENABLED": "true",
            "TENALI_CASH_GL_ENABLED": "true",
            "TENALI_CASH_GL_TEST_COMPANY_IDS": tenant_ids,
            "TENALI_BORROWING_GL_ENABLED": "true",
            "TENALI_BORROWING_GL_REVIEW_ENABLED": "true",
            "TENALI_BORROWING_GL_TEST_COMPANY_IDS": tenant_ids,
            "TENALI_SALES_GL_ENABLED": "true",
            "TENALI_SALES_COLLECTION_GL_ENABLED": "true",
            "TENALI_SALES_COLLECTION_GL_TEST_COMPANY_IDS": tenant_ids,
            "TENALI_EXPENSE_GL_REVIEW_ENABLED": "true",
            "TENALI_EXPENSE_GL_ENABLED": "true",
            "TENALI_EXPENSE_GL_TEST_COMPANY_IDS": tenant_ids,
        })
        flags.start()
        self.addCleanup(flags.stop)

        with self.engine.begin() as conn:
            conn.execute(text("""insert into tenant_users(id,company_id,email,display_name,password_hash)
                values(:id,:company,:email,'Synthetic tenant owner','test')"""),
                {"id": self.second_owner, "company": self.other,
                 "email": f"{self.second_owner}@example.invalid"})
            conn.execute(text("""insert into tenant_memberships(company_id,user_id,role,is_active)
                values(:company,:user,'owner',true)"""),
                {"company": self.other, "user": self.second_owner})
            conn.execute(text("update parties set party_type='customer_vendor' where id=:party"),
                         {"party": self.other_party})
            conn.execute(text("insert into companies(id,company_name) values(:company,'Synthetic tenant three')"),
                         {"company": self.third_company})
            conn.execute(text("""insert into tenant_users(id,company_id,email,display_name,password_hash)
                values(:id,:company,:email,'Synthetic tenant owner','test')"""),
                {"id": self.third_owner, "company": self.third_company,
                 "email": f"{self.third_owner}@example.invalid"})
            conn.execute(text("""insert into tenant_memberships(company_id,user_id,role,is_active)
                values(:company,:user,'owner',true)"""),
                {"company": self.third_company, "user": self.third_owner})
            conn.execute(text("""insert into parties(id,company_id,party_type,legal_name)
                values(:party,:company,'customer_vendor','Synthetic tenant party')"""),
                {"party": self.third_party, "company": self.third_company})

            for index, item in enumerate(self.tenants, start=1):
                item.update(ar=uuid4(), income=uuid4(), expense=uuid4())
                conn.execute(text("""update companies set gst_registered=false,
                    address='Synthetic seller address' where id=:company"""),
                    {"company": item["company"]})
                conn.execute(text("update accounts set is_company_account=true where id=:bank"),
                             {"bank": item["bank"]})
                if index > 1:
                    conn.execute(text("""insert into stores(company_id,code,name,kind,holds_stock,is_default)
                        values(:company,'MAIN','Main','offline',true,true)"""),
                        {"company": item["company"]})
                    conn.execute(text("""insert into accounts(id,company_id,nickname,account_type,is_company_account)
                        values(:bank,:company,'Synthetic bank','bank',true)"""),
                        {"bank": item["bank"], "company": item["company"]})
                    conn.execute(text("""insert into borrowing_gl_test_allowlist(company_id,reason)
                        values(:company,'Three-tenant synthetic test')"""),
                        {"company": item["company"]})
                    conn.execute(text("""insert into gl_accounts(id,company_id,code,name,account_type) values
                        (:cash,:company,'BANK','Synthetic bank','asset'),
                        (:asset,:company,'LOAN_ASSET','Loan receivable','asset'),
                        (:liability,:company,'LOAN_LIABILITY','Loan payable','liability')"""),
                        {"cash": item["cash"], "asset": item["asset"], "liability": item["liability"],
                         "company": item["company"]})
                conn.execute(text("""insert into gl_accounts(id,company_id,code,name,account_type) values
                    (:ar,:company,'AR','Receivable','asset'),
                    (:income,:company,'REV','Service revenue','income'),
                    (:expense,:company,'EXP','Reviewed expense','expense')"""),
                    {"ar": item["ar"], "income": item["income"], "expense": item["expense"],
                     "company": item["company"]})
                conn.execute(text("""insert into sales_gl_policies
                    (company_id,receivable_account_id,revenue_account_id,reviewed_by,
                     service_only,zero_tax_only,active)
                    values(:company,:ar,:income,:owner,true,true,true)"""),
                    {"company": item["company"], "ar": item["ar"], "income": item["income"],
                     "owner": item["owner"]})
                for table in ("sales_collection_gl_test_allowlist", "expense_gl_test_allowlist"):
                    conn.execute(text(f"insert into {table}(company_id,reason) "
                                      "values(:company,'Three-tenant synthetic test')"),
                                 {"company": item["company"]})

        for item in self.tenants:
            with self.session(item["company"], item["owner"]) as db:
                if item["company"] != self.company:
                    self.cash_gl.set_mapping(db, item["company"], item["bank"], item["cash"])
                    self.cash_gl.activate(db, item["company"], "NEW TEST TENANT")
                    for side in ("asset", "liability"):
                        reviewed = self.review.record_review(
                            db, item["party"], item[side], side, "Reviewed synthetic party ledger")
                        self.borrowing_gl.add_mapping(db, item["company"], reviewed["id"])
                    self.borrowing_gl.activate(db, item["company"], "NEW TEST TENANT")
                else:
                    conn = db.execute(text("select count(*) from borrowing_gl_mappings "
                                           "where company_id=:company"),
                                      {"company": item["company"]})
                    self.assertGreaterEqual(conn.scalar_one(), 2)

    def test_three_tenants_post_independent_flows_with_balanced_gl(self):
        from app.schemas.billing import InvoiceCreate, InvoiceLineCreate
        from app.schemas.collections import ReceivablePaymentCreate

        expected = {}
        for index, item in enumerate(self.tenants, start=1):
            invoice_day = date(2026, 1, 1)
            operations = [
                ("borrow", Decimal("100"), date(2026, 1, 1)),
                ("repay", Decimal("30"), date(2026, 1, 2)),
                ("lend", Decimal("40"), date(2026, 1, 3)),
                ("collect", Decimal("10"), date(2026, 1, 4)),
            ]
            borrowing_ids = []
            for direction, amount, day in operations:
                payload = self.BorrowingEntryCreate(
                    party_id=item["party"], direction=direction, amount=amount,
                    transaction_date=day, account_id=item["bank"], idempotency_key=str(uuid4()))
                with self.session(item["company"], item["owner"]) as db:
                    result = self.SettlementsService(db).create_borrowing(
                        str(item["company"]), payload, commit=False)
                    borrowing_ids.append(result["id"])

            with self.engine.connect() as conn:
                store = conn.execute(text("select id from stores where company_id=:company"),
                                     {"company": item["company"]}).scalar_one()
            with self.session(item["company"], item["owner"]) as db:
                invoice = self.BillingService(db).create_invoice(str(item["company"]), InvoiceCreate(
                    customer_party_id=item["party"], store_id=store, invoice_date=invoice_day,
                    idempotency_key=str(uuid4()), sales_gl_service_attestation=True,
                    billing_address="Synthetic customer address", place_of_supply="29 - Karnataka",
                    lines=[InvoiceLineCreate(description=f"Synthetic zero-tax service {index}",
                                             quantity=Decimal("1"), rate=Decimal("50"))]),
                    commit=False)
                receivable = db.execute(text("select id from receivables where invoice_id=:invoice"),
                                        {"invoice": invoice["id"]}).scalar_one()
            with self.session(item["company"], item["owner"]) as db:
                collection = self.CollectionsService(db).collect_receivable(
                    str(receivable), str(item["company"]),
                    ReceivablePaymentCreate(amount=Decimal("20"), account_id=item["bank"],
                                            payment_mode="bank", payment_date=date(2026, 1, 5),
                                            idempotency_key=str(uuid4())), commit=False)

            with self.session(item["company"], item["owner"]) as db:
                review = self.expense_review.review_category(db, self.CategoryReviewInput(
                    category="Synthetic expense", ledger_account_id=item["expense"],
                    notes="Reviewed synthetic zero-tax expense category"))
                approved = self.expense_review.approve_category(db, review["id"])
            self.assertEqual(approved["state"], "review_only")
            with self.session(item["company"], item["owner"]) as db:
                draft = self.expense_review.review_draft(db, self.DraftReviewInput(
                    category="Synthetic expense", account_id=item["bank"], amount=Decimal("12.50"),
                    expense_date=date(2026, 1, 6), description="Synthetic zero-tax expense",
                    zero_tax_confirmation="ZERO TAX", idempotency_key=str(uuid4())))
            self.assertEqual(draft["state"], "review_only")
            with self.session(item["company"], item["owner"]) as db:
                posted_expense = self.expense_review.post_draft(db, draft["id"])

            item.update(invoice=invoice["id"], collection=collection["id"], draft=draft["id"],
                        expense_transaction=posted_expense["transaction_id"],
                        borrowings=borrowing_ids)
            expected[item["company"]] = [
                (item["cash"], Decimal("100"), Decimal("0")),
                (item["liability"], Decimal("0"), Decimal("100")),
                (item["liability"], Decimal("30"), Decimal("0")),
                (item["cash"], Decimal("0"), Decimal("30")),
                (item["asset"], Decimal("40"), Decimal("0")),
                (item["cash"], Decimal("0"), Decimal("40")),
                (item["cash"], Decimal("10"), Decimal("0")),
                (item["asset"], Decimal("0"), Decimal("10")),
                (item["ar"], Decimal("50"), Decimal("0")),
                (item["income"], Decimal("0"), Decimal("50")),
                (item["cash"], Decimal("20"), Decimal("0")),
                (item["ar"], Decimal("0"), Decimal("20")),
                (item["expense"], Decimal("12.50"), Decimal("0")),
                (item["cash"], Decimal("0"), Decimal("12.50")),
            ]

        cross_tenant_ids = {}
        with self.engine.connect() as conn:
            for item in self.tenants:
                cross_tenant_ids[item["company"]] = {
                    "borrowing": item["borrowings"],
                    "invoice": item["invoice"],
                    "draft": item["draft"],
                    "vouchers": conn.execute(text("select id from gl_vouchers where company_id=:company"),
                                             {"company": item["company"]}).scalars().all(),
                }

        for item in self.tenants:
            company = item["company"]
            with self.session(company, item["owner"]) as db:
                lines = db.execute(text("""select l.account_id,l.debit,l.credit from gl_vouchers v
                    join gl_lines l on l.company_id=v.company_id and l.voucher_id=v.id
                    where v.company_id=:company"""), {"company": company}).all()
                self.assertCountEqual(lines, expected[company])
                self.assertEqual(db.execute(text("select count(*) from gl_vouchers "
                                                 "where company_id=:company"),
                                            {"company": company}).scalar_one(), 7)
                self.assertEqual(db.execute(text("""select total,gst_total,amount_received
                    from invoices where id=:invoice"""),
                    {"invoice": item["invoice"]}).one(),
                    (Decimal("50"), Decimal("0"), Decimal("20")))
                unbalanced = db.execute(text("""select count(*) from (
                    select v.id from gl_vouchers v join gl_lines l
                      on l.company_id=v.company_id and l.voucher_id=v.id
                    where v.company_id=:company group by v.id
                    having sum(l.debit) <> sum(l.credit)) q"""), {"company": company}).scalar_one()
                self.assertEqual(unbalanced, 0)

                balances = db.execute(text("""select l.account_id,
                    sum(l.debit-l.credit) as net from gl_vouchers v
                    join gl_lines l on l.company_id=v.company_id and l.voucher_id=v.id
                    where v.company_id=:company group by l.account_id"""),
                    {"company": company}).all()
                self.assertEqual(dict(balances), {
                    item["cash"]: Decimal("47.50"),
                    item["asset"]: Decimal("30"),
                    item["ar"]: Decimal("30"),
                    item["expense"]: Decimal("12.50"),
                    item["liability"]: Decimal("-70"),
                    item["income"]: Decimal("-50"),
                })

                trial = self.reports.trial_balance(db, str(company), date(2026, 1, 6), all_posted=True)
                sheet = self.reports.balance_sheet(db, str(company), date(2026, 1, 6), all_posted=True)
                pnl = self.reports.profit_and_loss(
                    db, str(company), date(2026, 1, 1), date(2026, 1, 6), all_posted=True)
                self.assertEqual((trial["debit_total"], trial["credit_total"]),
                                 (Decimal("120"), Decimal("120")))
                self.assertEqual((sheet["asset_total"], sheet["liabilities_and_equity"],
                                  sheet["unclosed_earnings"]),
                                 (Decimal("107.50"), Decimal("107.50"), Decimal("37.50")))
                self.assertEqual((pnl["income_total"], pnl["expense_total"], pnl["net_income"]),
                                 (Decimal("50"), Decimal("12.50"), Decimal("37.50")))
                for report in (trial, sheet, pnl):
                    self.assertEqual(report["scope"]["included_posted_voucher_count"], 7)
                    self.assertEqual(report["scope"]["excluded_posted_voucher_count"], 0)
                    self.assertIn("not a complete financial statement", report["scope"]["limitation"])

                periods = [
                    ("daily", date(2026, 1, 2), date(2026, 1, 2), "0", "120", "120", "50", 3, 1),
                    ("weekly", date(2025, 12, 29), date(2026, 1, 4), "50", "120", "120", "50", 5, 5),
                    ("monthly", date(2026, 1, 1), date(2026, 1, 31), "37.50", "120", "107.50", "37.50", 7, 7),
                    ("quarterly", date(2026, 1, 1), date(2026, 3, 31), "37.50", "120", "107.50", "37.50", 7, 7),
                    ("half-yearly", date(2025, 10, 1), date(2026, 3, 31), "37.50", "120", "107.50", "37.50", 7, 7),
                    ("annual", date(2025, 4, 1), date(2026, 3, 31), "37.50", "120", "107.50", "37.50", 7, 7),
                ]
                for label, start, end, net, trial_total, assets, earnings, snapshot_count, pnl_count in periods:
                    with self.subTest(company=company, period=label):
                        period_trial = self.reports.trial_balance(db, str(company), end, all_posted=True)
                        period_sheet = self.reports.balance_sheet(db, str(company), end, all_posted=True)
                        period_pnl = self.reports.profit_and_loss(db, str(company), start, end, all_posted=True)
                        self.assertEqual((period_trial["debit_total"], period_trial["credit_total"]),
                                         (Decimal(trial_total), Decimal(trial_total)))
                        self.assertEqual((period_sheet["asset_total"], period_sheet["liabilities_and_equity"],
                                          period_sheet["unclosed_earnings"]),
                                         (Decimal(assets), Decimal(assets), Decimal(earnings)))
                        self.assertEqual(period_pnl["net_income"], Decimal(net))
                        for report, count in ((period_trial, snapshot_count), (period_sheet, snapshot_count),
                                              (period_pnl, pnl_count)):
                            self.assertEqual(report["scope"]["included_posted_voucher_count"], count)
                            self.assertEqual(report["scope"]["excluded_posted_voucher_count"], 0)
                            self.assertIn("not a complete financial statement", report["scope"]["limitation"])

                for other in self.tenants:
                    if other["company"] == company:
                        continue
                    ids = cross_tenant_ids[other["company"]]
                    for borrowing_id in ids["borrowing"]:
                        self.assertEqual(db.execute(text("select count(*) from borrowings where id=:id"),
                                                    {"id": borrowing_id}).scalar_one(), 0)
                    self.assertEqual(db.execute(text("select count(*) from invoices where id=:id"),
                                                {"id": ids["invoice"]}).scalar_one(), 0)
                    self.assertEqual(db.execute(text("select count(*) from expense_gl_draft_reviews where id=:id"),
                                                {"id": ids["draft"]}).scalar_one(), 0)
                    for voucher_id in ids["vouchers"]:
                        self.assertEqual(db.execute(text("select count(*) from gl_vouchers where id=:id"),
                                                    {"id": voucher_id}).scalar_one(), 0)

        from app.schemas.purchases import PurchaseCreate, PurchasePaymentCreate
        from app.services.purchases_service import PurchasesService

        with self.engine.begin() as conn:
            for item in self.tenants:
                item.update(payable=uuid4(), purchase_expense=uuid4())
                conn.execute(text("update parties set party_type='customer_vendor' where id=:id"),
                             {"id": item["party"]})
                conn.execute(text("""insert into gl_accounts(id,company_id,code,name,account_type) values
                    (:payable,:company,'AP','Vendor payable','liability'),
                    (:expense,:company,'PURCHASE_EXP','Service purchase expense','expense')"""),
                    {"company": item["company"], "payable": item["payable"], "expense": item["purchase_expense"]})
                conn.execute(text("""insert into purchase_gl_policies
                    (company_id,payable_account_id,expense_account_id,reviewed_by,active)
                    values(:company,:payable,:expense,:owner,true)"""),
                    {"company": item["company"], "payable": item["payable"],
                     "expense": item["purchase_expense"], "owner": item["owner"]})
                conn.execute(text("""insert into purchase_payment_gl_test_allowlist(company_id,reason)
                    values(:company,'Combined three-tenant synthetic test')"""), {"company": item["company"]})
                conn.execute(text("""insert into hsn_masters(company_id,code,description,gst_rate)
                    values(:company,'9983','Synthetic service',0)"""), {"company": item["company"]})

        with patch.dict(os.environ, {
            "TENALI_PURCHASE_GL_ENABLED": "true",
            "TENALI_PURCHASE_PAYMENT_GL_ENABLED": "true",
            "TENALI_PURCHASE_GST_REVIEW_ENABLED": "",
            "TENALI_PURCHASE_PAYMENT_GL_TEST_COMPANY_IDS": ",".join(str(item["company"]) for item in self.tenants),
        }):
            with self.engine.connect() as conn:
                retry_protection = conn.execute(text("select to_regclass('purchase_service_retry_links')")).scalar()
            if retry_protection is None:
                item = self.tenants[0]
                with self.session(item["company"], item["owner"]) as db:
                    with self.assertRaises(HTTPException) as unavailable:
                        PurchasesService(db).create_purchase(str(item["company"]), PurchaseCreate(
                            vendor_party_id=item["party"], purchase_date=date(2026, 1, 7), receipt_type="SERVICE",
                            purchase_gl_service_attestation=True, idempotency_key=str(uuid4()),
                            bill_number="SYNTHETIC-SERVICE-1",
                            lines=[{"description": "Synthetic service", "hsn": "9983", "quantity": "1", "rate": "25"}]),
                            commit=False)
                    self.assertEqual(unavailable.exception.status_code, 503)
                return
            for item in self.tenants:
                with self.session(item["company"], item["owner"]) as db:
                    purchase = PurchasesService(db).create_purchase(str(item["company"]), PurchaseCreate(
                        vendor_party_id=item["party"], purchase_date=date(2026, 1, 7), receipt_type="SERVICE",
                        purchase_gl_service_attestation=True, idempotency_key=str(uuid4()),
                        bill_number="SYNTHETIC-SERVICE-1",
                        lines=[{"description": "Synthetic service", "hsn": "9983", "quantity": "1", "rate": "25"}]),
                        commit=False)
                with self.session(item["company"], item["owner"]) as db:
                    PurchasesService(db).add_purchase_payment(str(purchase["id"]), str(item["company"]),
                        PurchasePaymentCreate(amount=Decimal("10"), account_id=item["bank"], payment_mode="bank",
                                              payment_date=date(2026, 1, 8), idempotency_key=str(uuid4())),
                        commit=False)

            for item in self.tenants:
                with self.session(item["company"], item["owner"]) as db:
                    for start, end in ((date(2026, 1, 1), date(2026, 1, 31)),
                                       (date(2026, 1, 1), date(2026, 3, 31)),
                                       (date(2025, 10, 1), date(2026, 3, 31)),
                                       (date(2025, 4, 1), date(2026, 3, 31))):
                        with self.subTest(company=item["company"], start=start, end=end):
                            trial = self.reports.trial_balance(db, str(item["company"]), end, all_posted=True)
                            sheet = self.reports.balance_sheet(db, str(item["company"]), end, all_posted=True)
                            pnl = self.reports.profit_and_loss(db, str(item["company"]), start, end, all_posted=True)
                            self.assertEqual((trial["debit_total"], trial["credit_total"]),
                                             (Decimal("135"), Decimal("135")))
                            self.assertEqual((sheet["asset_total"], sheet["liabilities_and_equity"],
                                              sheet["unclosed_earnings"]),
                                             (Decimal("97.50"), Decimal("97.50"), Decimal("12.50")))
                            self.assertEqual((pnl["income_total"], pnl["expense_total"], pnl["net_income"]),
                                             (Decimal("50"), Decimal("37.50"), Decimal("12.50")))
                            for report in (trial, sheet, pnl):
                                self.assertEqual(report["scope"]["included_posted_voucher_count"], 9)
