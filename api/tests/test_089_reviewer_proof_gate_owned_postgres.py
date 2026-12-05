"""Adversarial checks on a runner-owned disposable PostgreSQL cluster only."""
import hashlib
import hmac
import logging
import os
from pathlib import Path
import time
import unittest

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

import test_reviewer_session_proof_owned_postgres as proof_support
import test_borrowing_gl_review_postgres as support


@unittest.skipUnless(os.environ.get("BORROWING_GL_TEST_URL"), "Use the owned PostgreSQL runner")
class ReviewerGateTests(unittest.TestCase):
    revision_target = "089_reviewer_proof_gate"
    legacy_reviewer_proof = True
    setUp = support.BorrowingGLReviewPostgresTests.setUp
    tearDownClass = classmethod(proof_support.ReviewerSessionProofTests.tearDownClass.__func__)
    connection = proof_support.ReviewerSessionProofTests.connection
    insert_session = proof_support.ReviewerSessionProofTests.insert_session

    @classmethod
    def setUpClass(cls):
        proof_support.ReviewerSessionProofTests.setUpClass.__func__(cls)
        try:
            from app.core.protected_database import protect_database_parameters
            protect_database_parameters(cls.scoped)
        except BaseException:
            proof_support.ReviewerSessionProofTests.tearDownClass.__func__(cls)
            raise

    def bind(self, conn, company=None, actor=None):
        conn.execute(text("""select set_config('app.tenant_id',:company,true),
            set_config('app.actor_user_id',:actor,true)"""),
            {"company": str(company or self.company), "actor": str(actor or self.owner)})

    def proof(self, conn, cookie, company=None, actor=None):
        company, actor = company or self.company, actor or self.owner
        pid, tx, backend, server = conn.execute(
            text("select * from public.tenali_reviewer_proof_context()")).one()
        message = f"tenali-reviewer-v1:{pid}:{tx}:{backend}:{server}:{company}:{actor}".encode("ascii")
        return hmac.digest(hashlib.sha256(cookie.encode()).digest(), message, "sha256").hex()

    def set_proof(self, conn, proof):
        conn.execute(text("select set_config('app.reviewer_proof',:proof,true)"), {"proof": proof})

    def gates(self, conn, company=None, actor=None):
        return conn.execute(text("""select
            public.borrowing_gl_review_authorized(:c,:u),
            public.purchase_gl_reviewer_allowed(:c,:u),
            public.inventory_transfer_review_authorized(:c,:u)"""),
            {"c": company or self.company, "u": actor or self.owner}).one()

    def assert_gates(self, conn, expected, company=None, actor=None):
        self.assertEqual(tuple(self.gates(conn, company, actor)), (expected,) * 3)

    def test_valid_reviews_and_forged_inputs(self):
        cookie, _ = self.insert_session()
        with self.connection() as conn:
            self.bind(conn)
            self.assert_gates(conn, False)
            for value in ("", "f" * 63, "f" * 65, "g" * 64, "f" * 63 + "\n", "0" * 64):
                self.set_proof(conn, value)
                self.assert_gates(conn, False)
            proof = self.proof(conn, cookie)
            self.set_proof(conn, proof.upper())
            self.assert_gates(conn, True)
            self.assert_gates(conn, False, actor=self.staff)
            self.assert_gates(conn, False, company=self.other)
            self.bind(conn, actor=self.staff)
            self.assert_gates(conn, False)
            self.assert_gates(conn, False, actor=self.staff)
            self.bind(conn, company=self.other)
            self.assert_gates(conn, False)
            self.assert_gates(conn, False, company=self.other)
            self.bind(conn)
            conn.execute(text("select set_config('app.actor_user_id','invalid',true)"))
            self.assert_gates(conn, False)
            self.bind(conn)
            self.assert_gates(conn, True)
            args = {"c": self.company, "u": self.owner, "p": self.party, "a": self.asset}
            conn.execute(text("""insert into borrowing_gl_reviews
                (company_id,party_id,ledger_account_id,side,reviewed_by,notes)
                values(:c,:p,:a,'asset',:u,'Synthetic review')"""), args)
            conn.execute(text("""insert into inventory_transfer_reviews
                (company_id,reviewed_by,review_date,inventory_account_id,reviewed_value,notes)
                values(:c,:u,current_date,:a,0,'Synthetic review')"""), args)
            purchase = """insert into purchases(company_id,vendor_party_id,purchase_date,subtotal,total,receipt_type,
                purchase_gl_service_attested,purchase_gl_reviewed_by,line_items)
                values(:c,:p,current_date,10,10,'SERVICE',true,:u,'[]')"""
            savepoint = conn.begin_nested()
            conn.execute(text(purchase), args)
            savepoint.rollback()
            self.set_proof(conn, "0" * 64)
            for statement, reason in (
                ("""insert into borrowing_gl_reviews(company_id,party_id,ledger_account_id,side,reviewed_by,notes)
                   values(:c,:p,:a,'asset',:u,'Rejected review')""", "review requires"),
                ("""insert into inventory_transfer_reviews(company_id,reviewed_by,review_date,inventory_account_id,reviewed_value,notes)
                   values(:c,:u,current_date,:a,0,'Rejected review')""", "review requires"),
                (purchase, "requires tenant owner or administrator review"),
            ):
                with self.assertRaises(DBAPIError) as failure:
                    with conn.begin_nested():
                        conn.execute(text(statement), args)
                self.assertIn(reason, str(failure.exception).lower())

    def test_replay_expiry_revocation_and_reset_role(self):
        cookie, digest = self.insert_session(expiry="2 seconds")
        with self.connection() as first:
            self.bind(first)
            proof = self.proof(first, cookie)
            self.set_proof(first, proof)
            self.assert_gates(first, True)
            with self.connection() as second:
                self.bind(second)
                self.set_proof(second, proof)
                self.assert_gates(second, False)
            time.sleep(2.1)
            self.assert_gates(first, False)
        with self.connection() as later:
            self.bind(later)
            self.set_proof(later, proof)
            self.assert_gates(later, False)
        cookie, digest = self.insert_session()
        with self.connection() as conn:
            self.bind(conn)
            self.set_proof(conn, self.proof(conn, cookie))
            self.assert_gates(conn, True)
            conn.execute(text("reset role"))
            with self.assertRaises(DBAPIError):
                with conn.begin_nested():
                    self.gates(conn)
            conn.execute(text("set local role tenali_runtime"))
            self.assert_gates(conn, True)
        with self.engine.begin() as conn:
            conn.execute(text("delete from tenant_sessions where token_hash=:hash"), {"hash": digest})
        with self.connection() as conn:
            self.bind(conn)
            self.set_proof(conn, self.proof(conn, cookie))
            self.assert_gates(conn, False)
        with self.engine.begin() as conn:
            conn.execute(text("set local role tenali_runtime"))
            self.bind(conn)
            self.set_proof(conn, "0" * 64)
            self.assert_gates(conn, False)

    def test_authority_locked_and_privileged_login_cannot_impersonate(self):
        cookie, digest = self.insert_session()
        with self.connection() as conn:
            self.bind(conn)
            self.set_proof(conn, self.proof(conn, cookie))
            self.assert_gates(conn, True)
            with self.engine.begin() as authority:
                authority.execute(text("set local lock_timeout='200ms'"))
                for sql, params in (
                    ("delete from tenant_sessions where token_hash=:hash", {"hash": digest}),
                    ("update tenant_memberships set role='staff' where company_id=:c and user_id=:u",
                     {"c": self.company, "u": self.owner}),
                ):
                    with self.assertRaises(DBAPIError) as failure:
                        with authority.begin_nested():
                            authority.execute(text(sql), params)
                    self.assertEqual(failure.exception.orig.sqlstate, "55P03")
        with self.engine.begin() as authority:
            authority.execute(text("update tenant_memberships set role='staff' where company_id=:c and user_id=:u"),
                              {"c": self.company, "u": self.owner})
        with self.connection() as conn:
            self.bind(conn)
            self.set_proof(conn, self.proof(conn, cookie))
            self.assert_gates(conn, False)
        with self.engine.begin() as authority:
            authority.execute(text("update tenant_memberships set role='owner' where company_id=:c and user_id=:u"),
                              {"c": self.company, "u": self.owner})
            authority.execute(text("set local log_parameter_max_length=0"))
            authority.execute(text("set local log_parameter_max_length_on_error=0"))
            authority.execute(text(f"set local session authorization {self.role}"))
            authority.execute(text("set local role tenali_runtime"))
            self.bind(authority)
            pid, tx, backend, server = authority.execute(text("""select pg_backend_pid(),txid_current(),
                (extract(epoch from a.backend_start)*1000000)::bigint,
                (extract(epoch from pg_postmaster_start_time())*1000000)::bigint
                from pg_stat_activity a where a.pid=pg_backend_pid()""")).one()
            message = f"tenali-reviewer-v1:{pid}:{tx}:{backend}:{server}:{self.company}:{self.owner}".encode("ascii")
            forged = hmac.digest(hashlib.sha256(cookie.encode()).digest(), message, "sha256").hex()
            self.set_proof(authority, forged)
            self.assert_gates(authority, False)

    def test_logs_volatility_and_unsafe_downgrade(self):
        cookie, digest = self.insert_session()
        with self.assertLogs("sqlalchemy.engine.Engine", level=logging.INFO) as logs:
            with self.connection() as conn:
                self.bind(conn)
                proof = self.proof(conn, cookie)
                self.set_proof(conn, proof)
                self.assert_gates(conn, True)
                with self.assertRaises(DBAPIError) as failure:
                    with conn.begin_nested():
                        conn.execute(text("select :proof, 1/0"), {"proof": proof})
                self.assertNotIn(proof, str(failure.exception))
        combined = "\n".join(logs.output) + (
            Path(os.environ["BORROWING_GL_TEST_DATA"]).parent / "postgres.log").read_text(encoding="utf-8")
        for secret in (cookie, digest, proof):
            self.assertNotIn(secret, combined)
        with self.engine.connect() as conn:
            values = conn.execute(text("""select provolatile from pg_proc
                where oid in ('public.borrowing_gl_review_authorized(uuid,uuid)'::regprocedure,
                    'public.purchase_gl_reviewer_allowed(uuid,uuid)'::regprocedure,
                    'public.inventory_transfer_review_authorized(uuid,uuid)'::regprocedure,
                    'public.tenali_reviewer_gate_proof(uuid,uuid)'::regprocedure)""")).scalars().all()
            self.assertEqual(values.count("v"), 4)
        from alembic import command
        from alembic.config import Config
        cfg = Config(str(support.ROOT / "api" / "alembic.ini"))
        cfg.set_main_option("script_location", str(support.ROOT / "api" / "alembic"))
        with self.assertRaises(NotImplementedError):
            command.downgrade(cfg, "088_reviewer_session_proof")
        with self.engine.connect() as conn:
            self.assertEqual(conn.execute(text("select version_num from alembic_version")).scalar_one(),
                             self.revision_target)
