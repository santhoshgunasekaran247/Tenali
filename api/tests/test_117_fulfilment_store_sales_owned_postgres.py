"""Ledger goods sales billed from an online store, issued from its fulfilment store, with service lines."""

import os
import unittest
from decimal import Decimal
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import text

from app.schemas.billing import InvoiceCreate
from app.services import product_sale_ledger
import test_114_product_sale_ledger_owned_postgres as base


@unittest.skipUnless(os.environ.get("BORROWING_GL_TEST_URL"), "Use the isolated PostgreSQL runner")
class FulfilmentStoreSaleTests(base.ProductSaleLedgerTests):
    revision_target = "117_fulfilment_store_sales"

    def setUp(self):
        super().setUp()
        self.online = uuid4()
        with self.engine.begin() as conn:
            conn.execute(text("""insert into stores(id,company_id,code,name,kind,holds_stock,is_default,fulfilment_store_id)
                values(:id,:company,'WEB','Online store','online',false,false,:source)"""),
                {"id": self.online, "company": self.company, "source": self.source_store})
            conn.execute(text("""insert into hsn_masters(company_id,code,description,gst_rate)
                values(:company,'9965','Shipping',18) on conflict do nothing"""), {"company": self.company})

    def online_invoice(self, goods=True):
        lines = [{"description": "Shipping", "hsn": "9965", "quantity": "1", "rate": "59",
                  "gst_rate": "18", "price_includes_gst": True}]
        if goods:
            lines.insert(0, {"product_id": self.product_id, "description": "Goods", "hsn": "9999",
                             "quantity": "1", "rate": "59", "gst_rate": "18", "price_includes_gst": True})
        return InvoiceCreate(idempotency_key=str(uuid4()), store_id=self.online, customer_party_id=self.customer,
                             invoice_date=self.day, place_of_supply="29 - Karnataka", lines=lines)

    def test_online_sale_issues_from_fulfilment_store_and_books_shipping_as_revenue(self):
        payload = self.payload().model_copy(update={"invoice": self.online_invoice()})
        result = self.create(payload)
        self.assertEqual(result["cost_of_goods"], Decimal("3.33"))
        self.assertEqual(str(result["invoice"]["store_id"]), str(self.online))
        with self.session() as db:
            value = self.valuation.get_balance(db, self.math.Pool(self.company, self.source_store, self.product_id))
            self.assertEqual((value["quantity"], value["value"]), (Decimal("2"), Decimal("6.67")))
            lines = db.execute(text("""select account_id,debit,credit from gl_lines
                where company_id=:company and voucher_id=:voucher order by line_no"""),
                {"company": self.company, "voucher": result["voucher_id"]}).all()
            self.assertEqual(lines, [(self.receivable_gl, 118, 0), (self.revenue, 0, 100), (self.cgst, 0, 9),
                                     (self.sgst, 0, 9), (self.cogs, Decimal("3.33"), 0),
                                     (self.asset, 0, Decimal("3.33"))])
            moved = db.execute(text("""select store_id from stock_movements where company_id=:company
                and reference_type='invoice' and reference_id=:id"""),
                {"company": self.company, "id": result["invoice"]["id"]}).scalars().all()
            self.assertEqual(moved, [self.source_store])

    def test_service_only_sale_is_refused(self):
        payload = self.payload().model_copy(update={"invoice": self.online_invoice(goods=False)})
        with self.assertRaises(HTTPException) as failure:
            self.create(payload)
        self.assertEqual(failure.exception.status_code, 422)

    def test_defaults_post_an_order_sale_without_choosing_ledgers(self):
        with self.session() as db:
            with self.assertRaises(HTTPException) as missing:
                product_sale_ledger.create_with_defaults(db, self.company, self.online_invoice())
            self.assertEqual(missing.exception.status_code, 409)
            with self.assertRaises(HTTPException) as wrong:
                product_sale_ledger.set_defaults(db, self.company, self.mapping, self.asset, self.revenue)
            self.assertEqual(wrong.exception.status_code, 422)
            saved = product_sale_ledger.set_defaults(db, self.company, self.mapping, self.asset, self.cogs)
            self.assertEqual((saved["cogs_account_id"], saved["inventory_account_id"]), (self.cogs, self.asset))
            self.assertTrue(product_sale_ledger.ledger_goods_active(db, str(self.company)))
            db.commit()
        with self.session() as db:
            result = product_sale_ledger.create_with_defaults(db, self.company, self.online_invoice())
            db.commit()
        self.assertEqual(result["cost_of_goods"], Decimal("3.33"))


if __name__ == "__main__":
    unittest.main()
