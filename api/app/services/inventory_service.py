import hashlib
import json
import re
from collections import defaultdict
from datetime import date
from decimal import Decimal
from uuid import UUID, uuid4

from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.schemas.inventory import BulkVendorMapping, ExternalMovementSource, ProductInput, ProductMerge, ReorderReminder, StockAdjustment, StockTransferCreate, VariantInput, VendorOfferInput
from app.services.access import allowed_stores
from app.services.inventory_pricing import resolve_catalog_price
from app.services.period_lock_service import assert_period_open, lock_period_for_write
from app.services.posting_service import replay_posting, finish_posting, request_hash
from app.services.object_storage import FileStore, portable_image_url
from app.services.pagination import cursor_page, decode_cursor


def draft_has_books_stock(db, company_id: str, draft_id: str) -> bool:
    """Books-on stock carries a value, so a draft with stock history is merged by moving its valued stock instead of
    rewriting posted documents."""
    from app.services.inventory_valuation_transfer import is_test_inventory_fenced
    if not is_test_inventory_fenced(db, company_id):
        return False
    params = {"company": company_id, "draft": str(draft_id)}
    return bool(db.execute(text("""select exists(select 1 from stock_movements where company_id=:company and product_id=:draft)
            or exists(select 1 from stock_balances where company_id=:company and product_id=:draft)"""), params).scalar())


class InventoryService:
    def __init__(self, db: Session, company_id: str | None = None):
        self.db = db
        company = db.execute(text("""select id from companies where is_active = true
            and (cast(:id as uuid) is null or id = cast(:id as uuid)) order by created_at, id limit 1"""), {"id": company_id}).scalar_one_or_none()
        if not company:
            raise HTTPException(404, "Company not found")
        self.company_id = str(company)

    def _product(self, product_id: str, lock: bool = False) -> dict:
        row = self.db.execute(text("select * from products where id=:id and company_id=:company" + (" for update" if lock else "")),
                              {"id": product_id, "company": self.company_id}).mappings().first()
        if not row:
            raise HTTPException(404, "Product not found")
        return dict(row)

    def _variant(self, product_id: str, variant_id: str) -> dict:
        row = self.db.execute(text("select * from product_variants where id=:id and product_id=:product"),
                              {"id": variant_id, "product": product_id}).mappings().first()
        if not row:
            raise HTTPException(404, "Variant does not belong to this product")
        return dict(row)

    def _vendor(self, vendor_id: str) -> None:
        if not self.db.execute(text("""select id from parties where id=:id and company_id=:company
            and is_active=true and party_type in ('vendor','customer_vendor')"""),
            {"id": vendor_id, "company": self.company_id}).scalar_one_or_none():
            raise HTTPException(422, "Select an active vendor from this company")

    def _write(self, table: str, values: dict, row_id: str | None = None) -> str:
        if table not in {"products", "product_variants", "vendor_contributions"}:
            raise ValueError("Invalid inventory table")
        params = {}
        expressions = {}
        for key, value in values.items():
            if not re.fullmatch(r"[a-z_]+", key):
                raise ValueError("Invalid inventory field")
            if key in {"attributes", "image_originals"}:
                params[key] = json.dumps(value)
                expressions[key] = f"cast(:{key} as jsonb)"
            else:
                params[key] = str(value) if isinstance(value, UUID) else value
                expressions[key] = f":{key}"
        if row_id:
            params["row_id"] = row_id
            query = f"update {table} set " + ", ".join(f"{key}={expression}" for key, expression in expressions.items()) + ", updated_at=now() where id=:row_id returning id"
        else:
            query = f"insert into {table} (" + ", ".join(expressions) + ") values (" + ", ".join(expressions.values()) + ") returning id"
        return str(self.db.execute(text(query), params).scalar_one())

    def lookups(self) -> dict:
        result = {}
        for key, table in [("brands", "brands"), ("categories", "product_categories")]:
            result[key] = [dict(row) for row in self.db.execute(text(f"select id, name, code from {table} where company_id=:company and is_active=true order by name"), {"company": self.company_id}).mappings()]
        result["tags"] = [row["name"] for row in self.db.execute(text(
            "select name from product_tags where company_id=:company order by name, code"
        ), {"company": self.company_id}).mappings()]
        result["vendors"] = [dict(row) for row in self.db.execute(text("""select id, legal_name, contact_person, phone, email, address from parties
            where company_id=:company and is_active=true and party_type in ('vendor','customer_vendor') order by legal_name"""), {"company": self.company_id}).mappings()]
        return result

    def master_entries(self,kind:str, *, search: str = "", limit: int | None = None)->dict:
        table={"brands":"brands","categories":"product_categories"}.get(kind)
        if not table:
            raise HTTPException(422,"Invalid master type")
        return {"items":[dict(row) for row in self.db.execute(text(f"""select id,name,code,description,is_active from {table}
            where company_id=:company and (:search='' or strpos(lower(name),lower(:search))>0
                or strpos(lower(code),lower(:search))>0) order by name,id limit :limit"""),
            {"company":self.company_id, "search": search, "limit": limit}).mappings()]}

    def master_entries_page(self, kind: str, page_size: int, cursor: str | None = None, search: str = "") -> dict:
        table = {"brands": "brands", "categories": "product_categories"}.get(kind)
        if not table:
            raise HTTPException(422, "Invalid master type")
        boundary = decode_cursor(cursor, ("name", "id"))
        params = {"company": self.company_id, "search": search, "limit": page_size + 1}
        condition = ""
        if boundary:
            condition = "and (name,id) > (:name,cast(:id as uuid))"
            params.update(boundary)
        rows = self.db.execute(text(f"""select id,name,code,description,is_active from {table}
            where company_id=:company and (:search='' or strpos(lower(name),lower(:search))>0
                or strpos(lower(code),lower(:search))>0) {condition}
            order by name,id limit :limit"""), params).mappings().all()
        return cursor_page(rows, page_size, ("name", "id"))

    def search_stock(self, search: str, limit: int, store_id: str | None = None) -> dict:
        permitted = allowed_stores(self.db.info.get("tenant_context"))
        if store_id:
            from app.services.stores_service import get_store
            get_store(self.db, self.company_id, store_id, require_active=False)
        rows = self.db.execute(text("""
            select p.id,p.name,p.sku,p.hsn_code,p.is_draft,
                coalesce((select sum(b.quantity) from stock_balances b
                    where b.company_id=p.company_id and b.product_id=p.id
                    and (cast(:stores as uuid[]) is null or b.store_id=any(cast(:stores as uuid[])))
                    and (cast(:store as uuid) is null or b.store_id=cast(:store as uuid))),0) as stock_qty
            from products p where p.company_id=:company and p.is_active
                and (strpos(lower(p.name),lower(:search))>0 or strpos(lower(coalesce(p.sku,'')),lower(:search))>0)
            order by p.name,p.id limit :limit
        """), {"company": self.company_id, "search": search, "limit": limit,
               "stores": permitted, "store": store_id}).mappings()
        return {"items": [dict(row) for row in rows],
                "stock_scope": "Sum across permitted stores only, including all variants; not vendor availability."}

    def update_lookup(self,kind:str,record_id:str,payload, *, commit: bool = True)->dict:
        table={"brands":"brands","categories":"product_categories"}.get(kind)
        if not table:
            raise HTTPException(422,"Invalid master type")
        try:
            row=self.db.execute(text(f"update {table} set name=:name,description=:description,is_active=:active"+(", display_title=:name" if kind=="categories" else "")+" where id=:id and company_id=:company returning id,name,code,description,is_active"),
                {"id":record_id,"company":self.company_id,"name":payload.name,"description":payload.description,"active":payload.is_active}).mappings().first()
            if not row:
                raise HTTPException(404,"Master entry not found")
            if commit:
                self.db.commit()
        except IntegrityError as error:
            if commit:
                self.db.rollback()
            else:
                raise
            raise HTTPException(409,"This name already exists") from error
        return dict(row)

    def create_lookup(self, kind: str, name: str, description: str = "", is_active: bool = True, *, commit: bool = True) -> dict:
        table = {"brands": "brands", "categories": "product_categories"}.get(kind)
        if not table:
            raise HTTPException(422, "Invalid lookup type")
        code = (re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-") or "item")[:60] + "-" + uuid4().hex[:8]
        try:
            row = self.db.execute(text(f"insert into {table}(company_id,name,code,description,is_active) values(:company,:name,:code,:description,:active) returning id,name,code,description,is_active"),
                                  {"company": self.company_id, "name": name, "code": code,"description":description,"active":is_active}).mappings().one()
            if commit:
                self.db.commit()
        except IntegrityError as error:
            if commit:
                self.db.rollback()
            else:
                raise
            raise HTTPException(409, "This name already exists") from error
        return dict(row)

    def _require_product_hsn(self, values: dict) -> None:
        if not values.get("hsn_code") and self.db.execute(
            text("select gst_registered from companies where id=:company"), {"company": self.company_id}
        ).scalar_one():
            raise HTTPException(422, "Select an active HSN/SAC code and GST rate for this product")

    def _validate_item(self, values: dict, product_id: str | None, variant_id: str | None = None) -> None:
        for field, table in [("brand_id", "brands"), ("category_id", "product_categories")]:
            if values.get(field) and not self.db.execute(text(f"select id from {table} where id=:id and company_id=:company and is_active=true"),
                {"id": str(values[field]), "company": self.company_id}).scalar_one_or_none():
                raise HTTPException(422, f"Invalid {field}")
        if values.get("category_ids"):
            ids = [str(category_id) for category_id in values["category_ids"]]
            count = self.db.execute(text("""select count(*) from product_categories
                where company_id=:company and is_active=true and id=any(cast(:ids as uuid[]))"""),
                {"company": self.company_id, "ids": ids}).scalar_one()
            if count != len(ids):
                raise HTTPException(422, "Select active categories from this company")
        if values.get("hsn_code") and not self.db.execute(text("select id from hsn_masters where company_id=:company and code=:code and is_active=true"),
            {"company": self.company_id, "code": values["hsn_code"]}).scalar_one_or_none():
            raise HTTPException(422, "Select an active HSN/SAC code")
        if values.get("preferred_vendor_id"):
            vendor_id = str(values["preferred_vendor_id"])
            self._vendor(vendor_id)
            if not product_id or not self.db.execute(text("""select id from vendor_contributions where product_id=:product
                and variant_id is not distinct from cast(:variant as uuid) and vendor_id=:vendor and is_active=true limit 1"""),
                {"product": product_id, "variant": variant_id, "vendor": vendor_id}).scalar_one_or_none():
                raise HTTPException(422, "Map an active vendor offer to this product/variant before selecting it as preferred")

    def _data(self, product_ids: list[str] | None = None) -> tuple:
        products = [dict(row) for row in self.db.execute(text("""select p.*, b.name as brand_name, c.name as category_name,
            coalesce((select array_agg(assignment.category_id order by
                (assignment.category_id=p.category_id) desc, category.name, category.id)
                from product_category_products assignment join product_categories category
                  on category.company_id=assignment.company_id and category.id=assignment.category_id
                where assignment.company_id=p.company_id and assignment.product_id=p.id), ARRAY[]::uuid[]) as category_ids,
            coalesce((select array_agg(tag.name order by tag.name)
                from product_tag_products assignment join product_tags tag
                  on tag.company_id=assignment.company_id and tag.id=assignment.tag_id
                where assignment.company_id=p.company_id and assignment.product_id=p.id), ARRAY[]::text[]) as tags
            from products p left join brands b on b.id=p.brand_id left join product_categories c on c.id=p.category_id
            where p.company_id=:company and (cast(:ids as uuid[]) is null or p.id=any(cast(:ids as uuid[])))
            order by p.home_order,p.name,p.id"""), {"company": self.company_id, "ids": product_ids}).mappings()]
        variants = [dict(row) for row in self.db.execute(text("""select v.* from product_variants v join products p on p.id=v.product_id
            where p.company_id=:company and (cast(:ids as uuid[]) is null or p.id=any(cast(:ids as uuid[])))
            order by v.created_at,v.id"""), {"company": self.company_id, "ids": product_ids}).mappings()]
        offers = [dict(row) for row in self.db.execute(text("""select offer.*, vendor.legal_name as vendor_name, vendor.contact_person,
            vendor.phone, vendor.email, vendor.address, vendor.is_active as vendor_active
            from vendor_contributions offer join products p on p.id=offer.product_id
            join parties vendor on vendor.id=offer.vendor_id and vendor.company_id=p.company_id
            where p.company_id=:company and (cast(:ids as uuid[]) is null or p.id=any(cast(:ids as uuid[])))
            order by offer.created_at,offer.id"""), {"company": self.company_id, "ids": product_ids}).mappings()]
        permitted = allowed_stores(self.db.info.get("tenant_context"))
        stocks = {(str(row["product_id"]), str(row["variant_id"]) if row["variant_id"] else None): row["quantity"] for row in self.db.execute(text("""
            select product_id,variant_id,sum(quantity) as quantity from stock_balances where company_id=:company
            and (cast(:permitted as uuid[]) is null or store_id=any(cast(:permitted as uuid[])))
            and (cast(:ids as uuid[]) is null or product_id=any(cast(:ids as uuid[])))
            group by product_id,variant_id
        """), {"company": self.company_id, "permitted": permitted, "ids": product_ids}).mappings()}
        store_stocks = defaultdict(list)
        for row in self.db.execute(text("""select b.product_id,b.variant_id,b.store_id,s.code as store_code,s.name as store_name,sum(b.quantity) as quantity
            from stock_balances b join stores s on s.id=b.store_id where b.company_id=:company
            and (cast(:permitted as uuid[]) is null or b.store_id=any(cast(:permitted as uuid[])))
            and (cast(:ids as uuid[]) is null or b.product_id=any(cast(:ids as uuid[])))
            group by b.product_id,b.variant_id,b.store_id,s.code,s.name,s.is_default order by s.is_default desc,s.code"""), {"company": self.company_id, "permitted": permitted, "ids": product_ids}).mappings():
            store_stocks[(str(row["product_id"]), str(row["variant_id"]) if row["variant_id"] else None)].append(
                {"store_id": str(row["store_id"]), "store_code": row["store_code"], "store_name": row["store_name"], "quantity": row["quantity"]})
        self._store_stocks = store_stocks
        return products, variants, offers, stocks

    def _enrich(self, item: dict, offers: list[dict], quantity, inherited_vendor=None, parent: dict | None = None) -> dict:
        result = dict(item)
        preferred = item.get("preferred_vendor_id") or inherited_vendor
        available = [offer for offer in offers if offer["is_active"] and offer["vendor_active"]]
        offer = next((offer for offer in available if preferred and str(offer["vendor_id"]) == str(preferred)), None)
        mrp = offer["mrp"] if offer else (item.get("mrp") if not preferred else None)
        pricing = parent if item.get("pricing_mode") == "inherit" and parent else item
        try:
            result.update(resolve_catalog_price(mrp, pricing.get("selling_price"), pricing.get("discount_percent"), pricing.get("pricing_mode", "price")))
            result["pricing_error"] = None
        except HTTPException as error:
            result.update(effective_mrp=mrp, catalog_price=item.get("selling_price"), effective_discount=None, pricing_error=error.detail)
        result.update(effective_buying_price=offer["buying_price"] if offer else None,
                      preferred_vendor_name=offer["vendor_name"] if offer else None,
                      vendor_available_quantity=offer.get("available_quantity", 0) if offer else None,
                      vendor_availability=offer.get("availability", "UNKNOWN") if offer else "UNKNOWN",
                      vendor_lead_time_days=offer.get("lead_time_days", 0) if offer else None,
                      vendor_count=len(available), stock_qty=quantity or Decimal("0"), offers=offers,
                      store_stocks=getattr(self, "_store_stocks", {}).get((str(item.get("product_id") or item.get("id")), str(item["id"]) if item.get("product_id") else None), []))
        return result

    def list_products(self, product_ids: list[str] | None = None) -> dict:
        products, variants, offers, stocks = self._data(product_ids)
        offer_map = defaultdict(list)
        for offer in offers:
            offer_map[(str(offer["product_id"]), str(offer["variant_id"]) if offer["variant_id"] else None)].append(offer)
        variant_map = defaultdict(list)
        for variant in variants:
            variant_map[str(variant["product_id"])].append(variant)
        totals = defaultdict(Decimal)
        for (product_id, _), quantity in stocks.items():
            totals[product_id] += quantity
        result = []
        for product in products:
            product_id = str(product["id"])
            item = self._enrich(product, offer_map[(product_id, None)], totals[product_id])
            item["base_stock_qty"] = stocks.get((product_id, None), Decimal("0"))
            item["variants"] = [self._enrich(variant, offer_map[(product_id, str(variant["id"]))], stocks.get((product_id, str(variant["id"]))), product.get("preferred_vendor_id"), product) for variant in variant_map[product_id]]
            result.append(item)
        return {"items": result}

    def product_page(self, page_size: int, cursor: str | None = None, search: str = "",
                     vendor_id: str | None = None, include_inactive: bool = False,
                     ids_only: bool = False) -> dict:
        boundary = decode_cursor(cursor, ("home_order", "name", "id"))
        params = {"company": self.company_id, "vendor": vendor_id, "inactive": include_inactive,
                  "limit": page_size + 1}
        conditions = ["p.company_id=:company", "(:inactive or p.is_active)",
                      """(cast(:vendor as uuid) is null or exists
                      (select 1 from vendor_contributions o where o.product_id=p.id and o.vendor_id=cast(:vendor as uuid)))"""]
        for index, term in enumerate(search.lower().split()):
            params[f"term{index}"] = term
            conditions.append(f"""strpos(lower(concat_ws(' ', p.name, p.item_name, p.sku, p.portal_product_id,
                b.name, c.name, coalesce((select string_agg(concat_ws(' ', v.variant_name,v.sku,v.size,v.colour), ' '
                order by v.created_at,v.id) from product_variants v where v.product_id=p.id), ''))), :term{index}) > 0""")
        if boundary:
            conditions.append("(p.home_order,p.name,p.id) > (cast(:home_order as integer),:name,cast(:id as uuid))")
            params.update(boundary)
        rows = self.db.execute(text(f"""select p.id,p.home_order,p.name from products p
            left join brands b on b.id=p.brand_id left join product_categories c on c.id=p.category_id
            where {' and '.join(conditions)} order by p.home_order,p.name,p.id limit :limit"""), params).mappings().all()
        page = cursor_page(rows, page_size, ("home_order", "name", "id"))
        ids = [str(row["id"]) for row in page["items"]]
        page["items"] = ids if ids_only else self.list_products(ids)["items"]
        return page

    def detail(self, product_id: str) -> dict:
        self._product(product_id)
        return next(item for item in self.list_products([product_id])["items"])

    def _check_price(self, product_id: str, variant_id: str | None = None) -> None:
        product = self.detail(product_id)
        item = next((variant for variant in product["variants"] if str(variant["id"]) == variant_id), None) if variant_id else product
        if item and item["pricing_error"]:
            raise HTTPException(422, item["pricing_error"])
        if not variant_id:
            for variant in product["variants"]:
                if variant["is_active"] and variant["pricing_error"]:
                    raise HTTPException(422, f"{variant['variant_name']}: {variant['pricing_error']}")

    def preview_product(self, payload: ProductInput, product_id: str | None = None) -> dict:
        current = self.detail(product_id) if product_id else None
        if current and current.get("is_draft") and payload.catalog_visible:
            raise HTTPException(422, "Confirm this draft product before showing it on the storefront")
        values = payload.model_dump()
        if not product_id:
            self._require_product_hsn(values)
        self._validate_item(values, product_id)
        projected = self._enrich({**(current or {}), **values}, current["offers"] if current else [], Decimal("0"))
        if projected["pricing_error"]:
            raise HTTPException(422, projected["pricing_error"])
        for variant in current["variants"] if current else []:
            proposed_variant = self._enrich(variant, variant["offers"], Decimal("0"), values["preferred_vendor_id"], projected)
            if variant["is_active"] and proposed_variant["pricing_error"]:
                raise HTTPException(422, f"{variant['variant_name']}: {proposed_variant['pricing_error']}")
        return {"name": payload.name, "catalog_price": projected["catalog_price"],
                "effective_mrp": projected["effective_mrp"], "effective_discount": projected["effective_discount"],
                "fields": payload.model_dump(mode="json"), "stock_added": "0"}

    def save_product(self, payload: ProductInput, product_id: str | None = None, *, commit: bool = True) -> dict:
        current = self._product(product_id, lock=True) if product_id else None
        if current and current.get("is_draft") and payload.catalog_visible:
            raise HTTPException(422, "Confirm this draft product before showing it on the storefront")
        values = payload.model_dump()
        if not product_id:
            self._require_product_hsn(values)
        tag_names = values.pop("tags", None)
        self._validate_item(values, product_id)
        category_ids = values.pop("category_ids", None)
        if category_ids is None and (not current or str(current.get("category_id") or "") != str(values.get("category_id") or "")):
            category_ids = [values["category_id"]] if values.get("category_id") else []
        background = (values["image_background"] or (current or {}).get("image_background") or "#ffffff").lower()
        background_changed = bool(current and background != ((current.get("image_background") or "#ffffff").lower()))
        values["image_background"] = background
        files = FileStore(self.db)
        images, originals = {}, {}
        current_images = {current.get("image_url"), *((current.get("image_urls") or "").split("|"))} if current else set()
        for source in dict.fromkeys([values["image_url"], *values["image_urls"]]):
            if source and background_changed and source in current_images:
                from app.services.product_images import display_image
                original = (current.get("image_originals") or {}).get(source) or source
                content = files.stored_product_image(self.company_id, original)
                display = display_image(content, background=background)
                images[source] = portable_image_url(files.save(self.company_id, display, "image/webp", public=True, kind="image", portable=True))
            elif source and not background_changed and source in current_images:
                images[source], original = source, None
            else:
                images[source], original = files.product_image(self.company_id, source, background=background)
            if original:
                originals[images[source]] = original
        values["image_url"] = images[values["image_url"]]
        values["image_urls"] = "|".join(images[image] for image in values["image_urls"])
        in_use = {values["image_url"], *values["image_urls"].split("|")} - {None, ""}
        # Keep the uploaded original beside each website display image that is still on the product.
        values["image_originals"] = {display: original for display, original in
                                     {**((current or {}).get("image_originals") or {}), **originals}.items() if display in in_use}
        if not product_id:
            values.update(company_id=self.company_id, portal_product_id=f"PRD-{uuid4().hex[:12].upper()}")
        product_id = self._write("products", values, product_id)
        if category_ids is not None:
            self.db.execute(text("delete from product_category_products where company_id=:company and product_id=:product"),
                            {"company": self.company_id, "product": product_id})
            for category_id in category_ids:
                self.db.execute(text("""insert into product_category_products(company_id, product_id, category_id)
                    values(:company, :product, :category)"""),
                    {"company": self.company_id, "product": product_id, "category": str(category_id)})
        if tag_names is not None:
            self._save_product_tags(product_id, tag_names)
        self._check_price(product_id)
        if commit:
            self.db.commit()
        return self.detail(product_id)

    def _save_product_tags(self, product_id: str, tag_names: list[str]) -> None:
        names = list(dict.fromkeys(name.strip() for name in tag_names if name.strip()))
        self.db.execute(text("delete from product_tag_products where company_id=:company and product_id=:product"),
                        {"company": self.company_id, "product": product_id})
        for name in names:
            normalized = name.casefold()
            slug = re.sub(r"[^a-z0-9]+", "-", normalized).strip("-")[:60].strip("-")
            code = f"{slug or 'tag'}-{hashlib.sha256(normalized.encode('utf-8')).hexdigest()[:12]}"
            tag_id = self.db.execute(text("""
                insert into product_tags(company_id, code, name) values (:company, :code, :name)
                on conflict(company_id, code) do update set name=product_tags.name
                returning id
            """), {"company": self.company_id, "code": code, "name": name}).scalar_one()
            self.db.execute(text("""
                insert into product_tag_products(company_id, tag_id, product_id)
                values (:company, :tag, :product) on conflict do nothing
            """), {"company": self.company_id, "tag": tag_id, "product": product_id})
        self.db.execute(text("""
            delete from product_tags tag where tag.company_id=:company and not exists (
                select 1 from product_tag_products assignment where assignment.company_id=tag.company_id and assignment.tag_id=tag.id
            )
        """), {"company": self.company_id})

    def enhance_product_image(self, product_id: str, image_url: str) -> dict:
        """Re-render one published product image with the product-photo pipeline (AI background removal and
        super-resolution when TENALI_IMAGE_AI is on), starting from the kept original upload when there is one,
        and swap it in wherever the product uses that image."""
        from app.services import vision_models
        from app.services.product_images import display_image

        def images_of(product: dict) -> list[str]:
            return [image for image in [product.get("image_url"), *(product.get("image_urls") or "").split("|")] if image]

        product = self._product(product_id)
        if image_url not in images_of(product):
            raise HTTPException(422, "This image is not on the product. Save the product first, then fix its image.")
        files = FileStore(self.db)
        original = (product.get("image_originals") or {}).get(image_url)
        content = files.stored_product_image(self.company_id, original or image_url)
        self.db.commit()  # Nothing is written yet; do not hold a transaction open while the models run.
        background = product.get("image_background") or "#ffffff"
        display = display_image(content, background=background)
        product = self._product(product_id, lock=True)
        if image_url not in images_of(product) or (product.get("image_background") or "#ffffff") != background:
            raise HTTPException(409, "The product images changed while the photo was being fixed. Reload and try again.")
        enhanced = portable_image_url(files.save(self.company_id, display, "image/webp", public=True, kind="image", portable=True))
        swap = lambda image: enhanced if image == image_url else image
        gallery = list(dict.fromkeys(swap(image) for image in (product.get("image_urls") or "").split("|") if image))
        originals = {display_url: kept for display_url, kept in (product.get("image_originals") or {}).items() if display_url != image_url}
        if enhanced != (original or image_url):
            # Keep the source beside the new display image so it can be re-rendered again later.
            originals[enhanced] = original or image_url
        self._write("products", {"image_url": swap(product.get("image_url")), "image_urls": "|".join(gallery),
                                 "image_originals": originals}, product_id)
        self.db.commit()
        return {"product": self.detail(product_id), "image_url": enhanced, "ai_models": vision_models.enabled()}

    def confirm_draft(self, product_id: str, *, commit: bool = True) -> dict:
        product = self._product(product_id, lock=True)
        self._require_product_hsn(product)
        self.db.execute(text("update products set is_draft=false, updated_at=now() where id=:id and company_id=:company"),
                        {"id": product_id, "company": self.company_id})
        if commit:
            self.db.commit()
        return self.detail(product_id)

    def merge_draft(self, draft_id: str, payload: ProductMerge, *, commit: bool = True) -> dict:
        """Fold a draft from a purchase bill into an existing product: stock history, store balances,
        bill/transfer lines and vendor offers move to the target, then the draft is removed."""
        identity = self.db.info.get("tenant_context", {})
        if identity.get("role") not in {"owner", "admin"}:
            raise HTTPException(403, "Only owners and administrators can merge products")
        target_id = str(payload.target_product_id)
        if target_id == draft_id:
            raise HTTPException(422, "Choose a different product to merge into")
        lock_period_for_write(self.db, self.company_id, "Product merge")
        draft = self._product(draft_id, lock=True)
        if not draft.get("is_draft"):
            raise HTTPException(422, "Only draft products can be merged into another product")
        target = self._product(target_id, lock=True)
        if not target["is_active"]:
            raise HTTPException(422, "Merge into an active product")
        variant_id = str(payload.target_variant_id) if payload.target_variant_id else None
        if variant_id:
            if not self._variant(target_id, variant_id)["is_active"]:
                raise HTTPException(422, "Merge into an active variant")
        elif self.db.execute(text("select 1 from product_variants where product_id=:product and is_active=true limit 1"),
                             {"product": target_id}).scalar_one_or_none():
            raise HTTPException(422, f"Choose which variant of {target['name']} receives the stock")
        if self.db.execute(text("select 1 from product_variants where product_id=:product limit 1"), {"product": draft_id}).scalar_one_or_none():
            raise HTTPException(422, "A draft with variants cannot be merged")
        params = {"draft": draft_id, "target": target_id, "variant": variant_id, "company": self.company_id}
        if draft_has_books_stock(self.db, self.company_id, draft_id):
            # Posted bills, sales and stock history stay on the draft; its valued stock moves to the target pool.
            self.db.execute(text("select * from public.merge_draft_product_stock(:company,:draft,:target,cast(:variant as uuid))"),
                            params)
            self.db.execute(text("update enquiries set product_id=:target, variant_id=cast(:variant as uuid) where product_id=:draft"),
                            params)
            self._merge_vendor_details(draft, params)
            self.db.execute(text("""update products set is_draft=false, is_active=false, updated_at=now()
                where id=:draft and company_id=:company"""), params)
            if commit:
                self.db.commit()
            return self.detail(target_id)

        for balance in self.db.execute(text("""select id,store_id,quantity from stock_balances
            where company_id=:company and product_id=:draft for update"""), params).mappings().all():
            existing = self.db.execute(text("""select id from stock_balances where company_id=:company and store_id=:store
                and product_id=:target and variant_id is not distinct from cast(:variant as uuid) for update"""),
                {**params, "store": balance["store_id"]}).scalar_one_or_none()
            if existing:
                self.db.execute(text("update stock_balances set quantity=quantity+:quantity where id=:id"), {"id": existing, "quantity": balance["quantity"]})
                self.db.execute(text("delete from stock_balances where id=:id"), {"id": balance["id"]})
            else:
                self.db.execute(text("update stock_balances set product_id=:target, variant_id=cast(:variant as uuid) where id=:id"), {**params, "id": balance["id"]})
        for table in ("stock_movements", "purchase_items", "invoice_items", "enquiries"):
            self.db.execute(text(f"update {table} set product_id=:target, variant_id=cast(:variant as uuid) where product_id=:draft"), params)

        def repoint(lines):
            changed = False
            for line in lines or []:
                if isinstance(line, dict) and str(line.get("product_id")) == draft_id:
                    line.update(product_id=target_id, variant_id=variant_id)
                    changed = True
            return changed
        reference = f"%{draft_id}%"
        for table, column in (("purchases", "line_items"), ("stock_transfers", "lines")):
            for row in self.db.execute(text(f"select id,{column} as lines from {table} where company_id=:company and {column}::text like :reference"),
                                       {"company": self.company_id, "reference": reference}).mappings().all():
                lines = row["lines"]
                if repoint(lines):
                    self.db.execute(text(f"update {table} set {column}=cast(:lines as jsonb) where id=:id"), {"id": row["id"], "lines": json.dumps(lines)})

        self._merge_vendor_details(draft, params)
        self.db.execute(text("delete from products where id=:draft and company_id=:company"), params)
        if commit:
            self.db.commit()
        return self.detail(target_id)

    def _merge_vendor_details(self, draft: dict, params: dict) -> None:
        target_id, variant_id = params["target"], params["variant"]
        for offer in self.db.execute(text("select id,vendor_id from vendor_contributions where product_id=:draft"), params).mappings().all():
            taken = self.db.execute(text("""select 1 from vendor_contributions where product_id=:target
                and variant_id is not distinct from cast(:variant as uuid) and vendor_id=:vendor limit 1"""),
                {**params, "vendor": offer["vendor_id"]}).scalar_one_or_none()
            if taken:
                self.db.execute(text("delete from vendor_contributions where id=:id"), {"id": offer["id"]})
            else:
                self.db.execute(text("update vendor_contributions set product_id=:target, variant_id=cast(:variant as uuid), updated_at=now() where id=:id"),
                                {**params, "id": offer["id"]})
        preferred_table = "product_variants" if variant_id else "products"
        self.db.execute(text(f"""update {preferred_table} set preferred_vendor_id=:vendor where id=:id and preferred_vendor_id is null
            and exists(select 1 from vendor_contributions where vendor_id=:vendor and product_id=:target
                       and variant_id is not distinct from cast(:variant as uuid) and is_active=true)"""),
            {**params, "id": variant_id or target_id, "vendor": draft.get("preferred_vendor_id")})
        if draft.get("hsn_code"):
            self.db.execute(text("update products set hsn_code=:hsn, updated_at=now() where id=:target and coalesce(hsn_code,'')=''"),
                            {**params, "hsn": draft["hsn_code"]})

    def preview_product_deletion(self, product_id: str) -> dict:
        identity = self.db.info.get("tenant_context", {})
        if identity.get("role") not in {"owner", "admin"}:
            raise HTTPException(403, "Only owners and administrators can delete products")
        self._product(product_id, lock=True)
        params = {"product": product_id, "company": self.company_id, "reference": f"%{product_id}%"}
        used = self.db.execute(text("""
            select exists(select 1 from stock_balances where product_id=:product and quantity<>0)
                or exists(select 1 from stock_movements where product_id=:product)
                or exists(select 1 from invoice_items where product_id=:product)
                or exists(select 1 from purchase_items where product_id=:product)
                or exists(select 1 from enquiries where product_id=:product)
                or exists(select 1 from invoices where company_id=:company and document_data::text ilike :reference)
                or exists(select 1 from purchases where company_id=:company and line_items::text ilike :reference)
                or exists(select 1 from shop_orders where company_id=:company and items::text ilike :reference)
                or exists(select 1 from stock_transfers where company_id=:company and lines::text ilike :reference)
        """), params).scalar_one()
        if used:
            raise HTTPException(409, "This product has stock or business history. Make it inactive instead to preserve records.")
        return {"id": product_id, "can_delete": True, "confirm_text": self._product(product_id)["name"]}

    def delete_product(self, product_id: str, *, commit: bool = True) -> dict:
        lock_period_for_write(self.db, self.company_id, "Product deletion")
        self.preview_product_deletion(product_id)
        params = {"product": product_id, "company": self.company_id}
        try:
            # Statement triggers fence inventory tables once the books are on, so skip the no-op delete.
            if self.db.execute(text("select 1 from stock_balances where product_id=:product and company_id=:company limit 1"), params).first():
                self.db.execute(text("delete from stock_balances where product_id=:product and company_id=:company"), params)
            self.db.execute(text("delete from vendor_contributions where product_id=:product"), params)
            self.db.execute(text("delete from products where id=:product and company_id=:company"), params)
            if commit:
                self.db.commit()
        except IntegrityError as error:
            if commit:
                self.db.rollback()
            raise HTTPException(409, "This product is linked to other records. Make it inactive instead.") from error
        return {"deleted": True, "id": product_id}

    def save_variant(self, product_id: str, payload: VariantInput, variant_id: str | None = None, *, commit: bool = True) -> dict:
        self._product(product_id, lock=True)
        current = self._variant(product_id, variant_id) if variant_id else None
        values = payload.model_dump()
        self._validate_item(values, product_id, variant_id)
        duplicate = self.db.execute(text("""select id from product_variants where product_id=:product and is_active=true
            and id is distinct from cast(:id as uuid) and lower(coalesce(size,''))=lower(:size)
            and lower(coalesce(colour,''))=lower(:colour) and (coalesce(:size,'')<>'' or coalesce(:colour,'')<>'') limit 1"""),
            {"product": product_id, "id": variant_id, "size": values.get("size") or "", "colour": values.get("colour") or ""}).scalar_one_or_none()
        if duplicate:
            raise HTTPException(409, "An active variant with this size and colour already exists")
        if "image_url" not in payload.model_fields_set:
            values.pop("image_url", None)
        else:
            source = values["image_url"]
            if current and source == current.get("image_url"):
                values["image_original_url"] = current.get("image_original_url")
            else:
                values["image_url"], values["image_original_url"] = FileStore(self.db).product_image(self.company_id, source)
        if not variant_id:
            values["product_id"] = product_id
        variant_id = self._write("product_variants", values, variant_id)
        self._check_price(product_id, variant_id)
        if commit:
            self.db.commit()
        return {**self.detail(product_id), "saved_variant_id": variant_id}

    def save_offer(self, product_id: str, payload: VendorOfferInput, offer_id: str | None = None, commit: bool = True) -> dict:
        product = self._product(product_id, lock=True)
        self._vendor(str(payload.vendor_id))
        variant_id = str(payload.variant_id) if payload.variant_id else None
        variant = self._variant(product_id, variant_id) if variant_id else None
        if offer_id and not self.db.execute(text("select id from vendor_contributions where id=:id and product_id=:product"), {"id": offer_id, "product": product_id}).scalar_one_or_none():
            raise HTTPException(404, "Vendor offer not found")
        duplicate = self.db.execute(text("""select id from vendor_contributions where product_id=:product and vendor_id=:vendor
            and variant_id is not distinct from cast(:variant as uuid) and id is distinct from cast(:id as uuid) limit 1"""),
            {"product": product_id, "vendor": str(payload.vendor_id), "variant": variant_id, "id": offer_id}).scalar_one_or_none()
        if duplicate:
            raise HTTPException(409, "This vendor is already mapped to the selected product/variant; edit its offer")
        if offer_id:
            old = self.db.execute(text("select vendor_id,variant_id from vendor_contributions where id=:id"), {"id": offer_id}).mappings().one()
            if str(old["vendor_id"]) != str(payload.vendor_id) or old["variant_id"] != payload.variant_id:
                raise HTTPException(422, "An offer's product, variant and vendor cannot be changed; deactivate it and add a new mapping")
        values = payload.model_dump()
        if not offer_id:
            values["product_id"] = product_id
        offer_id = self._write("vendor_contributions", values, offer_id)
        target = variant or product
        if not target.get("preferred_vendor_id") and payload.is_active and not (variant and product.get("preferred_vendor_id")):
            self._write("product_variants" if variant else "products", {"preferred_vendor_id": payload.vendor_id}, variant_id or product_id)
        self._check_price(product_id, variant_id)
        if commit:
            self.db.commit()
        return {**self.detail(product_id), "saved_offer_id": offer_id}

    def bulk_map(self, payload: BulkVendorMapping, *, commit: bool = True) -> dict:
        self._vendor(str(payload.vendor_id))
        product_ids = sorted({str(product_id) for product_id in payload.product_ids})
        for product_id in product_ids:
            self._product(product_id, lock=True)
        for product_id in product_ids:
            exists = self.db.execute(text("select id from vendor_contributions where product_id=:product and vendor_id=:vendor and variant_id is null limit 1"), {"product": product_id, "vendor": str(payload.vendor_id)}).scalar_one_or_none()
            if not exists:
                self.save_offer(product_id, VendorOfferInput(vendor_id=payload.vendor_id), commit=False)
        if commit:
            self.db.commit()
        return {"mapped_count": len(product_ids)}

    def adjust_stock(self, product_id: str, payload: StockAdjustment, commit: bool = True, reference_type: str = "manual_inventory",
                     reference_id: str | None = None, store_id: str | None = None, movement_type: str | None = None) -> dict:
        from app.services.stores_service import stock_store
        if reference_type == "manual_inventory":
            lock_period_for_write(self.db, self.company_id, "Manual inventory adjustment")
            from app.services.inventory_valuation_transfer import is_test_inventory_fenced
            if is_test_inventory_fenced(self.db, self.company_id):
                raise HTTPException(422, "Your books are on, so stock can't be added or removed by hand. "
                                         "Add stock with a purchase bill and move it between stores with a stock transfer.")
        self._product(product_id, lock=True)
        store = stock_store(self.db, self.company_id, store_id or (str(payload.store_id) if payload.store_id else None))
        store_id = str(store["id"])
        cached = replay_posting(self.db, self.company_id, f"stock:{product_id}", payload) if commit else None
        if cached is not None:
            return cached
        if reference_type == "manual_inventory":
            assert_period_open(self.db, self.company_id, date.today(), "Adjusting inventory")
        variant_id = str(payload.variant_id) if payload.variant_id else None
        if variant_id:
            self._variant(product_id, variant_id)
        row = self.db.execute(text("""select id,quantity from stock_balances where company_id=:company and store_id=:store
            and product_id=:product and variant_id is not distinct from cast(:variant as uuid) for update"""),
            {"company": self.company_id, "store": store_id, "product": product_id, "variant": variant_id}).mappings().first()
        total = row["quantity"] if row else Decimal("0")
        new_total = total + (payload.quantity if payload.direction == "IN" else -payload.quantity)
        if new_total < 0:
            raise HTTPException(422, f"Stock at {store['code']} cannot become negative (available {total})")
        if payload.direction == "OUT":
            from app.services.shop_stock import reserved_stock
            reserved = reserved_stock(self.db, self.company_id, product_id, variant_id, store_id,
                                      reference_id if reference_type == "shop_order" else None)
            if new_total < reserved:
                raise HTTPException(422, f"Stock at {store['code']} is reserved by online orders ({reserved} reserved)")
        if row:
            self.db.execute(text("update stock_balances set quantity=:quantity where id=:id"), {"id": row["id"], "quantity": new_total})
        else:
            self.db.execute(text("insert into stock_balances(company_id,store_id,product_id,variant_id,quantity) values(:company,:store,:product,:variant,:quantity)"),
                            {"company": self.company_id, "store": store_id, "product": product_id, "variant": variant_id, "quantity": new_total})
        movement = movement_type or ("SALE" if reference_type in {"invoice", "shop_order"} else "PURCHASE" if reference_type == "purchase_receipt"
                                     else f"ADJUSTMENT_{payload.direction}")
        unit_value = payload.unit_cost if payload.direction == "IN" and reference_type == "manual_inventory" else None
        self.db.execute(text("""insert into stock_movements(company_id,store_id,product_id,variant_id,movement_type,quantity,notes,reference_type,reference_id,unit_value)
            values(:company,:store,:product,:variant,:movement,:quantity,:notes,:reference_type,:reference_id,:unit_value)"""),
            {"company": self.company_id, "store": store_id, "product": product_id, "variant": variant_id, "movement": movement, "quantity": payload.quantity,
             "notes": payload.notes, "reference_type": reference_type, "reference_id": reference_id, "unit_value": unit_value})
        result = self.detail(product_id)
        if commit:
            finish_posting(self.db, self.company_id, f"stock:{product_id}", payload, result)
            self.db.commit()
        return result

    def available_stock(self, store_id: str, product_id: str, variant_id: str | None, exclude_order: str | None = None) -> Decimal:
        from app.services.shop_stock import reserved_stock
        balance = self.db.execute(text("""select coalesce(sum(quantity),0) from stock_balances where company_id=:company
            and store_id=:store and product_id=:product and variant_id is not distinct from cast(:variant as uuid)"""),
            {"company": self.company_id, "store": store_id, "product": product_id, "variant": variant_id}).scalar_one()
        return Decimal(str(balance)) - reserved_stock(self.db, self.company_id, product_id, variant_id, store_id, exclude_order)

    def transfer_stock(
        self,
        payload: StockTransferCreate,
        *,
        commit: bool = True,
        reversal_of_transfer_id: str | None = None,
        write_authorizer=None,
    ) -> dict:
        from app.services.stores_service import stock_store
        lock_period_for_write(self.db, self.company_id, "Stock transfer")
        cached = replay_posting(self.db, self.company_id, "stock_transfer", payload)
        if cached is not None:
            return cached
        source = stock_store(self.db, self.company_id, str(payload.from_store_id))
        target = stock_store(self.db, self.company_id, str(payload.to_store_id))
        if source["id"] == target["id"]:
            raise HTTPException(422, "Choose two different stores")
        transfer_date = payload.transfer_date or date.today()
        assert_period_open(self.db, self.company_id, transfer_date, "Transferring stock")
        row = self.db.execute(text("""insert into stock_transfers(company_id,from_store_id,to_store_id,transfer_date,reference,notes,lines,created_by_user_id,reversal_of_transfer_id)
            values(:company,:from_store,:to_store,:date,:reference,:notes,cast(:lines as jsonb),cast(:actor as uuid),cast(:reversal as uuid)) returning id"""),
            {"company": self.company_id, "from_store": str(source["id"]), "to_store": str(target["id"]), "date": transfer_date,
             "reference": payload.reference, "notes": payload.notes,
             "lines": json.dumps([line.model_dump(mode="json") for line in payload.lines]),
             "actor": (self.db.info.get("tenant_context") or {}).get("user_id"), "reversal": reversal_of_transfer_id}).mappings().one()
        transfer_id = str(row["id"])
        if write_authorizer is not None:
            write_authorizer(transfer_id)
        for line in sorted(payload.lines, key=lambda item: (str(item.product_id), str(item.variant_id or ""))):
            note = f"Transfer {source['code']} -> {target['code']}: {payload.notes}"
            movement_out = StockAdjustment(variant_id=line.variant_id, direction="OUT", quantity=line.quantity, notes=note)
            movement_in = StockAdjustment(variant_id=line.variant_id, direction="IN", quantity=line.quantity, notes=note)
            self.adjust_stock(str(line.product_id), movement_out, commit=False, reference_type="stock_transfer",
                              reference_id=transfer_id, store_id=str(source["id"]), movement_type="TRANSFER_OUT")
            self.adjust_stock(str(line.product_id), movement_in, commit=False, reference_type="stock_transfer",
                              reference_id=transfer_id, store_id=str(target["id"]), movement_type="TRANSFER_IN")
        result = self.transfer_detail(transfer_id)
        finish_posting(self.db, self.company_id, "stock_transfer", payload, result)
        if commit:
            self.db.commit()
        return result

    def reverse_transfer(self, transfer_id: str, notes: str, *, commit: bool = True, write_authorizer=None) -> dict:
        from app.schemas.inventory import StockTransferCreate, StockTransferLine
        original = self.transfer_detail(transfer_id)
        if original["reversal_of_transfer_id"]:
            raise HTTPException(422, "A reversal transfer cannot be reversed again")
        if original["reversed_by_transfer_id"]:
            raise HTTPException(422, "This transfer has already been reversed")
        payload = StockTransferCreate(
            from_store_id=original["to_store_id"], to_store_id=original["from_store_id"],
            notes=notes, reference=original["reference"], idempotency_key=f"reverse:{transfer_id}",
            lines=[StockTransferLine(**line) for line in original["lines"]],
        )
        result = self.transfer_stock(payload, commit=False, reversal_of_transfer_id=transfer_id,
                                     write_authorizer=write_authorizer)
        if commit:
            self.db.commit()
        return self.transfer_detail(str(result["id"]))

    def transfer_detail(self, transfer_id: str) -> dict:
        row = self.db.execute(text("""select t.*, src.code as from_store_code, dst.code as to_store_code,
                (select r.id from stock_transfers r where r.company_id=t.company_id and r.reversal_of_transfer_id=t.id) as reversed_by_transfer_id
            from stock_transfers t join stores src on src.id=t.from_store_id join stores dst on dst.id=t.to_store_id
            where t.id=:id and t.company_id=:company"""), {"id": transfer_id, "company": self.company_id}).mappings().first()
        if not row:
            raise HTTPException(404, "Transfer not found")
        return dict(row)

    def list_transfers(self, limit: int = 100) -> dict:
        rows = self.db.execute(text("""select t.*, src.code as from_store_code, dst.code as to_store_code,
                (select r.id from stock_transfers r where r.company_id=t.company_id and r.reversal_of_transfer_id=t.id) as reversed_by_transfer_id
            from stock_transfers t join stores src on src.id=t.from_store_id join stores dst on dst.id=t.to_store_id
            where t.company_id=:company order by t.transfer_date desc, t.created_at desc limit :limit"""),
            {"company": self.company_id, "limit": max(1, min(limit, 500))}).mappings().all()
        return {"items": [dict(row) for row in rows]}

    def movements(self, product_id: str, page_size: int | None = None, cursor: str | None = None) -> dict:
        self._product(product_id)
        from app.services.pagination import cursor_page, decode_cursor
        fields = ("created_at", "id")
        boundary = decode_cursor(cursor, fields)
        size = page_size if page_size is not None else 50
        query = """select * from stock_movements where company_id=:company and product_id=:product
            and (cast(:permitted as uuid[]) is null or store_id=any(cast(:permitted as uuid[])))"""
        params = {"company": self.company_id, "product": product_id,
                  "permitted": allowed_stores(self.db.info.get("tenant_context")), "limit": size + (1 if page_size is not None else 0)}
        if boundary:
            query += " and (created_at,id) < (cast(:created_at as timestamptz),cast(:id as uuid))"
            params.update(boundary)
        rows = self.db.execute(text(query + " order by created_at desc,id desc limit :limit"), params).mappings().all()
        if page_size is None:
            return {"items": [dict(row) for row in rows]}
        return cursor_page(rows, size, fields)

    def stock_reconciliation(self, *, search: str = "", limit: int | None = None, store_id: str | None = None) -> dict:
        rows = self.db.execute(
            text(
                """
                with balances as (
                    select store_id, product_id, variant_id, sum(quantity) as quantity
                    from stock_balances where company_id = :company
                    group by store_id, product_id, variant_id
                ),
                movements as (
                    select m.store_id, m.product_id, m.variant_id, count(*) as movement_count,
                           sum(case when m.movement_type in ('PURCHASE','GIFT_IN','ADJUSTMENT_IN','TRANSFER_IN')
                                    then m.quantity else -m.quantity end) as quantity,
                           count(*) filter (where
                               (m.reference_type in ('invoice', 'invoice_cancellation')
                                and not exists (select 1 from invoices i
                                    where i.company_id = m.company_id and i.id = m.reference_id))
                               or
                               (m.reference_type in ('purchase_receipt', 'purchase_cancellation')
                                and not exists (select 1 from purchases p
                                    where p.company_id = m.company_id and p.id = m.reference_id))
                               or
                               (m.reference_type = 'shop_order'
                                and not exists (select 1 from shop_orders o
                                    where o.company_id = m.company_id and o.id = m.reference_id))
                               or
                               (m.reference_type = 'stock_transfer'
                                and not exists (select 1 from stock_transfers t
                                    where t.company_id = m.company_id and t.id = m.reference_id))
                           ) as missing_document_references
                    from stock_movements m where m.company_id = :company
                    group by m.store_id, m.product_id, m.variant_id
                )
                select s.id as store_id, s.code as store_code, p.id as product_id, p.name as product_name,
                       coalesce(b.variant_id, m.variant_id) as variant_id, v.variant_name,
                       coalesce(b.quantity, 0) as balance_quantity,
                       coalesce(m.quantity, 0) as movement_quantity,
                       coalesce(b.quantity, 0) - coalesce(m.quantity, 0) as difference,
                       coalesce(m.movement_count, 0) as movement_count,
                       coalesce(m.missing_document_references, 0) as missing_document_references
                from balances b full outer join movements m
                  on m.store_id = b.store_id and m.product_id = b.product_id and m.variant_id is not distinct from b.variant_id
                join stores s on s.id = coalesce(b.store_id, m.store_id)
                  and (cast(:permitted as uuid[]) is null or s.id = any(cast(:permitted as uuid[])))
                join products p on p.id = coalesce(b.product_id, m.product_id) and p.company_id = :company
                left join product_variants v on v.id = coalesce(b.variant_id, m.variant_id)
                where (:search='' or strpos(lower(p.name),lower(:search))>0
                    or strpos(lower(coalesce(p.sku,'')),lower(:search))>0)
                    and (cast(:store as uuid) is null or s.id=cast(:store as uuid))
                order by s.is_default desc, s.code, p.name, v.variant_name nulls first, p.id
                limit :limit
                """
            ),
            {"company": self.company_id, "permitted": allowed_stores(self.db.info.get("tenant_context")),
             "search": search, "limit": limit, "store": store_id},
        ).mappings().all()
        return {"items": [dict(row) for row in rows]}

    def search_reorder_alerts(self, search: str, limit: int, store_id: str | None = None) -> dict:
        rows = self.db.execute(text("""
            with items as (
                select p.id as product_id,null::uuid as variant_id,p.name as product_name,null::text as variant_name,
                    p.sku,p.reorder_enabled,p.reorder_level,p.reorder_target,p.reorder_reminder_date
                from products p where p.company_id=:company and p.is_active
                union all
                select p.id,v.id,p.name,v.variant_name,coalesce(v.sku,p.sku),v.reorder_enabled,
                    v.reorder_level,v.reorder_target,v.reorder_reminder_date
                from product_variants v join products p on p.id=v.product_id
                where p.company_id=:company and p.is_active and v.is_active
            ), quantities as (
                select item.*,coalesce((select sum(b.quantity) from stock_balances b
                    where b.company_id=:company and b.product_id=item.product_id
                    and (item.variant_id is null or b.variant_id=item.variant_id)
                    and (cast(:permitted as uuid[]) is null or b.store_id=any(cast(:permitted as uuid[])))
                    and (cast(:store as uuid) is null or b.store_id=cast(:store as uuid))),0) as stock_qty
                from items item where item.reorder_enabled
                    and (:search='' or strpos(lower(item.product_name),lower(:search))>0
                        or strpos(lower(coalesce(item.sku,'')),lower(:search))>0)
            )
            select product_id,variant_id,product_name,variant_name,stock_qty,reorder_level,
                greatest(0,reorder_target-stock_qty) as reorder_quantity,
                reorder_reminder_date as reminder_date,
                coalesce(reorder_reminder_date<=current_date,false) as reminder_due,
                stock_qty<=reorder_level as low_stock from quantities
            where stock_qty<=reorder_level or reorder_reminder_date<=current_date
            order by product_name,product_id,variant_id nulls first limit :limit
        """), {"company": self.company_id, "search": search, "limit": limit, "store": store_id,
               "permitted": allowed_stores(self.db.info.get("tenant_context"))}).mappings()
        return {"items": [dict(row) for row in rows]}

    def missing_movement_sources(self, *, movement_id: str | None = None) -> dict:
        rows = self.db.execute(
            text(
                """
                select m.id, m.store_id, s.code as store_code, m.product_id, p.name as product_name, m.variant_id, v.variant_name,
                       m.movement_type, m.quantity, m.reference_type, m.reference_id, m.notes, m.created_at
                from stock_movements m
                join products p on p.id = m.product_id and p.company_id = m.company_id
                join stores s on s.id = m.store_id and s.company_id = m.company_id
                left join product_variants v on v.id = m.variant_id
                where m.company_id = :company
                  and (cast(:movement as uuid) is null or m.id=cast(:movement as uuid))
                  and (cast(:permitted as uuid[]) is null or m.store_id = any(cast(:permitted as uuid[])))
                  and ((m.reference_type in ('invoice', 'invoice_cancellation')
                        and not exists (select 1 from invoices i
                            where i.company_id = m.company_id and i.id = m.reference_id))
                       or (m.reference_type in ('purchase_receipt', 'purchase_cancellation')
                        and not exists (select 1 from purchases pu
                            where pu.company_id = m.company_id and pu.id = m.reference_id)))
                order by m.created_at, m.id
                """
            ),
            {"company": self.company_id, "movement": movement_id, "permitted": allowed_stores(self.db.info.get("tenant_context"))},
        ).mappings().all()
        return {"items": [dict(row) for row in rows]}

    def attribute_external_source(self, movement_id: str, payload: ExternalMovementSource, *, commit: bool = True) -> dict:
        """Re-attribute a movement whose in-system source document no longer exists to an external document.

        Quantities and balances are never changed; only the source attribution and notes are updated,
        and only when the referenced invoice/purchase is actually missing.
        """
        lock_period_for_write(self.db, self.company_id, "Movement attribution")
        missing = {str(row["id"]) for row in self.missing_movement_sources(movement_id=movement_id)["items"]}
        if movement_id not in missing:
            raise HTTPException(422, "Only movements whose source document is missing can be re-attributed")
        row = self.db.execute(
            text(
                """
                update stock_movements
                set reference_type = 'external_document', reference_id = null,
                    notes = :notes
                where id = :id and company_id = :company
                returning id, product_id, variant_id, movement_type, quantity, reference_type, reference_id, notes
                """
            ),
            {
                "id": movement_id, "company": self.company_id,
                "notes": f"External document {payload.external_reference}: {payload.notes}",
            },
        ).mappings().one()
        if commit:
            self.db.commit()
        return dict(row)

    def alerts(self) -> dict:
        result = []
        for product in self.list_products()["items"]:
            if not product["is_active"]:
                continue
            for item in [product, *product["variants"]]:
                if not item["is_active"] or not item["reorder_enabled"]:
                    continue
                low = item["stock_qty"] <= item["reorder_level"]
                due = bool(item["reorder_reminder_date"] and item["reorder_reminder_date"] <= date.today())
                if low or due:
                    result.append({"product_id": product["id"], "variant_id": item["id"] if item is not product else None,
                                   "product_name": product["name"], "variant_name": item.get("variant_name"),
                                   "stock_qty": item["stock_qty"], "reorder_level": item["reorder_level"],
                                   "reorder_quantity": max(Decimal("0"), item["reorder_target"] - item["stock_qty"]),
                                   "reminder_date": item["reorder_reminder_date"], "reminder_due": due, "low_stock": low})
        return {"items": result}

    def remind(self, product_id: str, payload: ReorderReminder, *, commit: bool = True) -> dict:
        self._product(product_id, lock=True)
        variant_id = str(payload.variant_id) if payload.variant_id else None
        if variant_id:
            self._variant(product_id, variant_id)
        self._write("product_variants" if variant_id else "products", {"reorder_reminder_date": payload.reminder_date}, variant_id or product_id)
        if commit:
            self.db.commit()
        return self.alerts()
