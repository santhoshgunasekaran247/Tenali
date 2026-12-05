"""Three-tenant service and manual suspense/clearing reconciliation on an owned cluster."""
from datetime import date
from decimal import Decimal
import os
import unittest
from unittest.mock import patch
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import text

import test_mixed_gl_postgres as support


@unittest.skipUnless(os.environ.get("BORROWING_GL_TEST_URL"), "Use the owned isolated PostgreSQL runner")
class ThreeTenantSalesOwnedPostgresTests(unittest.TestCase):
    session = support.MixedGLPostgresTests.session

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
        support.MixedGLPostgresTests.setUp(self)
        self.third_company, self.third_owner, self.third_party = uuid4(), uuid4(), uuid4()
        self.second_owner = uuid4()
        self.tenants = [
            {"company": self.company, "owner": self.owner, "party": self.party,
             "bank": self.bank, "cash_ledger": self.cash_ledger,
             "ar": uuid4(), "income": uuid4(), "amount": Decimal("100"), "collection": Decimal("30")},
            {"company": self.other, "owner": self.second_owner, "party": self.other_party,
             "bank": uuid4(), "cash_ledger": uuid4(),
             "ar": uuid4(), "income": uuid4(), "amount": Decimal("200"), "collection": Decimal("50")},
            {"company": self.third_company, "owner": self.third_owner, "party": self.third_party,
             "bank": uuid4(), "cash_ledger": uuid4(),
             "ar": uuid4(), "income": uuid4(), "amount": Decimal("300"), "collection": Decimal("90")},
        ]
        tenant_ids = ",".join(str(item["company"]) for item in self.tenants)
        flags = patch.dict(os.environ, {
            "TENALI_GENERAL_LEDGER_ENABLED": "true",
            "TENALI_CASH_GL_ENABLED": "true",
            "TENALI_CASH_GL_TEST_COMPANY_IDS": tenant_ids,
            "TENALI_SALES_GL_ENABLED": "true",
            "TENALI_SALES_COLLECTION_GL_ENABLED": "true",
            "TENALI_SALES_COLLECTION_GL_TEST_COMPANY_IDS": tenant_ids,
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
                values(:party,:company,'customer','Synthetic tenant customer')"""),
                {"party": self.third_party, "company": self.third_company})
            for item in self.tenants:
                conn.execute(text("""update companies set gst_registered=false,address='Synthetic seller address'
                    where id=:company"""), {"company": item["company"]})
                if item["company"] != self.company:
                    conn.execute(text("""insert into stores(company_id,code,name,kind,holds_stock,is_default)
                        values(:company,'MAIN','Main','offline',true,true)"""),
                        {"company": item["company"]})
                    conn.execute(text("""insert into accounts(id,company_id,nickname,account_type)
                        values(:bank,:company,'Synthetic bank','bank')"""),
                        {"bank": item["bank"], "company": item["company"]})
                    conn.execute(text("""insert into gl_accounts(id,company_id,code,name,account_type) values
                        (:cash,:company,'BANK','Synthetic bank','asset')"""),
                        {"cash": item["cash_ledger"], "company": item["company"]})
                conn.execute(text("""insert into gl_accounts(id,company_id,code,name,account_type) values
                    (:ar,:company,'AR','Receivable','asset'),(:income,:company,'REV','Service revenue','income')"""),
                    {"ar": item["ar"], "income": item["income"], "company": item["company"]})
                conn.execute(text("""insert into sales_gl_policies
                    (company_id,receivable_account_id,revenue_account_id,reviewed_by,
                     service_only,zero_tax_only,active)
                    values(:company,:ar,:income,:owner,true,true,true)"""),
                    {"company": item["company"], "ar": item["ar"], "income": item["income"],
                     "owner": item["owner"]})
                conn.execute(text("""insert into sales_collection_gl_test_allowlist(company_id,reason)
                    values(:company,'Three-tenant synthetic acceptance test')"""),
                    {"company": item["company"]})

        for item in self.tenants[1:]:
            with self.session(item["company"], item["owner"]) as db:
                self.cash_gl.set_mapping(db, item["company"], item["bank"], item["cash_ledger"])
                self.cash_gl.activate(db, item["company"], "NEW TEST TENANT")

    def test_zero_tax_service_sales_collections_isolate_and_reconcile_three_tenants(self):
        from app.schemas.billing import InvoiceCreate, InvoiceLineCreate
        from app.schemas.collections import ReceivablePaymentCreate
        from app.services.billing_service import BillingService
        from app.services.collections_service import CollectionsService
        from app.services import general_ledger_interface as reports

        day = date(2026, 1, 2)
        expected = []
        for index, item in enumerate(self.tenants, start=1):
            with self.engine.connect() as conn:
                store = conn.execute(text("select id from stores where company_id=:company"),
                                     {"company": item["company"]}).scalar_one()
            with self.session(item["company"], item["owner"]) as db:
                invoice = BillingService(db).create_invoice(str(item["company"]), InvoiceCreate(
                    customer_party_id=item["party"], store_id=store, invoice_date=date(2026, 1, 1),
                    idempotency_key=str(uuid4()), sales_gl_service_attestation=True,
                    billing_address="Synthetic customer address", place_of_supply="29 - Karnataka",
                    lines=[InvoiceLineCreate(description=f"Synthetic service {index}",
                                             quantity=Decimal("1"), rate=item["amount"])]),
                    commit=False)
                receivable = db.execute(text("select id from receivables where invoice_id=:invoice"),
                                        {"invoice": invoice["id"]}).scalar_one()
            with self.session(item["company"], item["owner"]) as db:
                collection = CollectionsService(db).collect_receivable(
                    str(receivable), str(item["company"]),
                    ReceivablePaymentCreate(amount=item["collection"], account_id=item["bank"],
                                            payment_mode="bank", payment_date=day,
                                            idempotency_key=str(uuid4())), commit=False)
            item.update(invoice=invoice["id"], collection_id=collection["id"])
            expected.append((item, item["amount"], item["collection"]))

        for item, sale, collected in expected:
            with self.session(item["company"], item["owner"]) as db:
                invoice = db.execute(text("""select total,gst_total,amount_received
                    from invoices where id=:id"""), {"id": item["invoice"]}).one()
                self.assertEqual(invoice, (sale, Decimal("0"), collected))

                lines = db.execute(text("""select l.account_id,l.debit,l.credit
                    from gl_vouchers v join gl_lines l
                      on l.company_id=v.company_id and l.voucher_id=v.id
                    where v.company_id=:company order by v.voucher_date,v.source_type,l.line_no"""),
                    {"company": item["company"]}).all()
                self.assertCountEqual(lines, [
                    (item["ar"], sale, Decimal("0")),
                    (item["income"], Decimal("0"), sale),
                    (item["cash_ledger"], collected, Decimal("0")),
                    (item["ar"], Decimal("0"), collected),
                ])

                trial = reports.trial_balance(db, str(item["company"]), day, all_posted=True)
                sheet = reports.balance_sheet(db, str(item["company"]), day, all_posted=True)
                pnl = reports.profit_and_loss(db, str(item["company"]), date(2026, 1, 1), day,
                                              all_posted=True)
                self.assertEqual((trial["debit_total"], trial["credit_total"]),
                                 (sale, sale))
                self.assertEqual((sheet["asset_total"], sheet["liabilities_and_equity"],
                                  sheet["unclosed_earnings"]), (sale, sale, sale))
                self.assertEqual((pnl["income_total"], pnl["expense_total"], pnl["net_income"]),
                                 (sale, Decimal("0"), sale))
                coverage = reports.source_coverage(db, str(item["company"]), day)
                self.assertEqual({row["source"]: (row["total"], row["linked_to_posted_voucher"],
                                                  row["without_direct_posted_link"])
                                  for row in coverage["items"]},
                                 {"sales_invoices": (1, 1, 0), "purchases": (0, 0, 0),
                                  "account_transactions": (1, 1, 0)})
                earlier = reports.source_coverage(db, str(item["company"]), date(2026, 1, 1))
                self.assertEqual({row["source"]: row["total"] for row in earlier["items"]},
                                 {"sales_invoices": 1, "purchases": 0, "account_transactions": 0})
                for report in (trial, sheet, pnl):
                    self.assertEqual(report["scope"]["included_posted_voucher_count"], 2)
                    self.assertEqual(report["scope"]["excluded_posted_voucher_count"], 0)
                    self.assertIn("not a complete financial statement", report["scope"]["limitation"])

                self.assertEqual(db.execute(text("select count(*) from gl_vouchers")).scalar_one(), 2)
                for other in self.tenants:
                    if other is not item:
                        self.assertEqual(db.execute(text("select count(*) from invoices where id=:id"),
                                                    {"id": other["invoice"]}).scalar_one(), 0)

    def test_sales_retry_with_same_request_object_keeps_original_values(self):
        from app.schemas.billing import InvoiceCreate, InvoiceLineCreate
        from app.services.billing_service import BillingService

        registered = self.tenants[1]
        with self.engine.begin() as conn:
            conn.execute(text("""update companies set gst_registered=true,gst_number='29ABCDE1234F1Z5'
                where id=:company"""), {"company": registered["company"]})
            conn.execute(text("""insert into hsn_masters(company_id,code,description,gst_rate)
                values(:company,'9983','Synthetic service',0)"""), {"company": registered["company"]})
        for item, gst_registered in ((self.tenants[0], False), (registered, True)):
            with self.subTest(gst_registered=gst_registered):
                with self.engine.connect() as conn:
                    store = conn.execute(text("select id from stores where company_id=:company and is_default"),
                                         {"company": item["company"]}).scalar_one()
                request = InvoiceCreate(
                    customer_party_id=item["party"], store_id=store, invoice_date=date(2026, 1, 1),
                    idempotency_key=str(uuid4()), sales_gl_service_attestation=True,
                    billing_address="Synthetic customer address", place_of_supply="29 - Karnataka",
                    lines=[InvoiceLineCreate(description="Synthetic service", hsn="9983", quantity=Decimal("1"),
                                             rate=item["amount"], gst_rate=Decimal("18"))])
                original = request.model_dump(mode="json")
                with self.session(item["company"], item["owner"]) as db:
                    first = BillingService(db).create_invoice(str(item["company"]), request, commit=False)
                    self.assertEqual(request.model_dump(mode="json"), original)
                    replay = BillingService(db).create_invoice(str(item["company"]), request, commit=False)
                    self.assertEqual(str(first["id"]), str(replay["id"]))
                    changed = request.model_copy(deep=True)
                    changed.lines[0].rate += Decimal("1")
                    with self.assertRaises(HTTPException) as error:
                        BillingService(db).create_invoice(str(item["company"]), changed, commit=False)
                    self.assertEqual(error.exception.status_code, 409)
                    self.assertEqual(db.execute(text("select count(*) from invoices")).scalar_one(), 1)
                    self.assertEqual(db.execute(text("select count(*) from gl_vouchers")).scalar_one(), 1)

    def test_zero_tax_service_purchases_and_vendor_payments_isolate_three_tenants(self):
        from app.schemas.purchases import PurchaseCreate, PurchasePaymentCreate
        from app.services.purchases_service import PurchasesService
        from app.services import general_ledger_interface as reports

        day = date(2026, 1, 2)
        tenant_ids = ",".join(str(item["company"]) for item in self.tenants)
        flags = {"TENALI_PURCHASE_GL_ENABLED": "true", "TENALI_PURCHASE_GST_REVIEW_ENABLED": "",
                 "TENALI_PURCHASE_PAYMENT_GL_ENABLED": "true",
                 "TENALI_PURCHASE_PAYMENT_GL_TEST_COMPANY_IDS": tenant_ids}
        with self.engine.begin() as conn:
            for item in self.tenants:
                item["payable"], item["expense"] = uuid4(), uuid4()
                conn.execute(text("update parties set party_type='customer_vendor' where id=:party"),
                             {"party": item["party"]})
                conn.execute(text("""insert into gl_accounts(id,company_id,code,name,account_type) values
                    (:payable,:company,'AP','Payable','liability'),
                    (:expense,:company,'EXP','Service expense','expense')"""),
                    {"payable": item["payable"], "expense": item["expense"], "company": item["company"]})
                conn.execute(text("""insert into purchase_gl_policies
                    (company_id,payable_account_id,expense_account_id,reviewed_by,active)
                    values(:company,:payable,:expense,:owner,true)"""),
                    {"company": item["company"], "payable": item["payable"],
                     "expense": item["expense"], "owner": item["owner"]})
                conn.execute(text("""insert into hsn_masters(company_id,code,description,gst_rate)
                    values(:company,'9983','Synthetic service',0)"""), {"company": item["company"]})
                conn.execute(text("""insert into purchase_payment_gl_test_allowlist(company_id,reason)
                    values(:company,'Three-tenant synthetic acceptance test')"""),
                    {"company": item["company"]})
        with patch.dict(os.environ, flags):
            for item in self.tenants:
                with self.session(item["company"], item["owner"]) as db:
                    store = db.execute(text("select id from stores where company_id=:company and is_default"),
                                       {"company": item["company"]}).scalar_one()
                    purchase = PurchasesService(db).create_purchase(str(item["company"]), PurchaseCreate(bill_number="SUP-TTSOP-271",
                        vendor_party_id=item["party"], store_id=store, purchase_date=date(2026, 1, 1),
                        receipt_type="SERVICE", purchase_gl_service_attestation=True, idempotency_key=str(uuid4()),
                        lines=[{"description": "Synthetic service", "hsn": "9983", "quantity": "1",
                                "rate": item["amount"]}]), commit=False)
                with self.session(item["company"], item["owner"]) as db:
                    PurchasesService(db).add_purchase_payment(str(purchase["id"]), str(item["company"]),
                        PurchasePaymentCreate(amount=item["collection"], account_id=item["bank"], payment_mode="bank",
                                              payment_date=day, idempotency_key=str(uuid4())), commit=False)
                item.update(purchase=purchase["id"])

            for item in self.tenants:
                with self.session(item["company"], item["owner"]) as db:
                    self.assertEqual(db.execute(text("""select total,gst_total,amount_paid,payment_status
                        from purchases where id=:id"""), {"id": item["purchase"]}).one(),
                        (item["amount"], Decimal("0"), item["collection"], "PARTIAL"))
                    lines = db.execute(text("""select l.account_id,l.debit,l.credit
                        from gl_vouchers v join gl_lines l on l.company_id=v.company_id and l.voucher_id=v.id
                        where v.company_id=:company"""), {"company": item["company"]}).all()
                    self.assertCountEqual(lines, [
                        (item["expense"], item["amount"], Decimal("0")),
                        (item["payable"], Decimal("0"), item["amount"]),
                        (item["payable"], item["collection"], Decimal("0")),
                        (item["cash_ledger"], Decimal("0"), item["collection"]),
                    ])
                    trial = reports.trial_balance(db, str(item["company"]), day, all_posted=True)
                    sheet = reports.balance_sheet(db, str(item["company"]), day, all_posted=True)
                    pnl = reports.profit_and_loss(db, str(item["company"]), date(2026, 1, 1), day,
                                                  all_posted=True)
                    self.assertEqual((trial["debit_total"], trial["credit_total"]),
                                     (item["amount"], item["amount"]))
                    self.assertEqual((sheet["asset_total"], sheet["liabilities_and_equity"]),
                                     (-item["collection"], -item["collection"]))
                    self.assertEqual((pnl["expense_total"], pnl["net_income"]),
                                     (item["amount"], -item["amount"]))
                    coverage = reports.source_coverage(db, str(item["company"]), day)
                    self.assertEqual({row["source"]: (row["total"], row["linked_to_posted_voucher"])
                                      for row in coverage["items"]},
                                     {"sales_invoices": (0, 0), "purchases": (1, 1),
                                      "account_transactions": (1, 1)})
                    for other in self.tenants:
                        if other is not item:
                            self.assertEqual(db.execute(text("select count(*) from purchases where id=:id"),
                                                        {"id": other["purchase"]}).scalar_one(), 0)

    def test_suspense_and_clearing_reconcile_separately_for_three_tenants(self):
        from app.schemas.accounts import AccountTransactionCreate
        from app.schemas.general_ledger import VoucherCreate
        from app.services import general_ledger as gl, general_ledger_interface as reports
        from app.services.accounts_service import AccountsService

        day = date(2026, 1, 2)
        with self.engine.begin() as conn:
            for item in self.tenants:
                item.update(clearing_ledger=uuid4(), suspense=uuid4())
                conn.execute(text("""insert into gl_accounts(id,company_id,code,name,account_type) values
                    (:clearing,:company,'CLEAR','Gateway clearing','asset'),
                    (:suspense,:company,'SUSP','Unidentified receipt','liability')"""),
                    {"clearing": item["clearing_ledger"], "suspense": item["suspense"],
                     "company": item["company"]})
        for item in self.tenants:
            with self.session(item["company"], item["owner"]) as db:
                service = AccountsService(db)
                gl.post_voucher(db, item["company"], VoucherCreate(
                    voucher_date=day, description="Unidentified gateway receipt", source_type="manual",
                    source_id=str(uuid4()), lines=[{"account_id": item["clearing_ledger"], "debit": "100"},
                                                    {"account_id": item["suspense"], "credit": "100"}]))
                service.create_transaction(str(item["company"]), AccountTransactionCreate(
                    to_account_id=item["bank"], counterpart_ledger_account_id=item["clearing_ledger"],
                    amount=Decimal("70"), transaction_date=day, description="Gateway settlement"), commit=False)
                gl.post_voucher(db, item["company"], VoucherCreate(
                    voucher_date=day, description="Identify part of receipt", source_type="manual",
                    source_id=str(uuid4()), lines=[{"account_id": item["suspense"], "debit": "50"},
                                                    {"account_id": item["income"], "credit": "50"}]))
        for item in self.tenants:
            with self.session(item["company"], item["owner"]) as db:
                trial = reports.trial_balance(db, str(item["company"]), day, all_posted=True)
                balances = {row["id"]: (row["debit_balance"], row["credit_balance"]) for row in trial["items"]}
                self.assertEqual(balances[item["clearing_ledger"]], (Decimal("30"), Decimal("0")))
                self.assertEqual(balances[item["cash_ledger"]], (Decimal("70"), Decimal("0")))
                self.assertEqual(balances[item["suspense"]], (Decimal("0"), Decimal("50")))
                self.assertEqual(balances[item["income"]], (Decimal("0"), Decimal("50")))
                self.assertEqual((trial["debit_total"], trial["credit_total"]), (Decimal("100"), Decimal("100")))
                sheet = reports.balance_sheet(db, str(item["company"]), day, all_posted=True)
                self.assertEqual((sheet["asset_total"], sheet["liabilities_and_equity"]),
                                 (Decimal("100"), Decimal("100")))
                for other in self.tenants:
                    if other is not item:
                        self.assertEqual(db.execute(text("select count(*) from gl_accounts where id=:id"),
                                                    {"id": other["suspense"]}).scalar_one(), 0)
