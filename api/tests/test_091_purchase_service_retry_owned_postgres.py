"""Exercise service-purchase retry integrity on a disposable PostgreSQL cluster."""
from contextlib import ExitStack, contextmanager
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from threading import Barrier
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

import test_090_test_service_policy_approval_owned_postgres as support


class PurchaseServiceRetry091Tests(support.TestServicePolicyApproval):
    revision_target = "091_purchase_retry_integrity"

    @contextmanager
    def purchase_session(self):
        from app.core import database

        cookie, _ = self.insert_session()
        self.allow()
        with self.connection() as conn:
            self.bind(conn)
            self.set_proof(conn, self.proof(conn, cookie))
            self.activate(conn, "purchase")
        with self.engine.begin() as conn:
            conn.execute(text("""insert into hsn_masters(company_id,code,description,gst_rate)
                values(:company,'9983','Zero-tax service',0)"""), {"company": self.company})
        identity = {"company_id": str(self.company), "user_id": str(self.owner), "role": "owner"}
        request = SimpleNamespace(state=SimpleNamespace(tenant=identity), cookies={"tenali_session": cookie})
        self.request = request
        flags = {"TENALI_PURCHASE_GL_ENABLED": "true", "TENALI_PURCHASE_GST_REVIEW_ENABLED": ""}
        with patch.dict("os.environ", flags):
            dependency = database.get_db(request)
            db = next(dependency)
            db.info["tenali_managed_schema"] = True
            try:
                yield db
            finally:
                dependency.close()

    def payload(self, key, amount="40"):
        from app.schemas.purchases import PurchaseCreate

        return PurchaseCreate(
            vendor_party_id=self.party, purchase_date=date(2026, 1, 1), receipt_type="SERVICE",
            bill_number=key,
            idempotency_key=key, purchase_gl_service_attestation=True,
            lines=[{"description": "Service", "hsn": "9983", "quantity": "1", "rate": amount}])

    def test_retry_is_bound_to_original_purchase_and_immutable_response(self):
        from app.services.posting_service import request_hash
        from app.services.purchases_service import PurchasesService

        key, forged_key = str(uuid4()), str(uuid4())
        payload = self.payload(key)
        with self.purchase_session() as db:
            first = PurchasesService(db).create_purchase(str(self.company), payload, commit=False)
            db.commit()
            replay = PurchasesService(db).create_purchase(str(self.company), self.payload(key), commit=False)
            self.assertEqual(str(first["id"]), str(replay["id"]))
            self.assertEqual(str(first["purchase_gl_voucher_id"]), str(replay["purchase_gl_voucher_id"]))
            db.rollback()
            with self.assertRaises(HTTPException) as error:
                PurchasesService(db).create_purchase(str(self.company), self.payload(key, "80"), commit=False)
            self.assertEqual(error.exception.status_code, 409)
            db.rollback()
            forged = self.payload(forged_key, "80")
            with self.assertRaises(DBAPIError):
                with self.connection() as conn:
                    self.bind(conn)
                    conn.execute(text("""insert into posting_requests
                        (company_id,operation,request_key,payload_hash,response)
                        select company_id,operation,:new_key,:hash,response from posting_requests
                        where company_id=:company and operation='purchase' and request_key=:old_key"""),
                        {"company": self.company, "old_key": key, "new_key": forged_key,
                         "hash": request_hash(forged)})
            for statement in (
                "update posting_requests set response=jsonb_set(response,'{total}','80') "
                "where company_id=:company and operation='purchase' and request_key=:key",
                "delete from posting_requests where company_id=:company and operation='purchase' and request_key=:key",
                "delete from purchase_service_retry_links where company_id=:company and request_key=:key",
                "update purchases set notes='changed' where company_id=:company and bill_number=:key",
                "delete from purchases where company_id=:company and bill_number=:key",
                "select request_body from purchase_service_retry_links where company_id=:company and request_key=:key",
            ):
                with self.assertRaises(DBAPIError):
                    with self.connection() as conn:
                        self.bind(conn)
                        conn.execute(text(statement), {"company": self.company, "key": key})
            replay = PurchasesService(db).create_purchase(str(self.company), self.payload(key), commit=False)
            self.assertEqual(str(first["id"]), str(replay["id"]))
            db.rollback()
        with self.engine.connect() as conn:
            self.assertEqual(conn.execute(text("select count(*) from purchases where company_id=:c"),
                                          {"c": self.company}).scalar_one(), 1)
            self.assertEqual(conn.execute(text("select count(*) from purchase_service_retry_links where company_id=:c"),
                                          {"c": self.company}).scalar_one(), 1)
            self.assertTrue(conn.execute(text("""select
                encode(sha256(convert_to(request_body,'UTF8')),'hex')=payload_hash
                and cast(request_body as jsonb)->>'idempotency_key'=request_key
                from purchase_service_retry_links where company_id=:c"""), {"c": self.company}).scalar_one())

    def test_request_evidence_must_match_hash_and_purchase(self):
        from app.services import posting_service
        from app.services.purchases_service import PurchasesService

        with self.purchase_session() as db:
            for case in ("hash of another request", "another request with its own hash"):
                key = str(uuid4())
                other = self.payload(key, "80")
                substitutes = {"request_hash": posting_service.request_hash(other)}
                if case == "another request with its own hash":
                    substitutes["request_body"] = posting_service.request_body(other)
                with self.subTest(case), ExitStack() as stack:
                    for name, value in substitutes.items():
                        stack.enter_context(patch(f"app.services.purchases_service.{name}", return_value=value))
                    with self.assertRaises(DBAPIError):
                        PurchasesService(db).create_purchase(str(self.company), self.payload(key), commit=False)
                db.rollback()
        with self.engine.connect() as conn:
            for table in ("purchases", "gl_vouchers", "purchase_service_retry_links", "posting_requests"):
                self.assertEqual(conn.execute(text(f"select count(*) from {table} where company_id=:c"),
                                              {"c": self.company}).scalar_one(), 0)

    def test_existing_purchase_cannot_be_attested_later(self):
        with self.engine.begin() as conn:
            purchase = conn.execute(text("""insert into purchases
                (company_id,vendor_party_id,purchase_date,total,bill_number)
                values(:company,:vendor,'2026-01-01',10,'LEGACY-1') returning id"""),
                {"company": self.company, "vendor": self.party}).scalar_one()
        with self.assertRaises(DBAPIError), self.engine.begin() as conn:
            conn.execute(text("update purchases set purchase_gl_service_attested=true where id=:id"),
                         {"id": purchase})

    def test_failure_to_save_retry_response_rolls_back_purchase_and_voucher(self):
        from app.services.purchases_service import PurchasesService

        with self.purchase_session() as db:
            with patch("app.services.purchases_service.finish_posting", side_effect=RuntimeError("test failure")):
                with self.assertRaisesRegex(RuntimeError, "test failure"):
                    PurchasesService(db).create_purchase(str(self.company), self.payload(str(uuid4())), commit=False)
            db.rollback()
        with self.engine.connect() as conn:
            for table in ("purchases", "gl_vouchers", "purchase_service_retry_links", "posting_requests"):
                self.assertEqual(conn.execute(text(f"select count(*) from {table} where company_id=:c"),
                                              {"c": self.company}).scalar_one(), 0)

    def test_forged_initial_response_rolls_back_purchase(self):
        from app.services.posting_service import finish_posting
        from app.services.purchases_service import PurchasesService

        def corrupt_response(db, company_id, operation, payload, response, original_hash):
            finish_posting(db, company_id, operation, payload, response, original_hash)
            db.execute(text("""update posting_requests set response=jsonb_set(response,'{total}','80')
                where company_id=:company and operation='purchase' and request_key=:key"""),
                {"company": company_id, "key": payload.idempotency_key})

        with self.purchase_session() as db:
            with patch("app.services.purchases_service.finish_posting", side_effect=corrupt_response):
                with self.assertRaises(DBAPIError):
                    PurchasesService(db).create_purchase(str(self.company), self.payload(str(uuid4())), commit=False)
            db.rollback()
        with self.engine.connect() as conn:
            for table in ("purchases", "gl_vouchers", "purchase_service_retry_links", "posting_requests"):
                self.assertEqual(conn.execute(text(f"select count(*) from {table} where company_id=:c"),
                                              {"c": self.company}).scalar_one(), 0)

    def test_concurrent_identical_submissions_create_one_purchase(self):
        from app.core import database
        from app.services.purchases_service import PurchasesService

        key = str(uuid4())
        gate = Barrier(2, timeout=15)
        with self.purchase_session():
            def submit(_):
                dependency = database.get_db(self.request)
                db = next(dependency)
                db.info["tenali_managed_schema"] = True
                try:
                    gate.wait()
                    result = PurchasesService(db).create_purchase(
                        str(self.company), self.payload(key), commit=False)
                    db.commit()
                    return str(result["id"])
                finally:
                    dependency.close()

            with ThreadPoolExecutor(max_workers=2) as pool:
                results = list(pool.map(submit, range(2)))
            self.assertEqual(results[0], results[1])
        with self.engine.connect() as conn:
            for table in ("purchases", "gl_vouchers", "purchase_service_retry_links", "posting_requests"):
                self.assertEqual(conn.execute(text(f"select count(*) from {table} where company_id=:c"),
                                              {"c": self.company}).scalar_one(), 1)

    def test_retry_after_cancellation_returns_original_response(self):
        from app.services.document_cancellation import Cancellation, cancel_document
        from app.services.purchases_service import PurchasesService

        key = str(uuid4())
        with self.purchase_session() as db:
            first = PurchasesService(db).create_purchase(str(self.company), self.payload(key), commit=False)
            db.commit()
            cancel_document(db, str(self.company), "purchase", str(first["id"]),
                            Cancellation(reason="Test cancellation", cancellation_date=date(2026, 1, 2)),
                            commit=False)
            db.commit()
            replay = PurchasesService(db).create_purchase(str(self.company), self.payload(key), commit=False)
            self.assertEqual(str(replay["id"]), str(first["id"]))
            self.assertEqual(replay["status"], "POSTED")
            self.assertEqual(str(replay["purchase_gl_voucher_id"]), str(first["purchase_gl_voucher_id"]))
            db.rollback()
        with self.connection() as conn:
            self.bind(conn, company=self.other)
            self.assertEqual(conn.execute(text("""select count(*) from purchase_service_retry_links
                where company_id=:company"""), {"company": self.company}).scalar_one(), 0)
