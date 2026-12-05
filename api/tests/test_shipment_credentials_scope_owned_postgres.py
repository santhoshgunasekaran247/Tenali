"""Shipment operations against an owned cluster with credential SELECT denied."""
import json
import os
import unittest
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from unittest.mock import patch
from uuid import uuid4

from cryptography.fernet import Fernet
from fastapi import HTTPException
from sqlalchemy import event, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

import test_borrowing_gl_review_postgres as support
import test_online_order_accounting_owned_postgres as online
import test_order_credentials_scope_owned_postgres as order_scope


@unittest.skipUnless(os.environ.get("BORROWING_GL_TEST_URL"), "Use the owned PostgreSQL runner")
class ShipmentCredentialScopeTests(unittest.TestCase):
    revision_target = "086_legacy_return_fence"
    session = support.BorrowingGLReviewPostgresTests.session
    setUpClass = classmethod(support.BorrowingGLReviewPostgresTests.setUpClass.__func__)
    tearDownClass = classmethod(support.BorrowingGLReviewPostgresTests.tearDownClass.__func__)
    order = online.OnlineOrderAccountingTests.order
    restrict_order_reads = order_scope.OrderCredentialScopeTests.restrict_order_reads

    def setUp(self):
        online.OnlineOrderAccountingTests.setUp(self)
        key = patch.dict(os.environ, {"TENALI_CREDENTIAL_KEY": Fernet.generate_key().decode()})
        key.start()
        self.addCleanup(key.stop)
        self.restrict_order_reads()
        from app.services import shop_checkout
        self.credentials = {"shiprocket_email": "api@example.invalid", "shiprocket_password": "synthetic"}
        self.ciphertext = shop_checkout.providers.encrypt_credentials(str(self.company), self.credentials)
        with self.engine.begin() as conn:
            conn.execute(text("update checkout_settings set credentials=:credentials where company_id=:company"),
                         {"company": self.company, "credentials": self.ciphertext})

    def shipment_order(self, *, status="confirmed", saved=True):
        order = self.order("cod")
        items = [{"product_id": str(self.product), "variant_id": None, "name": "Synthetic",
                  "sku": "SYN", "quantity": 1, "unit_paise": 1000}]
        address = {"name": "Synthetic", "address": "Synthetic address", "city": "Bengaluru",
                   "pincode": "560001", "state": "Karnataka", "phone": "9876543210"}
        with self.engine.begin() as conn:
            conn.execute(text("""update shop_orders set shipping_provider='shiprocket',status=:status,
                credentials=:credentials,pickup_location='Synthetic',items=cast(:items as jsonb),
                address=cast(:address as jsonb) where id=:id"""),
                {"id": order, "status": status, "credentials": self.ciphertext if saved else None,
                 "items": json.dumps(items), "address": json.dumps(address)})
        return order

    @staticmethod
    def package():
        from app.schemas.checkout import PackageInput
        return PackageInput(weight=1, length=10, width=10, height=10)

    def state(self, order):
        with self.engine.connect() as conn:
            return conn.execute(text("""select status,shiprocket_order_id,shipment_id,shipping_error,awb
                from shop_orders where id=:id"""), {"id": order}).one()

    def test_create_idempotent_with_scoped_credential_select_denied(self):
        from app.services import shop_checkout

        order = self.shipment_order()
        def provider(_, method, path, *args):
            return {"token": "synthetic"} if path == "/auth/login" else {"order_id": 991, "shipment_id": 552}
        with patch.object(shop_checkout.providers, "provider_request", side_effect=provider) as called:
            with self.session() as db, Session(self.engine) as identity:
                self.assertFalse(db.execute(text("""select has_column_privilege(current_user,
                    'shop_orders','credentials','select')""")).scalar_one())
                result = shop_checkout.create_shipment(db, identity, str(self.company), str(order), self.package())
                self.assertEqual((result["status"], result["shiprocket_order_id"]), ("shipment_booked", 991))
                self.assertNotIn("credentials", result)
            with self.session() as db, Session(self.engine) as identity:
                result = shop_checkout.create_shipment(db, identity, str(self.company), str(order), self.package())
            self.assertEqual(result["shiprocket_order_id"], 991)
            self.assertEqual(called.call_count, 2)

    def test_booking_snapshots_fallback_credentials_before_provider_submission(self):
        from app.services import shop_checkout

        order = self.shipment_order(saved=False)

        def provider(_, method, path, *args):
            if path == "/auth/login":
                return {"token": "synthetic"}
            with self.engine.connect() as conn:
                status, snapshot = conn.execute(text("select status,credentials from shop_orders where id=:id"),
                                                {"id": order}).one()
            self.assertEqual(status, "shipping_pending")
            self.assertEqual(shop_checkout.providers.decrypt_credentials(str(self.company), snapshot), self.credentials)
            return {"order_id": 991, "shipment_id": 552}

        with patch.object(shop_checkout.providers, "provider_request", side_effect=provider):
            with self.session() as db, Session(self.engine) as identity:
                result = shop_checkout.create_shipment(db, identity, str(self.company), str(order), self.package())
        self.assertEqual(result["status"], "shipment_booked")

    def test_reconcile_and_release_without_credential_select(self):
        from app.services import shop_checkout
        pending = self.shipment_order(status="shipping_pending", saved=False)
        responses = [{"token": "synthetic"}, {"data": {"channel_order_id": str(pending),
                     "shipments": [{"id": 552, "awb": "AWB1"}]}}]
        with patch.object(shop_checkout.providers, "provider_request", side_effect=lambda *a, **k: responses.pop(0)):
            with self.session() as db, Session(self.engine) as identity:
                result = shop_checkout.reconcile_shipment(db, str(self.company), str(pending), 991, identity)
                self.assertEqual((result["status"], result["shiprocket_order_id"], result["awb"]),
                                 ("shipment_booked", 991, "AWB1"))
        pending = self.shipment_order(status="shipping_pending")
        with self.session() as db:
            result = shop_checkout.release_shipment(db, str(self.company), str(pending))
            self.assertEqual(result["status"], "confirmed")

    def test_release_cannot_race_active_provider_submission(self):
        from app.services import shop_checkout
        order = self.shipment_order()

        def provider(_, method, path, *args):
            if path == "/auth/login":
                return {"token": "synthetic"}
            with self.assertRaises(HTTPException) as error:
                with self.session() as db:
                    shop_checkout.release_shipment(db, str(self.company), str(order))
            self.assertEqual(error.exception.status_code, 409)
            with self.assertRaises(HTTPException) as error:
                with self.session() as db, Session(self.engine) as identity:
                    shop_checkout.create_shipment(db, identity, str(self.company), str(order), self.package())
            self.assertEqual(error.exception.status_code, 409)
            with self.assertRaises(HTTPException) as error:
                with self.session() as db, Session(self.engine) as identity:
                    shop_checkout.reconcile_shipment(db, str(self.company), str(order), 991, identity)
            self.assertEqual(error.exception.status_code, 409)
            return {"order_id": 991, "shipment_id": 552}

        with patch.object(shop_checkout.providers, "provider_request", side_effect=provider):
            with self.session() as db, Session(self.engine) as identity:
                result = shop_checkout.create_shipment(db, identity, str(self.company), str(order), self.package())
        self.assertEqual(result["shiprocket_order_id"], 991)

    def test_definite_and_uncertain_failures_preserve_retry_guard_and_release_lock(self):
        from app.services import shop_checkout

        for provider_status in (422, 503):
            with self.subTest(provider_status=provider_status):
                order = self.shipment_order()
                error = shop_checkout.providers.ProviderError("synthetic failure", provider_status)

                def provider(_, method, path, *args):
                    if path == "/auth/login":
                        return {"token": "synthetic"}
                    raise error

                with patch.object(shop_checkout.providers, "provider_request", side_effect=provider):
                    with self.assertRaises(HTTPException):
                        with self.session() as db, Session(self.engine) as identity:
                            shop_checkout.create_shipment(db, identity, str(self.company), str(order), self.package())
                state = self.state(order)
                self.assertEqual(state.status, "confirmed" if provider_status == 422 else "shipping_pending")
                if provider_status == 503:
                    self.assertEqual(state.shipping_error, shop_checkout.UNCERTAIN_MARKER)
                    with self.session() as db:
                        result = shop_checkout.release_shipment(db, str(self.company), str(order))
                        self.assertEqual(result["status"], "confirmed")
                with self.session() as db:
                    got = db.execute(text("select pg_try_advisory_xact_lock(hashtextextended(:key,0))"),
                        {"key": shop_checkout._shipment_lock_key(str(self.company), str(order))}).scalar_one()
                    self.assertTrue(got)

    def test_locked_order_uses_fresh_identity_snapshot(self):
        from app.services import shop_checkout

        order = self.shipment_order()
        newer = {"shiprocket_email": "new@example.invalid", "shiprocket_password": "synthetic-new"}
        cipher = shop_checkout.providers.encrypt_credentials(str(self.company), newer)
        starting = Event()

        def book():
            with self.session() as db, Session(self.engine) as identity:
                starting.set()
                return shop_checkout.create_shipment(db, identity, str(self.company), str(order), self.package())

        def provider(_, method, path, auth, payload=None):
            if path == "/auth/login":
                self.assertEqual(payload["email"], newer["shiprocket_email"])
                return {"token": "synthetic"}
            return {"order_id": 993, "shipment_id": 553}

        with patch.object(shop_checkout.providers, "provider_request", side_effect=provider):
            with ThreadPoolExecutor(max_workers=1) as pool:
                with self.engine.begin() as writer:
                    writer.execute(text("update shop_orders set credentials=:value where id=:id"),
                                   {"value": cipher, "id": order})
                    future = pool.submit(book)
                    self.assertTrue(starting.wait(5))
                    self.assertFalse(future.done())
                result = future.result(timeout=12)
        self.assertEqual(result["shiprocket_order_id"], 993)

    def test_wrong_tenant_and_stale_identity_fail_before_provider_call(self):
        from app.services import shop_checkout

        order = self.shipment_order()
        with patch.object(shop_checkout.providers, "provider_request") as provider:
            with self.assertRaises(HTTPException) as error:
                with self.session(company=self.other) as db, Session(self.engine) as identity:
                    shop_checkout.create_shipment(db, identity, str(self.company), str(order), self.package())
            self.assertEqual(error.exception.status_code, 404)
            with self.session() as db, Session(self.engine) as identity:
                identity.connection(execution_options={"isolation_level": "REPEATABLE READ"})
                with self.assertRaises(HTTPException) as error:
                    shop_checkout.create_shipment(db, identity, str(self.company), str(order), self.package())
                self.assertEqual(error.exception.status_code, 422)
            pending = self.shipment_order(status="shipping_pending")
            with self.assertRaises(HTTPException) as error:
                with self.session(company=self.other) as db, Session(self.engine) as identity:
                    shop_checkout.reconcile_shipment(db, str(self.company), str(pending), 991, identity)
            self.assertEqual(error.exception.status_code, 409)
            with self.assertRaises(HTTPException) as error:
                with self.session(company=self.other) as db:
                    shop_checkout.release_shipment(db, str(self.company), str(pending))
            self.assertEqual(error.exception.status_code, 409)
            with self.session() as db, Session(self.engine) as identity:
                identity.connection(execution_options={"isolation_level": "REPEATABLE READ"})
                with self.assertRaises(HTTPException) as error:
                    shop_checkout.reconcile_shipment(db, str(self.company), str(pending), 991, identity)
                self.assertEqual(error.exception.status_code, 422)
            provider.assert_not_called()
        self.assertEqual(self.state(order).status, "confirmed")

    def test_failed_identity_transaction_does_not_leak_submission_lock(self):
        from app.services import shop_checkout

        order = self.shipment_order()
        with self.assertRaises(DBAPIError):
            with self.session() as db, Session(self.engine) as identity:
                with shop_checkout._shipment_submission_guard(db, identity, str(self.company), str(order)):
                    identity.execute(text("select 1/0"))
        with self.session() as db:
            self.assertTrue(db.execute(text("select pg_try_advisory_xact_lock(hashtextextended(:key,0))"),
                {"key": shop_checkout._shipment_lock_key(str(self.company), str(order))}).scalar_one())

    def test_tracking_skips_order_changed_after_remote_lookup(self):
        from app.services import shop_checkout
        order = self.shipment_order(status="shipment_booked")
        with self.engine.begin() as conn:
            conn.execute(text("update shop_orders set shiprocket_order_id=991 where id=:id"), {"id": order})

        def provider(_, method, path, *args):
            if path == "/auth/login":
                return {"token": "synthetic"}
            with self.engine.begin() as conn:
                conn.execute(text("update shop_orders set shiprocket_order_id=992 where id=:id"), {"id": order})
            return {"data": {"channel_order_id": str(order), "shipments": [{"id": 552, "awb": "OLD"}]}}

        try:
            with patch.object(shop_checkout.providers, "provider_request", side_effect=provider):
                with self.session() as db, Session(self.engine) as identity:
                    result = shop_checkout.sync_tracking(db, identity, str(self.company))
            self.assertEqual(result["updated"], 0)
            self.assertIsNone(self.state(order).awb)
        finally:
            shop_checkout._tracking_synced_at.pop(str(self.company), None)

    def test_tracking_rejects_changed_settings_without_partial_update(self):
        from app.services import shop_checkout
        order = self.shipment_order(status="shipment_booked")
        with self.engine.begin() as conn:
            conn.execute(text("update shop_orders set shiprocket_order_id=991 where id=:id"), {"id": order})

        def provider(_, method, path, *args):
            if path == "/auth/login":
                return {"token": "synthetic"}
            with self.engine.begin() as conn:
                conn.execute(text("update checkout_settings set credentials='changed' where company_id=:company"),
                             {"company": self.company})
            return {"data": {"channel_order_id": str(order), "shipments": [{"id": 552, "awb": "OLD"}]}}

        try:
            with patch.object(shop_checkout.providers, "provider_request", side_effect=provider):
                with self.assertRaises(HTTPException) as error:
                    with self.session() as db, Session(self.engine) as identity:
                        shop_checkout.sync_tracking(db, identity, str(self.company))
            self.assertEqual(error.exception.status_code, 409)
            self.assertIsNone(self.state(order).awb)
        finally:
            shop_checkout._tracking_synced_at.pop(str(self.company), None)

    def test_tracking_skips_changed_shipment_association(self):
        from app.services import shop_checkout
        order = self.shipment_order(status="shipment_booked")
        with self.engine.begin() as conn:
            conn.execute(text("update shop_orders set shiprocket_order_id=991,shipment_id=552 where id=:id"),
                         {"id": order})

        def provider(_, method, path, *args):
            if path == "/auth/login":
                return {"token": "synthetic"}
            with self.engine.begin() as conn:
                conn.execute(text("update shop_orders set shipment_id=553 where id=:id"), {"id": order})
            return {"data": {"channel_order_id": str(order), "shipments": [{"id": 552, "awb": "OLD"}]}}

        try:
            with patch.object(shop_checkout.providers, "provider_request", side_effect=provider):
                with self.session() as db, Session(self.engine) as identity:
                    result = shop_checkout.sync_tracking(db, identity, str(self.company))
            self.assertEqual(result["updated"], 0)
            self.assertIsNone(self.state(order).awb)
        finally:
            shop_checkout._tracking_synced_at.pop(str(self.company), None)

    def test_tracking_pins_settings_until_order_update_commits(self):
        from app.services import shop_checkout
        order = self.shipment_order(status="shipment_booked")
        with self.engine.begin() as conn:
            conn.execute(text("update shop_orders set shiprocket_order_id=991,shipment_id=552 where id=:id"),
                         {"id": order})
        observed = []

        def verify_pin(conn, cursor, statement, parameters, context, executemany):
            if not statement.startswith("update shop_orders set awb="):
                return
            with self.engine.begin() as contender:
                contender.execute(text("set local lock_timeout='200ms'"))
                with self.assertRaises(DBAPIError) as error:
                    contender.execute(text("update checkout_settings set credentials=:credentials where company_id=:company"),
                                      {"company": self.company, "credentials": self.ciphertext})
                self.assertEqual(error.exception.orig.sqlstate, "55P03")
            observed.append(True)

        def provider(_, method, path, *args):
            if path == "/auth/login":
                return {"token": "synthetic"}
            return {"data": {"channel_order_id": str(order), "shipments": [{"id": 552, "awb": "NEW"}]}}

        try:
            with patch.object(shop_checkout.providers, "provider_request", side_effect=provider):
                with self.session() as db, Session(self.engine) as identity:
                    scoped_engine = db.get_bind()
                    event.listen(scoped_engine, "before_cursor_execute", verify_pin)
                    try:
                        result = shop_checkout.sync_tracking(db, identity, str(self.company))
                    finally:
                        event.remove(scoped_engine, "before_cursor_execute", verify_pin)
            self.assertEqual(result["updated"], 1)
            self.assertEqual(observed, [True])
            self.assertEqual(self.state(order).awb, "NEW")
        finally:
            shop_checkout._tracking_synced_at.pop(str(self.company), None)

    def test_staff_http_routes_require_administrator_and_preserve_scope(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from app.api.routes import auth, shop
        from app.services import shop_checkout
        from app.services.tenant_context import CSRF_COOKIE, SESSION_COOKIE
        from app.services.tenant_security import token_digest

        with self.engine.begin() as conn:
            for token, actor in (("synthetic-owner", self.owner), ("synthetic-staff", self.staff)):
                conn.execute(text("""insert into tenant_sessions(token_hash,user_id,company_id,expires_at)
                    values(:token,:actor,:company,now()+interval '1 hour')"""),
                    {"token": token_digest(token), "actor": actor, "company": self.company})
        order = self.shipment_order()
        pending = self.shipment_order(status="shipping_pending")
        app = FastAPI()
        app.include_router(shop.admin_router, prefix="/staff")

        def identity_db():
            with Session(self.engine) as db:
                yield db

        def scoped_db():
            with self.session() as db:
                yield db

        app.dependency_overrides[shop.identity_db] = identity_db
        app.dependency_overrides[shop.get_db] = scoped_db

        def provider(_, method, path, *args):
            if path == "/auth/login":
                return {"token": "synthetic"}
            if path == "/orders/create/adhoc":
                return {"order_id": 991, "shipment_id": 552}
            return {"data": {"channel_order_id": str(order), "shipments": [{"id": 552, "awb": "AWB1"}]}}

        path = f"/staff/orders/{order}/ship"
        payload = {"weight": 1, "length": 10, "width": 10, "height": 10}
        try:
            with patch.object(auth, "host_company", return_value=None), \
                 patch.object(shop_checkout.providers, "provider_request", side_effect=provider) as called, \
                 TestClient(app, base_url="http://localhost") as client:
                client.cookies.set(SESSION_COOKIE, "synthetic-staff")
                client.cookies.set(CSRF_COOKIE, "synthetic-csrf")
                headers = {"X-CSRF-Token": "synthetic-csrf"}
                self.assertEqual(client.post(path, json=payload, headers=headers).status_code, 403)
                called.assert_not_called()
                client.cookies.set(SESSION_COOKIE, "synthetic-owner")
                self.assertEqual(client.post(path, json=payload).status_code, 403)
                self.assertEqual(client.post(path, json=payload, headers=headers).status_code, 200)
                self.assertEqual(client.post("/staff/tracking/sync", headers=headers).json()["updated"], 1)
                response = client.post(f"/staff/orders/{order}/reconcile-shipment",
                                       json={"provider_order_id": 991}, headers=headers)
                self.assertEqual(response.status_code, 200, response.text)
                response = client.post(f"/staff/orders/{pending}/release-shipment", headers=headers)
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual(response.json()["status"], "confirmed")
        finally:
            shop_checkout._tracking_synced_at.pop(str(self.company), None)

