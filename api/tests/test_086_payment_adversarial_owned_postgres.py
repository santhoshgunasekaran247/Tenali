"""Linked payment and collection race regressions with migration 086."""
import test_cancellation_refund_owned_postgres as fixtures
import test_purchase_payment_adversarial_owned_postgres as purchase
import test_sales_collection_adversarial_owned_postgres as sales


class Revision086Fixture:
    revision_target = "086_legacy_return_fence"
    setUpClass = classmethod(fixtures.CancellationRefundChecks.setUpClass.__func__)
    tearDownClass = classmethod(fixtures.CancellationRefundChecks.tearDownClass.__func__)


class CollectionAdversarial086Tests(Revision086Fixture, sales.CollectionAdversarialOwnedPostgresTests):
    pass


class PurchasePaymentAdversarial086Tests(Revision086Fixture, purchase.PurchasePaymentAdversarialOwnedPostgresTests):
    pass
