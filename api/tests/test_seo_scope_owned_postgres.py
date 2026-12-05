"""SEO session separation against a runner-owned disposable database."""
import json
import os
import unittest
from unittest.mock import patch
from uuid import uuid4

from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker
from starlette.requests import Request

import test_borrowing_gl_review_postgres as support


@unittest.skipUnless(os.environ.get("BORROWING_GL_TEST_URL"), "Use the owned PostgreSQL runner")
class SeoScopeOwnedPostgresTests(unittest.TestCase):
    revision_target = "086_legacy_return_fence"
    setUpClass = classmethod(support.BorrowingGLReviewPostgresTests.setUpClass.__func__)
    tearDownClass = classmethod(support.BorrowingGLReviewPostgresTests.tearDownClass.__func__)

    def setUp(self):
        self.company, self.other = uuid4(), uuid4()
        self.slug = "seo-" + uuid4().hex
        self.visible, self.hidden, self.foreign = uuid4(), uuid4(), uuid4()
        with self.engine.begin() as conn:
            conn.execute(text("insert into companies(id,company_name) values(:a,'SEO tenant'),(:b,'Other tenant')"),
                         {"a": self.company, "b": self.other})
            conn.execute(text("""insert into stores(company_id,code,name,kind,holds_stock,is_default)
                values(:company,'MAIN','Main','offline',true,true)"""), {"company": self.company})
            conn.execute(text("update companies set tenant_slug=:slug where id=:company"),
                         {"company": self.company, "slug": self.slug})
            for product, company, name, visible in (
                (self.visible, self.company, "Public synthetic item", True),
                (self.hidden, self.company, "Hidden synthetic item", False),
                (self.foreign, self.other, "Other tenant item", True),
            ):
                conn.execute(text("""insert into products
                    (id,company_id,portal_product_id,name,catalog_visible)
                    values(:id,:company,:code,:name,:visible)"""),
                    {"id": product, "company": company, "code": uuid4().hex,
                     "name": name, "visible": visible})
        self.factory = sessionmaker(bind=self.engine)
        self.patch = patch("app.services.seo.SessionLocal", self.factory, create=True)
        self.patch.start()
        self.addCleanup(self.patch.stop)
        self.environment = patch.dict(os.environ, {"TENALI_ENV": "development", "TENALI_BASE_DOMAIN": "",
                                                   "TENALI_PUBLIC_ORIGIN": "https://example.invalid"})
        self.environment.start()
        self.addCleanup(self.environment.stop)

    @staticmethod
    def request():
        return Request({"type": "http", "scheme": "http", "server": ("localhost", 80),
                        "path": "/", "headers": [(b"host", b"localhost")], "query_string": b""})

    def test_scoped_context_uses_a_different_connection_and_closes(self):
        from app.services import seo

        with self.factory() as identity:
            pid = identity.execute(text("select pg_backend_pid()")).scalar_one()
            with seo.scope_catalog(str(self.company)) as scoped:
                scoped_pid, role, company = scoped.execute(text("""select pg_backend_pid(), current_user,
                    current_setting('app.tenant_id')""")).one()
                self.assertNotEqual(scoped_pid, pid)
                self.assertEqual((role, company), ("tenali_runtime", str(self.company)))
                self.assertIsNone(identity.info.get("tenant_context"))
                self.assertEqual(identity.execute(text("select current_user")).scalar_one(), "borrowing_test")
            self.assertEqual(identity.execute(text("select pg_backend_pid(),current_user")).one(),
                             (pid, "borrowing_test"))
        with self.engine.connect() as conn:
            self.assertEqual(conn.execute(text("select current_user")).scalar_one(), "borrowing_test")

    def test_page_and_sitemap_leave_identity_session_privileged_and_filter_catalogue(self):
        from app.services import seo

        base = f"/c/{self.slug}"
        with self.factory() as identity:
            pid = identity.execute(text("select pg_backend_pid()")).scalar_one()
            page = seo.build_page(self.request(), base)
            self.assertIn("Public synthetic item", page.body)
            self.assertNotIn("Hidden synthetic item", page.body)
            self.assertNotIn("Other tenant item", page.body)
            product = seo.build_page(self.request(), f"{base}/products/{self.visible}")
            self.assertEqual(product.status, 200)
            for item in (self.hidden, self.foreign, uuid4()):
                self.assertEqual(seo.build_page(self.request(), f"{base}/products/{item}").status, 404)
            sitemap = seo.sitemap(self.request(), f"{base}/sitemap.xml")
            self.assertIn(str(self.visible), sitemap)
            self.assertNotIn(str(self.hidden), sitemap)
            self.assertNotIn(str(self.foreign), sitemap)
            self.assertEqual(identity.execute(text("select pg_backend_pid(),current_user")).one(),
                             (pid, "borrowing_test"))
            self.assertIsNone(identity.info.get("tenant_context"))

    def test_scope_is_closed_after_error_and_early_page_return(self):
        from app.services import seo

        with self.factory() as identity:
            identity.execute(text("select 1"))
            with self.assertRaisesRegex(RuntimeError, "synthetic failure"):
                with seo.scope_catalog(str(self.company)) as scoped:
                    scoped.execute(text("select 1"))
                    raise RuntimeError("synthetic failure")
            self.assertEqual(self.engine.pool.checkedout(), 1)
            page = seo.build_page(self.request(), f"/c/{self.slug}/products/not-a-uuid")
            self.assertEqual(page.status, 404)
            self.assertEqual(self.engine.pool.checkedout(), 1)
            self.assertEqual(identity.execute(text("select current_user")).scalar_one(), "borrowing_test")

    def test_single_connection_pool_handles_pages_and_sitemaps(self):
        from app.services import seo

        engine = create_engine(self.engine.url, pool_size=1, max_overflow=0, pool_timeout=2,
                               connect_args={"hostaddr": "127.0.0.1", "sslmode": "disable",
                                             "options": "-cstatement_timeout=15000"})
        try:
            with patch.object(seo, "SessionLocal", sessionmaker(bind=engine)):
                page = seo.build_page(self.request(), f"/c/{self.slug}/products/{self.visible}")
                self.assertEqual(page.status, 200)
                sitemap = seo.sitemap(self.request(), f"/c/{self.slug}/sitemap.xml")
                self.assertIn(str(self.visible), sitemap)
                self.assertEqual(engine.pool.checkedout(), 0)
        finally:
            engine.dispose()

    def test_http_metadata_and_document_retain_public_behaviour(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from app.api.routes import seo as routes

        app = FastAPI()
        app.include_router(routes.router)
        template = '<html><head></head><body><div id="root"></div></body></html>'
        published = {"title": "Synthetic privacy", "business_name": "Synthetic shop",
                     "address": "Synthetic address", "contact_email": "test@example.invalid",
                     "body": "Published policy text"}
        draft = {**published, "body": "Unpublished policy text"}
        with self.engine.begin() as conn:
            conn.execute(text("""insert into legal_policies
                (company_id,kind,draft,published,published_revision,published_at)
                values (:company,'privacy',cast(:draft as jsonb),cast(:published as jsonb),1,now())"""),
                {"company": self.company, "draft": json.dumps(draft), "published": json.dumps(published)})
        with patch.object(routes, "SessionLocal", self.factory), patch.object(routes, "web_template", return_value=template), \
             TestClient(app, base_url="http://localhost") as client:
            path = f"/c/{self.slug}/products/{self.visible}"
            metadata = client.get("/api/seo/metadata", params={"path": path})
            self.assertEqual(metadata.status_code, 200, metadata.text)
            self.assertEqual(metadata.json()["canonical"], "https://example.invalid" + path)
            document = client.get("/seo/pages" + path)
            self.assertEqual(document.status_code, 200, document.text)
            self.assertIn("Public synthetic item", document.text)
            self.assertEqual(client.get(f"/seo/pages/c/{self.slug}/products/{self.hidden}").status_code, 404)
            sitemap = client.get(f"/seo/pages/c/{self.slug}/sitemap.xml")
            self.assertEqual(sitemap.status_code, 200, sitemap.text)
            self.assertIn(str(self.visible), sitemap.text)
            self.assertNotIn(str(self.foreign), sitemap.text)
            self.assertIn(f"/c/{self.slug}/policies/tenant/privacy", sitemap.text)
            policy = client.get(f"/seo/pages/c/{self.slug}/policies/tenant/privacy")
            self.assertEqual(policy.status_code, 200, policy.text)
            self.assertIn("Published policy text", policy.text)
            self.assertNotIn("Unpublished policy text", policy.text)
            self.assertEqual(client.head("/seo/pages" + path).content, b"")
            self.assertIn("Sitemap:", client.get("/seo/pages/robots.txt").text)
            self.assertEqual(client.get(f"/seo/pages/c/{self.slug}/portal/reports").headers["x-robots-tag"],
                             "noindex, follow")
            with self.engine.begin() as conn:
                conn.execute(text("update companies set storefront_enabled=false where id=:company"),
                             {"company": self.company})
            self.assertEqual(client.get("/seo/pages" + path).status_code, 404)
            closed = client.get(f"/seo/pages/c/{self.slug}")
            self.assertEqual(closed.status_code, 200)
            self.assertEqual(closed.headers["x-robots-tag"], "noindex, follow")
            self.assertEqual(client.get(f"/seo/pages/c/{self.slug}/sitemap.xml").status_code, 404)


if __name__ == "__main__":
    unittest.main()
