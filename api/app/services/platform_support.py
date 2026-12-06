"""Platform roles, two-admin approvals, workspace queries, platform tickets and in-app notifications for the
Operations Portal and the Platform console.

* Queries are chats raised by workspace owners/admins (or started by a platform announcement). The Tenali team replies;
  either side can close a query, after which nobody can post and the workspace raises a new query instead.
* Tickets are raised by the platform team about one workspace; its owners/admins can read and comment on them.
* Request tickets are the one exception: a workspace owner/admin asks the Tenali team to switch on the books or AI,
  remove the books, or start from scratch. One request of each kind can be open at a time; the platform resolves it
  when it allows the feature or when a second platform admin approves the reset.

Visibility rules:
* Tenants only ever see rows with their own ``company_id``; query and ticket threads are per workspace.
* ``tenant_all`` notifications reach every member of the workspace; ``tenant_admins`` only owners and admins.
* ``platform`` notifications reach every platform user (owner, admin and support).
"""
from __future__ import annotations

from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.orm import Session

PLATFORM_ROLES = ("owner", "admin", "support")
# Menu -> functions. A permission is "<menu>.<function>"; the platform owner always holds all of them.
PERMISSION_CATALOG = {
    "workspaces": {"label": "Client administration", "functions": {
        "view": "See client workspaces", "manage": "Enable, disable and change workspace controls",
        "request_reset": "Request removing books, start from scratch or deletion", "approve_reset": "Approve another admin's request"}},
    "ai": {"label": "Tenali AI", "functions": {"view": "See AI settings and usage", "manage": "Change AI settings and limits"}},
    "authentication": {"label": "Authentication", "functions": {"view": "See sign-in settings", "manage": "Change sign-in settings"}},
    "policies": {"label": "Public policies", "functions": {"view": "See policies", "manage": "Edit and publish policies"}},
    "queries": {"label": "Workspace queries", "functions": {
        "view": "See all workspace queries", "reply": "Reply to queries", "close": "Close queries"}},
    "tickets": {"label": "Tickets", "functions": {
        "view": "See all tickets", "reply": "Comment and change status", "create": "Raise tickets for a workspace",
        "manage": "Assign tickets to a group"}},
    "notifications": {"label": "Notifications", "functions": {
        "view": "See platform notifications", "broadcast": "Send notifications to workspaces"}},
    "users": {"label": "Platform users & roles", "functions": {"view": "See platform users", "manage": "Add users and change roles"}},
}
ALL_PERMISSIONS = sorted(f"{menu}.{function}" for menu, spec in PERMISSION_CATALOG.items() for function in spec["functions"])
TICKET_STATUSES = ("open", "in_progress", "resolved", "closed")
STATUS_LABELS = {"open": "Open", "in_progress": "In progress", "resolved": "Resolved", "closed": "Closed"}
# Older platform routes are guarded by URL: reading needs "<menu>.view", changing needs "<menu>.manage".
LEGACY_PATH_MENUS = (("/social-login", "authentication"), ("/ai", "ai"), ("/workspaces", "workspaces"), ("/policies", "policies"))


def permissions_for(db: Session, role: str) -> list[str]:
    if role == "owner":
        return list(ALL_PERMISSIONS)
    return sorted(row[0] for row in db.execute(text("select permission from platform_role_permissions where role=:role"), {"role": role}))


def require(identity: dict, permission: str) -> None:
    if permission not in identity.get("permissions", ()):
        menu, function = permission.split(".")
        label = PERMISSION_CATALOG.get(menu, {}).get("functions", {}).get(function, permission)
        raise HTTPException(403, f"Your platform role ({identity.get('role')}) cannot do this: {label}")


def check_legacy_path(identity: dict, path: str, method: str) -> None:
    path = path.removeprefix("/api").removeprefix("/platform")
    for prefix, menu in LEGACY_PATH_MENUS:
        if path == prefix or path.startswith(prefix + "/"):
            require(identity, f"{menu}.view" if method in {"GET", "HEAD"} else f"{menu}.manage")
            return


# ---------------------------------------------------------------------------------------------------- notifications

def notify(db: Session, *, audience: str, title: str, body: str = "", company_id=None, kind: str = "message",
           ticket_id=None, query_id=None, user_id=None, admin_id=None, name: str = "") -> None:
    db.execute(text("""insert into notifications(company_id,audience,kind,title,body,ticket_id,query_id,created_by_user_id,
        created_by_admin_id,created_by_name) values(:company,:audience,:kind,:title,:body,:ticket,:query,:user,:admin,:name)"""),
        {"company": company_id, "audience": audience, "kind": kind, "title": title[:200], "body": body[:5000],
         "ticket": ticket_id, "query": query_id, "user": user_id, "admin": admin_id, "name": name[:150]})


def _tenant_filter(identity: dict) -> str:
    admins = identity.get("role") in {"owner", "admin"}
    return "n.company_id=:company and " + ("n.audience in ('tenant_all','tenant_admins')" if admins else "n.audience='tenant_all'")


def tenant_notifications(db: Session, identity: dict, unread_only: bool = False) -> dict:
    params = {"company": str(identity["company_id"]), "reader": str(identity["user_id"])}
    where = _tenant_filter(identity)
    read = "exists(select 1 from notification_reads r where r.notification_id=n.id and r.reader_kind='tenant' and r.reader_id=:reader)"
    items = db.execute(text(f"""select n.id,n.kind,n.title,n.body,n.ticket_id,t.ticket_number,n.query_id,q.query_number,
        n.created_by_name,n.created_at,(n.created_by_user_id is not null) as posted_by_workspace,{read} as is_read
        from notifications n left join support_tickets t on t.id=n.ticket_id left join support_queries q on q.id=n.query_id
        where {where} {'and not ' + read if unread_only else ''} order by n.created_at desc limit 100"""), params).mappings().all()
    unread = db.execute(text(f"select count(*) from notifications n where {where} and not {read}"), params).scalar_one()
    return {"items": [dict(row) for row in items], "unread": unread}


def tenant_mark_read(db: Session, identity: dict, notification_id=None) -> dict:
    params = {"company": str(identity["company_id"]), "reader": str(identity["user_id"]), "id": notification_id}
    db.execute(text(f"""insert into notification_reads(notification_id,company_id,reader_kind,reader_id)
        select n.id,n.company_id,'tenant',:reader from notifications n where {_tenant_filter(identity)}
        {'and n.id=:id' if notification_id else ''} on conflict do nothing"""), params)
    db.commit()
    return tenant_notifications(db, identity)


def tenant_post(db: Session, identity: dict, title: str, body: str) -> dict:
    notify(db, audience="tenant_all", company_id=str(identity["company_id"]), title=title, body=body,
           user_id=str(identity["user_id"]), name=identity.get("display_name") or "")
    db.commit()
    return tenant_notifications(db, identity)


def tenant_delete(db: Session, identity: dict, notification_id) -> dict:
    row = db.execute(text("""delete from notifications where id=:id and company_id=:company and audience='tenant_all'
        and created_by_user_id is not null returning id"""), {"id": notification_id, "company": str(identity["company_id"])}).first()
    if not row:
        raise HTTPException(404, "Only notices posted in this workspace can be deleted")
    db.commit()
    return tenant_notifications(db, identity)


def platform_notifications(db: Session, identity: dict, unread_only: bool = False) -> dict:
    params = {"reader": str(identity["id"])}
    read = "exists(select 1 from notification_reads r where r.notification_id=n.id and r.reader_kind='platform' and r.reader_id=:reader)"
    items = db.execute(text(f"""select n.id,n.kind,n.title,n.body,n.ticket_id,t.ticket_number,n.query_id,q.query_number,
        n.company_id,c.company_name,n.created_by_name,n.created_at,{read} as is_read from notifications n
        left join support_tickets t on t.id=n.ticket_id left join support_queries q on q.id=n.query_id
        left join companies c on c.id=n.company_id
        where n.audience='platform' {'and not ' + read if unread_only else ''} order by n.created_at desc limit 100"""), params).mappings().all()
    unread = db.execute(text(f"select count(*) from notifications n where n.audience='platform' and not {read}"), params).scalar_one()
    return {"items": [dict(row) for row in items], "unread": unread}


def platform_mark_read(db: Session, identity: dict, notification_id=None) -> dict:
    db.execute(text(f"""insert into notification_reads(notification_id,company_id,reader_kind,reader_id)
        select n.id,n.company_id,'platform',:reader from notifications n where n.audience='platform'
        {'and n.id=:id' if notification_id else ''} on conflict do nothing"""), {"reader": str(identity["id"]), "id": notification_id})
    db.commit()
    return platform_notifications(db, identity)


# ---------------------------------------------------------------------------------------------------------- queries

# An open query closes itself when the Tenali team spoke last and the workspace stays silent this long.
QUERY_IDLE_DAYS = 2
AUTO_CLOSER = "Tenali (automatic)"
QUERY_COLUMNS = f"""q.id,q.query_number,q.company_id,c.company_name,c.tenant_slug,q.origin,q.subject,q.status,q.created_by_name,
    (q.created_by_admin_id is not null) as started_by_platform,q.closed_by_name,q.closed_at,q.created_at,q.updated_at,
    (select count(*) from support_query_messages m where m.query_id=q.id and m.author_kind<>'system') as message_count,
    (select m.author_kind from support_query_messages m where m.query_id=q.id and m.author_kind<>'system'
        order by m.created_at desc,m.id desc limit 1) as last_from,
    case when q.status='open' and (select m.author_kind from support_query_messages m where m.query_id=q.id and m.author_kind<>'system'
        order by m.created_at desc,m.id desc limit 1)='platform'
      then (select max(m.created_at) from support_query_messages m where m.query_id=q.id and m.author_kind<>'system')
        + interval '{QUERY_IDLE_DAYS} days' end as auto_close_at"""


def query_label(query: dict) -> str:
    return f"Q-{query['query_number']}"



def close_stale_queries(db: Session) -> int:
    """Close open queries where the Tenali team spoke last and the workspace has not answered for two days.

    Runs whenever queries or notifications are read and from a periodic loop, so it works even after the API slept.
    ``skip locked`` keeps concurrent workers from closing the same query twice."""
    closed = db.execute(text(f"""with stale as (
            select q.id from support_queries q
            cross join lateral (select m.author_kind,m.created_at from support_query_messages m
                where m.query_id=q.id and m.author_kind<>'system' order by m.created_at desc,m.id desc limit 1) last
            where q.status='open' and last.author_kind='platform' and last.created_at < now()-interval '{QUERY_IDLE_DAYS} days'
            for update of q skip locked)
        update support_queries q set status='closed',closed_by_name=:name,closed_at=now(),updated_at=now()
        from stale where q.id=stale.id returning q.id,q.query_number,q.company_id,q.subject"""), {"name": AUTO_CLOSER}).mappings().all()
    for query in closed:
        _message(db, query, "system", f"Closed automatically: no reply from the workspace for {QUERY_IDLE_DAYS} days after the "
                 "Tenali team's last message. Raise a new query if you still need help.", AUTO_CLOSER)
        for audience in ("tenant_admins", "platform"):
            notify(db, audience=audience, company_id=str(query["company_id"]), kind="query", query_id=str(query["id"]),
                   title=f"{query_label(query)} was closed automatically after {QUERY_IDLE_DAYS} days without a reply: {query['subject']}",
                   name=AUTO_CLOSER)
    db.commit()
    return len(closed)


def list_queries(db: Session, company_id=None, status: str | None = None) -> list[dict]:
    clauses, params = [], {}
    if company_id:
        clauses.append("q.company_id=:company"); params["company"] = str(company_id)
    if status:
        clauses.append("q.status=:status"); params["status"] = status
    where = ("where " + " and ".join(clauses)) if clauses else ""
    return [dict(row) for row in db.execute(text(f"""select {QUERY_COLUMNS} from support_queries q
        join companies c on c.id=q.company_id {where} order by (q.status='open') desc,q.updated_at desc limit 200"""), params).mappings()]


def get_query(db: Session, query_id, company_id=None) -> dict:
    row = db.execute(text(f"""select {QUERY_COLUMNS} from support_queries q join companies c on c.id=q.company_id
        where q.id=:id {'and q.company_id=:company' if company_id else ''}"""),
        {"id": str(query_id), "company": str(company_id) if company_id else None}).mappings().first()
    if not row:
        raise HTTPException(404, "Query not found")
    query = dict(row)
    query["messages"] = [dict(item) for item in db.execute(text("""select id,author_kind,author_name,body,created_at
        from support_query_messages where query_id=:id order by created_at,id"""), {"id": str(query_id)}).mappings()]
    return query


def _message(db, query: dict, kind: str, body: str, name: str, user_id=None, admin_id=None) -> None:
    db.execute(text("""insert into support_query_messages(query_id,company_id,author_kind,author_user_id,author_admin_id,author_name,body)
        values(:query,:company,:kind,:user,:admin,:name,:body)"""),
        {"query": str(query["id"]), "company": str(query["company_id"]), "kind": kind, "user": user_id, "admin": admin_id,
         "name": name[:150], "body": body})
    db.execute(text("update support_queries set updated_at=now() where id=:id"), {"id": str(query["id"])})


def _create_query(db, *, company_id, origin, subject, body, name, user_id=None, admin_id=None) -> dict:
    query = dict(db.execute(text("""insert into support_queries(company_id,origin,subject,created_by_user_id,created_by_admin_id,
        created_by_name) values(:company,:origin,:subject,:user,:admin,:name) returning id,query_number,company_id"""),
        {"company": str(company_id), "origin": origin, "subject": subject, "user": user_id, "admin": admin_id,
         "name": name[:150]}).mappings().one())
    _message(db, query, "platform" if admin_id else "tenant", body, name, user_id, admin_id)
    return query


def _require_open(query: dict) -> None:
    if query["status"] == "closed":
        raise HTTPException(409, f"{query_label(query)} is closed. Raise a new query if you still need help.")


def _tenant_name(identity: dict) -> str:
    return identity.get("display_name") or identity.get("email") or ""


def tenant_raise_query(db: Session, identity: dict, subject: str, body: str) -> dict:
    name = _tenant_name(identity)
    query = _create_query(db, company_id=identity["company_id"], origin="tenant", subject=subject, body=body, name=name,
                          user_id=str(identity["user_id"]))
    notify(db, audience="platform", company_id=str(identity["company_id"]), kind="query", query_id=str(query["id"]),
           title=f"New query {query_label(query)} from {identity.get('company_name') or 'a workspace'}: {subject}", body=body,
           user_id=str(identity["user_id"]), name=name)
    db.commit()
    return get_query(db, query["id"], identity["company_id"])


def tenant_query_message(db: Session, identity: dict, query_id, body: str) -> dict:
    query = get_query(db, query_id, identity["company_id"])
    _require_open(query)
    name = _tenant_name(identity)
    _message(db, query, "tenant", body, name, user_id=str(identity["user_id"]))
    notify(db, audience="platform", company_id=str(query["company_id"]), kind="query", query_id=str(query_id),
           title=f"{query['company_name']} wrote on {query_label(query)}: {query['subject']}", body=body,
           user_id=str(identity["user_id"]), name=name)
    db.commit()
    return get_query(db, query_id, identity["company_id"])


def platform_query_message(db: Session, identity: dict, query_id, body: str) -> dict:
    query = get_query(db, query_id)
    _require_open(query)
    _message(db, query, "platform", body, identity["display_name"], admin_id=str(identity["id"]))
    notify(db, audience="tenant_admins", company_id=str(query["company_id"]), kind="query", query_id=str(query_id),
           title=f"Tenali team replied on {query_label(query)}: {query['subject']}", body=body,
           admin_id=str(identity["id"]), name="Tenali team")
    db.commit()
    return get_query(db, query_id)


def close_query(db: Session, query_id, *, name: str, company_id=None, user_id=None, admin_id=None) -> dict:
    """Close a query for good. ``company_id``/``user_id`` mean a workspace admin closed it; ``admin_id`` the Tenali team."""
    query = get_query(db, query_id, company_id)
    _require_open(query)
    db.execute(text("update support_queries set status='closed',closed_by_name=:name,closed_at=now(),updated_at=now() where id=:id"),
               {"name": name[:150], "id": str(query_id)})
    by_platform = admin_id is not None
    _message(db, query, "system", f"{'Tenali team' if by_platform else name} closed this query. No more messages can be added.", name)
    other_side = dict(audience="tenant_admins", name="Tenali team") if by_platform else dict(audience="platform", name=name)
    notify(db, company_id=str(query["company_id"]), kind="query", query_id=str(query_id), user_id=user_id, admin_id=admin_id,
           title=f"{query_label(query)} was closed by {'the Tenali team' if by_platform else query['company_name']}: {query['subject']}",
           **other_side)
    db.commit()
    return get_query(db, query_id, company_id)


# ---------------------------------------------------------------------------------------------------------- tickets

TICKET_COLUMNS = """t.id,t.ticket_number,t.company_id,c.company_name,c.tenant_slug,t.subject,t.status,t.assigned_group,
    t.origin,t.request_kind,t.created_by_name,t.created_at,t.updated_at,
    (select count(*) from support_ticket_comments m where m.ticket_id=t.id) as comment_count"""


def ticket_label(ticket: dict) -> str:
    return f"T-{ticket['ticket_number']}"


def list_tickets(db: Session, company_id=None, status: str | None = None, group: str | None = None) -> list[dict]:
    clauses, params = [], {}
    if company_id:
        clauses.append("t.company_id=:company"); params["company"] = str(company_id)
    if status:
        clauses.append("t.status=:status"); params["status"] = status
    if group:
        clauses.append("t.assigned_group=:group"); params["group"] = group
    where = ("where " + " and ".join(clauses)) if clauses else ""
    return [dict(row) for row in db.execute(text(f"""select {TICKET_COLUMNS} from support_tickets t
        join companies c on c.id=t.company_id {where} order by t.updated_at desc limit 200"""), params).mappings()]


def get_ticket(db: Session, ticket_id, company_id=None) -> dict:
    row = db.execute(text(f"""select {TICKET_COLUMNS} from support_tickets t join companies c on c.id=t.company_id
        where t.id=:id {'and t.company_id=:company' if company_id else ''}"""),
        {"id": str(ticket_id), "company": str(company_id) if company_id else None}).mappings().first()
    if not row:
        raise HTTPException(404, "Ticket not found")
    ticket = dict(row)
    ticket["comments"] = [dict(item) for item in db.execute(text("""select id,author_kind,author_name,body,created_at
        from support_ticket_comments where ticket_id=:id order by created_at,id"""), {"id": str(ticket_id)}).mappings()]
    return ticket


def _comment(db, ticket: dict, kind: str, body: str, name: str, user_id=None, admin_id=None) -> None:
    db.execute(text("""insert into support_ticket_comments(ticket_id,company_id,author_kind,author_user_id,author_admin_id,author_name,body)
        values(:ticket,:company,:kind,:user,:admin,:name,:body)"""),
        {"ticket": str(ticket["id"]), "company": str(ticket["company_id"]), "kind": kind, "user": user_id, "admin": admin_id,
         "name": name[:150], "body": body})
    db.execute(text("update support_tickets set updated_at=now() where id=:id"), {"id": str(ticket["id"])})


def tenant_comment(db: Session, identity: dict, ticket_id, body: str) -> dict:
    """Workspace owners/admins can add information to a ticket the Tenali team raised; status stays with the team."""
    ticket = get_ticket(db, ticket_id, identity["company_id"])
    if ticket["status"] == "closed":
        raise HTTPException(409, f"{ticket_label(ticket)} is closed")
    name = _tenant_name(identity)
    _comment(db, ticket, "tenant", body, name, user_id=str(identity["user_id"]))
    notify(db, audience="platform", company_id=str(identity["company_id"]), kind="ticket", ticket_id=str(ticket["id"]),
           title=f"{ticket['company_name']} commented on {ticket_label(ticket)}: {ticket['subject']}",
           body=body, user_id=str(identity["user_id"]), name=name)
    db.commit()
    return get_ticket(db, ticket_id, identity["company_id"])


def _set_status(db, ticket: dict, status: str, name: str) -> None:
    db.execute(text("update support_tickets set status=:status,updated_at=now() where id=:id"), {"status": status, "id": str(ticket["id"])})
    _comment(db, ticket, "system", f"{name} changed the status from {STATUS_LABELS[ticket['status']]} to {STATUS_LABELS[status]}.", name)


def platform_raise_ticket(db: Session, identity: dict, company_id, subject: str, body: str, group: str | None) -> dict:
    company = db.execute(text("select id,company_name from companies where id=:id"), {"id": str(company_id)}).mappings().first()
    if not company:
        raise HTTPException(404, "Workspace not found")
    row = db.execute(text("""insert into support_tickets(company_id,origin,subject,assigned_group,created_by_admin_id,created_by_name)
        values(:company,'platform_ticket',:subject,:group,:admin,:name) returning id,ticket_number,company_id"""),
        {"company": str(company_id), "subject": subject, "group": group, "admin": str(identity["id"]),
         "name": identity["display_name"][:150]}).mappings().one()
    ticket = dict(row)
    _comment(db, ticket, "platform", body, identity["display_name"], admin_id=str(identity["id"]))
    notify(db, audience="tenant_admins", company_id=str(company_id), kind="ticket", ticket_id=str(ticket["id"]),
           title=f"The Tenali team raised ticket {ticket_label(ticket)}: {subject}", body=body,
           admin_id=str(identity["id"]), name="Tenali team")
    notify(db, audience="platform", company_id=str(company_id), kind="ticket", ticket_id=str(ticket["id"]),
           title=f"{identity['display_name']} raised {ticket_label(ticket)} for {company['company_name']}"
           + (f" (assigned to {group})" if group else ""), body=subject, admin_id=str(identity["id"]), name=identity["display_name"])
    db.commit()
    return get_ticket(db, ticket["id"])


def platform_update_ticket(db: Session, identity: dict, ticket_id, body: str | None, status: str | None,
                           group: str | None, change_group: bool) -> dict:
    ticket = get_ticket(db, ticket_id)
    name = identity["display_name"]
    changes = []
    if body:
        _comment(db, ticket, "platform", body, name, admin_id=str(identity["id"]))
        changes.append("commented")
    if status and status != ticket["status"]:
        _set_status(db, ticket, status, name)
        changes.append(f"status is now {STATUS_LABELS[status]}")
    if change_group:
        require(identity, "tickets.manage")
    if change_group and group != ticket["assigned_group"]:
        db.execute(text("update support_tickets set assigned_group=:group,updated_at=now() where id=:id"), {"group": group, "id": str(ticket_id)})
        _comment(db, ticket, "system", f"{name} assigned this ticket to the {group or 'unassigned'} group.", name)
        notify(db, audience="platform", company_id=str(ticket["company_id"]), kind="ticket", ticket_id=str(ticket_id),
               title=f"{ticket_label(ticket)} assigned to {group or 'nobody'}: {ticket['subject']}", admin_id=str(identity["id"]), name=name)
    if not changes and not change_group:
        raise HTTPException(422, "Write a comment or change the status")
    if changes:
        notify(db, audience="tenant_admins", company_id=str(ticket["company_id"]), kind="ticket", ticket_id=str(ticket_id),
               title=f"Tenali team {' and '.join(changes)} on {ticket_label(ticket)}: {ticket['subject']}", body=body or "",
               admin_id=str(identity["id"]), name="Tenali team")
    db.commit()
    return get_ticket(db, ticket_id)


# Tenant request -> (ticket subject, what the workspace is asking for, what happens next).
REQUEST_KINDS = {
    "enable_books": ("Please switch on the books (accounting)",
                     "We would like to keep proper books: profit and loss, balance sheet, GST and day-end closing.",
                     "The Tenali team makes the books available; then an owner or admin opens them in First-day setup."),
    "enable_ai": ("Please switch on Tenali AI",
                  "We would like to use Tenali AI to ask questions, read bills and prepare entries for us to approve.",
                  "The Tenali team makes Tenali AI available; then an owner or admin switches it on in Company Setup."),
    "enable_storefront": ("Please switch on our online store",
                         "We would like customers to browse our products and order online from our own web address.",
                         "The Tenali team switches the online store on; then we design it, add our address and payments "
                         "in Company Setup."),
    "remove_books": ("Please remove our books (keep sales and purchases)",
                     "Stop the books for this workspace. Keep every sale, purchase, payment, stock and customer.",
                     "Two Tenali admins approve it. The books history is removed; the books can be opened again from today."),
    "start_from_scratch": ("Please start our workspace from scratch (full)",
                           "Remove every sale, purchase, payment, stock, money account and the books. Keep the catalog, "
                           "stores, team and website.",
                           "Two Tenali admins approve it. Stock becomes 0 and the books are opened again from First-day setup."),
    "accounting_only": ("Please clear our accounting (keep setup)",
                        "Remove every sale, purchase, payment, stock movement and the books. Keep the catalog, money "
                        "accounts, customers, suppliers and every setting.",
                        "Two Tenali admins approve it. Stock becomes 0 and the books are opened again from First-day setup."),
}
REQUEST_APPROVALS = {"remove_books": ("remove_books", None), "start_from_scratch": ("start_from_scratch", "full"),
                     "accounting_only": ("start_from_scratch", "accounting_only")}


def tenant_request(db: Session, identity: dict, kind: str, note: str = "") -> dict:
    """A workspace owner/admin asks the Tenali team for a change; the request is a ticket assigned to the admin group."""
    from sqlalchemy.exc import IntegrityError

    subject, asking, next_step = REQUEST_KINDS[kind]
    name = _tenant_name(identity)
    company = str(identity["company_id"])
    try:
        row = db.execute(text("""insert into support_tickets(company_id,origin,request_kind,subject,assigned_group,
            created_by_user_id,created_by_name) values(:company,'tenant_request',:kind,:subject,'admin',:user,:name)
            returning id,ticket_number,company_id"""), {"company": company, "kind": kind, "subject": subject,
            "user": str(identity["user_id"]), "name": name[:150]}).mappings().one()
    except IntegrityError:
        db.rollback()
        open_ticket = open_requests(db, company).get(kind)
        raise HTTPException(409, f"This request is already with the Tenali team"
                                 + (f" as T-{open_ticket['ticket_number']}" if open_ticket else "")) from None
    ticket = dict(row)
    details = asking + (f"\n\nNote from {name}: {note.strip()}" if note.strip() else "") + f"\n\nWhat happens next: {next_step}"
    _comment(db, ticket, "tenant", details, name, user_id=str(identity["user_id"]))
    company_name = db.execute(text("select company_name from companies where id=:id"), {"id": company}).scalar_one()
    notify(db, audience="platform", company_id=company, kind="ticket", ticket_id=str(ticket["id"]),
           title=f"{company_name} asks: {subject} ({ticket_label(ticket)})", body=details, user_id=str(identity["user_id"]), name=name)
    notify(db, audience="tenant_admins", company_id=company, kind="ticket", ticket_id=str(ticket["id"]),
           title=f"{name} sent a request to the Tenali team: {subject} ({ticket_label(ticket)})", body=next_step,
           user_id=str(identity["user_id"]), name=name)
    db.commit()
    return get_ticket(db, ticket["id"], company)


def open_requests(db: Session, company_id) -> dict:
    """The workspace's open request tickets, keyed by kind."""
    rows = db.execute(text("""select id,ticket_number,request_kind,status,created_at,created_by_name from support_tickets
        where company_id=:company and origin='tenant_request' and status in ('open','in_progress')"""),
        {"company": str(company_id)}).mappings()
    return {row["request_kind"]: dict(row) for row in rows}


def request_ticket(db: Session, ticket_id, company_id) -> dict:
    ticket = get_ticket(db, ticket_id, company_id)
    if ticket["origin"] != "tenant_request":
        raise HTTPException(422, f"{ticket_label(ticket)} is not a workspace request")
    return ticket


def update_request(db: Session, ticket: dict, body: str, status: str | None, admin_id=None, name: str = "Tenali team") -> None:
    """Comment on a request ticket from the platform side, optionally change its status, and tell the workspace."""
    _comment(db, ticket, "platform", body, name, admin_id=admin_id)
    if status and status != ticket["status"]:
        _set_status(db, ticket, status, name)
    notify(db, audience="tenant_admins", company_id=str(ticket["company_id"]), kind="ticket", ticket_id=str(ticket["id"]),
           title=f"Update on {ticket_label(ticket)}: {ticket['subject']}", body=body, admin_id=admin_id, name="Tenali team")


def resolve_requests(db: Session, company_id, kind: str, body: str, admin_id=None) -> None:
    for item in open_requests(db, company_id).values():
        if item["request_kind"] == kind:
            update_request(db, get_ticket(db, item["id"]), body, "resolved", admin_id=admin_id)


def broadcast(db: Session, identity: dict, company_ids: list | None, title: str, body: str) -> dict:
    """Send an announcement to workspace owners/admins. Each workspace gets its own query so it can reply in a chat."""
    if company_ids:
        companies = db.execute(text("select id from companies where id = any(cast(:ids as uuid[]))"),
                               {"ids": [str(value) for value in company_ids]}).scalars().all()
        if len(companies) != len(set(map(str, company_ids))):
            raise HTTPException(404, "One or more workspaces were not found")
    else:
        companies = db.execute(text("select id from companies where is_active")).scalars().all()
    for company in companies:
        query = _create_query(db, company_id=company, origin="announcement", subject=title, body=body,
                              name=identity["display_name"], admin_id=str(identity["id"]))
        notify(db, audience="tenant_admins", company_id=str(company), kind="announcement", query_id=str(query["id"]),
               title=title, body=body, admin_id=str(identity["id"]), name="Tenali team")
    db.commit()
    return {"sent_to": len(companies)}
