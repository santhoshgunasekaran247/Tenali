"""Reviewable product workbooks generated from a private AI reply."""
from io import BytesIO
import re
from typing import Literal
from zipfile import ZIP_DEFLATED, ZipFile

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text

from app.ai.media import MediaService, catalog_assets, catalog_photo_regions, crop_region
from app.services.bulk_import import BulkImport
from app.services.bulk_workbooks import workbook

REQUEST_PREFIX = "[TENALI_CATALOG_WORKBOOK]\n"
REPLY_PREFIX = "[TENALI_CATALOG_WORKBOOK_V1]\n"
CATALOG_INSTRUCTIONS = """
The user requests a reviewable product import workbook, not a business operation.
Extract product facts from the user's message and attached documents. Never invent
HSN, tax rates, prices, discounts, brands, category assignments, model numbers or image URLs.
When absent, write a brief plain-English description using the product name and ordinary
knowledge of its use, without inventing specifications, materials, warranties or claims.
Missing SKU values may use clearly generated internal stock codes, never pretend manufacturer codes.
Default image_background to white (English colour names, not hex codes).
image_url may contain a product image URL explicitly supplied in the source, never a guessed
URL. If using an attached image crop, set image_index/image_box and leave image_url null;
never supply both image_url and an image crop. brand_image_url and category_image_url may
contain supplied public HTTPS logos or category pictures, never guessed URLs. Their matching
file columns are available in the workbook.
Use square images: products 1000x1000 px, brand logos 600x600 px, categories 800x800 px,
PNG/JPEG/WebP under 1 MiB. Keep products un-stretched on a white or requested backdrop.
Use | between multiple category or label names. Labels may be any name the user gives
(for example Best seller or Specials); never invent labels. Set inventory_purpose to own_use
only when the user says the items are for the business's own use (packing material, supplies);
otherwise leave it null (goods for sale). brand_description only when supplied. Set image_index to the zero-based
image reference index only for an image that visibly contains the product.
When numbered photo panels are provided, set image_box to the matching region:N
identifier (label R1 means region:1), AND product_box to the tight object rectangle
inside that panel, in panel-relative 0-1000 coordinates. The panel includes advertising
text: do not use the whole panel as the product. Locate the named item, not props
(for example the milk frother, not the glass beside it). Include its complete shape.
Leave both image fields null if you cannot separate the object from overlaid text.
Match the product to the visible photo, not to an assumed row/column sequence.
Without numbered panels, image_box may be x0,y0,x1,y1 in 0-1000 coordinates,
normalized independently to the full image width and height, including blank margins.
For unnumbered crops, select only the object: exclude overlaid headings, feature captions,
neighbouring products, price/description rows and blank space.
If the image association or boundaries are uncertain, leave both fields null.
Use the provided PDF page and Excel sheet/row locations to help associate images,
but never guess an uncertain association. Describe the source catalog's visual
theme in reply. Use white unless a different background colour is explicitly requested.
Explain uncertainties, missing data or omitted images in reply. No records are saved.
Group sizes and colours of the same item under one product row followed by child rows only
when the source explicitly lists those variants. Never invent a size or colour variant.
Set record_type to product for every standalone item and parent product, never "parent" or
"standard". Set record_type to child only for listed variants, with parent_sku matching the earlier parent's
SKU, or a supplied parent_product_id. Use variant_name, size and colour for the child.
Use inherit pricing for a child unless a different selling price is supplied.
Discount percentage and pricing mode must come from the source; do not calculate or infer
discounts from listed prices. Vendor offer details (MRP, buying price, quantity, availability,
lead time, vendor SKU, reference and URL) must come from the source, never AI guesses.
Set vendor when supplying offer details. Vendor stock is not the business's own stock.
"""


class CatalogRow(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str
    sku: str | None
    description: str | None
    image_url: str | None = None
    brand: str | None
    brand_description: str | None = None
    categories: str | None
    hsn_code: str | None
    hsn_description: str | None
    gst_rate: str | None
    vendor: str | None
    labels: str | None
    selling_price: str | None
    discount_percent: str | None = None
    inventory_purpose: Literal["for_sale", "own_use"] | None = None
    image_background: str | None
    brand_image_url: str | None = None
    category_image_url: str | None = None
    image_index: int | None
    image_box: str | None = Field(description="Use the supplied region:N photo label when available; otherwise a normalized x0,y0,x1,y1 box.")
    product_box: str | None = Field(default=None, description="For a numbered panel, the tight product-only x0,y0,x1,y1 box, normalized to that panel (not the whole page). Exclude headings, icons, captions and unrelated props.")
    record_type: Literal["product", "child"] = "product"
    parent_product_id: str | None = None
    parent_sku: str | None = None
    variant_name: str | None = None
    size: str | None = None
    colour: str | None = None
    pricing_mode: Literal["price", "discount", "inherit"] | None = None
    vendor_mrp: str | None = None
    vendor_buying_price: str | None = None
    vendor_available_quantity: str | None = None
    vendor_availability: str | None = None
    vendor_lead_time_days: str | None = None
    vendor_sku: str | None = None
    vendor_reference: str | None = None
    vendor_product_url: str | None = None


class CatalogOutput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reply: str
    clarification: str | None
    products: list[CatalogRow] = Field(max_length=40)


def catalog_answer(parsed: CatalogOutput) -> str:
    if not parsed.products:
        raise ValueError("No products found")
    for row in parsed.products:
        if not row.name.strip() or (row.image_index is None) != (row.image_box is None):
            raise ValueError("Invalid catalog row")
        if row.record_type not in {"product", "child"} or (row.record_type == "child" and not (row.parent_sku or row.parent_product_id)):
            raise ValueError("Child variants need a parent SKU or product ID")
    result = REPLY_PREFIX + parsed.model_dump_json(exclude_defaults=True)
    if len(result) > 12000:
        raise ValueError("Catalog reply is too large")
    return result


def download_catalog(assistant, conversation_id, message_id):
    from app.ai.capabilities import current_identity
    assistant.require_enabled()
    assistant.conversation(conversation_id)
    assistant.identity = current_identity(assistant.db, assistant.identity)
    if assistant.identity.get("role") not in {"owner", "admin"}:
        raise HTTPException(403, "Only workspace owners and administrators can download bulk workbooks.")
    row = assistant.db.execute(text("""select a.content,u.attachment_ids from ai_messages a
        join ai_messages u on u.company_id=a.company_id and u.user_id=a.user_id
          and u.conversation_id=a.conversation_id and u.client_key=a.client_key and u.role='user'
        where a.id=:message and a.company_id=:company and a.user_id=:user
          and a.conversation_id=:conversation and a.role='assistant' and a.status='completed'"""),
        {**assistant.scope, "conversation": str(conversation_id), "message": str(message_id)}).mappings().first()
    if not row or not row["content"].startswith(REPLY_PREFIX):
        raise HTTPException(404, "Catalog workbook not found.")
    try:
        parsed = CatalogOutput.model_validate_json(row["content"][len(REPLY_PREFIX):])
        catalog_answer(parsed)
    except ValueError as error:
        raise HTTPException(422, "The saved catalog response is invalid.") from error
    files = catalog_assets(MediaService(assistant).attachments(conversation_id, row["attachment_ids"]))
    regions = {index: {f"region:{number}": box for number, box in enumerate(catalog_photo_regions(image["content"]), 1)}
               for index, image in enumerate(files) if image["mime_type"].startswith("image/")}
    records, images = [], {}
    used_skus = {product.sku.strip().casefold() for product in parsed.products if product.sku and product.sku.strip()}
    for index, product in enumerate(parsed.products, 1):
        record = product.model_dump(exclude={"image_index", "image_box", "product_box"}, exclude_none=True)
        if not (record.get("sku") or "").strip():
            stem = re.sub(r"[^A-Z0-9]+", "-", product.name.upper()).strip("-")[:65] or "PRODUCT"
            candidate = f"{stem}-{index:03}"
            suffix = 2
            while candidate.casefold() in used_skus:
                candidate = f"{stem}-{index:03}-{suffix}"
                suffix += 1
            record["sku"] = candidate
            used_skus.add(candidate.casefold())
        if not (record.get("description") or "").strip():
            brand = (product.brand or "").strip()
            record["description"] = product.name.strip() + (f" by {brand}." if brand else ".")
        record["image_background"] = product.image_background or "white"
        if product.record_type == "child":
            record["variant_name"] = product.variant_name or product.name
            record["pricing_mode"] = product.pricing_mode or ("price" if product.selling_price is not None else "inherit")
        if product.image_index is not None:
            if product.image_index < 0 or product.image_index >= len(files):
                raise HTTPException(422, f"Product {index} refers to an unavailable image.")
            image = files[product.image_index]
            if not image["mime_type"].startswith("image/"):
                raise HTTPException(422, f"Product {index} refers to a document instead of an image.")
            box = product.image_box
            choices = regions[product.image_index]
            if box and box.startswith("region:"):
                box = choices.get(box)
                if box is None:
                    raise HTTPException(422, f"Product {index} refers to an unavailable photo panel. Regenerate the catalog reply.")
            elif choices:
                raise HTTPException(422, f"Product {index} uses estimated image coordinates. Regenerate the catalog reply to select numbered photo panels.")
            region = crop_region(image["content"], box, preserve_alpha=True)
            if region is None:
                raise HTTPException(422, f"Product {index} has an invalid image region.")
            if choices and not product.product_box:
                raise HTTPException(422, f"Product {index} still uses a whole advert panel. Regenerate the catalogue reply to identify the product-only rectangle, excluding text.")
            if product.product_box:
                panel = BytesIO()
                region.save(panel, format="PNG")
                region = crop_region(panel.getvalue(), product.product_box, preserve_alpha=True)
                if region is None:
                    raise HTTPException(422, f"Product {index} has an invalid product-only rectangle. Regenerate the catalogue reply.")
            region.thumbnail((1000, 1000))
            output = BytesIO()
            transparent = region.mode == "RGBA"
            region.save(output, format="PNG" if transparent else "JPEG", **({} if transparent else {"quality": 85}))
            if output.tell() > 1024 * 1024:
                raise HTTPException(422, f"Product {index} image exceeds the bulk image size limit.")
            record["image_file"] = f"product-{index}.{'png' if transparent else 'jpg'}"
            images[record["image_file"]] = output.getvalue()
        records.append(record)
    if sum(map(len, images.values())) > 8 * 1024 * 1024:
        raise HTTPException(422, "Catalog images exceed the bulk image package limit; split the request.")
    notes = parsed.reply + (("\n\n" + parsed.clarification) if parsed.clarification else "")
    notes += "\n\nMissing SKUs use generated internal stock codes, not manufacturer part numbers. Descriptions may be AI-written; review them against the product. Default image background: white."
    content = workbook("products", records, BulkImport(assistant.db, assistant.scope["company"]).suggestions(),
                       notes=notes, ai_generated=True)
    output = BytesIO()
    with ZipFile(output, "w", ZIP_DEFLATED) as archive:
        archive.writestr("manifest.xlsx", content)
        for name, image in images.items():
            archive.writestr(f"images/{name}", image)
    return output.getvalue()
