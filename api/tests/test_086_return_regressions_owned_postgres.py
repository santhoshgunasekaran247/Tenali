"""Existing cancellation and online-order checks at migration 086."""
import test_cancellation_refund_owned_postgres as refunds
import test_goods_return_policy_owned_postgres as goods
import test_online_order_accounting_owned_postgres as online


class OnlineOrder086Tests(online.OnlineOrderAccountingTests):
    revision_target = "086_legacy_return_fence"


class GoodsReturn086Tests(goods.GoodsReturnPolicyTests):
    revision_target = "086_legacy_return_fence"


class SalesRefund086Tests(refunds.SalesCancellationRefundTests):
    revision_target = "086_legacy_return_fence"


class PurchaseRefund086Tests(refunds.PurchaseCancellationRefundTests):
    revision_target = "086_legacy_return_fence"
