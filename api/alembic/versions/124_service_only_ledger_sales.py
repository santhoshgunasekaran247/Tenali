"""Let a sale made only of services (repairs, delivery, installation) go into the books.

``post_product_sale_from`` already posts service lines as revenue and output GST without stock or COGS,
but it refused an invoice with no product line. Billing then fell back to a plain invoice that never
reached the general ledger. This drops that one check so every counter invoice is posted.

Revision ID: 124_service_only_ledger_sales
Revises: 123_store_staff_ledger_sales
"""

from alembic import op

revision = "124_service_only_ledger_sales"
down_revision = "123_store_staff_ledger_sales"
branch_labels = None
depends_on = None

SIGNATURE = "public.post_product_sale_from(uuid,uuid,uuid,uuid,uuid,uuid,text)"
GOODS_CHECK = """if goods=0 then
                raise exception 'A ledger goods sale needs at least one product line' using errcode='23514';
            end if;"""
NO_CHECK = "-- service-only sales are allowed"


def _swap(old: str, new: str) -> None:
    old_sql, new_sql = old.replace("'", "''"), new.replace("'", "''")
    op.execute(f"""
        do $$
        declare definition text;
        begin
            select pg_get_functiondef('{SIGNATURE}'::regprocedure) into definition;
            if definition is null or position('{old_sql}' in definition)=0 then
                raise exception 'Unexpected definition of {SIGNATURE}';
            end if;
            execute replace(definition, '{old_sql}', '{new_sql}');
        end $$;
    """)


def upgrade() -> None:
    _swap(GOODS_CHECK, NO_CHECK)


def downgrade() -> None:
    _swap(NO_CHECK, GOODS_CHECK)
