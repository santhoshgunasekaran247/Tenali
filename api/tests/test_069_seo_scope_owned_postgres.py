"""Verify SEO session separation on the pre-ledger application schema."""
import test_seo_scope_owned_postgres as support


class SeoScope069Tests(support.SeoScopeOwnedPostgresTests):
    revision_target = "069_ai_upload_limit"
