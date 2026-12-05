from __future__ import annotations

from collections.abc import Mapping

from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.orm import Session
from app.services.inventory_pricing import resolve_catalog_price


def _to_dict(row: Mapping[str, object] | object) -> dict:
    if isinstance(row, Mapping):
        return dict(row)
    return dict(row._mapping)


def _catalog_base_query() -> str:
    return """
        select
            p.id,
            p.portal_product_id,
            p.name,
            p.minimum_order_quantity,
            p.description,
            p.image_url,
            p.image_urls,
            p.image_background,
            p.mrp_display,
            p.selling_price_display,
            p.best_seller,
            p.sru_special,
            p.home_order,
            p.is_active,
            p.item_name, p.size, p.colour, p.weight, p.height, p.width, p.length, p.attributes,
            coalesce((
                select array_agg(tag.name order by tag.name)
                from product_tag_products assignment
                join product_tags tag on tag.company_id = assignment.company_id and tag.id = assignment.tag_id
                where assignment.company_id = p.company_id and assignment.product_id = p.id
            ), ARRAY[]::text[]) as tags,
            p.selling_price, p.pricing_mode, p.discount_percent, p.preferred_vendor_id,
            case when p.preferred_vendor_id is null then p.mrp else preferred.mrp end as reference_mrp,
            b.code as brand_code,
            b.name as brand_name,
            c.code as category_slug,
            coalesce(c.display_title, c.name) as category_title,
            coalesce(c.description, '') as category_description,
            coalesce(sb.quantity, 0) as stock_qty
        from products p
        left join brands b on b.id = p.brand_id
        left join product_categories c on c.id = p.category_id
        left join lateral (
            select offer.mrp from vendor_contributions offer
            join parties vendor on vendor.id=offer.vendor_id and vendor.company_id=p.company_id and vendor.is_active=true
            where offer.product_id=p.id and offer.variant_id is null and offer.vendor_id=p.preferred_vendor_id and offer.is_active=true
            order by offer.created_at,offer.id limit 1
        ) preferred on true
        left join lateral (
            select sum(balance.quantity) as quantity from stock_balances balance
            where balance.product_id=p.id and balance.company_id=p.company_id
            and (balance.variant_id is null or exists(select 1 from product_variants variant where variant.id=balance.variant_id and variant.is_active=true))
        ) sb on true
        where p.company_id = :company_id and p.is_active = true and p.catalog_visible = true
    """


def _public_product(row) -> dict:
    product = _to_dict(row)
    try:
        pricing = resolve_catalog_price(product.get("reference_mrp"), product.get("selling_price"), product.get("discount_percent"), product.get("pricing_mode", "price"))
    except HTTPException:
        pricing = {"effective_mrp": product.get("reference_mrp"), "catalog_price": None, "effective_discount": None}
    product["discount_percent"] = pricing["effective_discount"]
    if pricing["effective_mrp"] is not None:
        product["mrp_display"] = str(pricing["effective_mrp"])
    elif product.get("preferred_vendor_id"):
        product["mrp_display"] = ""
    if pricing["catalog_price"] is not None:
        product["selling_price_display"] = str(pricing["catalog_price"])
    elif product.get("pricing_mode") == "discount":
        product["selling_price_display"] = ""
    for key in ["reference_mrp", "selling_price", "pricing_mode", "preferred_vendor_id"]:
        product.pop(key, None)
    return product


def _catalog_categories_query() -> str:
    return """
        select c.id, c.code as category_slug, c.name,
               coalesce(c.display_title, c.name) as category_title,
               coalesce(c.description, '') as category_description,
               coalesce(nullif(c.image_url, ''), (
                   select coalesce(nullif(p.image_url, ''), nullif(split_part(p.image_urls, '|', 1), ''))
                   from products p
                   where p.company_id=c.company_id and p.is_active=true and p.catalog_visible=true
                     and (p.category_id=c.id or exists (
                         select 1 from product_category_products assignment
                         where assignment.company_id=c.company_id and assignment.category_id=c.id
                           and assignment.product_id=p.id))
                     and (nullif(p.image_url, '') is not null or nullif(p.image_urls, '') is not null)
                   order by p.home_order, p.name, p.id limit 1
               )) as image_url, c.home_order
        from product_categories c
        where c.company_id = :company_id and c.is_active = true
        order by c.home_order asc, c.name asc
    """


def _catalog_brands_query() -> str:
    return """
        select b.id, b.code, b.name, coalesce(b.description, '') as description,
               coalesce(nullif(b.image_url, ''), (
                   select coalesce(nullif(p.image_url, ''), nullif(split_part(p.image_urls, '|', 1), ''))
                   from products p
                   where p.company_id=b.company_id and p.brand_id=b.id
                     and p.is_active=true and p.catalog_visible=true
                     and (nullif(p.image_url, '') is not null or nullif(p.image_urls, '') is not null)
                   order by p.home_order, p.name, p.id limit 1
               )) as image_url
        from brands b
        where b.company_id=:company_id and b.is_active=true
        order by b.name, b.id
    """


class CatalogService:
    def __init__(self, db: Session):
        self.db = db

    def _resolve_company_id(self, company_id: str | None) -> str:
        if company_id:
            return company_id

        first_company = self.db.execute(
            text("select id from companies where is_active = true order by created_at asc limit 1")
        ).scalar_one_or_none()
        if not first_company:
            raise HTTPException(status_code=404, detail="No company configured")
        return str(first_company)

    def home(self, company_id: str | None = None) -> dict:
        resolved_company_id = self._resolve_company_id(company_id)

        company_row = self.db.execute(
            text(
                """
                select id, company_name, nickname, logo_url, phone, email, storefront_content, storefront_template
                from companies
                where id = :company_id and is_active = true
                """
            ),
            {"company_id": resolved_company_id},
        ).mappings().first()
        if not company_row:
            raise HTTPException(status_code=404, detail="Company not found")

        categories = self.db.execute(
            text(_catalog_categories_query()),
            {"company_id": resolved_company_id},
        ).mappings().all()

        products = self.db.execute(
            text(_catalog_base_query() + " order by p.home_order asc, p.name asc"),
            {"company_id": resolved_company_id},
        ).mappings().all()

        brands = self.db.execute(
            text(_catalog_brands_query()),
            {"company_id": resolved_company_id},
        ).mappings().all()

        all_products = [_public_product(row) for row in products]
        best_sellers = [row for row in all_products if row.get("best_seller")]
        sru_specials = [row for row in all_products if row.get("sru_special")]
        product_by_id = {str(product["id"]): product for product in all_products}
        category_by_id = {str(category["id"]): _to_dict(category) for category in categories}
        brand_by_id = {str(brand["id"]): _to_dict(brand) for brand in brands}
        sections = []
        section_rows = self.db.execute(text("""
            select id, section_key, section_type, title, eyebrow, description, image_url,
                   sort_order, is_enabled, configuration
            from storefront_sections
            where company_id = :company_id
            order by sort_order, id
        """), {"company_id": resolved_company_id}).mappings().all()
        item_tables = {
            "products": ("storefront_section_products", "product_id", product_by_id, "products"),
            "categories": ("storefront_section_categories", "category_id", category_by_id, "categories"),
            "brands": ("storefront_section_brands", "brand_id", brand_by_id, "brands"),
        }
        for section in section_rows:
            if not section["is_enabled"]:
                continue
            row = _to_dict(section)
            if row["section_type"] == "hero":
                sections.append(row)
                continue
            table, entity_column, items_by_id, response_key = item_tables[row["section_type"]]
            item_ids = self.db.execute(text(f"""
                select {entity_column} from {table}
                where company_id = :company_id and section_id = :section_id
                order by sort_order, {entity_column}
            """), {"company_id": resolved_company_id, "section_id": str(row["id"])}).scalars().all()
            row[response_key] = [items_by_id[str(item_id)] for item_id in item_ids if str(item_id) in items_by_id]
            source_label = row["configuration"].get("source_label") if row["section_type"] == "products" else None
            if source_label:
                label_ids = {str(product_id) for product_id in self.db.execute(text("""
                    select assignment.product_id from product_tag_products assignment
                    join product_tags tag on tag.company_id = assignment.company_id and tag.id = assignment.tag_id
                    where assignment.company_id = :company_id and tag.code = :code
                """), {"company_id": resolved_company_id, "code": source_label}).scalars().all()}
                ordered = [item for item in row[response_key] if str(item["id"]) in label_ids]
                seen = {str(item["id"]) for item in ordered}
                row[response_key] = ordered + [item for key, item in items_by_id.items() if key in label_ids and key not in seen]
            elif not row["configuration"].get("selected_only", False):
                selected = {str(item["id"]) for item in row[response_key]}
                row[response_key].extend(item for key, item in items_by_id.items() if key not in selected)
            sections.append(row)

        return {
            "company": _to_dict(company_row),
            "brands": [_to_dict(row) for row in brands],
            "categories": [_to_dict(row) for row in categories],
            "best_sellers": best_sellers,
            "sru_specials": sru_specials,
            "sections": sections,
            "classic_sections_configured": bool(section_rows),
            "catalog_products": all_products,
        }

    def list(
        self,
        company_id: str | None = None,
        brand: str | None = None,
        category: str | None = None,
        search: str | None = None,
        label: str | None = None,
    ) -> dict:
        resolved_company_id = self._resolve_company_id(company_id)

        company_row = self.db.execute(
            text(
                """
                select id, company_name, nickname, logo_url, phone, email, storefront_content, storefront_template
                from companies
                where id = :company_id and is_active = true
                """
            ),
            {"company_id": resolved_company_id},
        ).mappings().first()
        if not company_row:
            raise HTTPException(status_code=404, detail="Company not found")

        brands = self.db.execute(
            text(_catalog_brands_query()),
            {"company_id": resolved_company_id},
        ).mappings().all()

        categories = self.db.execute(
            text(_catalog_categories_query()),
            {"company_id": resolved_company_id},
        ).mappings().all()

        query = _catalog_base_query()
        params: dict[str, object] = {"company_id": resolved_company_id}

        if brand:
            query += " and b.code = :brand_code"
            params["brand_code"] = brand

        if category and category != "all":
            query += """ and (c.code = :category_slug or exists (
                select 1 from product_category_products assignment
                join product_categories category on category.company_id=assignment.company_id and category.id=assignment.category_id
                where assignment.company_id=p.company_id and assignment.product_id=p.id
                  and category.is_active and category.code=:category_slug))"""
            params["category_slug"] = category
        if search and search.strip():
            query += """ and (
                p.name ilike :search or coalesce(p.description, '') ilike :search
                or coalesce(b.name, '') ilike :search or coalesce(c.display_title, c.name, '') ilike :search
                or exists (
                    select 1 from product_category_products assignment
                    join product_categories category on category.company_id=assignment.company_id and category.id=assignment.category_id
                    where assignment.company_id=p.company_id and assignment.product_id=p.id
                      and category.is_active and coalesce(category.display_title, category.name, '') ilike :search
                )
                or exists (
                    select 1
                    from product_tag_products assignment
                    join product_tags tag on tag.company_id = assignment.company_id and tag.id = assignment.tag_id
                    where assignment.company_id = p.company_id and assignment.product_id = p.id
                      and tag.name ilike :search
                )
            )"""
            params["search"] = f"%{search.strip()}%"

        selected_label = None
        if label:
            selected_label = self.db.execute(text("""
                select code, name from product_tags where company_id = :company_id and code = :label_code
            """), {"company_id": resolved_company_id, "label_code": label}).mappings().first()
            query += """ and exists (
                select 1 from product_tag_products assignment
                join product_tags tag on tag.company_id = assignment.company_id and tag.id = assignment.tag_id
                where assignment.company_id = p.company_id and assignment.product_id = p.id and tag.code = :label_code
            )"""
            params["label_code"] = label
            query += """ order by coalesce((
                select placement.sort_order from storefront_sections section
                join storefront_section_products placement
                  on placement.company_id = section.company_id and placement.section_id = section.id
                where section.company_id = p.company_id and section.section_type = 'products'
                  and section.is_enabled = true and section.configuration->>'source_label' = :label_code
                  and placement.product_id = p.id
                order by section.sort_order, section.id limit 1
            ), 2147483647), p.home_order asc, p.name asc"""
        else:
            query += " order by p.home_order asc, p.name asc"

        products = self.db.execute(text(query), params).mappings().all()

        selected_brand = None
        if brand:
            selected_brand = next((row for row in brands if row["code"] == brand), None)

        selected_category = None
        if category and category != "all":
            selected_category = next(
                (row for row in categories if row["category_slug"] == category),
                None,
            )

        return {
            "company": _to_dict(company_row),
            "brands": [_to_dict(row) for row in brands],
            "categories": [_to_dict(row) for row in categories],
            "products": [_public_product(row) for row in products],
            "selected_brand": _to_dict(selected_brand) if selected_brand else None,
            "selected_category": _to_dict(selected_category) if selected_category else None,
            "selected_label": dict(selected_label) if selected_label else None,
        }

    def product_detail(self, product_id: str, company_id: str | None = None) -> dict:
        resolved_company_id = self._resolve_company_id(company_id)

        row = self.db.execute(
            text(_catalog_base_query() + " and p.id = :product_id limit 1"),
            {"company_id": resolved_company_id, "product_id": product_id},
        ).mappings().first()

        if not row:
            raise HTTPException(status_code=404, detail="Product not found")

        product = _public_product(row)
        image_urls = (product.get("image_urls") or "").split("|")
        product["gallery"] = [url.strip() for url in image_urls if url.strip()]
        if not product["gallery"] and product.get("image_url"):
            product["gallery"] = [product["image_url"]]

        variants = self.db.execute(text("""
            select variant.id,variant.variant_name,variant.image_url,variant.sku,variant.size,variant.colour,variant.item_name,variant.description,
                variant.weight,variant.height,variant.width,variant.length,variant.attributes,
                case when variant.pricing_mode='inherit' then p.pricing_mode else variant.pricing_mode end as pricing_mode,
                case when variant.pricing_mode='inherit' then p.selling_price else variant.selling_price end as selling_price,
                case when variant.pricing_mode='inherit' then p.discount_percent else variant.discount_percent end as discount_percent,
                case when coalesce(variant.preferred_vendor_id,p.preferred_vendor_id) is null then variant.mrp else preferred.mrp end as reference_mrp,
                coalesce(variant.preferred_vendor_id,p.preferred_vendor_id) as preferred_vendor_id,
                coalesce((select sum(quantity) from stock_balances where product_id=p.id and variant_id=variant.id and company_id=p.company_id),0) as stock_qty
            from product_variants variant join products p on p.id=variant.product_id
            left join lateral (
                select offer.mrp from vendor_contributions offer join parties vendor on vendor.id=offer.vendor_id and vendor.company_id=p.company_id and vendor.is_active=true
                where offer.product_id=p.id and offer.variant_id=variant.id and offer.vendor_id=coalesce(variant.preferred_vendor_id,p.preferred_vendor_id) and offer.is_active=true
                order by offer.created_at,offer.id limit 1
            ) preferred on true
            where p.id=:product_id and p.company_id=:company_id and variant.is_active=true order by variant.created_at,variant.id
        """), {"product_id": product_id, "company_id": resolved_company_id}).mappings().all()
        product["variants"] = [_public_product(variant) for variant in variants]
        company=self.db.execute(text("select id,company_name,nickname,logo_url,phone,email,storefront_content,storefront_template from companies where id=:company"),{"company":resolved_company_id}).mappings().one()
        return {"product": product,"company":dict(company)}
