"""Inventory review and writer regressions with the return fence installed."""
import test_inventory_review_snapshot_owned_postgres as support
import test_three_tenant_stock_owned_postgres as stock


class InventoryReview086Tests(support.InventoryReviewSnapshotTests):
    revision_target = "086_legacy_return_fence"


class ThreeTenantStock086Tests(stock.ThreeTenantStockOwnedPostgresTests):
    revision_target = "086_legacy_return_fence"
