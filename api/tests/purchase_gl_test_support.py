"""Read-only verification before any purchase test migration or app import."""
import os
from pathlib import Path
import re
import unittest
from unittest.mock import patch

import dotenv
from sqlalchemy import create_engine, text

from postgres_test_safety import validated_test_url

ROOT = Path(__file__).resolve().parents[2]


def prepare_database(migrate_and_load):
    raw = os.environ.get("PURCHASE_GL_TEST_DATABASE_URL")
    if not raw:
        raise unittest.SkipTest("Dedicated purchase cluster is not configured")
    if raw != os.environ.get("DATABASE_URL"):
        raise ValueError("DATABASE_URL does not match the dedicated purchase test URL")
    app_url = dotenv.dotenv_values(ROOT / "api" / ".env").get("DATABASE_URL")
    url, host = validated_test_url(raw, [app_url])
    if (host != "127.0.0.1" or url.host != "127.0.0.1" or url.username != "purchase_test"
            or url.database != "purchase_gl_test" or not url.password
            or str(url.port) != os.environ.get("PURCHASE_GL_TEST_PORT")
            or os.environ.get("PGHOSTADDR") or os.environ.get("PGSERVICE")):
        raise ValueError("Refusing non-isolated purchase test connection")
    data = Path(os.environ.get("PURCHASE_GL_TEST_DATA_DIRECTORY", "")).resolve()
    cluster = data.parent
    token = os.environ.get("PURCHASE_GL_TEST_OWNER_TOKEN", "")
    if (data.name != "data" or cluster.parent != ROOT or not re.fullmatch(r"\.purchase-gl-test-[a-f0-9]{32}", cluster.name)
            or not data.is_dir() or not re.fullmatch(r"[a-f0-9]{48}", token)
            or not (cluster / "owner.token").is_file()
            or (cluster / "owner.token").read_text(encoding="ascii") != token):
        raise ValueError("Test data directory must belong to this unique runner-owned cluster")
    engine = create_engine(url, connect_args={"hostaddr": host, "options": "-cstatement_timeout=15000"})
    try:
        with engine.connect() as db:
            live = db.execute(text("""select current_user as username,current_database() as database,
                host(inet_server_addr()) as host,inet_server_port() as port,
                current_setting('data_directory') as data_directory""")).mappings().one()
            if (live["username"] != url.username or live["database"] != url.database
                    or live["host"] != host or live["port"] != url.port
                    or Path(live["data_directory"]).resolve() != data):
                raise ValueError("Live PostgreSQL server does not match the runner-owned cluster")
        with patch.object(dotenv, "load_dotenv", return_value=False):
            migrate_and_load(engine)
        return engine
    except BaseException:
        engine.dispose()
        raise
