"""Recognize protected test openings during experimental cash activation."""
from alembic import op

revision = "097_test_cash_after_opening"
down_revision = "096_test_purchase_gst"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
        do $$ declare relation_name text; begin
            foreach relation_name in array array['test_opening_balances','gl_vouchers',
                'service_gl_policy_test_allowlist','gl_lines','cash_gl_mappings','accounts',
                'invoices','purchases','stock_movements','stock_balances','borrowings',
                'receivables','settlements','expenses','salary_transactions','shop_orders'] loop
                if row_security_active(('public.' || relation_name)::regclass) then
                    raise exception 'Migration owner cannot safely inspect %', relation_name;
                end if;
            end loop;
        end $$;
        create function public.test_cash_opening_voucher(tenant uuid) returns uuid
        language sql stable security definer set search_path=pg_catalog,public,pg_temp as $$
            select b.voucher_id
            from public.test_opening_balances b
            join public.gl_vouchers v on v.company_id=b.company_id and v.id=b.voucher_id
            where b.company_id=tenant and tenant=public.tenali_current_company()
              and exists(select 1 from public.service_gl_policy_test_allowlist where company_id=tenant)
              and v.posted and v.source_type='test_opening_balance' and v.source_id='opening'
              and v.voucher_date=b.opening_date and v.reversal_of is null
        $$;
        revoke all on function public.test_cash_opening_voucher(uuid) from public;
        grant execute on function public.test_cash_opening_voucher(uuid) to tenali_runtime;

        create function public.test_cash_opening_activation_guard() returns trigger
        language plpgsql security definer set search_path=pg_catalog,public,pg_temp as $$
        declare opening uuid;
        begin
            if old.cash_gl_active or not new.cash_gl_active then return new; end if;
            select voucher_id into opening from public.test_opening_balances where company_id=new.id;
            if opening is null then return new; end if;
            if not exists(select 1 from public.service_gl_policy_test_allowlist where company_id=new.id)
               or exists(select 1 from public.gl_vouchers where company_id=new.id and id<>opening)
               or exists(select 1 from public.gl_lines l join public.cash_gl_mappings m
                    on m.company_id=l.company_id and m.ledger_account_id=l.account_id
                    where l.company_id=new.id and l.voucher_id=opening)
               or exists(select 1 from public.accounts where company_id=new.id and opening_balance<>0)
               or exists(select 1 from public.invoices where company_id=new.id)
               or exists(select 1 from public.purchases where company_id=new.id)
               or exists(select 1 from public.stock_movements where company_id=new.id)
               or exists(select 1 from public.stock_balances where company_id=new.id and quantity<>0)
               or exists(select 1 from public.borrowings where company_id=new.id)
               or exists(select 1 from public.receivables where company_id=new.id)
               or exists(select 1 from public.settlements where company_id=new.id)
               or exists(select 1 from public.expenses where company_id=new.id)
               or exists(select 1 from public.salary_transactions where company_id=new.id)
               or exists(select 1 from public.shop_orders where company_id=new.id) then
                raise exception 'Test opening is incompatible with cash ledger activation' using errcode='23514';
            end if;
            return new;
        end $$;
        revoke all on function public.test_cash_opening_activation_guard() from public;
        create trigger test_cash_opening_activation_guard before update of cash_gl_active on public.companies
            for each row execute function public.test_cash_opening_activation_guard();
    """)


def downgrade():
    op.execute("drop trigger test_cash_opening_activation_guard on public.companies")
    op.execute("drop function public.test_cash_opening_activation_guard()")
    op.execute("drop function public.test_cash_opening_voucher(uuid)")
