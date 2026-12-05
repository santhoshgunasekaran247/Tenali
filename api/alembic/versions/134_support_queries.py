"""Split workspace queries (chat with the Tenali team) from platform tickets.

Queries are raised by workspace owners/admins (or start from a platform announcement) and are a simple chat that is
either open or closed; a closed query accepts no more messages. Tickets can only be raised by the platform team.
"""
from alembic import op

revision = "134_support_queries"
down_revision = "133_platform_support"
branch_labels = None
depends_on = None

QUERY_PERMISSIONS = {"admin": ("queries.view", "queries.reply", "queries.close"), "support": ("queries.view", "queries.reply")}


def upgrade():
    op.execute("""
        create table support_queries (
            id uuid primary key default gen_random_uuid(),
            query_number bigint generated always as identity (start with 1001) unique,
            company_id uuid not null references companies(id) on delete cascade,
            origin text not null default 'tenant' check(origin in ('tenant','announcement')),
            subject text not null check(length(subject) between 1 and 200),
            status text not null default 'open' check(status in ('open','closed')),
            created_by_user_id uuid,
            created_by_admin_id uuid references platform_admins(id),
            created_by_name text not null default '',
            closed_by_name text,
            closed_at timestamptz,
            created_at timestamptz not null default now(),
            updated_at timestamptz not null default now(),
            check((created_by_user_id is null)<>(created_by_admin_id is null)),
            check((status='closed')=(closed_at is not null))
        );
        create index support_queries_company on support_queries(company_id,updated_at desc);
        create index support_queries_recent on support_queries(updated_at desc);

        create table support_query_messages (
            id uuid primary key default gen_random_uuid(),
            query_id uuid not null references support_queries(id) on delete cascade,
            company_id uuid not null references companies(id) on delete cascade,
            author_kind text not null check(author_kind in ('tenant','platform','system')),
            author_user_id uuid,
            author_admin_id uuid references platform_admins(id),
            author_name text not null default '',
            body text not null check(length(body) between 1 and 5000),
            created_at timestamptz not null default now()
        );
        create index support_query_messages_query on support_query_messages(query_id,created_at);

        alter table notifications add column query_id uuid references support_queries(id) on delete cascade;

        -- Move tenant queries and announcements out of the ticket table, keeping their threads and notifications.
        create temporary table moved_queries on commit drop as
            select t.id as ticket_id, gen_random_uuid() as query_id, t.company_id, t.origin, t.subject, t.status,
                t.created_by_user_id, t.created_by_admin_id, t.created_by_name, t.created_at, t.updated_at
            from support_tickets t where t.origin<>'platform_ticket';
        insert into support_queries(id,company_id,origin,subject,status,created_by_user_id,created_by_admin_id,created_by_name,
                closed_by_name,closed_at,created_at,updated_at)
            select query_id,company_id,case when origin='announcement' then 'announcement' else 'tenant' end,subject,
                case when status in ('resolved','closed') then 'closed' else 'open' end,created_by_user_id,created_by_admin_id,
                created_by_name,case when status in ('resolved','closed') then '' end,
                case when status in ('resolved','closed') then updated_at end,created_at,updated_at
            from moved_queries order by created_at;
        insert into support_query_messages(query_id,company_id,author_kind,author_user_id,author_admin_id,author_name,body,created_at)
            select m.query_id,c.company_id,c.author_kind,c.author_user_id,c.author_admin_id,c.author_name,c.body,c.created_at
            from support_ticket_comments c join moved_queries m on m.ticket_id=c.ticket_id;
        update notifications n set query_id=m.query_id,ticket_id=null from moved_queries m where n.ticket_id=m.ticket_id;
        delete from support_tickets where origin<>'platform_ticket';

        alter table support_tickets drop constraint if exists support_tickets_origin_check;
        alter table support_tickets add constraint support_tickets_origin_check check(origin='platform_ticket');
        alter table support_tickets alter column origin set default 'platform_ticket';
        alter table support_tickets add constraint support_tickets_platform_only check(created_by_admin_id is not null);

        alter table support_queries enable row level security;
        alter table support_query_messages enable row level security;
        create policy support_queries_tenant on support_queries to tenali_runtime
            using(company_id=tenali_current_company()) with check(company_id=tenali_current_company());
        create policy support_query_messages_tenant on support_query_messages to tenali_runtime
            using(company_id=tenali_current_company()) with check(company_id=tenali_current_company());
        grant select on support_queries,support_query_messages to tenali_runtime;
    """)
    values = ",".join(f"('{role}','{permission}')" for role, permissions in QUERY_PERMISSIONS.items() for permission in permissions)
    op.execute(f"insert into platform_role_permissions(role,permission) values {values} on conflict do nothing")


def downgrade():
    op.execute("""
        delete from platform_role_permissions where permission like 'queries.%';
        alter table support_tickets drop constraint support_tickets_platform_only;
        alter table support_tickets drop constraint support_tickets_origin_check;
        alter table support_tickets alter column origin drop default;
        alter table support_tickets add constraint support_tickets_origin_check check(origin in ('tenant_query','platform_ticket','announcement'));
        alter table notifications drop column query_id;
        drop table support_query_messages; drop table support_queries;
    """)
