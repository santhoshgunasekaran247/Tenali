"""Revision 110: reviewer gates on the single application login (owned PostgreSQL only)."""
import os
import unittest
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

import test_borrowing_gl_review_postgres as support


@unittest.skipUnless(os.environ.get("BORROWING_GL_TEST_URL"), "Use the owned PostgreSQL runner")
class SingleLoginReviewerGateTests(unittest.TestCase):
    revision_target = "110_single_login_reviewer_gate"
    legacy_reviewer_proof = True
    setUpClass = classmethod(support.BorrowingGLReviewPostgresTests.setUpClass.__func__)
    tearDownClass = classmethod(support.BorrowingGLReviewPostgresTests.tearDownClass.__func__)
    setUp = support.BorrowingGLReviewPostgresTests.setUp
    session = support.BorrowingGLReviewPostgresTests.session

    def gates(self, db, company=None, user=None):
        return tuple(db.execute(text("""select
            public.borrowing_gl_review_authorized(:c,:u),
            public.purchase_gl_reviewer_allowed(:c,:u),
            public.inventory_transfer_review_authorized(:c,:u)"""),
            {"c": company or self.company, "u": user or self.owner}).one())

    def test_gate_requires_bound_actor_current_tenant_role_and_active_company(self):
        with self.session() as db:
            self.assertEqual(self.gates(db), (True, True, True))
            self.assertEqual(self.gates(db, user=self.staff), (False, False, False))
            self.assertEqual(self.gates(db, user=uuid4()), (False, False, False))
            self.assertEqual(self.gates(db, company=self.other), (False, False, False))
        with self.session(actor=self.staff, role="staff") as db:
            self.assertEqual(self.gates(db, user=self.staff), (False, False, False))
            self.assertEqual(self.gates(db), (False, False, False))
        with self.session(company=self.other) as db:
            self.assertEqual(self.gates(db), (False, False, False))
        with self.engine.begin() as conn:
            conn.execute(text("update companies set is_active=false where id=:c"), {"c": self.company})
        with self.session() as db:
            self.assertEqual(self.gates(db), (False, False, False))

    def direct_gate(self, db, user=None):
        return db.execute(text("select public.tenali_reviewer_gate_proof(:c,:u)"),
                          {"c": self.company, "u": user or self.owner}).scalar_one()

    def test_direct_gate_requires_active_owner_or_admin(self):
        with self.session() as db:
            self.assertTrue(self.direct_gate(db))
        with self.session(actor=self.staff, role="owner") as db:
            self.assertFalse(self.direct_gate(db, self.staff))
        for sql in ("update tenant_memberships set role='admin' where company_id=:c and user_id=:u",):
            with self.engine.begin() as conn:
                conn.execute(text(sql), {"c": self.company, "u": self.owner})
            with self.session() as db:
                self.assertTrue(self.direct_gate(db))
        for sql in ("update tenant_memberships set is_active=false where company_id=:c and user_id=:u",
                    "update tenant_memberships set is_active=true, role='staff' where company_id=:c and user_id=:u",
                    "update tenant_memberships set role='owner' where company_id=:c and user_id=:u;"
                    "update tenant_users set is_active=false where id=:u"):
            with self.engine.begin() as conn:
                for statement in sql.split(";"):
                    conn.execute(text(statement), {"c": self.company, "u": self.owner})
            with self.session() as db:
                self.assertFalse(self.direct_gate(db), sql)

    def test_role_change_waits_for_review_transaction(self):
        with self.session() as db:
            self.assertTrue(self.direct_gate(db))
            with self.engine.begin() as conn:
                conn.execute(text("set local lock_timeout='200ms'"))
                with self.assertRaises(DBAPIError) as failure, conn.begin_nested():
                    conn.execute(text("update tenant_memberships set role='staff' where company_id=:c and user_id=:u"),
                                 {"c": self.company, "u": self.owner})
                self.assertEqual(failure.exception.orig.sqlstate, "55P03")

    def test_api_authorization_matches_transaction_actor(self):
        from app.services.reviewer_session_proof import authorize_scoped_reviewer

        with self.session() as db:
            db.info["reviewer_proof_required"] = True
            authorize_scoped_reviewer(db, self.company, self.owner)
            with self.assertRaises(HTTPException) as failure:
                authorize_scoped_reviewer(db, self.company, self.staff)
            self.assertEqual(failure.exception.status_code, 401)
            with self.assertRaises(HTTPException):
                authorize_scoped_reviewer(db, self.other, self.owner)

    def test_downgrade_restores_proof_requirement(self):
        from alembic import command
        from alembic.config import Config

        cfg = Config(str(support.ROOT / "api" / "alembic.ini"))
        cfg.set_main_option("script_location", str(support.ROOT / "api" / "alembic"))
        command.downgrade(cfg, "109_test_vendor_refund_review")
        try:
            with self.session() as db:
                self.assertEqual(self.gates(db), (False, False, False))
        finally:
            command.upgrade(cfg, self.revision_target)
        with self.session() as db:
            self.assertEqual(self.gates(db), (True, True, True))
