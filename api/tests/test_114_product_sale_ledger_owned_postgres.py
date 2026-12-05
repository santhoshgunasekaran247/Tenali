"""Atomic goods sale posting with stock issue, COGS and linked collection on a runner-owned database."""

import os
import unittest
from decimal import Decimal
from unittest.mock import patch
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

import test_102_inventory_transfer_valuation_owned_postgres as support
from app.schemas.billing import InvoiceCreate
from app.schemas.general_ledger_http import ProductSaleLedgerInput
from app.services import product_sale_ledger


@unittest.skipUnless(os.environ.get("BORROWING_GL_TEST_URL"), "Use the isolated PostgreSQL runner")
class ProductSaleLedgerTests(unittest.TestCase):
    revision_target = "114_product_sale_ledger"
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
        self.customer, self.receivable_gl, self.revenue, self.cgst, self.sgst, self.cogs = [uuid4() for _ in range(6)]
        self.bank, self.bank_gl = uuid4(), uuid4()
        with self.engine.begin() as conn:
            conn.execute(text("""insert into parties(id,company_id,party_type,legal_name,address)
                values(:id,:company,'customer','Goods buyer','2 Buyer Road')"""),
                {"id": self.customer, "company": self.company})
            for identity, code, kind in ((self.receivable_gl, "AR", "asset"), (self.revenue, "SALES", "income"),
                                         (self.cgst, "CGST-OUT", "liability"), (self.sgst, "SGST-OUT", "liability"),
                                         (self.cogs, "COGS", "expense"), (self.bank_gl, "BANK", "asset")):
                conn.execute(text("""insert into gl_accounts(id,company_id,code,name,account_type)
                    values(:id,:company,:code,:code,:kind)"""),
                    {"id": identity, "company": self.company, "code": code, "kind": kind})
            conn.execute(text("""insert into accounts(id,company_id,nickname,account_type)
                values(:id,:company,'Sales bank','bank')"""), {"id": self.bank, "company": self.company})
            conn.execute(text("""insert into service_gl_policy_test_allowlist(company_id,reason)
                values(:company,'Owned goods sale test') on conflict do nothing"""), {"company": self.company})
            conn.execute(text("""insert into test_gst_collection_allowlist(company_id,reason)
                values(:company,'Owned goods collections')"""), {"company": self.company})
            conn.execute(text("""update companies set gst_registered=true,gst_number='29ABCDE1234F1Z5',
                address='1 Seller Street' where id=:company"""), {"company": self.company})
            conn.execute(text("update products set gst_rate=18,hsn_code='9999' where id=:product"),
                         {"product": self.product_id})
            conn.execute(text("""insert into hsn_masters(company_id,code,description,gst_rate)
                values(:company,'9999','Goods',18) on conflict do nothing"""), {"company": self.company})
        company = str(self.company)
        flags = {"TENALI_GENERAL_LEDGER_ENABLED": "true", "TENALI_LEDGER_SALES_ENABLED": "true",
                 "TENALI_LEDGER_SALES_COMPANY_IDS": company, "TENALI_CASH_GL_ENABLED": "true",
                 "TENALI_CASH_GL_TEST_COMPANY_IDS": company, "TENALI_TEST_SALES_GST_ENABLED": "true",
                 "TENALI_TEST_SALES_GST_COMPANY_IDS": company, "TENALI_TEST_GST_COLLECTION_ENABLED": "true",
                 "TENALI_TEST_GST_COLLECTION_COMPANY_IDS": company}
        setting = patch.dict(os.environ, flags)
        setting.start()
        self.addCleanup(setting.stop)
        from app.services import cash_gl
        with self.session() as db:
            cash_gl.set_mapping(db, self.company, self.bank, self.bank_gl)
            self.set_proof(db, self.proof(db, self.cookie))
            self.mapping = db.execute(text("""insert into sales_gst_mapping_reviews
                (company_id,receivable_account_id,revenue_account_id,cgst_account_id,sgst_account_id,reviewed_by,notes)
                values(:company,:ar,:revenue,:cgst,:sgst,:reviewer,'Goods sales') returning id"""),
                {"company": self.company, "ar": self.receivable_gl, "revenue": self.revenue,
                 "cgst": self.cgst, "sgst": self.sgst, "reviewer": self.owner}).scalar_one()
        with self.engine.begin() as conn:
            conn.execute(text("update companies set cash_gl_active=true where id=:company"), {"company": self.company})

    def payload(self, quantity="2", received="0"):
        paid = Decimal(received)
        return ProductSaleLedgerInput(
            invoice=InvoiceCreate(
                idempotency_key=str(uuid4()), store_id=self.source_store, customer_party_id=self.customer,
                invoice_date=self.day, place_of_supply="29 - Karnataka", amount_received=paid,
                account_id=self.bank if paid else None, payment_mode="bank" if paid else None,
                lines=[{"product_id": self.product_id, "description": "Goods", "hsn": "9999",
                        "quantity": quantity, "rate": "59", "gst_rate": "18", "price_includes_gst": True}],
            ),
            mapping_id=self.mapping, inventory_account_id=self.asset, cogs_account_id=self.cogs,
            confirmation="POST SALE AND ISSUE GOODS",
        )

    def create(self, payload):
        with self.session() as db:
            return product_sale_ledger.create(db, self.company, payload)

    def test_sale_issues_weighted_cost_posts_gst_and_collects_once(self):
        payload = self.payload(received="50")
        result = self.create(payload)
        self.assertEqual(result["cost_of_goods"], Decimal("6.67"))
        self.assertEqual((result["invoice"]["amount_received"], result["invoice"]["collection_status"]),
                         (Decimal("50"), "PARTIAL"))
        self.assertTrue(self.create(payload)["replayed"])
        with self.session() as db:
            value = self.valuation.get_balance(db, self.math.Pool(self.company, self.source_store, self.product_id))
            self.assertEqual((value["quantity"], value["value"]), (Decimal("1"), Decimal("3.33")))
            lines = db.execute(text("""select account_id,debit,credit from gl_lines
                where company_id=:company and voucher_id=:voucher order by line_no"""),
                {"company": self.company, "voucher": result["voucher_id"]}).all()
            self.assertEqual(lines, [(self.receivable_gl, 118, 0), (self.revenue, 0, 100), (self.cgst, 0, 9),
                                     (self.sgst, 0, 9), (self.cogs, Decimal("6.67"), 0),
                                     (self.asset, 0, Decimal("6.67"))])
            receivable = db.execute(text("""select sum(l.debit-l.credit) from gl_lines l join gl_vouchers v
                on v.company_id=l.company_id and v.id=l.voucher_id
                where l.company_id=:company and l.account_id=:ar and v.posted"""),
                {"company": self.company, "ar": self.receivable_gl}).scalar_one()
            self.assertEqual(receivable, 68)
            self.assertEqual(db.execute(text("""select count(*) from stock_movements where company_id=:company
                and reference_type='invoice' and reference_id=:id"""),
                {"company": self.company, "id": result["invoice"]["id"]}).scalar_one(), 1)

    def test_insufficient_valued_stock_rolls_back_the_whole_invoice(self):
        with self.assertRaises(DBAPIError):
            self.create(self.payload(quantity="4"))
        with self.engine.connect() as conn:
            self.assertEqual(conn.execute(text("select count(*) from invoices where company_id=:company"),
                                          {"company": self.company}).scalar_one(), 0)

    def test_ledger_sale_cannot_be_cancelled_or_reversed_without_goods_return(self):
        result = self.create(self.payload())
        with self.session() as db:
            with self.assertRaises(DBAPIError), db.begin_nested():
                db.execute(text("update invoices set status='CANCELLED' where company_id=:c and id=:id"),
                           {"c": self.company, "id": result["invoice"]["id"]})
        with patch.dict(os.environ, {"TENALI_LEDGER_SALES_ENABLED": "false"}):
            with self.assertRaises(HTTPException) as failure:
                self.create(self.payload())
            self.assertEqual(failure.exception.status_code, 404)
