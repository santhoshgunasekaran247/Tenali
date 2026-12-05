"""Run purchase GL tests in a password-protected disposable local cluster."""
import os
from pathlib import Path
import secrets
import shutil
import socket
import subprocess
import sys
from uuid import uuid4


def cleanup_cluster(cluster, binaries, env):
    data = cluster / "data"
    if (data / "postmaster.pid").exists():
        subprocess.run([str(binaries / "pg_ctl.exe"), "-D", str(data), "-w", "-m", "immediate", "stop"],
                       env=env, capture_output=True, text=True)
    if (data / "postmaster.pid").exists():
        raise RuntimeError("Own test cluster may still be running; retained its data for safe cleanup")
    status = subprocess.run([str(binaries / "pg_ctl.exe"), "-D", str(data), "status"],
                            env=env, capture_output=True, text=True)
    if status.returncode != 3 and not (status.returncode == 4 and not data.exists()):
        raise RuntimeError("Cannot prove own test cluster is stopped; retained its data")
    shutil.rmtree(cluster)


def main(pattern="test_purchase_gl_postgres.py"):
    root = Path(__file__).resolve().parents[2]
    binaries = Path(os.environ.get("TENALI_TEST_PG_BIN", r"C:\Users\Santhosh\.copilot\session-state\95ad6cdf-3d6c-4826-b695-653586720b6f\files\pgsql\bin"))
    for name in ("initdb.exe", "pg_ctl.exe", "psql.exe"):
        if not (binaries / name).is_file():
            raise RuntimeError("Official PostgreSQL binaries not available")
    cluster = root / (".purchase-gl-test-" + uuid4().hex)
    cluster.mkdir()
    password = secrets.token_hex(24)
    password_file = cluster / "password.txt"
    password_file.write_text(password, encoding="ascii")
    data = cluster / "data"
    owner_token = secrets.token_hex(24)
    (cluster / "owner.token").write_text(owner_token, encoding="ascii")
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    env = {key: value for key, value in os.environ.items() if not key.startswith("PG")}
    env.update(PGPASSWORD=password, PGHOST="127.0.0.1", PGPORT=str(port), PGUSER="purchase_test")
    try:
        subprocess.run([str(binaries / "initdb.exe"), "-D", str(data), "-U", "purchase_test",
                        "--pwfile=" + str(password_file), "--auth-host=scram-sha-256",
                        "--auth-local=scram-sha-256", "--encoding=UTF8", "--no-locale"],
                       env=env, check=True, capture_output=True, text=True)
        password_file.unlink()
        with (data / "postgresql.conf").open("a", encoding="ascii") as config:
            config.write(f"\nlisten_addresses='127.0.0.1'\nport={port}\nmax_connections=30\n")
        # On Windows the server inherits pg_ctl's pipes; file handles avoid a
        # communicate() wait for the long-lived child to close those pipes.
        with (cluster / "pgctl.log").open("w") as log:
            subprocess.run([str(binaries / "pg_ctl.exe"), "-D", str(data), "-l", str(cluster / "postgres.log"),
                            "-w", "start"], env=env, check=True, stdout=log, stderr=log)
        subprocess.run([str(binaries / "psql.exe"), "-d", "postgres", "-v", "ON_ERROR_STOP=1",
                        "-c", "create database purchase_gl_test"], env=env, check=True, capture_output=True, text=True)
        url = f"postgresql+psycopg://purchase_test:{password}@127.0.0.1:{port}/purchase_gl_test"
        env.update(DATABASE_URL=url, PURCHASE_GL_TEST_DATABASE_URL=url,
                   PURCHASE_GL_TEST_PORT=str(port), PURCHASE_GL_TEST_DATA_DIRECTORY=str(data),
                   PURCHASE_GL_TEST_OWNER_TOKEN=owner_token,
                   PYTHONPATH=str(root / "api"))
        result = subprocess.run([sys.executable, "-m", "unittest", "discover", "-s", str(root / "api" / "tests"),
                                 "-p", pattern, "-v"], cwd=root, env=env)
        return result.returncode
    finally:
        cleanup_cluster(cluster, binaries, env)


if __name__ == "__main__":
    sys.exit(main())
