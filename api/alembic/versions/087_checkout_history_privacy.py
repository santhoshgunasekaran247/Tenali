"""Restrict provider snapshots and expose tenant-safe history."""
from alembic import op

revision = "087_checkout_history_privacy"
down_revision = "086_legacy_return_fence"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
        do $$
        declare item record; columns_sql text; runtime oid;
        begin
            select oid into runtime from pg_roles
            where rolname='tenali_runtime' and not rolsuper and not rolbypassrls
              and not rolcanlogin and not rolcreatedb and not rolcreaterole and not rolinherit;
            if runtime is null or exists(select 1 from pg_auth_members where member=runtime) then
                raise exception 'Unexpected runtime role or role memberships';
            end if;
            if has_column_privilege(runtime,'public.checkout_settings','credentials','select') then
                raise exception 'Runtime can already select checkout credentials';
            end if;
            for item in select * from (values
                ('shop_orders',array['credentials']::text[]),
                ('deleted_records',array['payload']::text[]),
                ('audit_events',array['old_value','new_value']::text[])
            ) as targets(name,hidden) loop
                if not has_table_privilege(runtime,format('public.%I',item.name),'select')
                   or (select count(*) from pg_class c, lateral aclexplode(c.relacl) a
                       where c.oid=to_regclass(format('public.%I',item.name))
                         and a.grantee=runtime and a.privilege_type='SELECT' and not a.is_grantable) <> 1
                   or exists(select 1 from pg_class c, lateral aclexplode(c.relacl) a
                       where c.oid=to_regclass(format('public.%I',item.name))
                         and a.grantee=runtime and a.privilege_type='SELECT' and a.is_grantable)
                   or exists(select 1 from pg_attribute a, lateral aclexplode(a.attacl) x
                       where a.attrelid=to_regclass(format('public.%I',item.name))
                         and x.grantee=runtime and x.privilege_type='SELECT') then
                    raise exception 'Unexpected SELECT grants on %', item.name;
                end if;
                if not exists(select 1 from pg_class c join pg_roles r on r.oid=c.relowner
                    join pg_roles u on u.rolname=current_user
                    where c.oid=to_regclass(format('public.%I',item.name))
                      and (c.relowner=u.oid or u.rolsuper)
                      and (not c.relforcerowsecurity or u.rolsuper or u.rolbypassrls)) then
                    raise exception 'Migration owner cannot safely expose %', item.name;
                end if;
                select string_agg(quote_ident(attname),',' order by attnum) into columns_sql
                from pg_attribute where attrelid=to_regclass(format('public.%I',item.name))
                    and attnum>0 and not attisdropped and not (attname=any(item.hidden));
                execute format('revoke select on public.%I from tenali_runtime',item.name);
                execute format('revoke select (%s) on public.%I from tenali_runtime',
                               array_to_string(array(select quote_ident(x) from unnest(item.hidden) x),','), item.name);
                execute format('grant select (%s) on public.%I to tenali_runtime',columns_sql,item.name);
                if exists(select 1 from unnest(item.hidden) name
                    where has_column_privilege(runtime,format('public.%I',item.name),name,'select')) then
                    raise exception 'Indirect SELECT grant remains on %', item.name;
                end if;
            end loop;
        end $$;

        create function public.tenali_remove_history_credentials(value jsonb) returns jsonb
        language plpgsql immutable set search_path=pg_catalog,public,pg_temp as $$
        declare result jsonb;
        begin
            if jsonb_typeof(value)='object' then
                select coalesce(jsonb_object_agg(key,public.tenali_remove_history_credentials(val)),'{}'::jsonb)
                into result from jsonb_each(value) entry(key,val) where lower(key)<>'credentials';
                return result;
            elsif jsonb_typeof(value)='array' then
                select coalesce(jsonb_agg(public.tenali_remove_history_credentials(val) order by position),'[]'::jsonb)
                into result from jsonb_array_elements(value) with ordinality entry(val,position);
                return result;
            end if;
            return value;
        end $$;
        revoke all on function public.tenali_remove_history_credentials(jsonb) from public;
        grant execute on function public.tenali_remove_history_credentials(jsonb) to tenali_runtime;
        create function public.tenali_history_payload(entity text, value jsonb) returns jsonb
        language sql immutable set search_path=pg_catalog,public,pg_temp as $$
            select case
                when value is null then null
                when lower(entity) in ('shop_order','shop_orders','checkout_setting','checkout_settings') then (
                    select coalesce(jsonb_object_agg(key,val),'{}'::jsonb)
                    from jsonb_each(case when jsonb_typeof(value)='object' then value else '{}'::jsonb end) entry(key,val)
                    where key=any(array['status','total_paise','razorpay_order_id','razorpay_payment_id',
                        'shiprocket_order_id','shipment_id','shipping_provider','enabled','shipping_paise',
                        'prepaid_enabled','cod_enabled','pickup_enabled'])
                      and jsonb_typeof(val) in ('string','number','boolean','null')
                )
                else public.tenali_remove_history_credentials(value)
            end
        $$;
        revoke all on function public.tenali_history_payload(text,jsonb) from public;
        grant execute on function public.tenali_history_payload(text,jsonb) to tenali_runtime;
        create view public.tenali_visible_audit_events with (security_barrier=true) as
            select id,company_id,user_id,actor_user_id,action,entity_type,entity_id,
                public.tenali_history_payload(entity_type,old_value) as old_value,
                public.tenali_history_payload(entity_type,new_value) as new_value,
                source_type,created_at
            from public.audit_events where company_id=public.tenali_current_company();
        create view public.tenali_visible_deleted_records with (security_barrier=true) as
            select id,deletion_id,company_id,entity_type,entity_id,
                public.tenali_history_payload(entity_type,payload) as payload,deleted_at
            from public.deleted_records where company_id=public.tenali_current_company();
        revoke all on public.tenali_visible_audit_events,public.tenali_visible_deleted_records
            from public,tenali_runtime;
        grant select on public.tenali_visible_audit_events,public.tenali_visible_deleted_records to tenali_runtime;
        do $$ begin
            if has_table_privilege('tenali_runtime','public.tenali_visible_audit_events','insert,update,delete')
               or has_table_privilege('tenali_runtime','public.tenali_visible_deleted_records','insert,update,delete') then
                raise exception 'Unexpected write privileges on tenant history views';
            end if;
        end $$;
    """)


def downgrade():
    op.execute("""
        drop view public.tenali_visible_audit_events,public.tenali_visible_deleted_records;
        drop function public.tenali_history_payload(text,jsonb);
        drop function public.tenali_remove_history_credentials(jsonb);
        do $$
        declare item record; columns_sql text;
        begin
            for item in select * from (values
                ('shop_orders',array['credentials']::text[]),
                ('deleted_records',array['payload']::text[]),
                ('audit_events',array['old_value','new_value']::text[])
            ) as targets(name,hidden) loop
                select string_agg(quote_ident(attname),',' order by attnum) into columns_sql
                from pg_attribute where attrelid=to_regclass(format('public.%I',item.name))
                    and attnum>0 and not attisdropped and not (attname=any(item.hidden));
                execute format('revoke select (%s) on public.%I from tenali_runtime',columns_sql,item.name);
                execute format('grant select on public.%I to tenali_runtime',item.name);
            end loop;
        end $$;
    """)
