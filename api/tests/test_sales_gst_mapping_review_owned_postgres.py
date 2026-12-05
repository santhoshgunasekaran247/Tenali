"""Test GST mapping reviews after the complete Alembic upgrade chain."""
import hashlib
import os
from concurrent.futures import ThreadPoolExecutor
from queue import Queue
import secrets
import time
import unittest
from uuid import uuid4

from fastapi import FastAPI, HTTPException, Request
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session
from unittest.mock import patch

import test_089_reviewer_proof_gate_owned_postgres as proof_support
import test_borrowing_gl_review_postgres as support


@unittest.skipUnless(os.environ.get("BORROWING_GL_TEST_URL"), "Use the isolated PostgreSQL runner")
class SalesGstMappingReviewTests(unittest.TestCase):
    revision_target = "092_sales_gst_mapping_review"
    setUp = support.BorrowingGLReviewPostgresTests.setUp
    tearDownClass = classmethod(proof_support.ReviewerGateTests.tearDownClass.__func__)
    connection = proof_support.ReviewerGateTests.connection
    insert_session = proof_support.ReviewerGateTests.insert_session
    bind = proof_support.ReviewerGateTests.bind
    proof = proof_support.ReviewerGateTests.proof
    set_proof = proof_support.ReviewerGateTests.set_proof

    setUpClass = classmethod(proof_support.ReviewerGateTests.setUpClass.__func__)

    def create_accounts(self):
        revenue, tax, other_tax = uuid4(), uuid4(), uuid4()
        with self.engine.begin() as conn:
            conn.execute(text("""insert into gl_accounts(id,company_id,code,name,account_type)
                values(:revenue,:company,'REV','Revenue','income'),
                      (:tax,:company,'TAX2','Output tax','liability'),
                      (:other,:other_company,'TAX','Other tax','liability')"""),
                {"revenue": revenue, "tax": tax, "other": other_tax,
                 "company": self.company, "other_company": self.other})
        return revenue, tax, other_tax

    def insert_review(self, conn, **overrides):
        values = {"company": self.company, "reviewer": self.owner, "receivable": self.asset,
                  "revenue": self.revenue, "cgst": self.liability, "sgst": self.tax,
                  "igst": None, **overrides}
        return conn.execute(text("""insert into sales_gst_mapping_reviews
            (company_id,receivable_account_id,revenue_account_id,cgst_account_id,sgst_account_id,
             igst_account_id,reviewed_by,notes)
            values(:company,:receivable,:revenue,:cgst,:sgst,:igst,:reviewer,'Test review')
            returning id,state"""), values).one()

    def test_only_authenticated_allowlisted_tenant_can_record_review(self):
        self.revenue, self.tax, other_tax = self.create_accounts()
        cookie, _ = self.insert_session()
        with self.connection() as conn:
            self.bind(conn)
            with self.assertRaises(DBAPIError), conn.begin_nested():
                self.insert_review(conn)
            self.set_proof(conn, self.proof(conn, cookie))
            with self.assertRaises(DBAPIError), conn.begin_nested():
                self.insert_review(conn)
            with self.engine.begin() as admin:
                admin.execute(text("""insert into service_gl_policy_test_allowlist(company_id,reason)
                    values(:company,'Disposable review test')"""), {"company": self.company})
            for overrides in ({"reviewer": self.staff}, {"company": self.other},
                              {"sgst": self.liability}, {"cgst": self.asset},
                              {"cgst": other_tax}, {"cgst": None, "sgst": None}):
                with self.subTest(overrides=overrides):
                    with self.assertRaises(DBAPIError), conn.begin_nested():
                        self.insert_review(conn, **overrides)
            review_id, state = self.insert_review(conn)
            self.assertEqual(state, "review_only")
            self.assertEqual(conn.execute(text("select count(*) from gl_vouchers")).scalar_one(), 0)
            self.assertEqual(conn.execute(text("select count(*) from sales_gl_policies")).scalar_one(), 0)
        with self.engine.begin() as admin:
            for statement in (
                "update sales_gst_mapping_reviews set notes='changed' where id=:id",
                "delete from sales_gst_mapping_reviews where id=:id",
            ):
                with self.assertRaises(DBAPIError), admin.begin_nested():
                    admin.execute(text(statement), {"id": review_id})

    def test_three_tenant_reviews_remain_isolated(self):
        tenants = []
        with self.engine.begin() as conn:
            for index in range(3):
                company, owner, receivable, revenue, tax = (uuid4() for _ in range(5))
                cookie = secrets.token_urlsafe(48)
                conn.execute(text("insert into companies(id,company_name) values(:id,:name)"),
                             {"id": company, "name": f"GST test tenant {index}"})
                conn.execute(text("""insert into tenant_users(id,company_id,email,display_name,password_hash)
                    values(:id,:company,:email,'Owner','test')"""),
                    {"id": owner, "company": company, "email": f"{owner}@example.invalid"})
                conn.execute(text("""insert into tenant_memberships(company_id,user_id,role,is_active)
                    values(:company,:user,'owner',true)"""), {"company": company, "user": owner})
                conn.execute(text("""insert into tenant_sessions(token_hash,user_id,company_id,expires_at)
                    values(:hash,:user,:company,clock_timestamp()+interval '1 hour')"""),
                    {"hash": hashlib.sha256(cookie.encode()).hexdigest(), "user": owner, "company": company})
                conn.execute(text("""insert into service_gl_policy_test_allowlist(company_id,reason)
                    values(:company,'Disposable tenant test')"""), {"company": company})
                conn.execute(text("""insert into gl_accounts(id,company_id,code,name,account_type)
                    values(:receivable,:company,'AR','Receivable','asset'),
                          (:revenue,:company,'REV','Revenue','income'),
                          (:tax,:company,'GST','Output GST','liability')"""),
                    {"receivable": receivable, "revenue": revenue, "tax": tax, "company": company})
                tenants.append((company, owner, receivable, revenue, tax, cookie))
        for company, owner, receivable, revenue, tax, cookie in tenants:
            with self.connection() as conn:
                self.bind(conn, company=company, actor=owner)
                self.set_proof(conn, self.proof(conn, cookie, company=company, actor=owner))
                result = conn.execute(text("""insert into sales_gst_mapping_reviews
                    (company_id,receivable_account_id,revenue_account_id,igst_account_id,reviewed_by,notes)
                    values(:company,:receivable,:revenue,:tax,:owner,'Tenant review') returning id"""),
                    {"company": company, "receivable": receivable, "revenue": revenue,
                     "tax": tax, "owner": owner}).scalar_one()
                self.assertIsNotNone(result)
                self.assertEqual(conn.execute(text("select count(*) from sales_gst_mapping_reviews")).scalar_one(), 1)
        for company, owner, _, _, _, cookie in tenants:
            with self.connection() as conn:
                self.bind(conn, company=company, actor=owner)
                self.set_proof(conn, self.proof(conn, cookie, company=company, actor=owner))
                companies = conn.execute(text("select company_id from sales_gst_mapping_reviews")).scalars().all()
                self.assertEqual(companies, [company])

    def test_revocation_waits_for_review_and_blocks_later_reviews(self):
        self.revenue, self.tax, _ = self.create_accounts()
        cookie, digest = self.insert_session()
        with self.engine.begin() as conn:
            conn.execute(text("""insert into service_gl_policy_test_allowlist(company_id,reason)
                values(:company,'Disposable review test')"""), {"company": self.company})
        ready, revoker_ready = Queue(), Queue()

        def review():
            with self.connection() as conn:
                self.bind(conn)
                self.set_proof(conn, self.proof(conn, cookie))
                ready.put(conn.execute(text("select pg_backend_pid()")).scalar_one())
                self.insert_review(conn)

        def revoke():
            with self.engine.begin() as conn:
                revoker_ready.put(conn.execute(text("select pg_backend_pid()")).scalar_one())
                conn.execute(text("""update tenant_memberships set role='staff'
                    where company_id=:company and user_id=:user"""), {"company": self.company, "user": self.owner})

        def wait_blocked(pid, expected):
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                with self.engine.connect() as observer:
                    waiting = observer.execute(text("select pg_blocking_pids(:pid)"), {"pid": pid}).scalar_one()
                if expected in waiting:
                    return
                time.sleep(0.02)
            self.fail("Expected transaction did not wait for its blocker")

        with self.engine.connect() as blocker:
            transaction = blocker.begin()
            blocker.execute(text("select pg_advisory_xact_lock(hashtextextended(:key,0))"),
                            {"key": f"gl-period:{self.company}"})
            blocker_pid = blocker.execute(text("select pg_backend_pid()")).scalar_one()
            with ThreadPoolExecutor(max_workers=2) as pool:
                future = pool.submit(review)
                try:
                    pid = ready.get(timeout=8)
                    wait_blocked(pid, blocker_pid)
                    revocation = pool.submit(revoke)
                    wait_blocked(revoker_ready.get(timeout=8), pid)
                finally:
                    transaction.commit()
                future.result(timeout=10)
                revocation.result(timeout=10)
        with self.connection() as conn:
            self.bind(conn)
            self.set_proof(conn, self.proof(conn, cookie))
            with self.assertRaises(DBAPIError), conn.begin_nested():
                self.insert_review(conn)
        with self.engine.connect() as conn:
            self.assertEqual(conn.execute(text("""select count(*) from sales_gst_mapping_reviews
                where company_id=:company"""), {"company": self.company}).scalar_one(), 1)

    def test_test_only_review_api_requires_flag_and_protected_session(self):
        from app.api.routes.general_ledger import (
            create_test_sales_gst_mapping_review,
            list_test_sales_gst_mapping_reviews,
        )
        from app.schemas.general_ledger_http import TestSalesGstMappingReviewInput
        from app.services.reviewer_session_proof import ReviewerProofUnavailable

        self.revenue, self.tax, _ = self.create_accounts()
        cookie, _ = self.insert_session()
        with self.engine.begin() as conn:
            conn.execute(text("""insert into service_gl_policy_test_allowlist(company_id,reason)
                values(:company,'Disposable review test')"""), {"company": self.company})
        identity = {"company_id": str(self.company), "user_id": str(self.owner), "role": "owner"}
        request = Request({"type": "http", "headers": []})
        request.state.tenant = identity
        payload = TestSalesGstMappingReviewInput(
            receivable_account_id=self.asset, revenue_account_id=self.revenue,
            cgst_account_id=self.tax, notes="Reviewed mappings")

        def prepare(db, protected=True):
            db.execute(text("set local role tenali_runtime"))
            db.execute(text("""select set_config('app.tenant_id',:company,true),
                set_config('app.actor_user_id',:actor,true)"""),
                {"company": str(self.company), "actor": str(self.owner)})
            db.info.update(tenant_context=identity, reviewer_proof_required=protected, reviewer_cookie=cookie)

        flags = {"TENALI_GENERAL_LEDGER_ENABLED": "true", "TENALI_SALES_GST_REVIEW_TEST_ENABLED": "false",
                 "TENALI_SALES_GST_REVIEW_TEST_COMPANY_IDS": str(self.company)}
        with patch.dict(os.environ, flags), Session(self.scoped) as db:
            prepare(db)
            with self.assertRaises(HTTPException) as error:
                create_test_sales_gst_mapping_review(payload, request, db)
            self.assertEqual(error.exception.status_code, 404)
        flags["TENALI_SALES_GST_REVIEW_TEST_ENABLED"] = "true"
        with patch.dict(os.environ, flags), Session(self.scoped) as db:
            prepare(db, protected=False)
            with self.assertRaises(HTTPException) as error:
                create_test_sales_gst_mapping_review(payload, request, db)
            self.assertEqual(error.exception.status_code, 503)
        with patch.dict(os.environ, flags), Session(self.scoped) as db:
            prepare(db)
            with patch("app.api.routes.general_ledger.authorize_scoped_reviewer",
                       side_effect=ReviewerProofUnavailable("Unavailable")):
                with self.assertRaises(HTTPException) as error:
                    create_test_sales_gst_mapping_review(payload, request, db)
            self.assertEqual(error.exception.status_code, 503)
        with patch.dict(os.environ, flags), Session(self.scoped) as db:
            prepare(db)
            invalid = payload.model_copy(update={"cgst_account_id": self.asset})
            with self.assertRaises(HTTPException) as error:
                create_test_sales_gst_mapping_review(invalid, request, db)
            self.assertEqual(error.exception.status_code, 422)
        with patch.dict(os.environ, flags), Session(self.scoped) as db:
            prepare(db)
            result = create_test_sales_gst_mapping_review(payload, request, db)
            self.assertEqual(result["state"], "review_only")
        with patch.dict(os.environ, flags), Session(self.scoped) as db:
            prepare(db)
            listing = list_test_sales_gst_mapping_reviews(request, db)
            self.assertEqual([item["id"] for item in listing["items"]], [result["id"]])

    def test_http_review_uses_protected_session_and_does_not_post(self):
        from app.api.routes.general_ledger import router

        revenue, tax, _ = self.create_accounts()
        cookie, digest = self.insert_session()
        with self.engine.begin() as conn:
            conn.execute(text("""insert into service_gl_policy_test_allowlist(company_id,reason)
                values(:company,'Disposable HTTP test')"""), {"company": self.company})
        identity = {"company_id": str(self.company), "user_id": str(self.owner), "role": "owner"}
        app = FastAPI()

        @app.middleware("http")
        async def tenant_context(request, call_next):
            request.state.tenant = identity
            return await call_next(request)

        app.include_router(router, prefix="/general-ledger")
        payload = {"receivable_account_id": str(self.asset), "revenue_account_id": str(revenue),
                   "igst_account_id": str(tax), "notes": "Explicit review"}
        flags = {"TENALI_GENERAL_LEDGER_ENABLED": "true", "TENALI_SALES_GST_REVIEW_TEST_ENABLED": "true",
                 "TENALI_SALES_GST_REVIEW_TEST_COMPANY_IDS": str(self.company)}
        with patch.dict(os.environ, flags), \
             TestClient(app) as client:
            path = "/general-ledger/test-sales-gst-mapping-reviews"
            client.cookies.set("tenali_session", cookie)
            with patch.dict(os.environ, {"TENALI_SALES_GST_REVIEW_TEST_COMPANY_IDS": str(self.other)}):
                self.assertEqual(client.post(path, json=payload).status_code, 403)
            invalid = dict(payload, igst_account_id=str(self.asset))
            self.assertEqual(client.post(path, json=invalid).status_code, 422)
            response = client.post(path, json=payload)
            self.assertEqual(response.status_code, 201, response.text)
            self.assertEqual(response.json()["state"], "review_only")
            listing = client.get(path)
            self.assertEqual(listing.status_code, 200, listing.text)
            self.assertEqual([row["id"] for row in listing.json()["items"]], [response.json()["id"]])
        with self.engine.connect() as conn:
            self.assertEqual(conn.execute(text("select count(*) from gl_vouchers")).scalar_one(), 0)
            self.assertEqual(conn.execute(text("select count(*) from sales_gl_policies")).scalar_one(), 0)
