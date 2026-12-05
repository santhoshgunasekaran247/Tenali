"""Platform roles, two-admin approvals for destructive workspace tools, support tickets and notifications."""
from alembic import op

revision = "133_platform_support"
down_revision = "132_purchase_returns_merges"
branch_labels = None
depends_on = None

ADMIN_DEFAULTS = """workspaces.view workspaces.manage workspaces.request_reset workspaces.approve_reset ai.view ai.manage
authentication.view authentication.manage policies.view policies.manage tickets.view tickets.reply tickets.create
tickets.manage notifications.view notifications.broadcast users.view""".split()
SUPPORT_DEFAULTS = "workspaces.view ai.view authentication.view policies.view tickets.view tickets.reply notifications.view users.view".split()


def upgrade():
    op.execute("""
        alter table platform_admins add column if not exists role text not null default 'admin';
        alter table platform_admins add constraint platform_admins_role_check check(role in ('owner','admin','support'));
        alter table platform_admins add column if not exists created_at timestamptz not null default now();
        update platform_admins set role='owner' where lower(email)='santhoshgunasekaran2@gmail.com';

        create table platform_role_permissions (
            role text not null check(role in ('admin','support')),
            permission text not null check(permission ~ '^[a-z_]+\\.[a-z_]+$'),
            primary key(role,permission)
        );

        create table platform_approvals (
            id uuid primary key default gen_random_uuid(),
            company_id uuid not null,
            workspace_slug text not null,
            workspace_name text not null,
            action text not null check(action in ('start_from_scratch','delete_workspace')),
            options jsonb not null default '{}'::jsonb,
            reason text not null default '',
            requested_by uuid not null references platform_admins(id),
            decided_by uuid references platform_admins(id),
            status text not null default 'pending' check(status in ('pending','executed','rejected','cancelled','failed')),
            result jsonb,
            error text,
            created_at timestamptz not null default now(),
            decided_at timestamptz,
            check(decided_by is null or decided_by<>requested_by or status='cancelled')
        );
        create unique index platform_approvals_one_pending on platform_approvals(company_id,action) where status='pending';
        create index platform_approvals_recent on platform_approvals(created_at desc);

        create table support_tickets (
            id uuid primary key default gen_random_uuid(),
            ticket_number bigint generated always as identity (start with 1001) unique,
            company_id uuid not null references companies(id) on delete cascade,
            origin text not null check(origin in ('tenant_query','platform_ticket','announcement')),
            subject text not null check(length(subject) between 1 and 200),
            status text not null default 'open' check(status in ('open','in_progress','resolved','closed')),
            assigned_group text check(assigned_group in ('support','admin')),
            created_by_user_id uuid,
            created_by_admin_id uuid references platform_admins(id),
            created_by_name text not null default '',
            created_at timestamptz not null default now(),
            updated_at timestamptz not null default now(),
            check((created_by_user_id is null)<>(created_by_admin_id is null))
        );
        create index support_tickets_company on support_tickets(company_id,updated_at desc);
        create index support_tickets_recent on support_tickets(updated_at desc);

        create table support_ticket_comments (
            id uuid primary key default gen_random_uuid(),
            ticket_id uuid not null references support_tickets(id) on delete cascade,
            company_id uuid not null references companies(id) on delete cascade,
            author_kind text not null check(author_kind in ('tenant','platform','system')),
            author_user_id uuid,
            author_admin_id uuid references platform_admins(id),
            author_name text not null default '',
            body text not null check(length(body) between 1 and 5000),
            created_at timestamptz not null default now()
        );
        create index support_ticket_comments_ticket on support_ticket_comments(ticket_id,created_at);

        create table notifications (
            id uuid primary key default gen_random_uuid(),
            company_id uuid references companies(id) on delete cascade,
            audience text not null check(audience in ('tenant_all','tenant_admins','platform')),
            kind text not null default 'message' check(kind in ('message','ticket','query','announcement','approval')),
            title text not null check(length(title) between 1 and 200),
            body text not null default '' check(length(body)<=5000),
            ticket_id uuid references support_tickets(id) on delete cascade,
            created_by_user_id uuid,
            created_by_admin_id uuid references platform_admins(id),
            created_by_name text not null default '',
            created_at timestamptz not null default now(),
            check(audience='platform' or company_id is not null)
        );
        create index notifications_company on notifications(company_id,created_at desc);
        create index notifications_platform on notifications(created_at desc) where audience='platform';

        create table notification_reads (
            notification_id uuid not null references notifications(id) on delete cascade,
            company_id uuid references companies(id) on delete cascade,
            reader_kind text not null check(reader_kind in ('tenant','platform')),
            reader_id uuid not null,
            read_at timestamptz not null default now(),
            primary key(notification_id,reader_kind,reader_id)
        );
        create index notification_reads_reader on notification_reads(reader_kind,reader_id);

        alter table support_tickets enable row level security;
        alter table support_ticket_comments enable row level security;
        alter table notifications enable row level security;
        alter table notification_reads enable row level security;
        create policy support_tickets_tenant on support_tickets to tenali_runtime
            using(company_id=tenali_current_company()) with check(company_id=tenali_current_company());
        create policy support_ticket_comments_tenant on support_ticket_comments to tenali_runtime
            using(company_id=tenali_current_company()) with check(company_id=tenali_current_company());
        create policy notifications_tenant on notifications to tenali_runtime
            using(company_id=tenali_current_company() and audience<>'platform')
            with check(company_id=tenali_current_company() and audience<>'platform');
        create policy notification_reads_tenant on notification_reads to tenali_runtime
            using(company_id=tenali_current_company() and reader_kind='tenant')
            with check(company_id=tenali_current_company() and reader_kind='tenant');
        grant select on support_tickets,support_ticket_comments,notifications to tenali_runtime;
        grant select,insert on notification_reads to tenali_runtime;
    """)
    values = ",".join(f"('admin','{p}')" for p in ADMIN_DEFAULTS) + "," + ",".join(f"('support','{p}')" for p in SUPPORT_DEFAULTS)
    op.execute(f"insert into platform_role_permissions(role,permission) values {values}")


def downgrade():
    op.execute("""
        drop table notification_reads; drop table notifications; drop table support_ticket_comments;
        drop table support_tickets; drop table platform_approvals; drop table platform_role_permissions;
        alter table platform_admins drop column created_at; alter table platform_admins drop column role;
    """)
