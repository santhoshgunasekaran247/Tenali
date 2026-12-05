"""Ledger purchases and sales posted from inside a savepoint.

``post_product_purchase``, ``post_product_sale`` and ``post_product_sale_from`` only post a document created in
the same transaction, checked as ``xmin = txid_current()``. A row inserted inside a savepoint carries the
sub-transaction id, so AI execution and bulk upload (which save each document inside a savepoint so one failure
does not undo the rest) were refused. ``tenali_row_created_in_current_transaction`` also accepts the current
transaction's own sub-transactions: an id at or after this transaction's id that is still in progress and whose
row is visible to us can only be ours.
"""
from alembic import op

revision = "131_ledger_posting_savepoints"
down_revision = "130_bulk_purchase_jobs"
branch_labels = None
depends_on = None

FUNCTIONS = (
    "public.post_product_purchase(uuid,uuid,uuid,uuid,uuid,uuid,uuid,text)",
    "public.post_product_sale(uuid,uuid,uuid,uuid,uuid,text)",
    "public.post_product_sale_from(uuid,uuid,uuid,uuid,uuid,uuid,text)",
)
OLD = "x.xmin::text::bigint=mod(txid_current(),4294967296)"
NEW = "public.tenali_row_created_in_current_transaction(x.xmin)"


def _swap(old: str, new: str) -> None:
    for signature in FUNCTIONS:
        op.execute(f"""do $m$ declare body text; begin
            body := pg_get_functiondef('{signature}'::regprocedure);
            if position('{old}' in body)=0 then
                raise exception '{signature} has an unexpected body';
            end if;
            execute replace(body,'{old}','{new}');
        end $m$""")


def upgrade() -> None:
    op.execute("""
        create function public.tenali_row_created_in_current_transaction(row_xmin xid) returns boolean
        language plpgsql volatile set search_path=pg_catalog as $$
        declare candidate bigint;
        begin
            if row_xmin::text::bigint=mod(txid_current(),4294967296) then
                return true;
            end if;
            -- Sub-transaction ids are assigned after their parent's id and share its epoch.
            candidate := ((txid_current()>>32)<<32)+row_xmin::text::bigint;
            if candidate<txid_current() then
                return false;
            end if;
            return coalesce(txid_status(candidate)='in progress',false);
        exception when others then
            return false;
        end
        $$;
        revoke all on function public.tenali_row_created_in_current_transaction(xid) from public;
    """)
    _swap(OLD, NEW)


def downgrade() -> None:
    _swap(NEW, OLD)
    op.execute("drop function public.tenali_row_created_in_current_transaction(xid)")
