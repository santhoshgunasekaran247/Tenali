"""Adversarial tests for the unconnected reviewer proof on owned PostgreSQL."""
from contextlib import contextmanager
import hashlib
import hmac
import os
import secrets
import time
import unittest
from uuid import uuid4

from sqlalchemy import create_engine, text
from sqlalchemy.exc import DBAPIError

import test_borrowing_gl_review_postgres as support


@unittest.skipUnless(os.environ.get("BORROWING_GL_TEST_URL"), "Use the owned PostgreSQL runner")
class ReviewerSessionProofTests(unittest.TestCase):
    revision_target = "088_reviewer_session_proof"
    legacy_reviewer_proof = True
    setUp = support.BorrowingGLReviewPostgresTests.setUp

    @classmethod
    def setUpClass(cls):
        support.BorrowingGLReviewPostgresTests.setUpClass.__func__(cls)
        cls.role = "proof_" + uuid4().hex
        password = secrets.token_hex(24)
        try:
            with cls.engine.begin() as conn:
                conn.execute(text(f"create role {cls.role} login noinherit nosuperuser nocreatedb nocreaterole nobypassrls password '{password}'"))
                conn.execute(text(f"grant tenali_runtime to {cls.role}"))
                conn.execute(text(f"alter role {cls.role} set log_parameter_max_length = 0"))
                conn.execute(text(f"alter role {cls.role} set log_parameter_max_length_on_error = 0"))
                conn.execute(text(f"alter role {cls.role} set log_statement = 'all'"))
            cls.scoped = create_engine(cls.engine.url.set(username=cls.role, password=password),
                                       connect_args={"hostaddr": "127.0.0.1", "sslmode": "disable"},
                                       hide_parameters=True)
        except BaseException:
            support.BorrowingGLReviewPostgresTests.tearDownClass.__func__(cls)
            raise

    @classmethod
    def tearDownClass(cls):
        cls.scoped.dispose()
        try:
            with cls.engine.begin() as conn:
                conn.execute(text(f"revoke tenali_runtime from {cls.role}"))
                conn.execute(text(f"drop role {cls.role}"))
        finally:
            support.BorrowingGLReviewPostgresTests.tearDownClass.__func__(cls)

    @contextmanager
    def connection(self):
        with self.scoped.connect() as conn:
            with conn.begin():
                conn.execute(text("set local role tenali_runtime"))
                yield conn

    def insert_session(self, actor=None, cookie=None, expiry="1 hour"):
        actor = actor or self.owner
        cookie = cookie or secrets.token_urlsafe(48)
        digest = hashlib.sha256(cookie.encode()).hexdigest()
        with self.engine.begin() as conn:
            conn.execute(text("""insert into tenant_sessions(token_hash,user_id,company_id,expires_at)
                values(:digest,:actor,:company,clock_timestamp()+cast(:expiry as interval))"""),
                {"digest": digest, "actor": actor, "company": self.company, "expiry": expiry})
        return cookie, digest

    def verify(self, conn, cookie, company=None, actor=None):
        """Exercise the revision-088 primitive directly; the API no longer uses it."""
        company, actor = company or self.company, actor or self.owner
        if not conn.execute(text("select public.tenali_reviewer_proof_ready()")).scalar_one():
            return False
        context = conn.execute(text("select * from public.tenali_reviewer_proof_context()")).one_or_none()
        if context is None:
            return False
        pid, tx, backend, server = context
        message = f"tenali-reviewer-v1:{pid}:{tx}:{backend}:{server}:{company}:{actor}".encode("ascii")
        proof = hmac.digest(hashlib.sha256(cookie.encode()).digest(), message, "sha256")
        return conn.execute(text("select public.tenali_verify_reviewer_proof(:company,:user,:proof)"),
                            {"company": company, "user": actor, "proof": proof}).scalar_one()

    def test_valid_forged_expired_revoked_and_role_change(self):
        cookie, digest = self.insert_session()
        staff_cookie, _ = self.insert_session(actor=self.staff)
        with self.connection() as conn:
            self.assertTrue(self.verify(conn, cookie))
            self.assertFalse(self.verify(conn, cookie, company=self.other))
            self.assertFalse(self.verify(conn, cookie, actor=self.staff))
            self.assertFalse(self.verify(conn, staff_cookie, actor=self.staff))
            self.assertFalse(self.verify(conn, "wrong-cookie"))
            conn.execute(text("""select set_config('app.tenant_id',:company,true),
                set_config('app.actor_user_id',:actor,true)"""),
                {"company": str(self.other), "actor": str(self.staff)})
            self.assertFalse(self.verify(conn, cookie, company=self.other, actor=self.staff))
        with self.engine.begin() as conn:
            conn.execute(text("update tenant_sessions set expires_at=clock_timestamp()-interval '1 second' where token_hash=:hash"),
                         {"hash": digest})
        with self.connection() as conn:
            self.assertFalse(self.verify(conn, cookie))
        with self.engine.begin() as conn:
            conn.execute(text("delete from tenant_sessions where token_hash=:hash"), {"hash": digest})
        with self.connection() as conn:
            self.assertFalse(self.verify(conn, cookie))
        cookie, digest = self.insert_session()
        with self.engine.begin() as conn:
            conn.execute(text("update tenant_memberships set role='staff' where company_id=:company and user_id=:user"),
                         {"company": self.company, "user": self.owner})
        with self.connection() as conn:
            self.assertFalse(self.verify(conn, cookie))

    def test_inactive_authority_and_expiration_are_rechecked(self):
        cookie, _ = self.insert_session()
        cases = (
            ("tenant_users", "id=:user", {"user": self.owner}),
            ("tenant_memberships", "company_id=:company and user_id=:user",
             {"company": self.company, "user": self.owner}),
            ("companies", "id=:company", {"company": self.company}),
        )
        for table, where, params in cases:
            with self.engine.begin() as conn:
                conn.execute(text(f"update {table} set is_active=false where {where}"), params)
            try:
                with self.connection() as conn:
                    self.assertFalse(self.verify(conn, cookie))
            finally:
                with self.engine.begin() as conn:
                    conn.execute(text(f"update {table} set is_active=true where {where}"), params)
        short_cookie, _ = self.insert_session(expiry="1 second")
        with self.connection() as conn:
            self.assertTrue(self.verify(conn, short_cookie))
            time.sleep(1.1)
            self.assertFalse(self.verify(conn, short_cookie))

    def test_backend_and_transaction_bound(self):
        cookie, _ = self.insert_session()
        with self.connection() as first:
            ready = first.execute(text("select public.tenali_reviewer_proof_ready()")).scalar_one()
            identity = first.execute(text("""select session_user,current_setting('role'),
                usename,usesysid,(select oid from pg_roles where rolname=session_user)
                from pg_stat_activity where pid=pg_backend_pid()""")).one()
            self.assertTrue(ready, repr(identity))
            pid, tx, backend, server = first.execute(
                text("select * from public.tenali_reviewer_proof_context()")).one()
            self.assertIsNotNone(backend, repr(identity))
            message = f"tenali-reviewer-v1:{pid}:{tx}:{backend}:{server}:{self.company}:{self.owner}".encode("ascii")
            proof = hmac.digest(hashlib.sha256(cookie.encode()).digest(), message, "sha256")
            query = text("select public.tenali_verify_reviewer_proof(:company,:user,:proof)")
            args = {"company": self.company, "user": self.owner, "proof": proof}
            self.assertTrue(first.execute(query, args).scalar_one())
            with self.connection() as second:
                self.assertFalse(second.execute(query, args).scalar_one())
        with self.connection() as new_transaction:
            self.assertFalse(new_transaction.execute(query, args).scalar_one())

    def test_reset_role_does_not_expose_authority(self):
        with self.scoped.connect() as conn:
            with conn.begin():
                conn.execute(text("set local role tenali_runtime"))
                for query in ("select token_hash from tenant_sessions",
                              "select * from tenali_reviewer_private.matches('x','x',''::bytea)",
                              "select credentials from shop_orders"):
                    with self.assertRaises(DBAPIError) as failure:
                        with conn.begin_nested():
                            conn.execute(text(query))
                    self.assertEqual(failure.exception.orig.sqlstate, "42501")
                conn.execute(text("reset role"))
                self.assertEqual(conn.execute(text("select current_user")).scalar_one(), self.role)
                for query in ("select token_hash from tenant_sessions",
                              "select credentials from shop_orders",
                              "select public.tenali_reviewer_proof_ready()",
                              "set role borrowing_test"):
                    with self.assertRaises(DBAPIError) as failure:
                        with conn.begin_nested():
                            conn.execute(text(query))
                    self.assertEqual(failure.exception.orig.sqlstate, "42501")

    def test_revocation_and_role_change_wait_for_proof_transaction(self):
        cookie, digest = self.insert_session()
        for update, params in (
            ("delete from tenant_sessions where token_hash=:hash", {"hash": digest}),
            ("update tenant_memberships set role='staff' where company_id=:company and user_id=:user",
             {"company": self.company, "user": self.owner}),
        ):
            with self.connection() as scoped:
                self.assertTrue(self.verify(scoped, cookie))
                with self.engine.connect() as authority:
                    with authority.begin():
                        authority.execute(text("set local lock_timeout='200ms'"))
                        with self.assertRaises(DBAPIError) as failure:
                            with authority.begin_nested():
                                authority.execute(text(update), params)
                        self.assertEqual(failure.exception.orig.sqlstate, "55P03")
        with self.engine.begin() as authority:
            authority.execute(text("delete from tenant_sessions where token_hash=:hash"), {"hash": digest})
        with self.connection() as scoped:
            self.assertFalse(self.verify(scoped, cookie))

    def test_preflight_rejects_unsafe_privileges_logging_and_isolation(self):
        cookie, _ = self.insert_session()
        with self.engine.begin() as conn:
            conn.execute(text("set local role tenali_runtime"))
            self.assertFalse(conn.execute(text("select public.tenali_reviewer_proof_ready()")).scalar_one())
        with self.engine.begin() as conn:
            conn.execute(text("grant select(token_hash) on tenant_sessions to tenali_runtime"))
        try:
            with self.connection() as conn:
                self.assertFalse(self.verify(conn, cookie))
        finally:
            with self.engine.begin() as conn:
                conn.execute(text("revoke select(token_hash) on tenant_sessions from tenali_runtime"))
        with self.engine.begin() as conn:
            conn.execute(text("grant create on schema tenali_reviewer_private to tenali_runtime"))
        try:
            with self.connection() as conn:
                self.assertFalse(self.verify(conn, cookie))
        finally:
            with self.engine.begin() as conn:
                conn.execute(text("revoke create on schema tenali_reviewer_private from tenali_runtime"))
        other_role = "proof_extra_" + uuid4().hex
        with self.engine.begin() as conn:
            conn.execute(text(f"create role {other_role} nologin"))
            conn.execute(text(f"grant {other_role} to {self.role}"))
        try:
            with self.connection() as conn:
                self.assertFalse(self.verify(conn, cookie))
        finally:
            with self.engine.begin() as conn:
                conn.execute(text(f"revoke {other_role} from {self.role}"))
                conn.execute(text(f"drop role {other_role}"))
        with self.scoped.connect().execution_options(isolation_level="REPEATABLE READ") as conn:
            with conn.begin():
                conn.execute(text("set local role tenali_runtime"))
                self.assertFalse(self.verify(conn, cookie))
        for setting in ("pgaudit.log_parameter", "auto_explain.log_parameter_max_length"):
            with self.connection() as conn:
                conn.execute(text("select set_config(:setting,'1',true)"), {"setting": setting})
                self.assertFalse(conn.execute(text("select public.tenali_reviewer_proof_ready()")).scalar_one())
        with self.engine.begin() as conn:
            conn.execute(text(f"alter role {self.role} set log_parameter_max_length = 1"))
        self.scoped.dispose()
        try:
            with self.connection() as conn:
                self.assertFalse(self.verify(conn, cookie))
        finally:
            with self.engine.begin() as conn:
                conn.execute(text(f"alter role {self.role} set log_parameter_max_length = 0"))
            self.scoped.dispose()

    def test_privileged_login_cannot_impersonate_limited_session_authorization(self):
        with self.engine.connect() as conn:
            with conn.begin():
                conn.execute(text("set local log_parameter_max_length=0"))
                conn.execute(text("set local log_parameter_max_length_on_error=0"))
                conn.execute(text(f"set local session authorization {self.role}"))
                conn.execute(text("set local role tenali_runtime"))
                authenticated = conn.execute(text("""select usename from pg_stat_activity
                    where pid=pg_backend_pid()""")).scalar_one()
                self.assertNotEqual(authenticated, self.role)
                self.assertFalse(conn.execute(text("select public.tenali_reviewer_proof_ready()")).scalar_one())

    def test_migration_round_trip_preserves_default_and_never_activates(self):
        from alembic import command
        from alembic.config import Config
        cfg = Config(str(support.ROOT / "api" / "alembic.ini"))
        cfg.set_main_option("script_location", str(support.ROOT / "api" / "alembic"))
        command.downgrade(cfg, "087_checkout_history_privacy")
        with self.engine.connect() as conn:
            self.assertIsNone(conn.execute(text("""select to_regprocedure(
                'public.tenali_verify_reviewer_proof(uuid,uuid,bytea)')""")).scalar_one())
        command.upgrade(cfg, self.revision_target)
        cookie, _ = self.insert_session()
        with self.connection() as conn:
            self.assertTrue(self.verify(conn, cookie))
