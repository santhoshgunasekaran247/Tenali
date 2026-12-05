"""Parameter protection on an owned disposable PostgreSQL cluster."""
import importlib.util
import os
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from sqlalchemy import create_engine, event, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from app.core.protected_database import ProtectedDatabaseUnavailable, protect_database_parameters, protected_transport
from postgres_test_safety import validated_test_url


class ProtectedTransportTests(unittest.TestCase):
    def test_remote_requires_psycopg_tls_and_hostname_verification(self):
        info = SimpleNamespace(pgconn=SimpleNamespace(ssl_in_use=True),
                               get_parameters=lambda: {"sslmode": "verify-full"})
        conn = SimpleNamespace(engine=SimpleNamespace(url=SimpleNamespace(host="db.example.test")),
                               dialect=SimpleNamespace(driver="psycopg"),
                               connection=SimpleNamespace(driver_connection=SimpleNamespace(info=info)))
        self.assertTrue(protected_transport(conn, "192.0.2.1", "192.0.2.2"))
        info.pgconn.ssl_in_use = False
        self.assertFalse(protected_transport(conn, "192.0.2.1", "192.0.2.2"))
        info.pgconn.ssl_in_use = True
        info.get_parameters = lambda: {"sslmode": "require"}
        self.assertFalse(protected_transport(conn, "192.0.2.1", "192.0.2.2"))


@unittest.skipUnless(os.environ.get("BORROWING_GL_TEST_URL"), "Use the owned PostgreSQL runner")
class ProtectedDatabaseTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        url, host = validated_test_url(os.environ["BORROWING_GL_TEST_URL"], [])
        if url.username != "borrowing_test":
            raise RuntimeError("Unexpected owned test login")
        bootstrap = create_engine(url, connect_args={"hostaddr": host, "sslmode": "disable"})
        try:
            with bootstrap.begin() as conn:
                conn.execute(text("alter role borrowing_test set log_parameter_max_length=0"))
                conn.execute(text("alter role borrowing_test set log_parameter_max_length_on_error=0"))
                conn.execute(text("alter role borrowing_test set pgaudit.log_parameter='off'"))
                conn.execute(text("alter role borrowing_test set auto_explain.log_parameter_max_length=0"))
        finally:
            bootstrap.dispose()
        cls.engine = create_engine(url, connect_args={"hostaddr": host, "sslmode": "disable"},
                                   hide_parameters=True)
        protect_database_parameters(cls.engine)

    @classmethod
    def tearDownClass(cls):
        cls.engine.dispose()

    def test_safe_settings_allow_parameterized_sql(self):
        with self.engine.begin() as conn:
            self.assertEqual(conn.execute(text("select :value"), {"value": "ok"}).scalar_one(), "ok")

    def test_unsafe_settings_block_next_statement_before_its_parameters_are_sent(self):
        for setting, value in (
            ("log_parameter_max_length", "10"),
            ("log_parameter_max_length_on_error", "10"),
            ("pgaudit.log_parameter", "'on'"),
            ("auto_explain.log_parameter_max_length", "'10'"),
        ):
            with self.subTest(setting=setting):
                with self.engine.connect() as conn:
                    transaction = conn.begin()
                    try:
                        conn.execute(text(f"set local {setting}={value}"))
                        with self.assertRaises(ProtectedDatabaseUnavailable) as failure:
                            conn.execute(text("select :secret"), {"secret": "replayable-secret"})
                        self.assertNotIn("replayable-secret", str(failure.exception))
                    finally:
                        transaction.rollback()

    def test_engine_without_hidden_parameters_is_rejected(self):
        url, host = validated_test_url(os.environ["BORROWING_GL_TEST_URL"], [])
        engine = create_engine(url, connect_args={"hostaddr": host, "sslmode": "disable"})
        try:
            with self.assertRaises(ProtectedDatabaseUnavailable):
                protect_database_parameters(engine)
        finally:
            engine.dispose()

    def test_failed_statement_can_roll_back_savepoint_and_continue(self):
        with self.engine.begin() as conn:
            with self.assertRaises(DBAPIError):
                with conn.begin_nested():
                    conn.execute(text("select 1/0"))
            self.assertEqual(conn.execute(text("select :value"), {"value": "ok"}).scalar_one(), "ok")

    def test_application_engine_installs_guard_when_enabled(self):
        source = Path(__file__).resolve().parents[1] / "app" / "core" / "database.py"
        spec = importlib.util.spec_from_file_location("test_protected_app_database", source)
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        with patch("dotenv.load_dotenv"), patch.dict(os.environ, {
            "DATABASE_URL": os.environ["BORROWING_GL_TEST_URL"],
            "TENALI_PROTECTED_DATABASE_PARAMETERS": "true",
        }):
            spec.loader.exec_module(module)
        try:
            self.assertTrue(module.engine.hide_parameters)
            with module.engine.begin() as conn:
                self.assertEqual(conn.execute(text("select :value"), {"value": "ok"}).scalar_one(), "ok")
                conn.execute(text("set local log_parameter_max_length=10"))
                with self.assertRaises(ProtectedDatabaseUnavailable):
                    conn.execute(text("select :value"), {"value": "secret"})
        finally:
            event.remove(Session, "after_begin", module.apply_tenant_scope)
            module.engine.dispose()
