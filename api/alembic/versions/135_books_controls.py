"""Books (accounting) become a platform-controlled feature, plus tenant request tickets and "remove books only".

* ``tenant_feature_controls`` gains a ``books`` row per workspace, allowed by default, so the platform can switch the
  books off for a workspace that has not started using them.
* ``platform_approvals`` gains the ``remove_books`` action and an optional link to the ticket that asked for it.
* ``support_tickets`` can now also be a ``tenant_request``: a workspace owner/admin asking the Tenali team to switch on
  the books or AI, remove the books, or start from scratch. Only one request of each kind can be open at a time.
* Sales and purchase returns may lose their voucher link when the books are removed.
"""
from alembic import op

revision = "135_books_controls"
down_revision = "134_support_queries"
branch_labels = None
depends_on = None

REQUEST_KINDS = "('enable_books','enable_ai','remove_books','start_from_scratch','accounting_only')"
RETURN_VOUCHERS = (("product_sale_returns", "voucher_id"), ("product_sale_returns", "refund_voucher_id"),
                   ("product_purchase_returns", "voucher_id"), ("product_purchase_returns", "refund_voucher_id"))


def _seed_function(features: str) -> str:
    return f"""
        create or replace function tenali_seed_feature_controls() returns trigger language plpgsql
            security definer set search_path=public,pg_temp as $$
        begin
            insert into tenant_feature_controls(company_id,feature_key,platform_allowed)
                values {features};
            insert into ai_tenant_limits(company_id) values(NEW.id);
            insert into ai_tenant_settings(company_id) values(NEW.id);
            return NEW;
        end $$;
        revoke all on function tenali_seed_feature_controls() from public;
    """


def upgrade():
    op.execute("""
        alter table tenant_feature_controls drop constraint tenant_feature_controls_feature_key_check;
        alter table tenant_feature_controls add constraint tenant_feature_controls_feature_key_check
            check (feature_key in ('ai','storefront','books'));
        insert into tenant_feature_controls(company_id,feature_key,platform_allowed)
            select id,'books',true from companies on conflict (company_id,feature_key) do nothing;
    """)
    op.execute(_seed_function("(NEW.id,'storefront',true),(NEW.id,'ai',false),(NEW.id,'books',true)"))
    op.execute("""
        alter table platform_approvals drop constraint platform_approvals_action_check;
        alter table platform_approvals add constraint platform_approvals_action_check
            check (action in ('start_from_scratch','delete_workspace','remove_books'));
        alter table platform_approvals add column ticket_id uuid references support_tickets(id) on delete set null;

        alter table support_tickets drop constraint support_tickets_platform_only;
        alter table support_tickets drop constraint support_tickets_origin_check;
        alter table support_tickets add column request_kind text;
        alter table support_tickets add constraint support_tickets_origin_check check (
            (origin='platform_ticket' and created_by_admin_id is not null and request_kind is null)
            or (origin='tenant_request' and created_by_user_id is not null and request_kind in """ + REQUEST_KINDS + """));
        create unique index support_tickets_one_open_request on support_tickets(company_id,request_kind)
            where origin='tenant_request' and status in ('open','in_progress');
    """)
    for table, column in RETURN_VOUCHERS:
        op.execute(f"alter table {table} alter column {column} drop not null")


def downgrade():
    for table, column in RETURN_VOUCHERS:
        op.execute(f"alter table {table} alter column {column} set not null")
    op.execute("""
        drop index support_tickets_one_open_request;
        delete from support_tickets where origin='tenant_request';
        alter table support_tickets drop constraint support_tickets_origin_check;
        alter table support_tickets drop column request_kind;
        alter table support_tickets add constraint support_tickets_origin_check check (origin='platform_ticket');
        alter table support_tickets add constraint support_tickets_platform_only check (created_by_admin_id is not null);

        alter table platform_approvals drop column ticket_id;
        delete from platform_approvals where action='remove_books';
        alter table platform_approvals drop constraint platform_approvals_action_check;
        alter table platform_approvals add constraint platform_approvals_action_check
            check (action in ('start_from_scratch','delete_workspace'));

        delete from tenant_feature_controls where feature_key='books';
        alter table tenant_feature_controls drop constraint tenant_feature_controls_feature_key_check;
        alter table tenant_feature_controls add constraint tenant_feature_controls_feature_key_check
            check (feature_key in ('ai','storefront'));
    """)
    op.execute(_seed_function("(NEW.id,'storefront',true),(NEW.id,'ai',false)"))
