from fastapi import APIRouter
import os

from app.api.routes.accounts import router as accounts_router
from app.api.routes.auth import router as auth_router
from app.api.routes.platform import router as platform_router
from app.api.routes.shop import router as shop_router, admin_router as checkout_admin_router
from app.api.routes.billing import router as billing_router
from app.api.routes.catalog import router as catalog_router
from app.api.routes.collections import router as collections_router
from app.api.routes.company import router as company_router
from app.api.routes.reports import router as reports_router
from app.api.routes.inventory import router as inventory_router
from app.api.routes.documents import router as documents_router
from app.api.routes.masters import router as masters_router
from app.api.routes.health import router as health_router
from app.api.routes.parties import router as parties_router
from app.api.routes.purchases import router as purchases_router
from app.api.routes.purchase_requests import router as purchase_requests_router
from app.api.routes.settlements import router as settlements_router
from app.api.routes.stores import router as stores_router
from app.api.routes.general_ledger import router as general_ledger_router
from app.api.routes.test_gst_refund_review import router as test_gst_refund_review_router
from app.api.routes.test_gst_refunds import router as test_gst_refunds_router
from app.api.routes.test_vendor_refund_review import router as test_vendor_refund_review_router
from app.api.routes.test_vendor_refunds import router as test_vendor_refunds_router
from app.api.routes.test_inventory_receipts import router as test_inventory_receipts_router
from app.api.routes.test_goods_sales_mapping import router as test_goods_sales_mapping_router
from app.api.routes.test_goods_sale import router as test_goods_sale_router
from app.api.routes.dashboard import router as dashboard_router
from app.api.routes.deletions import router as deletions_router
from app.api.routes.books_setup import router as books_setup_router, loans_router as loan_terms_router
from app.api.routes.bulk import router as bulk_router
from app.api.routes.policies import public_router as public_policies_router, tenant_router as tenant_policies_router, platform_router as platform_policies_router
from app.api.routes.ai_settings import platform_router as ai_platform_router, tenant_router as ai_tenant_router
from app.api.routes.support import platform_router as platform_support_router, tenant_router as tenant_support_router
from app.ai.router import router as assistant_router

api_router = APIRouter()
api_router.include_router(auth_router,prefix="/auth",tags=["authentication"])
api_router.include_router(platform_router,prefix="/platform",tags=["platform administration"])
api_router.include_router(ai_platform_router, prefix="/platform", tags=["AI platform settings"])
api_router.include_router(platform_support_router, prefix="/platform", tags=["platform support"])
api_router.include_router(tenant_support_router, prefix="/company/support", tags=["workspace support and notifications"])
api_router.include_router(ai_tenant_router, prefix="/ai", tags=["AI tenant settings"])
api_router.include_router(assistant_router, prefix="/ai", tags=["AI conversations"])
api_router.include_router(platform_policies_router, prefix="/platform/policies", tags=["platform policies"])
api_router.include_router(tenant_policies_router, prefix="/company/policies", tags=["store policies"])
api_router.include_router(deletions_router, prefix="/company/deletions", tags=["transaction deletion"])
api_router.include_router(books_setup_router, prefix="/company/books", tags=["books setup"])
api_router.include_router(public_policies_router, prefix="/legal", tags=["public policies"])
api_router.include_router(shop_router,prefix="/shop",tags=["shopper accounts"])
api_router.include_router(checkout_admin_router,prefix="/checkout-admin",tags=["checkout administration"])
api_router.include_router(health_router)
api_router.include_router(catalog_router, prefix="/catalog", tags=["catalog"])
api_router.include_router(company_router, prefix="/company", tags=["company"])
api_router.include_router(reports_router,prefix="/reports",tags=["reports"])
api_router.include_router(inventory_router, prefix="/inventory", tags=["inventory"])
api_router.include_router(bulk_router, prefix="/bulk", tags=["bulk workbooks"])
api_router.include_router(stores_router, prefix="/stores", tags=["stores"])
api_router.include_router(dashboard_router, prefix="/dashboard", tags=["operations dashboard"])
api_router.include_router(documents_router, prefix="/documents", tags=["documents"])
api_router.include_router(masters_router, prefix="/masters", tags=["masters"])
api_router.include_router(parties_router, prefix="/parties", tags=["parties"])
api_router.include_router(accounts_router, prefix="/accounts", tags=["accounts"])
if os.getenv("TENALI_GENERAL_LEDGER_ENABLED", "").strip().lower() == "true":
    api_router.include_router(general_ledger_router, prefix="/general-ledger", tags=["manual general ledger"])
    api_router.include_router(test_gst_refund_review_router, prefix="/general-ledger", tags=["test refund review"])
    api_router.include_router(test_gst_refunds_router, prefix="/general-ledger", tags=["test GST refunds"])
    api_router.include_router(test_vendor_refund_review_router, prefix="/general-ledger", tags=["test vendor refund reviews"])
    api_router.include_router(test_vendor_refunds_router, prefix="/general-ledger", tags=["test vendor refunds"])
    api_router.include_router(test_inventory_receipts_router, prefix="/general-ledger", tags=["test inventory receipts"])
    api_router.include_router(test_goods_sales_mapping_router, prefix="/general-ledger", tags=["test goods sales mapping review"])
    api_router.include_router(test_goods_sale_router, prefix="/general-ledger", tags=["test goods sales invoices"])
api_router.include_router(billing_router, prefix="/billing", tags=["billing"])
api_router.include_router(purchase_requests_router, prefix="/purchases/requests", tags=["store purchase requests"])
api_router.include_router(purchases_router, prefix="/purchases", tags=["purchases"])
api_router.include_router(loan_terms_router, prefix="/settlements", tags=["loan interest"])
api_router.include_router(settlements_router, prefix="/settlements", tags=["settlements"])
api_router.include_router(collections_router, prefix="/collections", tags=["collections"])
