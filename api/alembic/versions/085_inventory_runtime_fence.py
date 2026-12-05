"""Serialize runtime stock writes with inventory review and period locking."""
from alembic import op

revision = "085_inventory_runtime_fence"
down_revision = "084_purchase_gl_payments"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
        create function inventory_runtime_period_lock() returns trigger language plpgsql as $$
        declare tenant uuid;
        begin
            if current_user <> 'tenali_runtime' then return null; end if;
            if current_setting('transaction_isolation') <> 'read committed' then
                raise exception 'Stock writes require READ COMMITTED isolation';
            end if;
            tenant := tenali_current_company();
            if tenant is null then raise exception 'Tenant context required for stock writes'; end if;
            perform pg_advisory_xact_lock(hashtextextended('gl-period:' || tenant::text,0));
            return null;
        end $$;
        create trigger inventory_balance_period_lock before insert or update or delete on stock_balances
            for each statement execute function inventory_runtime_period_lock();
        create trigger inventory_movement_period_lock before insert or update or delete on stock_movements
            for each statement execute function inventory_runtime_period_lock();
    """)


def downgrade():
    op.execute("""
        drop trigger inventory_movement_period_lock on stock_movements;
        drop trigger inventory_balance_period_lock on stock_balances;
        drop function inventory_runtime_period_lock();
    """)
