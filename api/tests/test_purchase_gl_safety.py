import importlib.util
import os
from pathlib import Path
import secrets
import shutil
import subprocess
import unittest
from unittest.mock import MagicMock, Mock, patch
from uuid import uuid4

import dotenv

import purchase_gl_test_support as support
import run_purchase_gl_isolated as runner


class PurchaseDatabaseSafetyTests(unittest.TestCase):
    def setUp(self):
        self.cluster = support.ROOT / (".purchase-gl-test-" + uuid4().hex)
        self.data = self.cluster / "data"
        self.data.mkdir(parents=True)
        self.token = secrets.token_hex(24)
        (self.cluster / "owner.token").write_text(self.token, encoding="ascii")
        self.addCleanup(lambda: shutil.rmtree(self.cluster) if self.cluster.exists() else None)
        self.raw = "postgresql+psycopg://purchase_test:fake-password@127.0.0.1:56784/purchase_gl_test"
        self.env = {
            "DATABASE_URL": self.raw, "PURCHASE_GL_TEST_DATABASE_URL": self.raw,
            "PURCHASE_GL_TEST_PORT": "56784", "PURCHASE_GL_TEST_DATA_DIRECTORY": str(self.data),
            "PURCHASE_GL_TEST_OWNER_TOKEN": self.token,
        }

    def test_skipped_import_leaves_dotenv_unchanged(self):
        original = dotenv.load_dotenv
        with patch.dict(os.environ, {}, clear=True):
            spec = importlib.util.spec_from_file_location("skipped_purchase_postgres",
                Path(__file__).with_name("test_purchase_gl_postgres.py"))
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            self.assertTrue(module.PurchasePostgresTests.__unittest_skip__)
        self.assertIs(dotenv.load_dotenv, original)

    def test_absent_unsafe_or_configured_database_never_reaches_engine_or_migrations(self):
        scenarios = [
            ({}, {}, unittest.SkipTest),
            ({**self.env, "DATABASE_URL": "different"}, {}, ValueError),
            ({**self.env, "DATABASE_URL": self.raw.replace("127.0.0.1", "remote"),
              "PURCHASE_GL_TEST_DATABASE_URL": self.raw.replace("127.0.0.1", "remote")}, {}, ValueError),
            (self.env, {"DATABASE_URL": "postgresql://app@remote/purchase_gl_test"}, ValueError),
            ({**self.env, "PURCHASE_GL_TEST_DATA_DIRECTORY": str(support.ROOT)}, {}, ValueError),
            ({**self.env, "PURCHASE_GL_TEST_OWNER_TOKEN": "f" * 48}, {}, ValueError),
        ]
        for env, configured, error in scenarios:
            migration = Mock()
            with self.subTest(env=tuple(env)), patch.dict(os.environ, env, clear=True), \
                 patch.object(dotenv, "dotenv_values", return_value=configured), \
                 patch.object(support, "create_engine") as engine, self.assertRaises(error):
                support.prepare_database(migration)
            engine.assert_not_called()
            migration.assert_not_called()

    def engine_for(self, live):
        engine = MagicMock()
        engine.connect.return_value.__enter__.return_value.execute.return_value.mappings.return_value.one.return_value = live
        return engine

    def test_live_server_mismatch_cannot_reach_migrations(self):
        expected = {"username": "purchase_test", "database": "purchase_gl_test", "host": "127.0.0.1",
                    "port": 56784, "data_directory": str(self.data)}
        original = dotenv.load_dotenv
        for key, value in (("username", "other"), ("database", "production"), ("host", "10.0.0.1"),
                           ("port", 5432), ("data_directory", str(support.ROOT))):
            engine = self.engine_for({**expected, key: value})
            migration = Mock()
            with self.subTest(key=key), patch.dict(os.environ, self.env, clear=True), \
                 patch.object(dotenv, "dotenv_values", return_value={}), \
                 patch.object(support, "create_engine", return_value=engine), self.assertRaises(ValueError):
                support.prepare_database(migration)
            migration.assert_not_called()
            engine.dispose.assert_called_once()
            self.assertIs(dotenv.load_dotenv, original)

    def test_dotenv_patch_is_scoped_and_restored_even_when_migrations_fail(self):
        live = {"username": "purchase_test", "database": "purchase_gl_test", "host": "127.0.0.1",
                "port": 56784, "data_directory": str(self.data)}
        original = dotenv.load_dotenv
        for fail in (False, True):
            engine = self.engine_for(live)
            def migrate(_):
                self.assertIsNot(dotenv.load_dotenv, original)
                self.assertFalse(dotenv.load_dotenv())
                if fail:
                    raise RuntimeError("Migration failed")
            with patch.dict(os.environ, self.env, clear=True), patch.object(dotenv, "dotenv_values", return_value={}), \
                 patch.object(support, "create_engine", return_value=engine):
                if fail:
                    with self.assertRaises(RuntimeError):
                        support.prepare_database(migrate)
                else:
                    self.assertIs(support.prepare_database(migrate), engine)
            self.assertIs(dotenv.load_dotenv, original)

    def test_failed_start_with_live_postmaster_and_failed_stop_retains_cluster(self):
        (self.data / "postmaster.pid").write_text("fake-pid", encoding="ascii")
        with patch.object(runner.subprocess, "run", return_value=Mock(returncode=1)) as command, \
             patch.object(runner.shutil, "rmtree") as remove, self.assertRaises(RuntimeError):
            runner.cleanup_cluster(self.cluster, Path("own-binaries"), {})
        remove.assert_not_called()
        self.assertTrue(self.data.exists())
        self.assertIn("stop", command.call_args.args[0])

    def test_main_failed_start_and_failed_stop_never_delete_created_cluster(self):
        created = []
        def command(args, **kwargs):
            if args[0].endswith("initdb.exe"):
                data = Path(args[args.index("-D") + 1])
                data.mkdir()
                (data / "postgresql.conf").write_text("", encoding="ascii")
                created.append(data.parent)
                self.addCleanup(lambda: shutil.rmtree(data.parent) if data.parent.exists() else None)
            elif "start" in args:
                data = Path(args[args.index("-D") + 1])
                (data / "postmaster.pid").write_text("fake-pid", encoding="ascii")
                raise subprocess.CalledProcessError(1, args)
            return Mock(returncode=1)
        with patch.object(runner.Path, "is_file", return_value=True), \
             patch.object(runner.subprocess, "run", side_effect=command), \
             patch.object(runner.shutil, "rmtree") as remove, self.assertRaises(RuntimeError):
            runner.main()
        remove.assert_not_called()
        self.assertEqual(len(created), 1)
        self.assertTrue((created[0] / "data" / "postmaster.pid").exists())

    def test_status_must_prove_cluster_is_not_running_before_deletion(self):
        for code in (0, 1, 4):
            with self.subTest(code=code), patch.object(runner.subprocess, "run", return_value=Mock(returncode=code)), \
                 patch.object(runner.shutil, "rmtree") as remove, self.assertRaises(RuntimeError):
                runner.cleanup_cluster(self.cluster, Path("own-binaries"), {})
            remove.assert_not_called()
        with patch.object(runner.subprocess, "run", return_value=Mock(returncode=3)), \
             patch.object(runner.shutil, "rmtree") as remove:
            runner.cleanup_cluster(self.cluster, Path("own-binaries"), {})
        remove.assert_called_once_with(self.cluster)


if __name__ == "__main__":
    unittest.main()
