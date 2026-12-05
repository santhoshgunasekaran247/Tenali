"""Synthetic settlement integration coverage on the runner-owned PostgreSQL cluster."""
from datetime import date
from decimal import Decimal
import os
import unittest
from unittest.mock import patch
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import text

import test_purchase_payment_gl_mixed_regression_postgres as support


@unittest.skipUnless(os.environ.get("BORROWING_GL_TEST_URL"), "Use the isolated PostgreSQL runner")
class AgentSettlementOwnedPostgresTests(unittest.TestCase):
    session = support.Migration084MixedRegressionTests.session

    @classmethod
    def setUpClass(cls):
        support.Migration084MixedRegressionTests.setUpClass.__func__(cls)
        try:
            with cls.engine.connect() as db:
                identity = db.execute(text("""select current_user,current_database(),
                    host(inet_server_addr()),inet_server_port(),current_setting('data_directory'),
                    current_setting('server_version_num')""")).one()
                if (identity[0] != "borrowing_test" or identity[1] != "borrowing_gl_test"
                        or identity[2] != "127.0.0.1"
                        or str(identity[3]) != os.environ.get("BORROWING_GL_TEST_PORT")
                        or os.path.normcase(os.path.abspath(identity[4]))
                        != os.path.normcase(os.path.abspath(os.environ["BORROWING_GL_TEST_DATA"]))
                        or not 170000 <= int(identity[5]) < 180000):
                    raise RuntimeError("Refusing PostgreSQL outside the runner-owned test cluster")
                if db.execute(text("select version_num from alembic_version")).scalar_one() != "084_purchase_gl_payments":
                    raise RuntimeError("Expected the verified 084 fixture")
        except BaseException:
            support.Migration084MixedRegressionTests.tearDownClass.__func__(cls)
            raise

    @classmethod
    def tearDownClass(cls):
        support.Migration084MixedRegressionTests.tearDownClass.__func__(cls)

    def setUp(self):
        support.Migration084MixedRegressionTests.setUp(self)
        self.ar, self.revenue, self.payable, self.expense = (uuid4() for _ in range(4))
        self.tenant_c, self.owner_b, self.owner_c = uuid4(), uuid4(), uuid4()
        self.tenant_b = self.other
        self.flags = patch.dict(os.environ, {
            "TENALI_GENERAL_LEDGER_ENABLED": "true",
            "TENALI_CASH_GL_ENABLED": "true",
            "TENALI_CASH_GL_TEST_COMPANY_IDS": str(self.company),
            "TENALI_SALES_GL_ENABLED": "true",
            "TENALI_SALES_COLLECTION_GL_ENABLED": "true",
            "TENALI_SALES_COLLECTION_GL_TEST_COMPANY_IDS": str(self.company),
            "TENALI_PURCHASE_GL_ENABLED": "true",
            "TENALI_PURCHASE_GST_REVIEW_ENABLED": "",
            "TENALI_PURCHASE_PAYMENT_GL_ENABLED": "true",
            "TENALI_PURCHASE_PAYMENT_GL_TEST_COMPANY_IDS": str(self.company),
        })
        self.flags.start()
        self.addCleanup(self.flags.stop)

        with self.engine.begin() as db:
            self.store = db.execute(text("select id from stores where company_id=:company"),
                                    {"company": self.company}).scalar_one()
            db.execute(text("update companies set gst_registered=false,address='Seller address' where id=:company"),
                       {"company": self.company})
            db.execute(text("""insert into gl_accounts(id,company_id,code,name,account_type) values
                (:ar,:company,'AR','Receivable','asset'),
                (:revenue,:company,'REV','Service revenue','income'),
                (:payable,:company,'AP','Payable','liability'),
                (:expense,:company,'EXP','Service expense','expense')"""),
                {"ar": self.ar, "revenue": self.revenue, "payable": self.payable,
                 "expense": self.expense, "company": self.company})
            db.execute(text("""insert into sales_gl_policies
                (company_id,receivable_account_id,revenue_account_id,reviewed_by,service_only,zero_tax_only,active)
                values(:company,:ar,:revenue,:owner,true,true,true)"""),
                {"company": self.company, "ar": self.ar, "revenue": self.revenue, "owner": self.owner})
            db.execute(text("""insert into purchase_gl_policies
                (company_id,payable_account_id,expense_account_id,reviewed_by,active)
                values(:company,:payable,:expense,:owner,true)"""),
                {"company": self.company, "payable": self.payable, "expense": self.expense,
                 "owner": self.owner})
            db.execute(text("insert into hsn_masters(company_id,code,description,gst_rate) values(:company,'9983','Service',0)"),
                       {"company": self.company})
            db.execute(text("""insert into sales_collection_gl_test_allowlist(company_id,reason)
                values(:company,'Synthetic owned-cluster integration test')"""),
                {"company": self.company})
            db.execute(text("""insert into purchase_payment_gl_test_allowlist(company_id,reason)
                values(:company,'Synthetic owned-cluster integration test')"""),
                {"company": self.company})
            db.execute(text("insert into companies(id,company_name) values(:company,'Settlement tenant C')"),
                       {"company": self.tenant_c})
            for company, owner in ((self.tenant_b, self.owner_b), (self.tenant_c, self.owner_c)):
                db.execute(text("""insert into tenant_users(id,company_id,email,display_name,password_hash)
                    values(:owner,:company,:email,'Synthetic tenant owner','test')"""),
                    {"owner": owner, "company": company, "email": f"{owner}@example.invalid"})
                db.execute(text("""insert into tenant_memberships(company_id,user_id,role,is_active)
                    values(:company,:owner,'owner',true)"""), {"company": company, "owner": owner})
                db.execute(text("""insert into stores(company_id,code,name,kind,holds_stock,is_default)
                    values(:company,'MAIN','Main','offline',true,true)"""), {"company": company})

        from app.schemas.billing import InvoiceCreate, InvoiceLineCreate
        from app.services.billing_service import BillingService
        with self.session() as db:
            self.invoice = BillingService(db).create_invoice(str(self.company), InvoiceCreate(
                customer_party_id=self.party, store_id=self.store, invoice_date=date(2026, 1, 1),
                idempotency_key=str(uuid4()), sales_gl_service_attestation=True,
                billing_address="Customer address", place_of_supply="29 - Karnataka",
                lines=[InvoiceLineCreate(description="Consulting", quantity=1, rate=Decimal("100"))]),
                commit=False)
            self.receivable = db.execute(text("select id from receivables where invoice_id=:invoice"),
                                         {"invoice": self.invoice["id"]}).scalar_one()

        from app.schemas.purchases import PurchaseCreate
        from app.services.purchases_service import PurchasesService
        with self.session() as db:
            self.purchase = PurchasesService(db).create_purchase(str(self.company), PurchaseCreate(bill_number="SUP-ASOP-119",
                vendor_party_id=self.party, store_id=self.store, purchase_date=date(2026, 1, 1),
                receipt_type="SERVICE", purchase_gl_service_attestation=True,
                idempotency_key=str(uuid4()),
                lines=[{"description": "Consulting", "hsn": "9983", "quantity": "1", "rate": "60"}]),
                commit=False)

    def _lines(self, voucher_id):
        with self.session() as db:
            return [(row.account_id, row.debit, row.credit) for row in db.execute(text("""
                select account_id,debit,credit from gl_lines
                where company_id=:company and voucher_id=:voucher order by line_no
            """), {"company": self.company, "voucher": voucher_id})]

    def test_three_tenant_service_settlements_reverse_and_reconcile(self):
        from app.schemas.accounts import TransactionReverseCreate
        from app.schemas.collections import ReceivablePaymentCreate
        from app.schemas.purchases import PurchasePaymentCreate
        from app.services import general_ledger
        from app.services.collections_service import CollectionsService
        from app.services.purchases_service import PurchasesService

        with self.session() as db:
            invoice_voucher = db.execute(text("select sales_gl_voucher_id from invoices where id=:id"),
                                         {"id": self.invoice["id"]}).scalar_one()
            purchase_voucher = db.execute(text("select purchase_gl_voucher_id from purchases where id=:id"),
                                          {"id": self.purchase["id"]}).scalar_one()
        self.assertEqual(self._lines(invoice_voucher), [
            (self.ar, Decimal("100"), Decimal("0")),
            (self.revenue, Decimal("0"), Decimal("100")),
        ])
        self.assertEqual(self._lines(purchase_voucher), [
            (self.expense, Decimal("60"), Decimal("0")),
            (self.payable, Decimal("0"), Decimal("60")),
        ])

        with self.session() as db:
            collection = CollectionsService(db).collect_receivable(str(self.receivable), str(self.company),
                ReceivablePaymentCreate(amount=Decimal("40"), account_id=self.bank, payment_mode="bank",
                    payment_date=date(2026, 1, 2), idempotency_key="three-tenant-collection"), commit=False)
            collection_transaction = db.execute(text("""select id from account_transactions
                where company_id=:company and source_type='receivable_payment' and source_id=:payment"""),
                {"company": self.company, "payment": collection["id"]}).scalar_one()
        with self.session() as db:
            payment = PurchasesService(db).add_purchase_payment(str(self.purchase["id"]), str(self.company),
                PurchasePaymentCreate(amount=Decimal("25"), account_id=self.bank, payment_mode="bank",
                    payment_date=date(2026, 1, 2), idempotency_key="three-tenant-payment"), commit=False)
            payment_id = db.execute(text("""select id from purchase_payments
                where company_id=:company and idempotency_key='three-tenant-payment'"""),
                {"company": self.company}).scalar_one()
            payment_transaction = db.execute(text("""select id from account_transactions
                where company_id=:company and source_type='purchase_payment' and source_id=:payment"""),
                {"company": self.company, "payment": payment_id}).scalar_one()

        with self.session() as db:
            collection_voucher = db.execute(text("select cash_gl_voucher_id from account_transactions where id=:id"),
                                            {"id": collection_transaction}).scalar_one()
            payment_voucher = db.execute(text("select cash_gl_voucher_id from account_transactions where id=:id"),
                                         {"id": payment_transaction}).scalar_one()
        self.assertEqual(self._lines(collection_voucher), [
            (self.cash_ledger, Decimal("40"), Decimal("0")),
            (self.ar, Decimal("0"), Decimal("40")),
        ])
        self.assertEqual(self._lines(payment_voucher), [
            (self.payable, Decimal("25"), Decimal("0")),
            (self.cash_ledger, Decimal("0"), Decimal("25")),
        ])

        with self.session() as db:
            trial = general_ledger.trial_balance(db, self.company, date(2026, 1, 2))
            sheet = general_ledger.balance_sheet(db, self.company, date(2026, 1, 2))
            profit = general_ledger.profit_and_loss(db, self.company, date(2026, 1, 1), date(2026, 1, 2))
            self.assertEqual((trial["debit_total"], trial["credit_total"]), (Decimal("135"), Decimal("135")))
            self.assertEqual((sheet["asset_total"], sheet["liability_total"], sheet["unclosed_earnings"],
                              sheet["liabilities_and_equity"]),
                             (Decimal("75"), Decimal("35"), Decimal("40"), Decimal("75")))
            self.assertEqual((profit["income_total"], profit["expense_total"], profit["net_income"]),
                             (Decimal("100"), Decimal("60"), Decimal("40")))

        with self.session(self.tenant_b, self.owner_b) as db:
            self.assertEqual(db.execute(text("select count(*) from invoices where id=:id"),
                                        {"id": self.invoice["id"]}).scalar_one(), 0)
            self.assertEqual(db.execute(text("select count(*) from purchases where id=:id"),
                                        {"id": self.purchase["id"]}).scalar_one(), 0)
            self.assertEqual(general_ledger.trial_balance(db, self.tenant_b, date(2026, 1, 2))["items"], [])
            with self.assertRaises(HTTPException) as error:
                CollectionsService(db).collect_receivable(str(self.receivable), str(self.tenant_b),
                    ReceivablePaymentCreate(amount=Decimal("1"), account_id=self.bank, payment_mode="bank",
                        payment_date=date(2026, 1, 2), idempotency_key="cross-tenant-collection"), commit=False)
            self.assertEqual(error.exception.status_code, 404)

        with self.session(self.tenant_c, self.owner_c) as db:
            self.assertEqual(db.execute(text("select count(*) from account_transactions")).scalar_one(), 0)
            self.assertEqual(general_ledger.trial_balance(db, self.tenant_c, date(2026, 1, 2))["items"], [])
            with self.assertRaises(HTTPException) as error:
                PurchasesService(db).add_purchase_payment(str(self.purchase["id"]), str(self.tenant_c),
                    PurchasePaymentCreate(amount=Decimal("1"), account_id=self.bank, payment_mode="bank",
                        payment_date=date(2026, 1, 2), idempotency_key="cross-tenant-payment"), commit=False)
            self.assertEqual(error.exception.status_code, 404)

        with self.session() as db:
            collection_reversal = self.AccountsService(db).reverse_transaction(
                str(collection_transaction), str(self.company),
                TransactionReverseCreate(transaction_date=date(2026, 1, 3)), commit=False)
        with self.session() as db:
            payment_reversal = self.AccountsService(db).reverse_transaction(
                str(payment_transaction), str(self.company),
                TransactionReverseCreate(transaction_date=date(2026, 1, 3)), commit=False)
        with self.session() as db:
            collection_reversal_voucher = db.execute(text("""select cash_gl_voucher_id
                from account_transactions where id=:id"""),
                {"id": collection_reversal["reversal_transaction"]["id"]}).scalar_one()
            payment_reversal_voucher = db.execute(text("""select cash_gl_voucher_id
                from account_transactions where id=:id"""),
                {"id": payment_reversal["reversal_transaction"]["id"]}).scalar_one()
        self.assertEqual(self._lines(collection_reversal_voucher), [
            (self.cash_ledger, Decimal("0"), Decimal("40")),
            (self.ar, Decimal("40"), Decimal("0")),
        ])
        self.assertEqual(self._lines(payment_reversal_voucher), [
            (self.payable, Decimal("0"), Decimal("25")),
            (self.cash_ledger, Decimal("25"), Decimal("0")),
        ])
        with self.session() as db:
            trial = general_ledger.trial_balance(db, self.company, date(2026, 1, 3))
            sheet = general_ledger.balance_sheet(db, self.company, date(2026, 1, 3))
            profit = general_ledger.profit_and_loss(db, self.company, date(2026, 1, 1), date(2026, 1, 3))
            self.assertEqual((trial["debit_total"], trial["credit_total"]), (Decimal("160"), Decimal("160")))
            self.assertEqual((sheet["asset_total"], sheet["liability_total"], sheet["unclosed_earnings"],
                              sheet["liabilities_and_equity"]),
                             (Decimal("100"), Decimal("60"), Decimal("40"), Decimal("100")))
            self.assertEqual((profit["income_total"], profit["expense_total"], profit["net_income"]),
                             (Decimal("100"), Decimal("60"), Decimal("40")))


if __name__ == "__main__":
    unittest.main()
