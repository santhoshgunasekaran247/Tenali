"""Run the rollback-only TENALI_TEST_DB suites on a disposable cluster migrated to revision 091.

Usage (repository root): python api/tests/run_legacy_isolated.py [module ...]
Nothing here reads api/.env: dotenv loading is disabled in the child process and DATABASE_URL is
forced to the runner-owned loopback cluster, so a configured application database is never opened.
"""
import os
from pathlib import Path
import re
import secrets
import shutil
import socket
import subprocess
import sys
from uuid import uuid4

# TENALI_LEGACY_ROOT/TENALI_LEGACY_REVISION let the runner exercise a clean `git archive` baseline.
REVISION = os.environ.get("TENALI_LEGACY_REVISION", "091_purchase_retry_integrity")
CHILD = r'''
import os, sys, unittest
import dotenv
dotenv.load_dotenv = lambda *args, **kwargs: False
if (os.environ["DATABASE_URL"] != os.environ["TENALI_LEGACY_TEST_URL"]
        or os.environ["TEST_DATABASE_URL"] != os.environ["TENALI_LEGACY_TEST_URL"]):
    raise SystemExit("DATABASE_URL does not match the runner-owned cluster")
sys.path[:0] = ["api", "api/tests"]
if sys.argv[1] == "migrate":
    from alembic import command
    from alembic.config import Config
    config = Config("api/alembic.ini")
    config.set_main_option("script_location", "api/alembic")
    command.upgrade(config, sys.argv[2])
else:
    unittest.main(module=None, argv=["x", "-v"] + sys.argv[2:])
'''


def main(modules=()):
    root = Path(os.environ.get("TENALI_LEGACY_ROOT") or Path(__file__).resolve().parents[2])
    binaries = Path(os.environ.get(
        "TENALI_TEST_PG_BIN",
        r"C:\Users\Santhosh\.copilot\session-state\95ad6cdf-3d6c-4826-b695-653586720b6f\files\pgsql\bin"))
    for binary in ("initdb.exe", "pg_ctl.exe", "psql.exe"):
        if not (binaries / binary).is_file():
            raise RuntimeError("PostgreSQL test binaries are unavailable")
    cluster = root / (".legacy-test-" + uuid4().hex)
    cluster.mkdir()
    data = cluster / "data"
    password = secrets.token_hex(24)
    password_file = cluster / "password.txt"
    password_file.write_text(password, encoding="ascii")
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    env = {key: value for key, value in os.environ.items() if not key.upper().startswith("PG")}
    env.update(PGPASSWORD=password, PGHOST="127.0.0.1", PGPORT=str(port), PGUSER="legacy_test")
    try:
        subprocess.run([str(binaries / "initdb.exe"), "-D", str(data), "-U", "legacy_test",
                        "--pwfile=" + str(password_file), "--auth-host=scram-sha-256",
                        "--auth-local=scram-sha-256", "--encoding=UTF8", "--no-locale"],
                       env=env, check=True, capture_output=True, text=True)
        password_file.unlink()
        with (data / "postgresql.conf").open("a", encoding="ascii") as config:
            config.write(f"\nlisten_addresses='127.0.0.1'\nport={port}\nmax_connections=40\n")
        with (cluster / "pgctl.log").open("w") as log:
            subprocess.run([str(binaries / "pg_ctl.exe"), "-D", str(data), "-l", str(cluster / "postgres.log"),
                            "-w", "start"], env=env, check=True, stdout=log, stderr=log)
        read_suite = modules and all(name == "test_ai_business_reads" or
                                     name.startswith("test_ai_business_reads.") for name in modules)
        database_name = ("tenali_ai_read_test_" if read_suite else "tenali_ai_write_test_") + uuid4().hex
        subprocess.run([str(binaries / "psql.exe"), "-d", "postgres", "-v", "ON_ERROR_STOP=1",
                        "-c", "create database " + database_name], env=env, check=True,
                       capture_output=True, text=True)
        subprocess.run([str(binaries / "psql.exe"), "-d", "postgres", "-v", "ON_ERROR_STOP=1",
                        "-c", "create database legacy_dedicated_test"], env=env, check=True,
                       capture_output=True, text=True)
        url = f"postgresql+psycopg://legacy_test:{password}@127.0.0.1:{port}/{database_name}"
        child_env = {key: value for key, value in env.items() if not key.upper().startswith("PG")}
        child_env.update(DATABASE_URL=url, TEST_DATABASE_URL=url, TENALI_LEGACY_TEST_URL=url, TENALI_TEST_DB="1",
                         TENALI_AI_ISOLATED_DB=database_name, PYTHONPATH=str(root / "api"))
        # Suites that build private schemas need a dedicated database whose name differs from DATABASE_URL's.
        dedicated = url.rsplit("/", 1)[0] + "/legacy_dedicated_test"
        # The inventory experiments require a freshly migrated, empty dedicated database.
        subprocess.run([sys.executable, "-I", "-c", CHILD, "migrate", REVISION], cwd=root, check=True,
                       env=dict(child_env, DATABASE_URL=dedicated, TEST_DATABASE_URL=dedicated,
                                TENALI_LEGACY_TEST_URL=dedicated))
        for name in ("TENALI_GL_TEST_DATABASE_URL", "TENALI_INVENTORY_TEST_DATABASE_URL",
                     "TENALI_INVENTORY_REVIEW_TEST_DATABASE_URL", "TENALI_INVENTORY_TRANSFER_TEST_DATABASE_URL"):
            child_env[name] = dedicated
        subprocess.run([sys.executable, "-I", "-c", CHILD, "migrate", REVISION], cwd=root, env=child_env, check=True)
        # -I would hide PYTHONPATH/cwd, so the unittest child inserts api paths explicitly.
        names = list(modules) or ["discover"]
        if names == ["discover"]:
            names = sorted(path.stem for path in (root / "api" / "tests").glob("test_*.py"))
        result = subprocess.run([sys.executable, "-I", "-c", CHILD, "run", *names], cwd=root, env=child_env)
        return result.returncode
    finally:
        if (data / "postmaster.pid").exists():
            subprocess.run([str(binaries / "pg_ctl.exe"), "-D", str(data), "-w", "-m", "immediate", "stop"],
                           env=env, capture_output=True, text=True)
        if (data / "postmaster.pid").exists():
            raise RuntimeError("Test cluster may still be running; its files were retained")
        if data.exists():
            status = subprocess.run([str(binaries / "pg_ctl.exe"), "-D", str(data), "status"],
                                    env=env, capture_output=True, text=True)
            if status.returncode != 3:
                raise RuntimeError("Cannot verify test cluster is stopped; its files were retained")
        if cluster.parent != root or not re.fullmatch(r"\.legacy-test-[a-f0-9]{32}", cluster.name):
            raise RuntimeError("Refusing to remove an unrelated directory")
        shutil.rmtree(cluster)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
