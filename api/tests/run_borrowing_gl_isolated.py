"""Run review-only tests in a newly created password-protected loopback cluster."""
import os
from pathlib import Path
import re
import secrets
import shutil
import socket
import subprocess
import sys
from uuid import uuid4


def main(pattern="test_borrowing_gl_review_postgres.py", test_filter=None):
    root = Path(__file__).resolve().parents[2]
    binaries = Path(os.environ.get(
        "TENALI_TEST_PG_BIN",
        r"C:\Users\Santhosh\.copilot\session-state\95ad6cdf-3d6c-4826-b695-653586720b6f\files\pgsql\bin",
    ))
    for binary in ("initdb.exe", "pg_ctl.exe", "psql.exe"):
        if not (binaries / binary).is_file():
            raise RuntimeError("PostgreSQL test binaries are unavailable")
    cluster = root / (".borrowing-gl-test-" + uuid4().hex)
    cluster.mkdir()
    data = cluster / "data"
    password = secrets.token_hex(24)
    token = secrets.token_hex(24)
    password_file = cluster / "password.txt"
    password_file.write_text(password, encoding="ascii")
    (cluster / "owner.token").write_text(token, encoding="ascii")
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    env = {key: value for key, value in os.environ.items() if not key.upper().startswith("PG")}
    env.update(PGPASSWORD=password, PGHOST="127.0.0.1", PGPORT=str(port), PGUSER="borrowing_test")
    try:
        subprocess.run([str(binaries / "initdb.exe"), "-D", str(data), "-U", "borrowing_test",
                        "--pwfile=" + str(password_file), "--auth-host=scram-sha-256",
                        "--auth-local=scram-sha-256", "--encoding=UTF8", "--no-locale"],
                       env=env, check=True, capture_output=True, text=True)
        password_file.unlink()
        with (data / "postgresql.conf").open("a", encoding="ascii") as config:
            config.write(f"\nlisten_addresses='127.0.0.1'\nport={port}\nmax_connections=30\n")
        with (cluster / "pgctl.log").open("w") as log:
            subprocess.run([str(binaries / "pg_ctl.exe"), "-D", str(data), "-l", str(cluster / "postgres.log"),
                            "-w", "start"], env=env, check=True, stdout=log, stderr=log)
        wrong_password = dict(env, PGPASSWORD=secrets.token_hex(24), PGCONNECT_TIMEOUT="5")
        bad_auth = subprocess.run([str(binaries / "psql.exe"), "-d", "postgres", "-c", "select 1"],
                                  env=wrong_password, capture_output=True, text=True, timeout=10)
        if bad_auth.returncode == 0:
            raise RuntimeError("Password authentication was not enforced")
        subprocess.run([str(binaries / "psql.exe"), "-d", "postgres", "-v", "ON_ERROR_STOP=1",
                        "-c", "create database borrowing_gl_test"], env=env,
                       check=True, capture_output=True, text=True)
        url = f"postgresql+psycopg://borrowing_test:{password}@127.0.0.1:{port}/borrowing_gl_test"
        # libpq settings are not inherited by the test process.
        test_env = {key: value for key, value in env.items() if not key.upper().startswith("PG")}
        test_env.update(DATABASE_URL=url, TEST_DATABASE_URL=url, BORROWING_GL_TEST_URL=url, BORROWING_GL_TEST_PORT=str(port),
                        BORROWING_GL_TEST_DATA=str(data), BORROWING_GL_TEST_TOKEN=token,
                        TENALI_BORROWING_GL_REVIEW_ENABLED="true", PYTHONPATH=str(root / "api"))
        command = [sys.executable, "-m", "unittest", "discover", "-s", str(root / "api" / "tests"),
                   "-p", pattern, "-v"]
        if test_filter:
            command.extend(["-k", test_filter])
        result = subprocess.run(command, cwd=root, env=test_env)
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
        if cluster.parent != root or not re.fullmatch(r"\.borrowing-gl-test-[a-f0-9]{32}", cluster.name):
            raise RuntimeError("Refusing to remove an unrelated directory")
        shutil.rmtree(cluster)


if __name__ == "__main__":
    sys.exit(main())
