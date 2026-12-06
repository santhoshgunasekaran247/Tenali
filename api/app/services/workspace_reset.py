"""Platform-admin tools to empty a workspace ("start from scratch") or delete it completely.

Both run as one database transaction with row triggers switched off (session_replication_role=replica), so the
deletion archive and foreign-key triggers do not fire; every foreign key that points at a removed row is checked
afterwards and the whole change is rolled back if anything would be left dangling.
"""
from __future__ import annotations

import os
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.orm import Session

# Business records removed when a workspace starts from scratch. Every ``test_*`` table is removed as well.
TRANSACTION_TABLES = """account_transactions accounting_period_locks borrowings loan_terms borrowing_gl_activation
borrowing_gl_balances borrowing_gl_mappings borrowing_gl_reviews cash_gl_mappings cod_settlement_items cod_settlements
document_sequences expense_gl_category_approvals expense_gl_category_reviews expense_gl_draft_reviews expense_gl_postings
expenses gl_accounts gl_lines gl_vouchers inventory_adjustment_authorizations inventory_transfer_reviews
inventory_valuation_events inventory_valuation_requests invoice_reconcile_runs invoices ledger_sale_defaults
posting_requests product_purchase_authorizations product_purchase_postings product_purchase_returns
product_sale_authorizations product_sale_postings product_sale_returns product_stock_merges purchase_payments
purchase_requests purchases purchase_gl_policies sales_gl_policies purchase_payment_gl_links
purchase_service_retry_links sales_collection_gl_links quotations receivable_payments receivable_reminders receivables
refund_settlements sale_returns sales_gst_mapping_reviews settlements salary_transactions shop_orders stock_balances
stock_movements stock_transfers stock_writeoff_postings store_daily_closes transaction_deletions deleted_records
borrowing_gl_test_allowlist expense_gl_test_allowlist service_gl_policy_test_allowlist
purchase_payment_gl_test_allowlist sales_collection_gl_test_allowlist accounts""".split()
# The books only: vouchers, ledgers, postings, books reviews and settings. Removing these keeps every sale, purchase,
# payment, stock movement, money account and contact. Every ``test_*`` table (the books pilots) is removed as well.
BOOKS_TABLES = """gl_lines gl_vouchers cash_gl_mappings borrowing_gl_activation borrowing_gl_balances borrowing_gl_mappings
borrowing_gl_reviews expense_gl_category_approvals expense_gl_category_reviews expense_gl_draft_reviews expense_gl_postings
inventory_transfer_reviews inventory_valuation_events inventory_valuation_requests inventory_adjustment_authorizations
ledger_sale_defaults sales_gst_mapping_reviews product_sale_postings product_purchase_postings product_sale_authorizations
product_purchase_authorizations sales_collection_gl_links purchase_payment_gl_links purchase_gl_policies sales_gl_policies
stock_writeoff_postings store_daily_closes posting_requests purchase_service_retry_links accounting_period_locks
borrowing_gl_test_allowlist expense_gl_test_allowlist service_gl_policy_test_allowlist purchase_payment_gl_test_allowlist
sales_collection_gl_test_allowlist gl_accounts""".split()
# Business rows that keep an optional pointer to a books voucher.
VOUCHER_LINKS = (("invoices", "sales_gl_voucher_id"), ("purchases", "purchase_gl_voucher_id"),
                 ("account_transactions", "cash_gl_voucher_id"), ("product_sale_returns", "voucher_id"),
                 ("product_sale_returns", "refund_voucher_id"), ("product_purchase_returns", "voucher_id"),
                 ("product_purchase_returns", "refund_voucher_id"))
TRANSACTION_DOCUMENTS = """select id from documents where company_id=:company and document_type in
    ('invoice','purchase_receipt','purchase_bill','receipt','quotation','credit_note','debit_note','expense_receipt')"""
# Rows that hang off a company-scoped parent but carry no company_id of their own.
CHILD_TABLES = (
    ("invoice_items", "invoice_id", "invoices"), ("purchase_items", "purchase_id", "purchases"),
    ("product_images", "product_id", "products"), ("vendor_contributions", "product_id", "products"),
    ("product_variants", "product_id", "products"), ("document_links", "document_id", "documents"),
    ("tenant_domain_bindings", "domain_id", "tenant_domains"),
)


class WorkspaceReset:
    def __init__(self, db: Session, company_id: str):
        self.db, self.company_id = db, str(company_id)
        self.removed: dict[str, int] = {}
        self.touched: set[str] = set()

    def _run(self, label: str, sql: str, table: str | None = None) -> None:
        count = self.db.execute(text(sql), {"company": self.company_id}).rowcount
        if table:
            self.touched.add(table)
        if count:
            self.removed[label] = self.removed.get(label, 0) + count

    def _begin(self) -> dict:
        row = self.db.execute(text("select id,tenant_slug,company_name,is_active from companies where id=:company for update"),
                              {"company": self.company_id}).mappings().first()
        if not row:
            raise HTTPException(404, "Workspace not found")
        self.db.execute(text("set local session_replication_role=replica"))
        self.db.execute(text("set local statement_timeout='10min'"))
        return dict(row)

    def _tables(self) -> set[str]:
        return {row[0] for row in self.db.execute(text("""select c.table_name from information_schema.columns c
            join information_schema.tables t on t.table_schema=c.table_schema and t.table_name=c.table_name
            where c.table_schema='public' and c.column_name='company_id' and t.table_type='BASE TABLE'"""))}

    def _check_orphans(self) -> None:
        """Nothing anywhere may still point at a removed row."""
        problems = []
        for child, parent, child_columns, parent_columns in self.db.execute(text("""select cl.relname,pr.relname,
                array(select attname from unnest(k.conkey) with ordinality u(n,o)
                      join pg_attribute a on a.attrelid=k.conrelid and a.attnum=u.n order by o),
                array(select attname from unnest(k.confkey) with ordinality u(n,o)
                      join pg_attribute a on a.attrelid=k.confrelid and a.attnum=u.n order by o)
            from pg_constraint k join pg_class cl on cl.oid=k.conrelid join pg_class pr on pr.oid=k.confrelid
            join pg_namespace n on n.oid=cl.relnamespace
            where k.contype='f' and n.nspname='public' and pr.relname = any(:parents)"""),
                {"parents": sorted(self.touched)}).all():
            present = " and ".join(f'ch."{column}" is not null' for column in child_columns)
            joined = " and ".join(f'p."{target}"=ch."{column}"' for column, target in zip(child_columns, parent_columns))
            count = self.db.execute(text(f"""select count(*) from public."{child}" ch where {present}
                and not exists(select 1 from public."{parent}" p where {joined})""")).scalar_one()
            if count:
                problems.append(f"{child} -> {parent} ({count})")
        if problems:
            self.db.rollback()
            raise HTTPException(409, "The workspace could not be emptied safely; nothing was changed. "
                                     "Records still linked: " + ", ".join(problems))

    def start_from_scratch(self, keep_parties: bool = False, mode: str = "full") -> dict:
        """Keep the product catalog (stock 0), stores, team, website and settings; remove everything else so the
        owner can open the books again from Company setup with fresh default accounts.

        ``mode="accounting_only"`` also keeps the money accounts (opening balances reset to 0, shop and Razorpay
        settlement links intact) and every customer and supplier; only transactions, stock and the books go."""
        if mode not in {"full", "accounting_only"}:
            raise HTTPException(422, "Choose full or accounting_only")
        accounting_only = mode == "accounting_only"
        keep_parties = keep_parties or accounting_only
        workspace = self._begin()
        tables = self._tables()
        for child, column, parent in CHILD_TABLES[:2]:
            self._run(child, f"delete from {child} where {column} in (select id from {parent} where company_id=:company)", child)
        self._run("documents", f"delete from document_links where document_id in ({TRANSACTION_DOCUMENTS})", "document_links")
        self._run("documents", f"delete from documents where id in ({TRANSACTION_DOCUMENTS})", "documents")
        if "enquiries" in tables:
            self.db.execute(text("update enquiries set invoice_id=null where company_id=:company and invoice_id is not null"),
                            {"company": self.company_id})
        removable = [name for name in TRANSACTION_TABLES if name in tables]
        if accounting_only:
            removable.remove("accounts")
            self.db.execute(text("update accounts set opening_balance=0 where company_id=:company and opening_balance<>0"),
                            {"company": self.company_id})
        else:
            self.db.execute(text("update stores set settlement_account_id=null where company_id=:company"), {"company": self.company_id})
        for table in removable + sorted(t for t in tables if t.startswith("test_")):
            self._run(table, f'delete from public."{table}" where company_id=:company', table)
        if not keep_parties:
            params = "where company_id=:company"
            self._run("vendor_contributions", f"delete from vendor_contributions where product_id in (select id from products {params})",
                      "vendor_contributions")
            for table in ("products", "product_variants"):
                self.db.execute(text(f"""update {table} set preferred_vendor_id=null where preferred_vendor_id is not null and
                    {'company_id=:company' if table == 'products' else 'product_id in (select id from products where company_id=:company)'}"""),
                    {"company": self.company_id})
            self.db.execute(text("update shopper_accounts set customer_party_id=null where company_id=:company"), {"company": self.company_id})
            if "employees" in tables:
                self._run("employees", "delete from employees where company_id=:company", "employees")
            self._run("parties", "delete from parties where company_id=:company and system_role is null", "parties")
        self.db.execute(text("""update companies set cash_gl_active=false,borrowing_gl_active=false,books_self_serve_at=null,
            books_started_at=null,books_start_date=null where id=:company"""), {"company": self.company_id})
        if "company_accounting_mode" in tables:
            self._run("company_accounting_mode", "delete from company_accounting_mode where company_id=:company")
        self.db.execute(text("set local session_replication_role=origin"))
        from app.services.tenant_auth import TenantAuth

        TenantAuth(self.db).seed_company_defaults(self.company_id)
        self._check_orphans()
        return {"workspace": workspace["tenant_slug"], "mode": mode, "removed": self.removed}

    def remove_books(self) -> dict:
        """Take the books away but keep the business: sales, purchases, payments, stock, money accounts, contacts,
        catalog and setup all stay. The books flags are cleared so the owner can open the books again from today."""
        workspace = self._begin()
        tables = self._tables()
        for table, column in VOUCHER_LINKS:
            if table in tables:
                self.db.execute(text(f'update public."{table}" set "{column}"=null where company_id=:company and "{column}" is not null'),
                                {"company": self.company_id})
        for table in [name for name in BOOKS_TABLES if name in tables] + sorted(t for t in tables if t.startswith("test_")):
            self._run(table, f'delete from public."{table}" where company_id=:company', table)
        self.db.execute(text("""update companies set cash_gl_active=false,borrowing_gl_active=false,books_self_serve_at=null,
            books_started_at=null,books_start_date=null where id=:company"""), {"company": self.company_id})
        if "company_accounting_mode" in tables:
            # Stopping the books is itself the choice: the workspace carries on with simple accounting.
            self.db.execute(text("""insert into company_accounting_mode(company_id,mode) values(:company,'simple')
                on conflict(company_id) do update set mode='simple',chosen_at=now(),chosen_by=null"""),
                {"company": self.company_id})
        self.db.execute(text("set local session_replication_role=origin"))
        self._check_orphans()
        from app.services import books_access

        books_access.forget(self.db, self.company_id)
        return {"workspace": workspace["tenant_slug"], "mode": "remove_books", "removed": self.removed}

    def delete_workspace(self) -> dict:
        """Delete every database row of a disabled workspace. Call ``purge_files`` after committing to remove its
        uploaded images and documents from file storage."""
        workspace = self._begin()
        if workspace["is_active"]:
            raise HTTPException(422, "Disable the workspace before deleting it")
        tables = self._tables()
        for child, column, parent in CHILD_TABLES:
            self._run(child, f"delete from {child} where {column} in (select id from {parent} where company_id=:company)", child)
        self.db.execute(text("update platform_audit set company_id=null where company_id=:company"), {"company": self.company_id})
        # Approval history outlives the workspace; it records the slug and name instead.
        for table in sorted(tables - {"platform_audit", "platform_approvals"}):
            self._run(table, f'delete from public."{table}" where company_id=:company', table)
        self._run("companies", "delete from companies where id=:company", "companies")
        self._check_orphans()
        return {"workspace": workspace["tenant_slug"], "removed": self.removed}

    def purge_files(self) -> dict:
        """Remove every stored object under this workspace's folder (``<company id>/``) from both buckets."""
        from app.services.object_storage import PRIVATE_BUCKET, PUBLIC_BUCKET, ObjectStorage

        prefix = str(UUID(self.company_id)) + "/"
        removed, errors = 0, []
        try:
            storage = ObjectStorage()
        except HTTPException as error:
            return {"files_removed": 0, "file_errors": [str(error.detail)]}
        for bucket in (PUBLIC_BUCKET, PRIVATE_BUCKET):
            for _ in range(200):
                listed = storage.request("POST", "object/list/" + bucket, json={"prefix": prefix, "limit": 1000, "offset": 0})
                if listed.status_code in (400, 404):
                    break
                if listed.status_code != 200:
                    errors.append(f"{bucket}: listing failed (HTTP {listed.status_code})")
                    break
                names = [prefix + item["name"] for item in listed.json() if item.get("name") and item.get("id")]
                if not names:
                    break
                deleted = storage.request("DELETE", "object/" + bucket, json={"prefixes": names})
                if deleted.status_code != 200:
                    errors.append(f"{bucket}: delete failed (HTTP {deleted.status_code})")
                    break
                removed += len(names)
        if os.getenv("TENALI_IMAGE_STORAGE", "supabase").strip().lower() == "s3":
            try:
                import boto3

                bucket = os.getenv("TENALI_IMAGE_S3_BUCKET", "").strip()
                client = boto3.client("s3", region_name=os.getenv("AWS_REGION") or None)
                for page in client.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix=f"{PUBLIC_BUCKET}/{prefix}"):
                    keys = [{"Key": item["Key"]} for item in page.get("Contents", [])]
                    if keys:
                        client.delete_objects(Bucket=bucket, Delete={"Objects": keys})
                        removed += len(keys)
            except Exception as error:  # noqa: BLE001 - reported to the platform admin, database delete already done
                errors.append(f"S3 images: {type(error).__name__}")
        return {"files_removed": removed, "file_errors": errors}
