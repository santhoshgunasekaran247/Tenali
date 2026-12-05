"""Financial-writer and period-close regressions at migration 086."""
import test_agent_collection_period_owned_postgres as collection
import test_cash_borrowing_period_owned_postgres as cash
import test_purchase_payment_period_owned_postgres as payment
import test_purchase_receipt_period_owned_postgres as receipt


class CollectionPeriod086Tests(collection.LegacyCollectionPeriodOwnedPostgresTests):
    revision_target = "086_legacy_return_fence"


class CashBorrowingPeriod086Tests(cash.CashBorrowingPeriodTests):
    revision_target = "086_legacy_return_fence"


class PurchasePaymentPeriod086Tests(payment.PurchasePaymentPeriodOwnedPostgresTests):
    revision_target = "086_legacy_return_fence"


class PurchaseReceiptPeriod086Tests(receipt.PurchaseReceiptPeriodTests):
    revision_target = "086_legacy_return_fence"
