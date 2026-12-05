"""Non-posting refund review on an owned disposable PostgreSQL cluster."""
import os
import hashlib
import secrets
import unittest
from unittest.mock import patch
from uuid import uuid4

from fastapi import HTTPException, Request
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

import test_089_reviewer_proof_gate_owned_postgres as proof_support
import test_095_test_gst_collections_owned_postgres as gst
import test_borrowing_gl_review_postgres as support


@unittest.skipUnless(os.environ.get("BORROWING_GL_TEST_URL"), "Use the owned PostgreSQL runner")
class RefundReviewTests(unittest.TestCase):
    revision_target = "101_test_gst_refund_review"
    setUpClass = classmethod(proof_support.ReviewerGateTests.setUpClass.__func__)
    tearDownClass = classmethod(proof_support.ReviewerGateTests.tearDownClass.__func__)
    setUp = support.BorrowingGLReviewPostgresTests.setUp
    connection = proof_support.ReviewerGateTests.connection
    insert_session = proof_support.ReviewerGateTests.insert_session
    bind = proof_support.ReviewerGateTests.bind
    proof = proof_support.ReviewerGateTests.proof
    set_proof = proof_support.ReviewerGateTests.set_proof

    def prepare(self):
        self.revenue, self.refund, self.other_liability = uuid4(), uuid4(), uuid4()
        self.cookie, _ = self.insert_session()
        with self.engine.begin() as conn:
            conn.execute(text("""insert into gl_accounts(id,company_id,code,name,account_type)
                values(:revenue,:company,'REV','Revenue','income'),
                      (:refund,:company,'REFUND','Customer refunds','liability'),
                      (:other,:other_company,'OTHER','Other','liability')"""),
                {"revenue": self.revenue, "refund": self.refund, "other": self.other_liability,
                 "company": self.company, "other_company": self.other})
            conn.execute(text("""insert into service_gl_policy_test_allowlist(company_id,reason)
                values(:company,'Disposable test')"""), {"company": self.company})
        with self.connection() as conn:
            self.bind(conn)
            self.set_proof(conn, self.proof(conn, self.cookie))
            self.mapping = conn.execute(text("""insert into sales_gst_mapping_reviews
                (company_id,receivable_account_id,revenue_account_id,cgst_account_id,reviewed_by,notes)
                values(:company,:ar,:revenue,:tax,:reviewer,'GST mapping review') returning id"""),
                {"company": self.company, "ar": self.asset, "revenue": self.revenue,
                 "tax": self.liability, "reviewer": self.owner}).scalar_one()

    def allow(self):
        with self.engine.begin() as conn:
            conn.execute(text("""insert into test_gst_refund_review_allowlist(company_id,reason)
                values(:company,'Disposable test')"""), {"company": self.company})

    def insert_review(self, conn, **overrides):
        params = {"company": self.company, "mapping": self.mapping, "liability": self.refund,
                  "reviewer": self.owner, **overrides}
        return conn.execute(text("""insert into test_gst_refund_liability_reviews
            (company_id,sales_mapping_id,liability_account_id,reviewed_by,notes)
            values(:company,:mapping,:liability,:reviewer,'Review only') returning id,state"""), params).one()

    def test_database_gates_immutability_and_no_posting(self):
        self.prepare()
        with self.connection() as conn:
            self.bind(conn)
            with self.assertRaises(DBAPIError), conn.begin_nested():
                self.insert_review(conn)
            self.set_proof(conn, self.proof(conn, self.cookie))
            with self.assertRaises(DBAPIError), conn.begin_nested():
                self.insert_review(conn)
            self.allow()
            for overrides in ({"reviewer": self.staff}, {"company": self.other},
                              {"mapping": uuid4()}, {"liability": self.asset},
                              {"liability": self.liability}, {"liability": self.other_liability}):
                with self.subTest(overrides=overrides), self.assertRaises(DBAPIError), conn.begin_nested():
                    self.insert_review(conn, **overrides)
            review, state = self.insert_review(conn)
            self.assertEqual(state, "review_only")
            for table in ("gl_vouchers", "gl_lines", "refund_settlements", "account_transactions"):
                self.assertEqual(conn.execute(text(f"select count(*) from {table}")).scalar_one(), 0)
        with self.engine.begin() as conn:
            for statement in ("update test_gst_refund_liability_reviews set notes='changed' where id=:id",
                              "delete from test_gst_refund_liability_reviews where id=:id"):
                with self.assertRaises(DBAPIError), conn.begin_nested():
                    conn.execute(text(statement), {"id": review})
        with self.connection() as conn:
            self.bind(conn, company=self.other)
            self.assertEqual(conn.execute(text("select count(*) from test_gst_refund_liability_reviews")).scalar_one(), 0)

    def test_api_flags_session_and_database_allowlist(self):
        from app.api.routes.test_gst_refund_review import RefundLiabilityReviewInput, create_review, list_reviews

        self.prepare()
        identity = {"company_id": str(self.company), "user_id": str(self.owner), "role": "owner"}
        request = Request({"type": "http", "headers": []})
        request.state.tenant = identity
        payload = RefundLiabilityReviewInput(sales_mapping_id=self.mapping,
            liability_account_id=self.refund, notes="Independent account review")

        def prepare(db, protected=True):
            db.execute(text("set local role tenali_runtime"))
            db.execute(text("""select set_config('app.tenant_id',:company,true),
                set_config('app.actor_user_id',:actor,true)"""),
                {"company": str(self.company), "actor": str(self.owner)})
            db.info.update(tenant_context=identity, reviewer_proof_required=protected, reviewer_cookie=self.cookie)

        flags = {"TENALI_GENERAL_LEDGER_ENABLED": "true", "TENALI_TEST_GST_REFUND_REVIEW_ENABLED": "false",
                 "TENALI_TEST_GST_REFUND_REVIEW_COMPANY_IDS": str(self.company)}
        with patch.dict(os.environ, flags), Session(self.scoped) as db:
            prepare(db)
            with self.assertRaises(HTTPException) as error:
                create_review(payload, request, db)
            self.assertEqual(error.exception.status_code, 404)
        flags["TENALI_TEST_GST_REFUND_REVIEW_ENABLED"] = "true"
        with patch.dict(os.environ, flags), Session(self.scoped) as db:
            prepare(db, protected=False)
            with self.assertRaises(HTTPException) as error:
                create_review(payload, request, db)
            self.assertEqual(error.exception.status_code, 503)
        with patch.dict(os.environ, flags), Session(self.scoped) as db:
            prepare(db)
            with self.assertRaises(HTTPException) as error:
                create_review(payload, request, db)
            self.assertEqual(error.exception.status_code, 422)
        self.allow()
        with patch.dict(os.environ, flags), Session(self.scoped) as db:
            prepare(db)
            created = create_review(payload, request, db)
            self.assertEqual(created["state"], "review_only")
        with patch.dict(os.environ, flags), Session(self.scoped) as db:
            prepare(db)
            self.assertEqual([row["id"] for row in list_reviews(request, db)["items"]], [created["id"]])

    def test_revoked_proof_inactive_account_and_repeatable_read_are_rejected(self):
        self.prepare()
        self.allow()
        with self.engine.begin() as conn:
            conn.execute(text("update gl_accounts set is_active=false where id=:id"), {"id": self.refund})
        with self.connection() as conn:
            self.bind(conn)
            self.set_proof(conn, self.proof(conn, self.cookie))
            with self.assertRaises(DBAPIError), conn.begin_nested():
                self.insert_review(conn)
        with self.engine.begin() as conn:
            conn.execute(text("update gl_accounts set is_active=true where id=:id"), {"id": self.refund})
        with self.scoped.connect().execution_options(isolation_level="REPEATABLE READ") as conn:
            with conn.begin():
                conn.execute(text("set local role tenali_runtime"))
                self.bind(conn)
                self.assertFalse(conn.execute(text("select public.tenali_reviewer_proof_ready()")).scalar_one())
                with self.assertRaises(DBAPIError), conn.begin_nested():
                    self.insert_review(conn)
        with self.engine.begin() as conn:
            conn.execute(text("update tenant_users set is_active=false where id=:id"), {"id": self.owner})
        with self.connection() as conn:
            self.bind(conn)
            self.set_proof(conn, self.proof(conn, self.cookie))
            with self.assertRaises(DBAPIError), conn.begin_nested():
                self.insert_review(conn)
        with self.engine.connect() as conn:
            self.assertEqual(conn.execute(text("""select count(*) from test_gst_refund_liability_reviews
                where company_id=:company"""), {"company": self.company}).scalar_one(), 0)

    def test_existing_foreign_sales_mapping_cannot_be_reviewed(self):
        self.prepare()
        self.allow()
        owner, ar, revenue, tax = (uuid4() for _ in range(4))
        cookie = secrets.token_urlsafe(48)
        with self.engine.begin() as conn:
            conn.execute(text("""insert into tenant_users(id,company_id,email,display_name,password_hash)
                values(:owner,:company,:email,'Owner','test')"""),
                {"owner": owner, "company": self.other, "email": f"{owner}@example.invalid"})
            conn.execute(text("""insert into tenant_memberships(company_id,user_id,role,is_active)
                values(:company,:owner,'owner',true)"""), {"company": self.other, "owner": owner})
            conn.execute(text("""insert into tenant_sessions(token_hash,user_id,company_id,expires_at)
                values(:hash,:owner,:company,clock_timestamp()+interval '1 hour')"""),
                {"hash": hashlib.sha256(cookie.encode()).hexdigest(), "owner": owner, "company": self.other})
            conn.execute(text("""insert into service_gl_policy_test_allowlist(company_id,reason)
                values(:company,'Disposable foreign test')"""), {"company": self.other})
            conn.execute(text("""insert into gl_accounts(id,company_id,code,name,account_type)
                values(:ar,:company,'AR','Receivable','asset'),(:revenue,:company,'REV','Revenue','income'),
                       (:tax,:company,'TAX','Tax','liability')"""),
                {"company": self.other, "ar": ar, "revenue": revenue, "tax": tax})
        with self.connection() as conn:
            self.bind(conn, company=self.other, actor=owner)
            self.set_proof(conn, self.proof(conn, cookie, company=self.other, actor=owner))
            mapping = conn.execute(text("""insert into sales_gst_mapping_reviews
                (company_id,receivable_account_id,revenue_account_id,cgst_account_id,reviewed_by,notes)
                values(:company,:ar,:revenue,:tax,:owner,'Foreign review') returning id"""),
                {"company": self.other, "ar": ar, "revenue": revenue, "tax": tax, "owner": owner}).scalar_one()
        with self.connection() as conn:
            self.bind(conn)
            self.set_proof(conn, self.proof(conn, self.cookie))
            with self.assertRaises(DBAPIError), conn.begin_nested():
                self.insert_review(conn, mapping=mapping)


class GstRefundBoundaryAt101(gst.TestGstCollections):
    revision_target = "101_test_gst_refund_review"
