"""Reconcile synthetic posted workflows and period reports at revision 089."""
from contextlib import contextmanager
import hashlib
import os
from pathlib import Path
import secrets
from uuid import uuid4

from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

import test_088_accountant_period_reports_owned_postgres as support


class AccountantPeriodReports089Tests(support.AccountantPeriodReports088Tests):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        try:
            from alembic import command
            from alembic.config import Config

            if os.environ.get("DATABASE_URL") != os.environ.get("BORROWING_GL_TEST_URL"):
                raise RuntimeError("DATABASE_URL changed before migration")
            root = Path(__file__).resolve().parents[2]
            config = Config(str(root / "api" / "alembic.ini"))
            config.set_main_option("script_location", str(root / "api" / "alembic"))
            command.upgrade(config, "089_reviewer_proof_gate")
            with cls.engine.connect() as conn:
                if conn.execute(text("select version_num from alembic_version")).scalar_one() != \
                        "089_reviewer_proof_gate":
                    raise RuntimeError("Unexpected migration revision")
            import test_borrowing_gl_review_postgres as gate_support
            gate_support.install_single_login_gate(cls.engine)

            cls.reviewer_login = "accountant_" + uuid4().hex
            password = secrets.token_hex(24)
            with cls.engine.begin() as conn:
                conn.execute(text(
                    f"create role {cls.reviewer_login} login noinherit nosuperuser "
                    "nocreatedb nocreaterole nobypassrls password "
                    f"'{password}'"
                ))
                conn.execute(text(f"grant tenali_runtime to {cls.reviewer_login}"))
                conn.execute(text(
                    f"alter role {cls.reviewer_login} set log_parameter_max_length = 0"
                ))
                conn.execute(text(
                    f"alter role {cls.reviewer_login} set log_parameter_max_length_on_error = 0"
                ))
                conn.execute(text(f"alter role {cls.reviewer_login} set log_statement = 'all'"))
            cls.reviewer_engine = create_engine(
                cls.engine.url.set(username=cls.reviewer_login, password=password),
                connect_args={"hostaddr": "127.0.0.1", "sslmode": "disable"},
                hide_parameters=True,
            )
            with cls.reviewer_engine.connect() as conn:
                identity = conn.execute(text("""select session_user,rolsuper,rolcreatedb,
                    rolcreaterole,rolbypassrls from pg_roles
                    where rolname=session_user""")).one()
                if identity != (cls.reviewer_login, False, False, False, False):
                    raise RuntimeError("Reviewer test login is not restricted")
        except BaseException:
            if hasattr(cls, "reviewer_engine"):
                cls.reviewer_engine.dispose()
            if hasattr(cls, "reviewer_login"):
                with cls.engine.begin() as conn:
                    conn.execute(text(f"drop role if exists {cls.reviewer_login}"))
            cls.tearDownClass()
            raise

    @classmethod
    def tearDownClass(cls):
        if hasattr(cls, "reviewer_engine"):
            cls.reviewer_engine.dispose()
        try:
            if hasattr(cls, "reviewer_login"):
                with cls.engine.begin() as conn:
                    conn.execute(text(f"drop role if exists {cls.reviewer_login}"))
        finally:
            super().tearDownClass()

    def _reviewer_cookie(self, company, actor):
        cookies = getattr(self, "_reviewer_cookies", None)
        if cookies is None:
            cookies = self._reviewer_cookies = {}
            self.addCleanup(self._remove_reviewer_cookies)
        key = (str(company), str(actor))
        if key not in cookies:
            cookie = secrets.token_urlsafe(48)
            digest = hashlib.sha256(cookie.encode("utf-8")).hexdigest()
            with self.engine.begin() as conn:
                conn.execute(text("""insert into tenant_sessions
                    (token_hash,user_id,company_id,expires_at)
                    values(:digest,:actor,:company,clock_timestamp()+interval '1 hour')"""),
                    {"digest": digest, "actor": actor, "company": company})
            cookies[key] = (cookie, digest)
        return cookies[key][0]

    def _remove_reviewer_cookies(self):
        cookies = getattr(self, "_reviewer_cookies", {})
        if cookies:
            with self.engine.begin() as conn:
                conn.execute(text("delete from tenant_sessions where token_hash = any(:hashes)"),
                             {"hashes": [digest for _, digest in cookies.values()]})

    def setUp(self):
        super().setUp()
        self.other_owner = uuid4()
        with self.engine.begin() as conn:
            conn.execute(text("""insert into tenant_users
                (id,company_id,email,display_name,password_hash)
                values(:id,:company,:email,'Synthetic other-tenant owner','test')"""),
                {"id": self.other_owner, "company": self.other,
                 "email": f"{self.other_owner}@example.invalid"})
            conn.execute(text("""insert into tenant_memberships(company_id,user_id,role,is_active)
                values(:company,:user,'owner',true)"""),
                {"company": self.other, "user": self.other_owner})

    @contextmanager
    def session(self, company=None, actor=None, role="owner"):
        from app.services.reviewer_session_proof import authorize_scoped_reviewer

        company = company or self.company
        if actor is None:
            actor = self.other_owner if company == self.other and hasattr(self, "other_owner") else self.owner
        cookie = self._reviewer_cookie(company, actor)
        with Session(self.reviewer_engine) as db:
            db.info.update(
                tenant_context={"company_id": str(company), "user_id": str(actor), "role": role},
                tenali_managed_schema=True,
                reviewer_proof_required=True,
                reviewer_cookie=cookie,
            )
            try:
                db.execute(text("set local role tenali_runtime"))
                db.execute(text("""select set_config('app.tenant_id',:company,true),
                    set_config('app.actor_user_id',:actor,true)"""),
                    {"company": str(company), "actor": str(actor)})
                authorize_scoped_reviewer(db, company, actor)
                yield db
                db.commit()
            except BaseException:
                db.rollback()
                raise

    def test_gate_requires_the_transaction_actor(self):
        with self.session() as db:
            self.assertEqual(tuple(db.execute(text("""select session_user,current_user,
                public.borrowing_gl_review_authorized(:company,:owner)"""),
                {"company": self.company, "owner": self.owner}).one()),
                (self.reviewer_login, "tenali_runtime", True))
        with self.reviewer_engine.begin() as conn:
            conn.execute(text("set local role tenali_runtime"))
            conn.execute(text("""select set_config('app.tenant_id',:company,true),
                set_config('app.actor_user_id',:actor,true)"""),
                {"company": str(self.company), "actor": str(self.other_owner)})
            self.assertFalse(conn.execute(text(
                "select public.borrowing_gl_review_authorized(:company,:owner)"),
                {"company": self.company, "owner": self.owner}).scalar_one())
