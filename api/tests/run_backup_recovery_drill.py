"""Backup/restore drill on two disposable local clusters; never connects to a configured database.

Usage (repository root): api/.venv/Scripts/python.exe api/tests/run_backup_recovery_drill.py

It migrates a runner-owned source cluster to revision 091, seeds two synthetic tenants, takes a roles dump
(pg_dumpall --globals-only) and a custom-format pg_dump, restores both into a second fresh cluster, then
compares schema fingerprints, row counts, grants, row-level-security state and live guard behavior. This
proves the dump/restore procedure and that the restored accounting fences still fire. It does not validate
any hosted provider's backups; do that separately against a throwaway restore target before deployment.
"""
import hashlib
import os
from pathlib import Path
import re
import secrets
import shutil
import socket
import subprocess
import sys
from uuid import uuid4

REVISION = os.environ.get("TENALI_DRILL_REVISION", "091_purchase_retry_integrity")
MIGRATE = r'''
import os, sys
import dotenv
dotenv.load_dotenv = lambda *args, **kwargs: False
if os.environ["DATABASE_URL"] != os.environ["TENALI_DRILL_URL"]:
    raise SystemExit("DATABASE_URL does not match the drill cluster")
sys.path[:0] = ["api"]
from alembic import command
from alembic.config import Config
config = Config("api/alembic.ini")
config.set_main_option("script_location", "api/alembic")
command.upgrade(config, sys.argv[1])
'''
FINGERPRINT = {
    "tables": "select table_name from information_schema.tables where table_schema='public' order by 1",
    "columns": """select table_name||'.'||column_name||':'||data_type||':'||is_nullable||':'||coalesce(column_default,'')
                  from information_schema.columns where table_schema='public' order by 1""",
    "constraints": """select conrelid::regclass||'.'||conname||':'||pg_get_constraintdef(oid)
                      from pg_constraint where connamespace='public'::regnamespace order by 1""",
    "indexes": "select indexdef from pg_indexes where schemaname='public' order by 1",
    "triggers": """select tgrelid::regclass||'.'||tgname||':'||pg_get_triggerdef(oid)
                   from pg_trigger where not tgisinternal and tgrelid::regclass::text not like 'pg_%' order by 1""",
    "functions": """select p.oid::regprocedure||':'||md5(pg_get_functiondef(p.oid))
                    from pg_proc p where pronamespace='public'::regnamespace and prokind='f' order by 1""",
    "policies": """select tablename||'.'||policyname||':'||cmd||':'||coalesce(qual,'')||':'||coalesce(with_check,'')
                   from pg_policies where schemaname='public' order by 1""",
    "rls": """select relname||':'||relrowsecurity||':'||relforcerowsecurity from pg_class
              where relnamespace='public'::regnamespace and relkind='r' order by 1""",
    "table_grants": """select grantee||':'||table_name||':'||privilege_type from information_schema.role_table_grants
                       where table_schema='public' and grantee not in ('postgres','legacy_test','drill_owner') order by 1""",
    "column_grants": """select grantee||':'||table_name||'.'||column_name||':'||privilege_type
                        from information_schema.column_privileges where table_schema='public'
                        and grantee not in ('postgres','legacy_test','drill_owner') order by 1""",
    "roles": "select rolname||':'||rolsuper||':'||rolbypassrls||':'||rolcanlogin from pg_roles where rolname like 'tenali%' order by 1",
}


class Cluster:
    def __init__(self, root, binaries, label):
        self.binaries = binaries
        self.dir = root / f".drill-{label}-{uuid4().hex}"
        self.dir.mkdir()
        self.data = self.dir / "data"
        self.password = secrets.token_hex(24)
        (self.dir / "password.txt").write_text(self.password, encoding="ascii")
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            self.port = sock.getsockname()[1]
        self.env = {k: v for k, v in os.environ.items() if not k.upper().startswith("PG")}
        self.env.update(PGPASSWORD=self.password, PGHOST="127.0.0.1", PGPORT=str(self.port), PGUSER="drill_owner")
        self.started = False

    def start(self):
        subprocess.run([str(self.binaries / "initdb.exe"), "-D", str(self.data), "-U", "drill_owner",
                        "--pwfile=" + str(self.dir / "password.txt"), "--auth-host=scram-sha-256",
                        "--auth-local=scram-sha-256", "--encoding=UTF8", "--no-locale"],
                       env=self.env, check=True, capture_output=True, text=True)
        (self.dir / "password.txt").unlink()
        with (self.data / "postgresql.conf").open("a", encoding="ascii") as config:
            config.write(f"\nlisten_addresses='127.0.0.1'\nport={self.port}\nmax_connections=30\n")
        with (self.dir / "pgctl.log").open("w") as log:
            subprocess.run([str(self.binaries / "pg_ctl.exe"), "-D", str(self.data), "-l", str(self.dir / "postgres.log"),
                            "-w", "start"], env=self.env, check=True, stdout=log, stderr=log)
        self.started = True

    def url(self, database):
        return f"postgresql+psycopg://drill_owner:{self.password}@127.0.0.1:{self.port}/{database}"

    def conninfo(self, database):
        return f"host=127.0.0.1 port={self.port} dbname={database} user=drill_owner password={self.password}"

    def psql(self, database, sql=None, file=None):
        args = [str(self.binaries / "psql.exe"), "-d", database, "-v", "ON_ERROR_STOP=1", "-X", "-q"]
        args += ["-c", sql] if sql else ["-f", str(file)]
        return subprocess.run(args, env=self.env, check=True, capture_output=True, text=True)

    def stop_and_remove(self, root):
        if self.started or (self.data / "postmaster.pid").exists():
            subprocess.run([str(self.binaries / "pg_ctl.exe"), "-D", str(self.data), "-w", "-m", "immediate", "stop"],
                           env=self.env, capture_output=True, text=True)
        if (self.data / "postmaster.pid").exists():
            raise RuntimeError("Drill cluster may still be running; its files were retained")
        if self.data.exists():
            status = subprocess.run([str(self.binaries / "pg_ctl.exe"), "-D", str(self.data), "status"],
                                    env=self.env, capture_output=True, text=True)
            if status.returncode != 3:
                raise RuntimeError("Cannot verify drill cluster is stopped; its files were retained")
        if self.dir.parent != root or not re.fullmatch(r"\.drill-[a-z]+-[a-f0-9]{32}", self.dir.name):
            raise RuntimeError("Refusing to remove an unrelated directory")
        shutil.rmtree(self.dir)


def query(cluster, database, sql, role=None, settings=()):
    import psycopg
    with psycopg.connect(cluster.conninfo(database), autocommit=False) as conn:
        if role:
            conn.execute(f"set local role {role}")
        for key, value in settings:
            conn.execute("select set_config(%s,%s,true)", (key, value))
        return conn.execute(sql).fetchall()


def fingerprint(cluster, database):
    return {name: hashlib.sha256("\n".join(str(r[0]) for r in query(cluster, database, sql)).encode()).hexdigest()
            for name, sql in FINGERPRINT.items()}


def row_counts(cluster, database):
    tables = [r[0] for r in query(cluster, database, FINGERPRINT["tables"])]
    import psycopg
    counts = {}
    with psycopg.connect(cluster.conninfo(database)) as conn:
        for table in tables:
            if conn.execute("select relkind from pg_class where relname=%s and relnamespace='public'::regnamespace",
                            (table,)).fetchone()[0] == "r":
                counts[table] = conn.execute(f'select count(*) from public."{table}"').fetchone()[0]
    return counts


def seed(cluster, database):
    import psycopg
    tenants = [str(uuid4()) for _ in range(2)]
    with psycopg.connect(cluster.conninfo(database)) as conn:
        for index, company in enumerate(tenants):
            party, store = str(uuid4()), str(uuid4())
            conn.execute("""insert into companies(id,company_name,address,gst_number,whatsapp_number)
                values(%s,%s,'Chennai','33ABCDE1234F1Z5','+919000000001')""", (company, f"Drill tenant {index}"))
            conn.execute("""insert into stores(id,company_id,code,name,kind,holds_stock,is_default)
                values(%s,%s,'MAIN','Main','offline',true,true)""", (store, company))
            conn.execute("""insert into parties(id,company_id,party_type,legal_name)
                values(%s,%s,'vendor','Drill vendor')""", (party, company))
            conn.execute("""insert into purchases(company_id,store_id,vendor_party_id,bill_number,purchase_date,
                subtotal,gst_total,total,receipt_type) values(%s,%s,%s,%s,'2026-01-05',100,18,118,'SERVICE')""",
                         (company, store, party, f"DRILL-{index}"))
        conn.commit()
    return tenants


def main():
    root = Path(__file__).resolve().parents[2]
    binaries = Path(os.environ.get(
        "TENALI_TEST_PG_BIN",
        r"C:\Users\Santhosh\.copilot\session-state\95ad6cdf-3d6c-4826-b695-653586720b6f\files\pgsql\bin"))
    for name in ("initdb.exe", "pg_ctl.exe", "psql.exe", "pg_dump.exe", "pg_dumpall.exe", "pg_restore.exe"):
        if not (binaries / name).is_file():
            raise RuntimeError(f"PostgreSQL binary unavailable: {name}")
    source, target = Cluster(root, binaries, "source"), Cluster(root, binaries, "target")
    failures = []
    try:
        source.start()
        source.psql("postgres", "create database drill_source")
        env = {k: v for k, v in source.env.items() if not k.upper().startswith("PG")}
        env.update(DATABASE_URL=source.url("drill_source"), TENALI_DRILL_URL=source.url("drill_source"))
        subprocess.run([sys.executable, "-I", "-c", MIGRATE, REVISION], cwd=root, env=env, check=True)
        tenants = seed(source, "drill_source")
        before_fp, before_counts = fingerprint(source, "drill_source"), row_counts(source, "drill_source")

        globals_file, dump_file = source.dir / "globals.sql", source.dir / "drill.dump"
        subprocess.run([str(binaries / "pg_dumpall.exe"), "--globals-only", "--no-role-passwords",
                        "-f", str(globals_file)], env=source.env, check=True)
        subprocess.run([str(binaries / "pg_dump.exe"), "-Fc", "-d", "drill_source", "-f", str(dump_file)],
                       env=source.env, check=True)
        listing = subprocess.run([str(binaries / "pg_restore.exe"), "--list", str(dump_file)],
                                 env=source.env, check=True, capture_output=True, text=True).stdout
        if "alembic_version" not in listing:
            failures.append("dump archive does not list alembic_version")

        target.start()
        # Roles are cluster-global: restore them first. The bootstrap superuser already exists in the target.
        globals_sql = "\n".join(line for line in globals_file.read_text(encoding="utf-8").splitlines()
                                if not re.match(r"(CREATE|ALTER) ROLE drill_owner\b", line))
        (target.dir / "globals.sql").write_text(globals_sql, encoding="utf-8")
        target.psql("postgres", file=target.dir / "globals.sql")
        target.psql("postgres", "create database drill_target")
        subprocess.run([str(binaries / "pg_restore.exe"), "--exit-on-error", "--no-owner", "-d", "drill_target",
                        str(dump_file)], env=target.env, check=True)

        if os.environ.get("TENALI_DRILL_SELFTEST") == "1":
            # Negative control: the drill must fail when the restored copy loses a guard.
            target.psql("drill_target", "drop trigger purchase_duplicate_guard on public.purchases")
        after_fp, after_counts = fingerprint(target, "drill_target"), row_counts(target, "drill_target")
        version = query(target, "drill_target", "select version_num from alembic_version")[0][0]
        if version != REVISION:
            failures.append(f"restored revision {version} != {REVISION}")
        for name in before_fp:
            if before_fp[name] != after_fp[name]:
                failures.append(f"fingerprint differs after restore: {name}")
        if before_counts != after_counts:
            failures.append("row counts differ after restore: " + ", ".join(
                t for t in before_counts if before_counts[t] != after_counts.get(t)))
        if before_counts.get("purchases") != 2:
            failures.append("seed did not create two purchases")

        # Live behavior on the restored database: runtime RLS scoping and the duplicate-purchase fence.
        for tenant in tenants:
            seen = query(target, "drill_target", "select count(*) from purchases", role="tenali_runtime",
                         settings=[("app.tenant_id", tenant)])[0][0]
            if seen != 1:
                failures.append(f"restored runtime role sees {seen} purchases for its own tenant (expected 1)")
        if query(target, "drill_target", "select count(*) from purchases", role="tenali_runtime")[0][0] != 0:
            failures.append("restored runtime role sees purchases without a tenant setting")
        import psycopg
        try:
            with psycopg.connect(target.conninfo("drill_target")) as conn:
                conn.execute("""insert into purchases(company_id,store_id,vendor_party_id,bill_number,purchase_date,
                    subtotal,gst_total,total,receipt_type)
                    select company_id,store_id,vendor_party_id,' drill-0 ',purchase_date,subtotal,gst_total,total,receipt_type
                    from purchases where bill_number='DRILL-0'""")
                conn.commit()
            failures.append("restored database accepted a duplicate purchase")
        except psycopg.errors.Error:
            pass
    finally:
        for cluster in (target, source):
            try:
                cluster.stop_and_remove(root)
            except Exception as error:  # report, but keep cleaning the other cluster
                failures.append(f"cleanup: {error}")
    if failures:
        print("BACKUP RECOVERY DRILL FAILED")
        for item in failures:
            print(" -", item)
        return 1
    print(f"BACKUP RECOVERY DRILL PASSED at revision {REVISION}: {len(before_fp)} schema fingerprints, "
          f"{len(before_counts)} table counts, RLS scoping and duplicate fence verified after restore")
    return 0


if __name__ == "__main__":
    sys.exit(main())
