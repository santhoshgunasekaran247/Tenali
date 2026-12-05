"""Unwired stock valuation reversal regressions at migration 086."""
import test_borrowing_gl_review_postgres as support
import test_inventory_transfer_reversal_owned_postgres as reversal


class InventoryTransferReversal086Tests(reversal.InventoryTransferReversalPostgresTests):
    revision_target = "086_legacy_return_fence"

    @classmethod
    def setUpClass(cls):
        support.BorrowingGLReviewPostgresTests.setUpClass.__func__(cls)
        try:
            import test_inventory_valuation_transfer_postgres as experiment
            from app.services.inventory_valuation_transfer import reverse_transfer_with_valuation, transfer_with_valuation

            cls.experiment = experiment.TransferExperimentPostgresTests
            cls.session = cls.experiment.session
            cls.payload = cls.experiment.payload
            cls.service = cls.experiment.service
            cls.assert_state = cls.experiment.assert_state
            cls.transfer = staticmethod(transfer_with_valuation)
            cls.reverse = staticmethod(reverse_transfer_with_valuation)
        except BaseException:
            support.BorrowingGLReviewPostgresTests.tearDownClass.__func__(cls)
            raise

    @classmethod
    def tearDownClass(cls):
        support.BorrowingGLReviewPostgresTests.tearDownClass.__func__(cls)


class InventoryTransferReversal090Tests(InventoryTransferReversal086Tests):
    revision_target = "090_test_service_policy_approval"
