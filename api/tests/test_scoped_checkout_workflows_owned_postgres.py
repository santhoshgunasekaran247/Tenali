"""Exercise checkout workflows with a genuinely restricted scoped login."""
from contextlib import contextmanager
import hashlib
import secrets
from uuid import uuid4

from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

from app.core.protected_database import protect_database_parameters
import test_checkout_privacy_workflows_owned_postgres as workflows


class RestrictedLogin:
    revision_target = "088_reviewer_session_proof"

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.login = "scoped_checkout_" + uuid4().hex
        password = secrets.token_hex(24)
        with cls.engine.begin() as conn:
            conn.execute(text(f"create role {cls.login} login noinherit nosuperuser nocreatedb nocreaterole nobypassrls password '{password}'"))
            conn.execute(text(f"grant tenali_runtime to {cls.login}"))
            conn.execute(text(f"alter role {cls.login} set log_parameter_max_length=0"))
            conn.execute(text(f"alter role {cls.login} set log_parameter_max_length_on_error=0"))
        cls.scoped = create_engine(cls.engine.url.set(username=cls.login, password=password),
                                   connect_args={"hostaddr": "127.0.0.1", "sslmode": "disable"},
                                   hide_parameters=True)
        protect_database_parameters(cls.scoped)
        cls.ScopedSession = sessionmaker(bind=cls.scoped)

    @classmethod
    def tearDownClass(cls):
        cls.scoped.dispose()
        try:
            with cls.engine.begin() as conn:
                conn.execute(text(f"revoke tenali_runtime from {cls.login}"))
                conn.execute(text(f"drop role {cls.login}"))
        finally:
            super().tearDownClass()

    def cookie(self):
        if not hasattr(self, "_reviewer_cookie"):
            self._reviewer_cookie = secrets.token_urlsafe(48)
            digest = hashlib.sha256(self._reviewer_cookie.encode()).hexdigest()
            with self.engine.begin() as conn:
                conn.execute(text("""insert into tenant_sessions(token_hash,user_id,company_id,expires_at)
                    values(:digest,:user,:company,clock_timestamp()+interval '1 hour')"""),
                    {"digest": digest, "user": self.owner, "company": self.company})
        return self._reviewer_cookie

    @contextmanager
    def session(self, company=None, actor=None, role="owner"):
        company, actor = company or self.company, actor or self.owner
        if company != self.company:
            role = "public"
        with self.ScopedSession() as db:
            db.info.update(tenant_context={"company_id": str(company), "user_id": str(actor), "role": role},
                           tenali_managed_schema=True)
            if role in {"owner", "admin"}:
                db.info["reviewer_cookie"] = self.cookie()
            try:
                yield db
                db.commit()
            except BaseException:
                db.rollback()
                raise


class ScopedCheckoutTests(RestrictedLogin, workflows.MigratedCheckoutTests):
    pass


class ScopedOrderTests(RestrictedLogin, workflows.MigratedOrderTests):
    pass


class ScopedPaymentTests(RestrictedLogin, workflows.MigratedPaymentTests):
    pass


class ScopedShipmentTests(RestrictedLogin, workflows.MigratedShipmentTests):
    pass
