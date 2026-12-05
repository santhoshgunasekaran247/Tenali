"""Payment verification with order credential SELECT denied to the runtime role."""
import hashlib
import hmac
import json
import os
import unittest
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest.mock import patch
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session, sessionmaker

import test_borrowing_gl_review_postgres as support
import test_online_order_accounting_owned_postgres as online
import test_order_credentials_scope_owned_postgres as order_scope


@unittest.skipUnless(os.environ.get("BORROWING_GL_TEST_URL"), "Use the owned PostgreSQL runner")
class PaymentCredentialScopeTests(unittest.TestCase):
    revision_target = "086_legacy_return_fence"
    session = support.BorrowingGLReviewPostgresTests.session
    setUpClass = classmethod(support.BorrowingGLReviewPostgresTests.setUpClass.__func__)
    tearDownClass = classmethod(support.BorrowingGLReviewPostgresTests.tearDownClass.__func__)
    order = online.OnlineOrderAccountingTests.order
    restrict_order_reads = order_scope.OrderCredentialScopeTests.restrict_order_reads

    def setUp(self):
        online.OnlineOrderAccountingTests.setUp(self)
        self.restrict_order_reads()
        self.secret = {"razorpay_key_secret": "synthetic-key",
                       "razorpay_webhook_secret": "synthetic-webhook"}
        self.other_shopper = uuid4()
        with self.engine.begin() as conn:
            conn.execute(text("""insert into shopper_accounts
                (id,company_id,email,display_name,password_hash,supabase_uid)
                values(:id,:company,:email,'Other synthetic shopper','test',:uid)"""),
                {"id": self.other_shopper, "company": self.company,
                 "email": f"{self.other_shopper}@example.invalid", "uid": str(uuid4())})
            conn.execute(text("update shopper_accounts set supabase_uid=:uid where id=:id"),
                         {"id": self.shopper, "uid": str(uuid4())})
            conn.execute(text("update stores set settlement_account_id=:account where id=:store"),
                         {"account": self.account, "store": self.online})

    def prepaid(self):
        order = self.order("cod")
        with self.engine.begin() as conn:
            conn.execute(text("""update shop_orders set status='awaiting_payment',payment_method='prepaid',
                razorpay_order_id=:provider,credentials='synthetic-ciphertext' where id=:id"""),
                {"id": order, "provider": f"order_{order.hex}"})
        return order

    def payments(self, order):
        with self.engine.connect() as conn:
            return conn.execute(text("""select status,razorpay_payment_id,advance_transaction_id
                from shop_orders where id=:id"""), {"id": order}).one()

    def test_confirm_reconcile_and_idempotency_without_scoped_secret_access(self):
        from app.services import shop_checkout

        order = self.prepaid()
        payment = f"pay_{order.hex}"
        with patch.object(shop_checkout.providers, "decrypt_credentials", return_value=self.secret), \
             patch.object(shop_checkout.providers, "captured_payment"), \
             patch.object(shop_checkout.providers, "provider_request",
                          return_value={"items": [{"status": "captured", "id": payment}]}):
            with self.session() as db, Session(self.engine) as identity:
                self.assertFalse(db.execute(text("""select has_column_privilege(current_user,
                    'shop_orders','credentials','select')""")).scalar_one())
                result = shop_checkout.reconcile_payment(db, identity, str(self.company), str(order),
                                                         shopper_id=str(self.shopper))
                self.assertEqual(result["status"], "paid")
                self.assertNotIn("credentials", result)
            with self.session() as db, Session(self.engine) as identity:
                repeated = shop_checkout.confirm_payment(db, identity, str(self.company), str(order),
                                                          payment, shopper_id=str(self.shopper))
                self.assertEqual(result["advance_transaction_id"], repeated["advance_transaction_id"])
            with self.assertRaises(HTTPException) as error:
                with self.session() as db, Session(self.engine) as identity:
                    shop_checkout.confirm_payment(db, identity, str(self.company), str(order), "pay_other")
            self.assertEqual(error.exception.status_code, 409)
        with self.engine.connect() as conn:
            count = conn.execute(text("""select count(*) from account_transactions
                where company_id=:company and source_type='shop_order' and source_id=:order"""),
                {"company": self.company, "order": order}).scalar_one()
        self.assertEqual(count, 1)

    def test_rejects_concurrent_changes_before_posting(self):
        from app.services import shop_checkout

        mutations = {
            "credentials": "credentials='different-synthetic-ciphertext'",
            "provider": "razorpay_order_id='order_changed'",
            "amount": "subtotal_paise=subtotal_paise+1,total_paise=total_paise+1",
            "method": "payment_method='cod'",
            "shopper": "shopper_id=:shopper",
        }
        for field, update in mutations.items():
            with self.subTest(field=field):
                order = self.prepaid()

                def verify(*_):
                    with self.engine.begin() as conn:
                        conn.execute(text(f"update shop_orders set {update} where id=:id"),
                                     {"id": order, "shopper": self.other_shopper})

                with patch.object(shop_checkout.providers, "decrypt_credentials", return_value=self.secret), \
                     patch.object(shop_checkout.providers, "captured_payment", side_effect=verify):
                    with self.assertRaises(HTTPException) as error:
                        with self.session() as db, Session(self.engine) as identity:
                            shop_checkout.confirm_payment(db, identity, str(self.company), str(order),
                                f"pay_{order.hex}", shopper_id=str(self.shopper))
                self.assertEqual(error.exception.status_code, 404 if field == "shopper" else 409)
                state = self.payments(order)
                self.assertEqual((state.status, state.razorpay_payment_id, state.advance_transaction_id),
                                 ("awaiting_payment", None, None))

    def test_concurrent_capture_posts_one_advance_with_credential_select_denied(self):
        from app.services import shop_checkout

        order = self.prepaid()
        barrier = Barrier(2)

        def capture():
            with self.session() as db, Session(self.engine) as identity:
                return shop_checkout.confirm_payment(db, identity, str(self.company), str(order),
                                                     f"pay_{order.hex}", shopper_id=str(self.shopper))

        with patch.object(shop_checkout.providers, "decrypt_credentials", return_value=self.secret), \
             patch.object(shop_checkout.providers, "captured_payment", side_effect=lambda *_: barrier.wait(8)):
            with ThreadPoolExecutor(max_workers=2) as pool:
                futures = [pool.submit(capture) for _ in range(2)]
                results = [future.result(timeout=15) for future in futures]
        self.assertIsNotNone(results[0]["advance_transaction_id"])
        self.assertEqual(results[0]["advance_transaction_id"], results[1]["advance_transaction_id"])
        with self.engine.connect() as conn:
            count = conn.execute(text("""select count(*) from account_transactions
                where company_id=:company and source_type='shop_order' and source_id=:order"""),
                {"company": self.company, "order": order}).scalar_one()
        self.assertEqual(count, 1)

    def test_reconciliation_rejects_provider_binding_change(self):
        from app.services import shop_checkout

        order = self.prepaid()
        def list_payment(*_):
            with self.engine.begin() as conn:
                conn.execute(text("update shop_orders set credentials='different-synthetic' where id=:id"),
                             {"id": order})
            return {"items": [{"status": "captured", "id": f"pay_{order.hex}"}]}

        with patch.object(shop_checkout.providers, "decrypt_credentials", return_value=self.secret), \
             patch.object(shop_checkout.providers, "provider_request", side_effect=list_payment), \
             patch.object(shop_checkout.providers, "captured_payment") as captured:
            with self.assertRaises(HTTPException) as error:
                with self.session() as db, Session(self.engine) as identity:
                    shop_checkout.reconcile_payment(db, identity, str(self.company), str(order))
            self.assertEqual(error.exception.status_code, 409)
            captured.assert_not_called()
        self.assertIsNone(self.payments(order).razorpay_payment_id)

    def test_rejects_stale_identity_snapshot_and_same_session(self):
        from app.services import shop_checkout

        order = self.prepaid()
        with self.assertRaises(HTTPException) as error:
            with self.session() as db:
                shop_checkout.confirm_payment(db, db, str(self.company), str(order), f"pay_{order.hex}")
        self.assertEqual(error.exception.status_code, 500)
        with self.session() as db, Session(self.engine) as identity:
            identity.connection(execution_options={"isolation_level": "REPEATABLE READ"})
            with self.assertRaises(HTTPException) as error:
                shop_checkout.confirm_payment(db, identity, str(self.company), str(order), f"pay_{order.hex}")
            self.assertEqual(error.exception.status_code, 422)
        with self.assertRaises(DBAPIError):
            with self.session() as db, self.session() as not_privileged:
                shop_checkout.confirm_payment(db, not_privileged, str(self.company), str(order),
                                               f"pay_{order.hex}")
        self.assertIsNone(self.payments(order).razorpay_payment_id)

    def test_bad_provider_result_and_wrong_tenant_do_not_post(self):
        from app.services import shop_checkout

        order = self.prepaid()
        with patch.object(shop_checkout.providers, "decrypt_credentials", return_value=self.secret), \
             patch.object(shop_checkout.providers, "provider_request",
                          return_value={"order_id": f"order_{order.hex}", "amount": 1,
                                        "currency": "INR", "status": "captured"}):
            with self.assertRaises(HTTPException) as error:
                with self.session() as db, Session(self.engine) as identity:
                    shop_checkout.confirm_payment(db, identity, str(self.company), str(order), f"pay_{order.hex}")
            self.assertEqual(error.exception.status_code, 409)
            with self.assertRaises(HTTPException) as error:
                with self.session(company=self.other) as db, Session(self.engine) as identity:
                    shop_checkout.confirm_payment(db, identity, str(self.company), str(order), f"pay_{order.hex}")
            self.assertEqual(error.exception.status_code, 404)
        self.assertIsNone(self.payments(order).razorpay_payment_id)

    def test_encrypted_snapshot_is_bound_to_the_order_tenant(self):
        from cryptography.fernet import Fernet
        from app.services import shop_checkout

        order = self.prepaid()
        with patch.dict(os.environ, {"TENALI_CREDENTIAL_KEY": Fernet.generate_key().decode()}):
            foreign = shop_checkout.providers.encrypt_credentials(str(self.other), self.secret)
            valid = shop_checkout.providers.encrypt_credentials(str(self.company), self.secret)
            with self.engine.begin() as conn:
                conn.execute(text("update shop_orders set credentials=:value where id=:id"),
                             {"id": order, "value": foreign})
            with patch.object(shop_checkout.providers, "captured_payment") as captured:
                with self.assertRaises(HTTPException) as error:
                    with self.session() as db, Session(self.engine) as identity:
                        shop_checkout.confirm_payment(db, identity, str(self.company), str(order), f"pay_{order.hex}")
                self.assertEqual(error.exception.status_code, 503)
                captured.assert_not_called()
                with self.engine.begin() as conn:
                    conn.execute(text("update shop_orders set credentials=:value where id=:id"),
                                 {"id": order, "value": valid})
                with self.session() as db, Session(self.engine) as identity:
                    result = shop_checkout.confirm_payment(db, identity, str(self.company), str(order),
                                                           f"pay_{order.hex}")
                self.assertEqual(result["status"], "paid")
                captured.assert_called_once()

    def test_late_capture_preserves_fulfilment_review(self):
        from app.services import shop_checkout

        for status in ("expired", "cancelled"):
            with self.subTest(status=status):
                order = self.prepaid()
                with self.engine.begin() as conn:
                    conn.execute(text("update shop_orders set status=:status where id=:id"),
                                 {"status": status, "id": order})
                with patch.object(shop_checkout.providers, "decrypt_credentials", return_value=self.secret), \
                     patch.object(shop_checkout.providers, "captured_payment"), \
                     self.session() as db, Session(self.engine) as identity:
                    result = shop_checkout.confirm_payment(db, identity, str(self.company), str(order),
                                                           f"pay_{order.hex}", shopper_id=str(self.shopper))
                self.assertEqual(result["status"], "fulfilment_review")
                self.assertIsNotNone(result["advance_transaction_id"])

    def test_http_shopper_staff_and_webhook_authorization(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from app.api.routes import auth, shop
        from app.services import shop_checkout
        from app.services.customer_security import SHOP_COOKIE, SHOP_CSRF
        from app.services.tenant_context import SESSION_COOKIE, CSRF_COOKIE
        from app.services.tenant_security import token_digest

        owner_token, shopper_token = "synthetic-owner", "synthetic-shopper"
        other_token, staff_token = "synthetic-other-shopper", "synthetic-staff"
        with self.engine.begin() as conn:
            conn.execute(text("""insert into tenant_sessions(token_hash,user_id,company_id,expires_at)
                values(:token,:owner,:company,now()+interval '1 hour')"""),
                {"token": token_digest(owner_token), "owner": self.owner, "company": self.company})
            conn.execute(text("""insert into shopper_sessions(token_hash,company_id,shopper_id,expires_at)
                values(:token,:company,:shopper,now()+interval '1 hour')"""),
                {"token": token_digest(shopper_token), "company": self.company, "shopper": self.shopper})
            conn.execute(text("""insert into shopper_sessions(token_hash,company_id,shopper_id,expires_at)
                values(:token,:company,:shopper,now()+interval '1 hour')"""),
                {"token": token_digest(other_token), "company": self.company, "shopper": self.other_shopper})
            conn.execute(text("""insert into tenant_sessions(token_hash,user_id,company_id,expires_at)
                values(:token,:staff,:company,now()+interval '1 hour')"""),
                {"token": token_digest(staff_token), "staff": self.staff, "company": self.company})
        app = FastAPI()
        app.include_router(shop.router)
        app.include_router(shop.admin_router, prefix="/staff")

        def identity_db():
            with Session(self.engine) as db:
                yield db

        def scoped_db():
            with self.session() as db:
                yield db

        app.dependency_overrides[shop.identity_db] = identity_db
        app.dependency_overrides[shop.shop_db] = scoped_db
        app.dependency_overrides[shop.get_db] = scoped_db
        order = self.prepaid()
        order_id, payment_id = f"order_{order.hex}", f"pay_{order.hex}"
        signature = hmac.new(self.secret["razorpay_key_secret"].encode(),
                             f"{order_id}|{payment_id}".encode(), hashlib.sha256).hexdigest()
        payload = {"razorpay_order_id": order_id, "razorpay_payment_id": payment_id,
                   "razorpay_signature": signature}
        company = {"id": self.company}
        with patch.object(shop, "storefront_company", return_value=company), \
             patch.object(shop, "host_company", return_value=None), \
             patch.object(shop, "company_by_slug", return_value=company), \
             patch.object(shop, "platform_host", return_value=True), \
             patch.object(auth, "host_company", return_value=None), \
             patch.object(shop, "SessionLocal", sessionmaker(bind=self.engine)), \
             patch.object(shop_checkout.providers, "decrypt_credentials", return_value=self.secret), \
             patch.object(shop_checkout.providers, "captured_payment"), \
             patch.object(shop_checkout.providers, "provider_request",
                          return_value={"items": [{"status": "captured", "id": payment_id}]}), \
             TestClient(app, base_url="http://localhost") as client:
            path = f"/orders/{order}/confirm"
            self.assertEqual(client.post(path, json=payload).status_code, 403)
            client.cookies.set(SHOP_COOKIE, shopper_token)
            client.cookies.set(SHOP_CSRF, "synthetic-csrf")
            headers = {"X-CSRF-Token": "synthetic-csrf"}
            client.cookies.set(SHOP_COOKIE, other_token)
            self.assertEqual(client.post(path, json=payload, headers=headers).status_code, 404)
            self.assertEqual(client.post(f"/orders/{order}/reconcile-payment", headers=headers).status_code, 404)
            client.cookies.set(SHOP_COOKIE, shopper_token)
            self.assertEqual(client.post(path, json={**payload, "razorpay_signature": "0"*64},
                                         headers=headers).status_code, 400)
            self.assertEqual(client.post(path, json=payload, headers=headers).status_code, 200)
            self.assertEqual(client.post(f"/orders/{order}/reconcile-payment", headers=headers).status_code, 200)
            self.assertEqual(client.post(f"/staff/orders/{order}/reconcile-payment").status_code, 401)
            client.cookies.set(SESSION_COOKIE, staff_token)
            client.cookies.set(CSRF_COOKIE, "synthetic-staff-csrf")
            self.assertEqual(client.post(f"/staff/orders/{order}/reconcile-payment",
                                         headers={"X-CSRF-Token": "synthetic-staff-csrf"}).status_code, 403)
            client.cookies.set(SESSION_COOKIE, owner_token)
            self.assertEqual(client.post(f"/staff/orders/{order}/reconcile-payment",
                                         headers={"X-CSRF-Token": "synthetic-staff-csrf"}).status_code, 200)
            body = json.dumps({"event": "payment.captured", "payload": {"payment": {"entity": {
                "order_id": order_id, "id": payment_id}}}}).encode()
            webhook_signature = hmac.new(self.secret["razorpay_webhook_secret"].encode(), body,
                                         hashlib.sha256).hexdigest()
            webhook = "/webhooks/razorpay/synthetic"
            self.assertEqual(client.post(webhook, content=body,
                                         headers={"X-Razorpay-Signature": "bad"}).status_code, 400)
            self.assertEqual(client.post(webhook, content=body,
                headers={"X-Razorpay-Signature": webhook_signature}).status_code, 200)

            race_order = self.prepaid()
            body = json.dumps({"event": "payment.captured", "payload": {"payment": {"entity": {
                "order_id": f"order_{race_order.hex}", "id": f"pay_{race_order.hex}"}}}}).encode()
            webhook_signature = hmac.new(self.secret["razorpay_webhook_secret"].encode(), body,
                                         hashlib.sha256).hexdigest()
            real_verify = shop.providers.verify_signature

            def rotate_after_signature(*args):
                real_verify(*args)
                with self.engine.begin() as conn:
                    conn.execute(text("update shop_orders set credentials='different-synthetic' where id=:id"),
                                 {"id": race_order})

            with patch.object(shop.providers, "verify_signature", side_effect=rotate_after_signature):
                response = client.post(webhook, content=body, headers={"X-Razorpay-Signature": webhook_signature})
            self.assertEqual(response.status_code, 409, response.text)
            self.assertIsNone(self.payments(race_order).razorpay_payment_id)


if __name__ == "__main__":
    unittest.main()
