"""Checkout policy reads on the runner-owned disposable PostgreSQL cluster."""
from decimal import Decimal
import os
import unittest
from unittest.mock import patch
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import text

import test_borrowing_gl_review_postgres as support
import test_order_credentials_scope_owned_postgres as order_support


@unittest.skipUnless(os.environ.get("BORROWING_GL_TEST_URL"), "Use the owned PostgreSQL runner")
class CheckoutPolicyScopeTests(unittest.TestCase):
    revision_target = "086_legacy_return_fence"
    session = support.BorrowingGLReviewPostgresTests.session
    setUpClass = classmethod(support.BorrowingGLReviewPostgresTests.setUpClass.__func__)
    tearDownClass = classmethod(support.BorrowingGLReviewPostgresTests.tearDownClass.__func__)
    restrict_order_reads = order_support.OrderCredentialScopeTests.restrict_order_reads

    def setUp(self):
        self.company, self.other, self.owner = uuid4(), uuid4(), uuid4()
        self.product = uuid4()
        with self.engine.begin() as conn:
            conn.execute(text("insert into companies(id,company_name) values(:a,'Checkout tenant'),(:b,'Other tenant')"),
                         {"a": self.company, "b": self.other})
            conn.execute(text("""insert into tenant_users(id,company_id,email,display_name,password_hash)
                values(:id,:company,:email,'Test owner','test')"""),
                {"id": self.owner, "company": self.company, "email": f"{self.owner}@example.invalid"})
            conn.execute(text("""insert into tenant_memberships(company_id,user_id,role,is_active)
                values(:company,:user,'owner',true)"""), {"company": self.company, "user": self.owner})
            conn.execute(text("""insert into stores(company_id,code,name,kind,holds_stock,is_default)
                values(:company,'MAIN','Main','offline',true,true)"""), {"company": self.company})
            self.store = conn.execute(text("select id from stores where company_id=:company and is_default"),
                                      {"company": self.company}).scalar_one()
            conn.execute(text("update companies set gst_registered=false where id=:company"),
                         {"company": self.company})
            conn.execute(text("""insert into stores(company_id,code,name,kind,holds_stock,fulfilment_store_id)
                values(:company,'WEB','Online','online',false,:store)"""),
                {"company": self.company, "store": self.store})
            conn.execute(text("""insert into products
                (id,company_id,portal_product_id,name,mrp,selling_price,pricing_mode,catalog_visible)
                values(:product,:company,:code,'Synthetic product',200,100,'price',true)"""),
                {"product": self.product, "company": self.company, "code": uuid4().hex})
            conn.execute(text("""insert into stock_balances(company_id,store_id,product_id,quantity)
                values(:company,:store,:product,5)"""),
                {"company": self.company, "store": self.store, "product": self.product})
            conn.execute(text("""insert into checkout_settings
                (company_id,enabled,credentials,shipping_paise,pickup_location)
                values(:company,true,'synthetic ciphertext',500,'Synthetic pickup')"""),
                {"company": self.company})
            conn.execute(text("""insert into checkout_settings
                (company_id,enabled,credentials,shipping_paise,pickup_location)
                values(:company,true,'other ciphertext',900,'Other pickup')"""),
                {"company": self.other})

    def payload(self):
        from app.schemas.checkout import CheckoutInput
        return CheckoutInput(request_key=uuid4(), items=[{"product_id": self.product, "quantity": 2}],
                             address={"name": "Synthetic", "phone": "9876543210",
                                      "address": "Synthetic address", "city": "Bengaluru",
                                      "state": "Karnataka", "pincode": "560001"})

    def test_quote_uses_scoped_policy_without_credential_access(self):
        from app.api.routes import shop
        with self.session() as db:
            self.assertFalse(db.execute(text("""select has_column_privilege(current_user,
                'checkout_settings','credentials','select')""")).scalar_one())
            result = shop.quote(self.payload(), {"id": self.company}, {"id": uuid4()}, db)
            self.assertEqual((result["subtotal_paise"], result["shipping_paise"], result["total_paise"]),
                             (Decimal("20000"), 500, Decimal("20500")))

    def test_quote_rejects_disabled_missing_and_other_tenant_policy(self):
        from app.api.routes import shop
        for action in ("disable", "delete"):
            with self.engine.begin() as conn:
                statement = ("update checkout_settings set enabled=false where company_id=:company"
                             if action == "disable" else "delete from checkout_settings where company_id=:company")
                conn.execute(text(statement), {"company": self.company})
            with self.session() as db, self.assertRaises(HTTPException) as error:
                shop.quote(self.payload(), {"id": self.company}, {"id": uuid4()}, db)
            self.assertEqual((error.exception.status_code, error.exception.detail),
                             (409, "Online checkout is not enabled for this store"))
        with self.session() as db, self.assertRaises(HTTPException) as error:
            shop.quote(self.payload(), {"id": self.other}, {"id": uuid4()}, db)
        self.assertEqual(error.exception.status_code, 409)

    def test_public_availability_works_under_runtime_role(self):
        from app.api.routes import shop
        with self.session() as db:
            result = shop.availability({"id": self.company}, db)
            self.assertTrue(result["enabled"])
            self.assertEqual(result["shipping_paise"], 500)
            self.assertFalse(result["gst_registered"])

    def test_http_routes_use_the_scoped_dependency(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from app.api.routes import shop

        app = FastAPI()
        app.include_router(shop.router)
        app.dependency_overrides[shop.open_store] = lambda: {"id": self.company}
        app.dependency_overrides[shop.customer] = lambda: {"id": uuid4()}
        with self.session() as db:
            app.dependency_overrides[shop.public_db] = lambda: db
            app.dependency_overrides[shop.shop_db] = lambda: db
            with TestClient(app) as client:
                available = client.get("/availability")
                self.assertEqual(available.status_code, 200, available.text)
                self.assertEqual(available.json()["shipping_paise"], 500)
                response = client.post("/quote", json=self.payload().model_dump(mode="json"))
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual(response.json()["total_paise"], 20500)

    def test_order_pricing_does_not_receive_credential_snapshot(self):
        from sqlalchemy.orm import Session
        from app.services import shop_checkout

        shopper = uuid4()
        with self.engine.begin() as conn:
            conn.execute(text("""insert into shopper_accounts
                (id,company_id,email,display_name,password_hash)
                values(:id,:company,:email,'Synthetic','test')"""),
                {"id": shopper, "company": self.company, "email": f"{shopper}@example.invalid"})
            conn.execute(text("update checkout_settings set cod_enabled=true where company_id=:company"),
                         {"company": self.company})
        self.restrict_order_reads()
        payload = self.payload().model_copy(update={"payment_method": "cod", "expected_total_paise": 20500})
        with self.session() as db, Session(self.engine) as identity, \
             patch.object(shop_checkout, "quote_order", wraps=shop_checkout.quote_order) as priced:
            result = shop_checkout.create_order(db, identity, str(self.company), str(shopper), payload)
            self.assertEqual(result["status"], "cod_requested")
            self.assertNotIn("credentials", priced.call_args.args[1])
            repeated = shop_checkout.create_order(db, identity, str(self.company), str(shopper), payload)
            self.assertEqual(repeated["id"], result["id"])
            with self.assertRaises(HTTPException) as error:
                shop_checkout.create_order(db, identity, str(self.company), str(shopper),
                                           payload.model_copy(update={"expected_total_paise": 1}))
            self.assertEqual(error.exception.status_code, 409)


if __name__ == "__main__":
    unittest.main()
