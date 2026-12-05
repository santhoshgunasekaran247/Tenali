"""Install an unconnected transaction-bound reviewer proof primitive."""
from alembic import op

revision = "088_reviewer_session_proof"
down_revision = "087_checkout_history_privacy"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
        create schema tenali_reviewer_private;
        revoke all on schema tenali_reviewer_private from public, tenali_runtime;
        create index tenant_sessions_reviewer_lookup on tenant_sessions(company_id,user_id);

        create function tenali_reviewer_private.matches(
            stored_hash text, message text, supplied bytea
        ) returns boolean language plpgsql immutable
        set search_path=pg_catalog,pg_temp as $$
        declare
            key_bytes bytea;
            inner_pad bytea := decode(repeat('00',64),'hex');
            outer_pad bytea := decode(repeat('00',64),'hex');
            actual bytea;
            difference integer := 0;
            value integer;
            i integer;
        begin
            if stored_hash !~ '^[0-9a-f]{64}$' or octet_length(supplied) <> 32 then
                return false;
            end if;
            key_bytes := decode(stored_hash,'hex');
            for i in 0..63 loop
                value := case when i < 32 then get_byte(key_bytes,i) else 0 end;
                inner_pad := set_byte(inner_pad,i,value # 54);
                outer_pad := set_byte(outer_pad,i,value # 92);
            end loop;
            actual := sha256(outer_pad || sha256(inner_pad || convert_to(message,'UTF8')));
            for i in 0..31 loop
                difference := difference | (get_byte(actual,i) # get_byte(supplied,i));
            end loop;
            return difference=0;
        end $$;
        revoke all on function tenali_reviewer_private.matches(text,text,bytea) from public, tenali_runtime;

        create function public.tenali_reviewer_proof_ready() returns boolean
        language plpgsql security definer
        set search_path=pg_catalog,pg_temp as $$
        declare login_oid oid; runtime_oid oid; item oid;
        begin
            select oid into login_oid from pg_roles
            where rolname=session_user and rolcanlogin and not rolsuper
                and not rolbypassrls and not rolcreatedb and not rolcreaterole
                and not rolreplication and not rolinherit;
            select oid into runtime_oid from pg_roles
            where rolname='tenali_runtime' and not rolcanlogin and not rolsuper
                and not rolbypassrls and not rolcreatedb and not rolcreaterole
                and not rolreplication and not rolinherit;
            if login_oid is null or runtime_oid is null or login_oid=runtime_oid
               or current_setting('role',true) is distinct from 'tenali_runtime'
               or not exists(select 1 from pg_stat_activity
                   where pid=pg_backend_pid() and usesysid=login_oid)
               or not exists(select 1 from pg_auth_members where member=login_oid and roleid=runtime_oid)
               or exists(select 1 from pg_auth_members where member=login_oid and roleid<>runtime_oid)
               or exists(select 1 from pg_auth_members where member=runtime_oid)
               or has_schema_privilege(login_oid,'public','create')
               or has_schema_privilege(runtime_oid,'public','create')
               or has_schema_privilege(login_oid,'tenali_reviewer_private','usage')
               or has_schema_privilege(runtime_oid,'tenali_reviewer_private','usage')
               or has_schema_privilege(login_oid,'tenali_reviewer_private','create')
               or has_schema_privilege(runtime_oid,'tenali_reviewer_private','create')
               or exists(select 1 from pg_class c join pg_namespace n on n.oid=c.relnamespace
                   where c.relowner in (login_oid,runtime_oid) and n.nspname not like 'pg_temp_%')
               or exists(select 1 from pg_proc where proowner in (login_oid,runtime_oid))
               or exists(select 1 from pg_namespace where nspowner in (login_oid,runtime_oid)
                   and nspname not like 'pg_temp_%')
               or exists(select 1 from pg_database where datdba in (login_oid,runtime_oid))
               or current_setting('log_parameter_max_length') <> '0'
               or current_setting('log_parameter_max_length_on_error') <> '0'
               or coalesce(current_setting('pgaudit.log_parameter',true),'off') <> 'off'
               or coalesce(current_setting('auto_explain.log_parameter_max_length',true),'0') <> '0'
               or not (coalesce((select ssl from pg_stat_ssl where pid=pg_backend_pid()),false)
                   or (coalesce(inet_server_addr() <<= '127.0.0.0/8'::cidr
                                or inet_server_addr() = '::1'::inet,false)
                       and coalesce(inet_client_addr() <<= '127.0.0.0/8'::cidr
                                    or inet_client_addr() = '::1'::inet,false)))
               or current_setting('transaction_isolation') <> 'read committed' then
                return false;
            end if;
            foreach item in array array['public.tenant_sessions'::regclass::oid,
                                        'public.tenant_users'::regclass::oid,
                                        'public.tenant_memberships'::regclass::oid] loop
                if has_any_column_privilege(login_oid,item,'select,insert,update,references')
                   or has_any_column_privilege(runtime_oid,item,'select,insert,update,references')
                   or has_table_privilege(login_oid,item,'delete,truncate,trigger')
                   or has_table_privilege(runtime_oid,item,'delete,truncate,trigger') then
                    return false;
                end if;
            end loop;
            return true;
        end $$;
        revoke all on function public.tenali_reviewer_proof_ready() from public, tenali_runtime;
        grant execute on function public.tenali_reviewer_proof_ready() to tenali_runtime;

        create function public.tenali_reviewer_proof_context()
        returns table(pid integer, transaction_id bigint, backend_started bigint, server_started bigint)
        language plpgsql security definer
        set search_path=pg_catalog,pg_temp as $$
        begin
            if not public.tenali_reviewer_proof_ready() then return; end if;
            return query select pg_backend_pid(),txid_current(),
                (extract(epoch from a.backend_start)*1000000)::bigint,
                (extract(epoch from pg_postmaster_start_time())*1000000)::bigint
                from pg_stat_activity a where a.pid=pg_backend_pid()
                    and a.backend_start is not null;
        end $$;
        revoke all on function public.tenali_reviewer_proof_context() from public, tenali_runtime;
        grant execute on function public.tenali_reviewer_proof_context() to tenali_runtime;

        create function public.tenali_verify_reviewer_proof(
            target_company uuid, target_user uuid, proof bytea
        ) returns boolean language plpgsql security definer
        set search_path=pg_catalog,pg_temp as $$
        declare candidate text; matched text; message text; binding record;
        begin
            if target_company is null or target_user is null or proof is null
               or octet_length(proof) <> 32
               or not public.tenali_reviewer_proof_ready() then
                return false;
            end if;
            select * into binding from public.tenali_reviewer_proof_context();
            if not found or binding.backend_started is null or binding.server_started is null then return false; end if;
            message := 'tenali-reviewer-v1:' || binding.pid::text || ':' ||
                binding.transaction_id::text || ':' || binding.backend_started::text || ':' || binding.server_started::text
                || ':' || target_company::text || ':' || target_user::text;
            for candidate in
                select s.token_hash from public.tenant_sessions s
                where s.company_id=target_company and s.user_id=target_user
                    and s.expires_at>clock_timestamp()
            loop
                if tenali_reviewer_private.matches(candidate,message,proof) then
                    matched := candidate;
                    exit;
                end if;
            end loop;
            if matched is null then return false; end if;
            perform 1 from public.tenant_memberships m
                where m.company_id=target_company and m.user_id=target_user
                  and m.is_active and m.role in ('owner','admin') for share;
            if not found then return false; end if;
            perform 1 from public.tenant_users u
                where u.id=target_user and u.is_active for share;
            if not found then return false; end if;
            perform 1 from public.companies c
                where c.id=target_company and c.is_active for share;
            if not found then return false; end if;
            perform 1 from public.tenant_sessions s
                where s.token_hash=matched and s.company_id=target_company
                  and s.user_id=target_user and s.expires_at>clock_timestamp() for share;
            return found;
        end $$;
        revoke all on function public.tenali_verify_reviewer_proof(uuid,uuid,bytea) from public, tenali_runtime;
        grant execute on function public.tenali_verify_reviewer_proof(uuid,uuid,bytea) to tenali_runtime;
    """)


def downgrade():
    op.execute("""
        drop function public.tenali_verify_reviewer_proof(uuid,uuid,bytea);
        drop function public.tenali_reviewer_proof_context();
        drop function public.tenali_reviewer_proof_ready();
        drop function tenali_reviewer_private.matches(text,text,bytea);
        drop schema tenali_reviewer_private;
        drop index tenant_sessions_reviewer_lookup;
    """)
