"""Operational stock isolation on an owned cluster; not a valuation or GL test."""
from datetime import date
from decimal import Decimal
import os
import unittest
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import text

import test_borrowing_gl_review_postgres as support


@unittest.skipUnless(os.environ.get("BORROWING_GL_TEST_URL"), "Use the owned isolated PostgreSQL runner")
class ThreeTenantStockOwnedPostgresTests(unittest.TestCase):
    revision_target = "085_inventory_runtime_fence"
    session = support.BorrowingGLReviewPostgresTests.session

    @classmethod
    def setUpClass(cls):
        support.BorrowingGLReviewPostgresTests.setUpClass.__func__(cls)

    @classmethod
    def tearDownClass(cls):
        support.BorrowingGLReviewPostgresTests.tearDownClass.__func__(cls)

    def setUp(self):
        support.BorrowingGLReviewPostgresTests.setUp(self)
        third, second_owner, third_owner = uuid4(), uuid4(), uuid4()
        self.tenants = [
            {"company": self.company, "owner": self.owner, "opening": 10, "out": 1, "transfer_qty": 3},
            {"company": self.other, "owner": second_owner, "opening": 20, "out": 2, "transfer_qty": 4},
            {"company": third, "owner": third_owner, "opening": 30, "out": 3, "transfer_qty": 5},
        ]
        with self.engine.begin() as conn:
            conn.execute(text("insert into companies(id,company_name) values(:id,'Synthetic stock tenant')"),
                         {"id": third})
            for item in self.tenants:
                company, owner = item["company"], item["owner"]
                if company != self.company:
                    conn.execute(text("""insert into tenant_users(id,company_id,email,display_name,password_hash)
                        values(:id,:company,:email,'Synthetic owner','test')"""),
                        {"id": owner, "company": company, "email": f"{owner}@example.invalid"})
                    conn.execute(text("""insert into tenant_memberships(company_id,user_id,role,is_active)
                        values(:company,:owner,'owner',true)"""), {"company": company, "owner": owner})
                    conn.execute(text("""insert into stores(company_id,code,name,kind,holds_stock,is_default)
                        values(:company,'MAIN','Main','offline',true,true)"""), {"company": company})
                item["source"] = conn.execute(text("select id from stores where company_id=:company and is_default"),
                                              {"company": company}).scalar_one()
                item["target"] = conn.execute(text("""insert into stores(company_id,code,name,kind,holds_stock)
                    values(:company,'OTHER','Other','offline',true) returning id"""),
                    {"company": company}).scalar_one()
                item["product"] = uuid4()
                conn.execute(text("""insert into products(id,company_id,portal_product_id,name)
                    values(:id,:company,:portal,'Synthetic stock item')"""),
                    {"id": item["product"], "company": company, "portal": str(item["product"])})

    def payload(self, item):
        from app.schemas.inventory import StockTransferCreate, StockTransferLine
        return StockTransferCreate(from_store_id=item["source"], to_store_id=item["target"],
            transfer_date=date.today(), notes="Synthetic transfer", idempotency_key=str(uuid4()),
            lines=[StockTransferLine(product_id=item["product"], quantity=Decimal(item["transfer_qty"]))])

    def adjust(self, service, item, direction, quantity):
        from app.schemas.inventory import StockAdjustment
        service.adjust_stock(str(item["product"]), StockAdjustment(
            direction=direction, quantity=Decimal(quantity), store_id=item["source"], notes="Synthetic adjustment"),
            commit=False)

    def assert_state(self, db, item, source, target, movements, transfers):
        balances = db.execute(text("""select store_id,quantity from stock_balances
            where company_id=:company and product_id=:product"""),
            {"company": item["company"], "product": item["product"]}).all()
        expected = [(item["source"], Decimal(source))]
        if target is not None:
            expected.append((item["target"], Decimal(target)))
        self.assertCountEqual(balances, expected)
        self.assertEqual(db.execute(text("select count(*) from stock_movements")).scalar_one(), movements)
        self.assertEqual(db.execute(text("select count(*) from stock_transfers")).scalar_one(), transfers)

    def test_three_tenant_stock_roundtrip_isolation_and_closed_period(self):
        from app.services.inventory_service import InventoryService

        for item in self.tenants:
            with self.session(item["company"], item["owner"]) as db:
                service = InventoryService(db, str(item["company"]))
                self.adjust(service, item, "IN", item["opening"])
                self.adjust(service, item, "OUT", item["out"])
                item["original"] = service.transfer_stock(self.payload(item), commit=False)["id"]
                self.assert_state(db, item, item["opening"] - item["out"] - item["transfer_qty"],
                                  item["transfer_qty"], 4, 1)

        for item in self.tenants:
            with self.session(item["company"], item["owner"]) as db:
                service = InventoryService(db, str(item["company"]))
                for other in self.tenants:
                    if other is item:
                        continue
                    for table, key in (("stock_balances", "product"), ("stock_movements", "product"),
                                       ("stock_transfers", "original")):
                        column = "id" if table == "stock_transfers" else "product_id"
                        self.assertEqual(db.execute(text(f"select count(*) from {table} where {column}=:id"),
                                                    {"id": other[key]}).scalar_one(), 0)
                    with self.assertRaises(HTTPException) as error:
                        service.reverse_transfer(str(other["original"]), "Cross-tenant attempt", commit=False)
                    self.assertEqual(error.exception.status_code, 404)
                    with self.assertRaises(HTTPException) as error:
                        self.adjust(service, other, "IN", 1)
                    self.assertEqual(error.exception.status_code, 404)
                    with self.assertRaises(HTTPException) as error:
                        service.transfer_stock(self.payload(item).model_copy(
                            update={"to_store_id": other["target"]}), commit=False)
                    self.assertEqual(error.exception.status_code, 404)
                    updated = db.execute(text("""update stock_balances set quantity=quantity+1
                        where product_id=:product"""), {"product": other["product"]})
                    self.assertEqual(updated.rowcount, 0)
                with self.assertRaises(HTTPException) as error:
                    self.adjust(service, item, "OUT", 999)
                self.assertEqual(error.exception.status_code, 422)
                self.assert_state(db, item, item["opening"] - item["out"] - item["transfer_qty"],
                                  item["transfer_qty"], 4, 1)

        closed = self.tenants[0]
        with self.engine.begin() as conn:
            conn.execute(text("""insert into accounting_period_locks(company_id,period_start,period_end,is_active)
                values(:company,:day,:day,true)"""), {"company": closed["company"], "day": date.today()})
        with self.session(closed["company"], closed["owner"]) as db:
            service = InventoryService(db, str(closed["company"]))
            for operation in (
                lambda: self.adjust(service, closed, "IN", 1),
                lambda: service.transfer_stock(self.payload(closed), commit=False),
                lambda: service.reverse_transfer(str(closed["original"]), "Closed reversal", commit=False),
            ):
                with self.assertRaises(HTTPException) as error:
                    operation()
                self.assertEqual(error.exception.status_code, 422)
            self.assert_state(db, closed, 6, 3, 4, 1)
            self.assertIsNone(service.transfer_detail(str(closed["original"]))["reversed_by_transfer_id"])

        for item in self.tenants[1:]:
            with self.session(item["company"], item["owner"]) as db:
                service = InventoryService(db, str(item["company"]))
                reversal = service.reverse_transfer(str(item["original"]), "Synthetic reversal", commit=False)
                self.assertEqual(str(reversal["reversal_of_transfer_id"]), str(item["original"]))
                self.assert_state(db, item, item["opening"] - item["out"], 0, 6, 2)

        with self.engine.begin() as conn:
            conn.execute(text("update accounting_period_locks set is_active=false where company_id=:company"),
                         {"company": closed["company"]})
        with self.session(closed["company"], closed["owner"]) as db:
            service = InventoryService(db, str(closed["company"]))
            reversal = service.reverse_transfer(str(closed["original"]), "Synthetic reversal", commit=False)
            self.assertEqual(str(reversal["reversal_of_transfer_id"]), str(closed["original"]))
            self.assert_state(db, closed, 9, 0, 6, 2)

        for item in self.tenants:
            with self.session(item["company"], item["owner"]) as db:
                service = InventoryService(db, str(item["company"]))
                with self.assertRaises(HTTPException) as error:
                    service.reverse_transfer(str(item["original"]), "Duplicate", commit=False)
                self.assertEqual(error.exception.status_code, 422)
                self.assert_state(db, item, item["opening"] - item["out"], 0, 6, 2)
                rows = db.execute(text("""select movement_type,quantity from stock_movements
                    where product_id=:product"""), {"product": item["product"]}).all()
                self.assertCountEqual(rows, [
                    ("ADJUSTMENT_IN", Decimal(item["opening"])),
                    ("ADJUSTMENT_OUT", Decimal(item["out"])),
                    ("TRANSFER_OUT", Decimal(item["transfer_qty"])),
                    ("TRANSFER_IN", Decimal(item["transfer_qty"])),
                    ("TRANSFER_OUT", Decimal(item["transfer_qty"])),
                    ("TRANSFER_IN", Decimal(item["transfer_qty"])),
                ])
