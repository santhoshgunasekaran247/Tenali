from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.orm import Session

from app.dependencies import get_db
from app.schemas.inventory import BulkVendorMapping, ExternalMovementSource, InventoryLookupCreate, ProductImageEnhance, ProductInput, ProductMerge, ReorderReminder, StockAdjustment, StockTransferCreate, StockTransferReverse, VariantImageInput, VendorOfferInput
from app.services.inventory_service import InventoryService

router = APIRouter()


def inventory_service(company_id: UUID | None = None, db: Session = Depends(get_db)) -> InventoryService:
    return InventoryService(db, str(company_id) if company_id else None)


@router.get("/lookups")
def lookups(service: InventoryService = Depends(inventory_service)):
    return service.lookups()


@router.post("/lookups/{kind}", status_code=201)
def create_lookup(kind: str, payload: InventoryLookupCreate, service: InventoryService = Depends(inventory_service)):
    return service.create_lookup(kind, payload.name,payload.description,payload.is_active)


@router.get("/lookups/{kind}")
def master_entries(kind: str, page_size: int | None = Query(None, ge=1, le=100),
                   cursor: str | None = Query(None, max_length=1000),
                   search: str = Query("", max_length=300),
                   service: InventoryService = Depends(inventory_service)):
    if page_size is None:
        if cursor or search:
            raise HTTPException(422, "page_size is required with search or cursor")
        return service.master_entries(kind)
    return service.master_entries_page(kind, page_size, cursor, search)


@router.put("/lookups/{kind}/{record_id}")
def update_lookup(kind:str,record_id:UUID,payload:InventoryLookupCreate,service:InventoryService=Depends(inventory_service)):
    return service.update_lookup(kind,str(record_id),payload)


@router.get("/products")
def products(page_size: int | None = Query(None, ge=1, le=100),
             cursor: str | None = Query(None, max_length=1000),
             search: str = Query("", max_length=300), vendor_id: UUID | None = None,
             include_inactive: bool = False, ids_only: bool = False,
             service: InventoryService = Depends(inventory_service)):
    if page_size is None:
        if cursor or search or vendor_id or include_inactive or ids_only:
            raise HTTPException(422, "page_size is required with product filters or cursor")
        return service.list_products()
    return service.product_page(page_size, cursor, search, str(vendor_id) if vendor_id else None, include_inactive, ids_only)


@router.post("/products", status_code=201)
def create_product(payload: ProductInput, service: InventoryService = Depends(inventory_service)):
    return service.save_product(payload)


@router.get("/products/{product_id}")
def product(product_id: UUID, service: InventoryService = Depends(inventory_service)):
    return service.detail(str(product_id))


@router.put("/products/{product_id}")
def update_product(product_id: UUID, payload: ProductInput, service: InventoryService = Depends(inventory_service)):
    return service.save_product(payload, str(product_id))


@router.post("/products/{product_id}/confirm")
def confirm_product(product_id: UUID, service: InventoryService = Depends(inventory_service)):
    return service.confirm_draft(str(product_id))


@router.post("/products/{product_id}/images/enhance")
def enhance_product_image(product_id: UUID, payload: ProductImageEnhance, service: InventoryService = Depends(inventory_service)):
    return service.enhance_product_image(str(product_id), payload.image_url)


@router.post("/products/{product_id}/merge")
def merge_product(product_id: UUID, payload: ProductMerge, service: InventoryService = Depends(inventory_service)):
    return service.merge_draft(str(product_id), payload)


@router.delete("/products/{product_id}")
def delete_product(product_id: UUID, service: InventoryService = Depends(inventory_service)):
    return service.delete_product(str(product_id))


@router.post("/products/{product_id}/variants", status_code=201)
def create_variant(product_id: UUID, payload: VariantImageInput, service: InventoryService = Depends(inventory_service)):
    return service.save_variant(str(product_id), payload)


@router.put("/products/{product_id}/variants/{variant_id}")
def update_variant(product_id: UUID, variant_id: UUID, payload: VariantImageInput, service: InventoryService = Depends(inventory_service)):
    return service.save_variant(str(product_id), payload, str(variant_id))


@router.post("/products/{product_id}/offers", status_code=201)
def create_offer(product_id: UUID, payload: VendorOfferInput, service: InventoryService = Depends(inventory_service)):
    return service.save_offer(str(product_id), payload)


@router.put("/products/{product_id}/offers/{offer_id}")
def update_offer(product_id: UUID, offer_id: UUID, payload: VendorOfferInput, service: InventoryService = Depends(inventory_service)):
    return service.save_offer(str(product_id), payload, str(offer_id))


@router.post("/products/vendor-mappings")
def bulk_mapping(payload: BulkVendorMapping, service: InventoryService = Depends(inventory_service)):
    return service.bulk_map(payload)


@router.post("/products/{product_id}/stock")
def adjust_stock(product_id: UUID, payload: StockAdjustment, service: InventoryService = Depends(inventory_service)):
    return service.adjust_stock(str(product_id), payload)


@router.get("/products/{product_id}/movements")
def movements(product_id: UUID, page_size: int | None = Query(None, ge=1, le=100),
              cursor: str | None = Query(None, max_length=1000), service: InventoryService = Depends(inventory_service)):
    if cursor and page_size is None:
        from fastapi import HTTPException
        raise HTTPException(422, "page_size is required with cursor")
    return service.movements(str(product_id), page_size, cursor)


@router.get("/alerts")
def alerts(service: InventoryService = Depends(inventory_service)):
    return service.alerts()

@router.get("/reconciliation")
def reconciliation(service: InventoryService = Depends(inventory_service)):
    return service.stock_reconciliation()


@router.get("/transfers")
def transfers(limit: int = 100, service: InventoryService = Depends(inventory_service)):
    return service.list_transfers(limit)


@router.post("/transfers", status_code=201)
def create_transfer(payload: StockTransferCreate, service: InventoryService = Depends(inventory_service)):
    from app.services.inventory_valuation_transfer import transfer_for_company
    return transfer_for_company(service, payload)


@router.post("/transfers/{transfer_id}/reverse", status_code=201)
def reverse_transfer(transfer_id: UUID, payload: StockTransferReverse, service: InventoryService = Depends(inventory_service)):
    from app.services.inventory_valuation_transfer import reverse_transfer_for_company
    return reverse_transfer_for_company(service, str(transfer_id), payload.notes)


@router.get("/reconciliation/missing-sources")
def missing_sources(service: InventoryService = Depends(inventory_service)):
    return service.missing_movement_sources()


@router.post("/movements/{movement_id}/external-source")
def attribute_external_source(movement_id: UUID, payload: ExternalMovementSource, service: InventoryService = Depends(inventory_service)):
    return service.attribute_external_source(str(movement_id), payload)


@router.put("/products/{product_id}/reminder")
def remind(product_id: UUID, payload: ReorderReminder, service: InventoryService = Depends(inventory_service)):
    return service.remind(str(product_id), payload)