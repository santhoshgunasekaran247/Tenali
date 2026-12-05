from datetime import date
from decimal import Decimal
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.schemas.company import validate_image_source
from app.services.product_images import PHOTO_REFERENCE, normalize_background

Money = Annotated[Decimal, Field(ge=0, max_digits=14, decimal_places=2)]
Quantity = Annotated[Decimal, Field(ge=0, max_digits=14, decimal_places=3)]


class ItemDetails(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    item_name: str | None = Field(default=None, max_length=200)
    description: str | None = Field(default=None, max_length=6000)
    size: str | None = Field(default=None, max_length=100)
    colour: str | None = Field(default=None, max_length=100)
    weight: Quantity | None = None
    height: Quantity | None = None
    width: Quantity | None = None
    length: Quantity | None = None
    attributes: dict[str, Annotated[str, Field(max_length=500)]] = Field(default_factory=dict, max_length=40)
    sku: str | None = Field(default=None, max_length=100)
    pricing_mode: Literal["price", "discount"] = "price"
    selling_price: Money | None = None
    discount_percent: Decimal = Field(default=Decimal("0"), ge=0, le=100, decimal_places=2)
    preferred_vendor_id: UUID | None = None
    reorder_level: Quantity = Decimal("0")
    reorder_target: Quantity = Decimal("0")
    reorder_enabled: bool = False
    reorder_reminder_date: date | None = None
    is_active: bool = True

    @model_validator(mode="after")
    def validate_reorder(self):
        if self.reorder_enabled and self.reorder_target < self.reorder_level:
            raise ValueError("Reorder target must be at least the reorder threshold")
        return self


class ProductInput(ItemDetails):
    name: str = Field(min_length=1, max_length=200)
    tags: list[Annotated[str, Field(min_length=1, max_length=80)]] | None = Field(default=None, max_length=30)
    minimum_order_quantity: int = Field(default=1, ge=1, le=100, strict=True)
    brand_id: UUID | None = None
    category_id: UUID | None = None
    category_ids: list[UUID] | None = Field(default=None, max_length=30)
    hsn_code: str | None = Field(default=None, pattern=r"^(?:\d{4}|\d{6}|\d{8})$")
    image_url: str | None = Field(default=None, max_length=1400000)
    image_urls: list[str] = Field(default_factory=list, max_length=12)
    image_background: str | None = Field(default=None, pattern=r"^#[0-9a-fA-F]{6}$")
    catalog_visible: bool = True
    best_seller: bool = False
    sru_special: bool = False
    home_order: int = Field(default=999, ge=0, le=99999)
    inventory_purpose: Literal["for_sale", "own_use"] = "for_sale"

    @model_validator(mode="after")
    def own_use_is_not_sold(self):
        # Items the business keeps for its own use (furniture, tools, supplies) never appear on the storefront.
        if self.inventory_purpose == "own_use":
            self.catalog_visible = self.best_seller = self.sru_special = False
        return self

    @field_validator("image_background", mode="before")
    @classmethod
    def named_background(cls, value):
        return normalize_background(value) if value is not None else None

    @model_validator(mode="after")
    def validate_images(self):
        for image in [self.image_url, *self.image_urls]:
            # AI bill-photo references are resolved and published by the file store when the product is saved.
            if not (image and PHOTO_REFERENCE.match(image)):
                validate_image_source(image)
        return self

    @model_validator(mode="after")
    def validate_categories(self):
        if self.category_ids is not None:
            if len(self.category_ids) != len(set(self.category_ids)):
                raise ValueError("Categories must be unique")
            if self.category_id and self.category_id not in self.category_ids:
                raise ValueError("The primary category must be one of the selected categories")
            if not self.category_id and self.category_ids:
                self.category_id = self.category_ids[0]
        return self


class VariantInput(ItemDetails):
    variant_name: str = Field(min_length=1, max_length=200)
    pricing_mode: Literal["price", "discount", "inherit"] = "inherit"


class VariantImageInput(VariantInput):
    image_url: str | None = Field(default=None, max_length=1400000)

    @model_validator(mode="after")
    def validate_image(self):
        if not (self.image_url and PHOTO_REFERENCE.match(self.image_url)):
            validate_image_source(self.image_url)
        return self


class ProductImageEnhance(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    image_url: str = Field(min_length=1, max_length=2000)


class VendorOfferInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    vendor_id: UUID
    variant_id: UUID | None = None
    mrp: Money | None = None
    buying_price: Money | None = None
    available_quantity: Quantity = Decimal("0")
    availability: Literal["AVAILABLE", "OUT_OF_STOCK", "ON_ORDER", "UNKNOWN"] = "UNKNOWN"
    lead_time_days: int = Field(default=0, ge=0, le=3650)
    sku: str | None = Field(default=None, max_length=100)
    vendor_reference: str | None = Field(default=None, max_length=300)
    vendor_product_url: str | None = Field(default=None, max_length=1000)
    is_active: bool = True


class BulkVendorMapping(BaseModel):
    vendor_id: UUID
    product_ids: list[UUID] = Field(min_length=1, max_length=200)


class StockAdjustment(BaseModel):
    idempotency_key: str | None = Field(default=None,min_length=8,max_length=120)
    store_id: UUID | None = None
    variant_id: UUID | None = None
    direction: Literal["IN", "OUT"]
    quantity: Decimal = Field(gt=0, max_digits=14, decimal_places=3)
    notes: str = Field(min_length=1, max_length=1000)
    # What one piece cost; used to value opening stock when the books are started.
    unit_cost: Decimal | None = Field(default=None, ge=0, max_digits=14, decimal_places=2)


class StockTransferLine(BaseModel):
    model_config = ConfigDict(extra="forbid")
    product_id: UUID
    variant_id: UUID | None = None
    quantity: Decimal = Field(gt=0, max_digits=14, decimal_places=3)


class StockTransferCreate(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    idempotency_key: str | None = Field(default=None, min_length=8, max_length=120)
    from_store_id: UUID
    to_store_id: UUID
    transfer_date: date | None = None
    reference: str | None = Field(default=None, max_length=200)
    notes: str = Field(min_length=1, max_length=1000)
    lines: list[StockTransferLine] = Field(min_length=1, max_length=200)

    @model_validator(mode="after")
    def check_distinct_lines(self):
        keys = [(line.product_id, line.variant_id) for line in self.lines]
        if len(keys) != len(set(keys)):
            raise ValueError("Each product/variant may appear only once per transfer")
        if self.from_store_id == self.to_store_id:
            raise ValueError("Choose two different stores")
        return self


class StockTransferReverse(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    notes: str = Field(min_length=1, max_length=1000)


class ReorderReminder(BaseModel):
    variant_id: UUID | None = None
    reminder_date: date


class ProductMerge(BaseModel):
    model_config = ConfigDict(extra="forbid")
    target_product_id: UUID
    target_variant_id: UUID | None = None


class ExternalMovementSource(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    external_reference: str = Field(min_length=1, max_length=200)
    notes: str = Field(min_length=1, max_length=1000)


class InventoryLookupCreate(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    name: str = Field(min_length=1, max_length=150)
    description: str = Field(default="",max_length=2000)
    is_active: bool = True