"""Empty-pool openings for transfers and ledger-posted valued stock write-offs."""

import os
import unittest
from decimal import Decimal
from unittest.mock import patch
from uuid import uuid4

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

import test_102_inventory_transfer_valuation_owned_postgres as support
from app.schemas.general_ledger_http import StockWriteoffInput
from app.services import product_sale_ledger


@unittest.skipUnless(os.environ.get("BORROWING_GL_TEST_URL"), "Use the isolated PostgreSQL runner")
class InventoryOpeningWriteoffTests(support.InventoryTransferValuationOwnedPostgresTests):
    revision_target = "115_pool_opening_writeoff"

    def setUp(self):
        super().setUp()
        self.loss = uuid4()
        self.empty_store = uuid4()
        with self.engine.begin() as conn:
            conn.execute(text("""insert into gl_accounts(id,company_id,code,name,account_type)
                values(:id,:company,'LOSS','Stock loss','expense')"""), {"id": self.loss, "company": self.company})
            conn.execute(text("""insert into stores(id,company_id,code,name,kind,holds_stock,is_default)
                values(:id,:company,'EMP','Empty branch','offline',true,false)"""),
                {"id": self.empty_store, "company": self.company})
        company = str(self.company)
        setting = patch.dict(os.environ, {"TENALI_LEDGER_SALES_ENABLED": "true",
                                          "TENALI_LEDGER_SALES_COMPANY_IDS": company})
        setting.start()
        self.addCleanup(setting.stop)

    def writeoff(self, quantity="1", key="writeoff-key-1"):
        return StockWriteoffInput(request_key=key, store_id=self.source_store, product_id=self.product_id,
                                  quantity=quantity, loss_account_id=self.loss, inventory_account_id=self.asset,
                                  reason="Damaged in store", confirmation="WRITE OFF STOCK")

    def test_transfer_to_a_never_stocked_store_opens_its_pool_at_zero(self):
        from app.services.inventory_valuation_transfer import transfer_for_company

        payload = self._payload(key="transfer-empty-store").model_copy(update={"to_store_id": self.empty_store})
        with self.session() as db:
            transfer_for_company(self._service(db), payload)
        with self.session() as db:
            self.assertEqual(self._value(db, self.empty_store), (Decimal("1"), Decimal("3.33")))
            self.assertEqual(self._value(db, self.source_store), (Decimal("2"), Decimal("6.67")))
        self.assertEqual(self._stock(self.empty_store), 1)

    def test_runtime_cannot_open_a_pool_that_already_holds_unvalued_stock(self):
        with self.engine.begin() as conn:
            conn.execute(text("""insert into stock_balances(company_id,store_id,product_id,quantity)
                values(:company,:store,:product,2)"""),
                {"company": self.company, "store": self.empty_store, "product": self.product_id})
        with self.session() as db:
            with self.assertRaises(DBAPIError):
                db.execute(text("select public.open_empty_inventory_pool(:c,:s,:p,null,current_date)"),
                           {"c": self.company, "s": self.empty_store, "p": self.product_id})

    def test_writeoff_issues_weighted_cost_to_stock_loss_once(self):
        with self.session() as db:
            result = product_sale_ledger.write_off(db, self.company, self.writeoff())
            db.commit()
        with self.session() as db:
            self.assertTrue(product_sale_ledger.write_off(db, self.company, self.writeoff())["replayed"])
            self.assertEqual(self._value(db, self.source_store), (Decimal("2"), Decimal("6.67")))
            lines = db.execute(text("""select account_id,debit,credit from gl_lines
                where company_id=:company and voucher_id=:voucher order by line_no"""),
                {"company": self.company, "voucher": result["voucher_id"]}).all()
            self.assertEqual(lines, [(self.loss, Decimal("3.33"), 0), (self.asset, 0, Decimal("3.33"))])
        self.assertEqual(self._stock(self.source_store), 2)
        with self.session() as db:
            with self.assertRaises(DBAPIError):
                product_sale_ledger.write_off(db, self.company, self.writeoff(quantity="5", key="writeoff-key-2"))
