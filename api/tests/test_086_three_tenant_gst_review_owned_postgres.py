"""GST-review metadata regression with the return fence installed."""
import test_three_tenant_gst_review_owned_postgres as support


class ThreeTenantGstReview086Tests(support.ThreeTenantGstReviewOwnedPostgresTests):
    revision_target = "086_legacy_return_fence"
