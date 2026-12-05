"""Verify the stock fence migration round trip on a disposable cluster."""
import os
import unittest
from uuid import uuid4

from sqlalchemy import text

import test_borrowing_gl_review_postgres as support


@unittest.skipUnless(os.environ.get("BORROWING_GL_TEST_URL"), "Use the isolated PostgreSQL runner")
class InventoryRuntimeFenceMigrationTests(unittest.TestCase):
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

    def test_downgrade_and_reupgrade_preserve_stock_and_restore_fence(self):
        from alembic import command
        from alembic.config import Config
        from sqlalchemy.exc import DBAPIError
        from sqlalchemy.orm import Session

        product = uuid4()
        with self.engine.begin() as conn:
            store = conn.execute(text("select id from stores where company_id=:company and is_default"),
                                 {"company": self.company}).scalar_one()
            conn.execute(text("""insert into products(id,company_id,portal_product_id,name)
                values(:id,:company,:portal,'Migration test product')"""),
                {"id": product, "company": self.company, "portal": str(product)})
            conn.execute(text("""insert into stock_balances(company_id,store_id,product_id,quantity)
                values(:company,:store,:product,2)"""),
                {"company": self.company, "store": store, "product": product})

        cfg = Config(str(support.ROOT / "api" / "alembic.ini"))
        cfg.set_main_option("script_location", str(support.ROOT / "api" / "alembic"))
        try:
            command.downgrade(cfg, "084_purchase_gl_payments")
            with self.engine.connect() as conn:
                self.assertEqual(conn.execute(text("select version_num from alembic_version")).scalar_one(),
                                 "084_purchase_gl_payments")
                self.assertEqual(conn.execute(text("""select count(*) from pg_trigger
                    where tgname in ('inventory_balance_period_lock','inventory_movement_period_lock')
                    and not tgisinternal""")).scalar_one(), 0)
                self.assertEqual(conn.execute(text("""select quantity from stock_balances
                    where company_id=:company and store_id=:store and product_id=:product"""),
                    {"company": self.company, "store": store, "product": product}).scalar_one(), 2)
        finally:
            command.upgrade(cfg, "085_inventory_runtime_fence")

        with self.engine.connect() as conn:
            self.assertEqual(conn.execute(text("""select count(*) from pg_trigger
                where tgname in ('inventory_balance_period_lock','inventory_movement_period_lock')
                and not tgisinternal""")).scalar_one(), 2)
        with self.assertRaises(DBAPIError) as error:
            with Session(self.engine) as db:
                db.connection(execution_options={"isolation_level": "REPEATABLE READ"})
                db.execute(text("set local role tenali_runtime"))
                db.execute(text("select set_config('app.tenant_id',:company,true)"),
                           {"company": str(self.company)})
                db.execute(text("""update stock_balances set quantity=3
                    where company_id=:company and store_id=:store and product_id=:product"""),
                    {"company": self.company, "store": store, "product": product})
        self.assertIn("READ COMMITTED", str(error.exception))
        with self.session() as db:
            self.assertEqual(db.execute(text("""select quantity from stock_balances
                where company_id=:company and store_id=:store and product_id=:product"""),
                {"company": self.company, "store": store, "product": product}).scalar_one(), 2)
