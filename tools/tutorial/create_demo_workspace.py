"""Create the "tenali-demo" sample workspace and its owner login in the TEST database.

Password sign-up is switched off in the app (new workspaces use social login), so the tutorial
workspace is created here with the same service the app uses, then filled by seed_demo.py over HTTP.

    TENALI_TUTORIAL_DATABASE_URL=<test database URL>  TENALI_DEMO_PASSWORD=<12+ chars>
    python tools/tutorial/create_demo_workspace.py [--reset]

--reset empties an existing demo workspace ("start from scratch": the products, stores and owner stay; sales,
purchases, stock, contacts, money accounts and the books go) so seed_demo.py can fill it again.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

import dotenv

ROOT = Path(__file__).resolve().parents[2]
URL = os.environ.get("TENALI_TUTORIAL_DATABASE_URL", "")
PASSWORD = os.environ.get("TENALI_DEMO_PASSWORD", "")
SLUG = os.environ.get("TENALI_DEMO_SLUG", "tenali-demo")
EMAIL = os.environ.get("TENALI_DEMO_EMAIL", "demo.owner@tenali-test.com")


def main() -> None:
    if not URL:
        sys.exit("Set TENALI_TUTORIAL_DATABASE_URL to the TEST database URL.")
    if len(PASSWORD) < 12:
        sys.exit("Set TENALI_DEMO_PASSWORD (12+ characters).")
    production = dotenv.dotenv_values(ROOT / "api" / ".env").get("DATABASE_URL")
    if production and production.strip() == URL.strip():
        sys.exit("Refusing: TENALI_TUTORIAL_DATABASE_URL is the production DATABASE_URL from api/.env.")
    os.environ["DATABASE_URL"] = URL
    # app.core.database reloads api/.env with override=True; keep the explicit test URL.
    dotenv.load_dotenv = lambda *args, **kwargs: False
    sys.path.insert(0, str(ROOT / "api"))
    from sqlalchemy import text
    from app.core.database import SessionLocal
    from app.services.tenant_security import Registration
    from app.services.tenant_auth import TenantAuth

    db = SessionLocal()
    try:
        existing = db.execute(text("select id from companies where tenant_slug=:slug"), {"slug": SLUG}).scalar_one_or_none()
        if existing and "--reset" in sys.argv[1:]:
            from app.services.workspace_reset import WorkspaceReset

            removed = WorkspaceReset(db, str(existing)).start_from_scratch()["removed"]
            db.commit()
            print(f"Emptied workspace {SLUG}: {sum(removed.values())} records removed")
            return
        if existing:
            print(f"Workspace {SLUG} already exists (use --reset to empty it)")
            return
        TenantAuth(db).register(Registration(company_name="Lakshmi Home Store", slug=SLUG, email=EMAIL,
                                             display_name="Lakshmi", password=PASSWORD))
        print(f"Created workspace {SLUG} with owner {EMAIL}")
    finally:
        db.close()


if __name__ == "__main__":
    main()
