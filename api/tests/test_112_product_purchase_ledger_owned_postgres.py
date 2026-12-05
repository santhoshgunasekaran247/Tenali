"""Atomic goods purchase posting on a runner-owned database."""

import os
import unittest
from decimal import Decimal
from unittest.mock import patch
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

import test_102_inventory_transfer_valuation_owned_postgres as support
from app.schemas.general_ledger_http import ProductPurchaseLedgerInput
from app.schemas.purchases import PurchaseCreate, PurchasePaymentCreate
from app.services import product_purchase_ledger
from app.services.purchases_service import PurchasesService


@unittest.skipUnless(os.environ.get("BORROWING_GL_TEST_URL"), "Use the isolated PostgreSQL runner")
class ProductPurchaseLedgerTests(unittest.TestCase):
    revision_target = "112_product_purchase_ledger"
    setUpClass = classmethod(support.InventoryTransferValuationOwnedPostgresTests.setUpClass.__func__)
    tearDownClass = classmethod(support.InventoryTransferValuationOwnedPostgresTests.tearDownClass.__func__)
    session = support.InventoryTransferValuationOwnedPostgresTests.session
    product = support.InventoryTransferValuationOwnedPostgresTests.product
    create_review = support.InventoryTransferValuationOwnedPostgresTests.create_review
    insert_session = support.InventoryTransferValuationOwnedPostgresTests.insert_session
    proof = support.InventoryTransferValuationOwnedPostgresTests.proof
    set_proof = support.InventoryTransferValuationOwnedPostgresTests.set_proof
    allowlist = support.InventoryTransferValuationOwnedPostgresTests.allowlist
    fence = support.InventoryTransferValuationOwnedPostgresTests.fence
    _opening_voucher = support.InventoryTransferValuationOwnedPostgresTests._opening_voucher

    def setUp(self):
        support.InventoryTransferValuationOwnedPostgresTests.setUp(self)
        self.vendor, self.cgst, self.sgst, self.bank, self.bank_gl = [uuid4() for _ in range(5)]
        with self.engine.begin() as conn:
            conn.execute(text("""insert into parties(id,company_id,party_type,legal_name)
                values(:id,:company,'vendor','Goods supplier')"""), {"id": self.vendor, "company": self.company})
            conn.execute(text("insert into vendor_contributions(vendor_id,product_id) values(:vendor,:product)"),
                         {"vendor": self.vendor, "product": self.product_id})
            for identity, code in ((self.cgst, "CGST"), (self.sgst, "SGST"), (self.bank_gl, "BANK")):
                conn.execute(text("""insert into gl_accounts(id,company_id,code,name,account_type)
                    values(:id,:company,:code,:code,'asset')"""), {"id": identity, "company": self.company, "code": code})
            conn.execute(text("""insert into accounts(id,company_id,nickname,account_type)
                values(:id,:company,'Purchase bank','bank')"""), {"id": self.bank, "company": self.company})
            conn.execute(text("""insert into service_gl_policy_test_allowlist(company_id,reason)
                values(:company,'Owned goods test') on conflict do nothing"""), {"company": self.company})
            conn.execute(text("""insert into test_purchase_gst_payment_allowlist(company_id,reason)
                values(:company,'Owned goods payments')"""), {"company": self.company})
            conn.execute(text("update companies set gst_registered=true where id=:company"), {"company": self.company})
            conn.execute(text("update products set gst_rate=18 where id=:product"), {"product": self.product_id})
            conn.execute(text("""insert into hsn_masters(company_id,code,description,gst_rate)
                values(:company,'9999','Goods',18) on conflict do nothing"""), {"company": self.company})
        flags = {"TENALI_GENERAL_LEDGER_ENABLED": "true",
                 "TENALI_LEDGER_PURCHASES_ENABLED": "true", "TENALI_LEDGER_PURCHASE_COMPANY_IDS": str(self.company),
                 "TENALI_PURCHASE_GST_REVIEW_ENABLED": "true", "TENALI_TEST_PURCHASE_GST_ENABLED": "true",
                 "TENALI_TEST_PURCHASE_GST_COMPANY_IDS": str(self.company), "TENALI_CASH_GL_ENABLED": "true",
                 "TENALI_CASH_GL_TEST_COMPANY_IDS": str(self.company), "TENALI_TEST_PURCHASE_GST_PAYMENTS_ENABLED": "true",
                 "TENALI_TEST_PURCHASE_GST_PAYMENT_COMPANY_IDS": str(self.company)}
        setting = patch.dict(os.environ, flags)
        setting.start()
        self.addCleanup(setting.stop)
        from app.services import cash_gl
        with self.session() as db:
            cash_gl.set_mapping(db, self.company, self.bank, self.bank_gl)
        with self.engine.begin() as conn:
            conn.execute(text("update companies set cash_gl_active=true where id=:company"), {"company": self.company})

    def payload(self, treatment="recoverable_input_tax", paid="0"):
        return ProductPurchaseLedgerInput(
            purchase=PurchaseCreate(
                idempotency_key=str(uuid4()), store_id=self.source_store, vendor_party_id=self.vendor,
                purchase_date=self.day, bill_number=str(uuid4()), receipt_type="PRODUCT", received_now=True,
                amount_paid=paid, account_id=self.bank if Decimal(paid) else None,
                payment_mode="bank" if Decimal(paid) else None,
                lines=[{"product_id": self.product_id, "description": "Goods", "hsn": "9999",
                        "quantity": "2", "rate": "50", "gst_rate": "18"}],
                gst_review={"treatment": treatment, "cgst": "9", "sgst": "9", "igst": "0"},
            ),
            payable_account_id=self.liability, inventory_account_id=self.asset,
            cgst_account_id=self.cgst, sgst_account_id=self.sgst,
            confirmation="POST PURCHASE AND RECEIVE GOODS",
        )

    def create(self, payload):
        with self.session() as db:
            return product_purchase_ledger.create(db, self.company, payload)

    def test_goods_input_tax_initial_and_followup_payments_and_replay(self):
        payload = self.payload(paid="40")
        result = self.create(payload)
        self.assertEqual(result["purchase"]["receipt_status"], "RECEIVED")
        self.assertEqual(result["purchase"]["amount_paid"], Decimal("40"))
        self.assertTrue(self.create(payload)["replayed"])
        with self.session() as db:
            PurchasesService(db).add_purchase_payment(str(result["purchase"]["id"]), str(self.company),
                PurchasePaymentCreate(amount="78", account_id=self.bank, payment_mode="bank",
                                      payment_date=self.day, idempotency_key=str(uuid4())), commit=False)
            value = self.valuation.get_balance(db, self.math.Pool(self.company, self.source_store, self.product_id))
            self.assertEqual((value["quantity"], value["value"]), (Decimal("5"), Decimal("110")))
            lines = db.execute(text("""select account_id,debit,credit from gl_lines
                where company_id=:company and voucher_id=:voucher order by line_no"""),
                {"company": self.company, "voucher": result["voucher_id"]}).all()
            self.assertEqual(lines, [(self.asset, 100, 0), (self.liability, 0, 118),
                                     (self.cgst, 9, 0), (self.sgst, 9, 0)])
            payable = db.execute(text("""select sum(l.credit-l.debit) from gl_lines l join gl_vouchers v
                on v.company_id=l.company_id and v.id=l.voucher_id where l.company_id=:company
                and l.account_id=:payable and v.posted and v.source_type<>'test_inventory_transfer_opening'"""),
                {"company": self.company, "payable": self.liability}).scalar_one()
            self.assertEqual(payable, 0)

    def test_nonrecoverable_tax_is_inventory_cost_not_input_tax(self):
        result = self.create(self.payload("nonrecoverable_cost"))
        with self.session() as db:
            value = self.valuation.get_balance(db, self.math.Pool(self.company, self.source_store, self.product_id))
            self.assertEqual(value["value"], Decimal("128"))
            self.assertEqual(db.execute(text("""select count(*) from gl_lines
                where company_id=:company and voucher_id=:id"""),
                {"company": self.company, "id": result["voucher_id"]}).scalar_one(), 2)

    def test_variant_lines_create_zero_openings_and_separate_valued_receipts(self):
        _, product = self.product()
        variants = [uuid4(), uuid4()]
        with self.engine.begin() as conn:
            conn.execute(text("update products set hsn_code='9999',gst_rate=18 where id=:id"), {"id": product})
            for variant in variants:
                conn.execute(text("""insert into product_variants(id,product_id,variant_name)
                    values(:id,:product,:name)"""), {"id": variant, "product": product, "name": str(variant)})
                conn.execute(text("""insert into vendor_contributions(vendor_id,product_id,variant_id)
                    values(:vendor,:product,:variant)"""),
                    {"vendor": self.vendor, "product": product, "variant": variant})
        data = self.payload().model_dump()
        data["purchase"]["lines"] = [{"product_id": product, "variant_id": variant, "hsn": "9999",
            "description": "Variant", "quantity": "1", "rate": "50", "gst_rate": "18"} for variant in variants]
        self.create(ProductPurchaseLedgerInput.model_validate(data))
        with self.session() as db:
            rows = db.execute(text("""select variant_id,after_quantity,after_value,pool_sequence
                from inventory_valuation_events where company_id=:company and product_id=:product and kind='RECEIPT'"""),
                {"company": self.company, "product": product}).all()
            self.assertCountEqual([tuple(row) for row in rows], [(variant, 1, 50, 2) for variant in variants])

    def test_initial_payment_failure_rolls_back_purchase_stock_and_voucher(self):
        with patch.dict(os.environ, {"TENALI_TEST_PURCHASE_GST_PAYMENTS_ENABLED": "false"}):
            with self.assertRaises(HTTPException):
                self.create(self.payload(paid="40"))
        with self.session() as db:
            self.assertEqual(db.execute(text("select count(*) from purchases where company_id=:company"),
                                       {"company": self.company}).scalar_one(), 0)
            balance = self.valuation.get_balance(db, self.math.Pool(self.company, self.source_store, self.product_id))
            self.assertEqual((balance["quantity"], balance["value"]), (3, 10))

    def test_changed_mapping_and_unvalued_stock_fail_without_partial_purchase(self):
        payload = self.payload()
        self.create(payload)
        changed = payload.model_copy(update={"cgst_account_id": self.bank_gl})
        with self.assertRaises(DBAPIError):
            self.create(changed)
        with self.engine.begin() as conn:
            conn.execute(text("""update stock_balances set quantity=99 where company_id=:company
                and store_id=:store and product_id=:product"""),
                {"company": self.company, "store": self.source_store, "product": self.product_id})
        before = None
        with self.engine.connect() as conn:
            before = conn.execute(text("select count(*) from purchases where company_id=:company"),
                                  {"company": self.company}).scalar_one()
        with self.assertRaises(DBAPIError):
            self.create(self.payload())
        with self.engine.connect() as conn:
            self.assertEqual(conn.execute(text("select count(*) from purchases where company_id=:company"),
                {"company": self.company}).scalar_one(), before)

    def test_accountant_can_post_but_goods_cannot_be_cancelled_without_valuation_return(self):
        with self.engine.begin() as conn:
            conn.execute(text("update tenant_memberships set role='accountant' where company_id=:c and user_id=:u"),
                         {"c": self.company, "u": self.owner})
        with self.session() as db:
            db.info["tenant_context"]["role"] = "accountant"
            result = product_purchase_ledger.create(db, self.company, self.payload(paid="40"))
            from app.services.general_ledger_interface import test_purchase_gst_activity
            report = test_purchase_gst_activity(db, str(self.company), self.day, self.day)
            self.assertEqual((report["inventory"], report["expense"]), (100, 0))
        with self.session() as db:
            db.info["tenant_context"]["role"] = "accountant"
            with self.assertRaises(DBAPIError), db.begin_nested():
                db.execute(text("update purchases set status='CANCELLED' where company_id=:c and id=:id"),
                           {"c": self.company, "id": result["purchase"]["id"]})
        with patch.dict(os.environ, {"TENALI_LEDGER_PURCHASES_ENABLED": "false"}):
            with self.assertRaises(HTTPException) as failure:
                self.create(self.payload())
            self.assertEqual(failure.exception.status_code, 404)
