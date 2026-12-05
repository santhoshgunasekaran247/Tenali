"""Verify existing zero-tax payment workflows across revision 098."""
import test_095_purchase_upgrade_owned_postgres as support


class PurchasePaymentUpgrade098Tests(support.PurchasePaymentUpgradeTests):
    revision_target = "097_test_cash_after_opening"
    upgrade_target = "098_test_purchase_gst_payments"
