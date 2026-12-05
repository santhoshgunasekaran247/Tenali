"""Verify existing purchase payment workflows across revision 096."""
import test_095_purchase_upgrade_owned_postgres as support


class PurchasePaymentUpgrade096Tests(support.PurchasePaymentUpgradeTests):
    revision_target = "095_test_gst_collections"
    upgrade_target = "096_test_purchase_gst"
