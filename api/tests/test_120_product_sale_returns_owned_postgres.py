"""120: valued sales returns with a cash-ledger refund; use the disposable PostgreSQL runner."""
import os
import unittest
from decimal import Decimal
from uuid import uuid4

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from app.schemas.general_ledger_http import ProductSaleReturnInput
from app.services import product_sale_ledger
import test_114_product_sale_ledger_owned_postgres as base


@unittest.skipUnless(os.environ.get("BORROWING_GL_TEST_URL"), "Use the isolated PostgreSQL runner")
class ProductSaleReturnTests(base.ProductSaleLedgerTests):
    revision_target = "120_product_sale_returns"

    def sale_return(self, invoice_id, quantity="1", key=None):
        payload = ProductSaleReturnInput(
            request_key=key or str(uuid4()), invoice_id=invoice_id, lines=[{"line": 1, "quantity": quantity}],
            refund_account_id=self.bank, reason="Customer returned goods", confirmation="RETURN GOODS AND REFUND")
        with self.session() as db:
            result = product_sale_ledger.return_sale(db, self.company, payload)
            db.commit()
        return result

    def balance(self, account):
        with self.engine.connect() as conn:
            return conn.execute(text("""select coalesce(sum(l.debit-l.credit),0) from gl_lines l join gl_vouchers v
                on v.company_id=l.company_id and v.id=l.voucher_id where l.company_id=:company
                and l.account_id=:account and v.posted"""), {"company": self.company, "account": account}).scalar_one()

    def pool(self):
        with self.session() as db:
            value = self.valuation.get_balance(db, self.math.Pool(self.company, self.source_store, self.product_id))
        return value["quantity"], value["value"]

    def test_partial_then_final_return_restores_stock_revenue_gst_and_refunds(self):
        sale = self.create(self.payload(quantity="2", received="118"))
        invoice = sale["invoice"]["id"]
        key = str(uuid4())
        first = self.sale_return(invoice, key=key)
        self.assertEqual((first["total"], first["cost_of_goods"]), (Decimal("59.00"), Decimal("3.34")))
        self.assertTrue(self.sale_return(invoice, key=key)["replayed"])
        self.assertEqual(self.pool(), (Decimal("2"), Decimal("6.67")))
        second = self.sale_return(invoice)
        self.assertEqual((second["total"], second["cost_of_goods"]), (Decimal("59.00"), Decimal("3.33")))
        self.assertEqual(self.pool(), (Decimal("3"), Decimal("10.00")))
        self.assertEqual(self.balance(self.receivable_gl), 0)
        self.assertEqual(self.balance(self.revenue), 0)
        self.assertEqual(self.balance(self.cgst), 0)
        self.assertEqual(self.balance(self.cogs), 0)
        self.assertEqual(self.balance(self.bank_gl), 0)
        with self.assertRaises(DBAPIError):
            self.sale_return(invoice)
        with self.session() as db:
            rows = product_sale_ledger.returnable_sales(db, self.company)
            listed = product_sale_ledger.list_returns(db, self.company)
            stock = db.execute(text("""select count(*) from stock_movements where company_id=:company
                and reference_type='sale_return' and movement_type='ADJUSTMENT_IN'"""),
                {"company": self.company}).scalar_one()
        self.assertEqual(rows[0]["lines"][0]["returnable"], Decimal("0"))
        self.assertEqual(len(listed), 2)
        self.assertEqual(stock, 2)

    def test_unpaid_sale_cannot_be_returned_and_returns_cannot_be_reversed(self):
        unpaid = self.create(self.payload(quantity="1"))
        with self.assertRaises(DBAPIError):
            self.sale_return(unpaid["invoice"]["id"])
        paid = self.create(self.payload(quantity="1", received="59"))
        done = self.sale_return(paid["invoice"]["id"])
        with self.assertRaises(DBAPIError), self.engine.begin() as conn:
            conn.execute(text("""insert into gl_vouchers(company_id,voucher_date,description,source_type,source_id,
                payload_hash,reversal_of) values(:company,current_date,'undo','manual','undo-return',
                repeat('a',64),:voucher)"""), {"company": self.company, "voucher": done["voucher_id"]})


if __name__ == "__main__":
    unittest.main()
