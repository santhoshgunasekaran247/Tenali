"""Platform roles, two-admin approvals, support tickets (tenant queries, platform tickets, announcements) and
in-app notifications for the Operations Portal and the Platform console.

Visibility rules:
* Tenants only ever see rows with their own ``company_id``; ticket threads are per workspace.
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
        "request_reset": "Request start from scratch or deletion", "approve_reset": "Approve another admin's request"}},
    "ai": {"label": "Tenali AI", "functions": {"view": "See AI settings and usage", "manage": "Change AI settings and limits"}},
    "authentication": {"label": "Authentication", "functions": {"view": "See sign-in settings", "manage": "Change sign-in settings"}},
    "policies": {"label": "Public policies", "functions": {"view": "See policies", "manage": "Edit and publish policies"}},
    "tickets": {"label": "Tickets & queries", "functions": {
        "view": "See all tickets and queries", "reply": "Reply and change status", "create": "Raise tickets for a workspace",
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
           ticket_id=None, user_id=None, admin_id=None, name: str = "") -> None:
    db.execute(text("""insert into notifications(company_id,audience,kind,title,body,ticket_id,created_by_user_id,
        created_by_admin_id,created_by_name) values(:company,:audience,:kind,:title,:body,:ticket,:user,:admin,:name)"""),
        {"company": company_id, "audience": audience, "kind": kind, "title": title[:200], "body": body[:5000],
         "ticket": ticket_id, "user": user_id, "admin": admin_id, "name": name[:150]})


def _tenant_filter(identity: dict) -> str:
    admins = identity.get("role") in {"owner", "admin"}
    return "n.company_id=:company and " + ("n.audience in ('tenant_all','tenant_admins')" if admins else "n.audience='tenant_all'")


def tenant_notifications(db: Session, identity: dict, unread_only: bool = False) -> dict:
    params = {"company": str(identity["company_id"]), "reader": str(identity["user_id"])}
    where = _tenant_filter(identity)
    read = "exists(select 1 from notification_reads r where r.notification_id=n.id and r.reader_kind='tenant' and r.reader_id=:reader)"
    items = db.execute(text(f"""select n.id,n.kind,n.title,n.body,n.ticket_id,t.ticket_number,n.created_by_name,n.created_at,
        (n.created_by_user_id is not null) as posted_by_workspace,{read} as is_read
        from notifications n left join support_tickets t on t.id=n.ticket_id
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
    items = db.execute(text(f"""select n.id,n.kind,n.title,n.body,n.ticket_id,t.ticket_number,n.company_id,c.company_name,
        n.created_by_name,n.created_at,{read} as is_read from notifications n
        left join support_tickets t on t.id=n.ticket_id left join companies c on c.id=n.company_id
        where n.audience='platform' {'and not ' + read if unread_only else ''} order by n.created_at desc limit 100"""), params).mappings().all()
    unread = db.execute(text(f"select count(*) from notifications n where n.audience='platform' and not {read}"), params).scalar_one()
    return {"items": [dict(row) for row in items], "unread": unread}


def platform_mark_read(db: Session, identity: dict, notification_id=None) -> dict:
    db.execute(text(f"""insert into notification_reads(notification_id,company_id,reader_kind,reader_id)
        select n.id,n.company_id,'platform',:reader from notifications n where n.audience='platform'
        {'and n.id=:id' if notification_id else ''} on conflict do nothing"""), {"reader": str(identity["id"]), "id": notification_id})
    db.commit()
    return platform_notifications(db, identity)


# ---------------------------------------------------------------------------------------------------------- tickets

TICKET_COLUMNS = """t.id,t.ticket_number,t.company_id,c.company_name,c.tenant_slug,t.origin,t.subject,t.status,t.assigned_group,
    t.created_by_name,(t.created_by_admin_id is not null) as raised_by_platform,t.created_at,t.updated_at,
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


def _create(db, *, company_id, origin, subject, body, group, name, user_id=None, admin_id=None) -> dict:
    row = db.execute(text("""insert into support_tickets(company_id,origin,subject,assigned_group,created_by_user_id,
        created_by_admin_id,created_by_name) values(:company,:origin,:subject,:group,:user,:admin,:name) returning id,ticket_number,company_id"""),
        {"company": str(company_id), "origin": origin, "subject": subject, "group": group, "user": user_id, "admin": admin_id,
         "name": name[:150]}).mappings().one()
    ticket = dict(row)
    _comment(db, ticket, "platform" if admin_id else "tenant", body, name, user_id, admin_id)
    return ticket


def tenant_raise_query(db: Session, identity: dict, subject: str, body: str) -> dict:
    name = identity.get("display_name") or identity.get("email") or ""
    ticket = _create(db, company_id=identity["company_id"], origin="tenant_query", subject=subject, body=body, group="support",
                     name=name, user_id=str(identity["user_id"]))
    notify(db, audience="platform", company_id=str(identity["company_id"]), kind="query", ticket_id=str(ticket["id"]),
           title=f"New query {ticket_label(ticket)} from {identity.get('company_name') or 'a workspace'}: {subject}", body=body,
           user_id=str(identity["user_id"]), name=name)
    notify(db, audience="tenant_admins", company_id=str(identity["company_id"]), kind="query", ticket_id=str(ticket["id"]),
           title=f"Query {ticket_label(ticket)} sent to the Tenali team: {subject}",
           body="You will be notified here when the Tenali team replies.", user_id=str(identity["user_id"]), name=name)
    db.commit()
    return get_ticket(db, ticket["id"], identity["company_id"])


def tenant_comment(db: Session, identity: dict, ticket_id, body: str, status: str | None = None) -> dict:
    ticket = get_ticket(db, ticket_id, identity["company_id"])
    name = identity.get("display_name") or identity.get("email") or ""
    if status and status != ticket["status"] and status not in {"open", "closed"}:
        raise HTTPException(422, "Workspaces can close a ticket or reopen it")
    if not body and not (status and status != ticket["status"]):
        raise HTTPException(422, "Write a reply or change the status")
    if body:
        _comment(db, ticket, "tenant", body, name, user_id=str(identity["user_id"]))
    if status and status != ticket["status"]:
        _set_status(db, ticket, status, name)
    notify(db, audience="platform", company_id=str(identity["company_id"]), kind="ticket", ticket_id=str(ticket["id"]),
           title=f"{ticket['company_name']} replied on {ticket_label(ticket)}: {ticket['subject']}"
           + (f" (now {STATUS_LABELS[status]})" if status and status != ticket["status"] else ""),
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
    ticket = _create(db, company_id=company_id, origin="platform_ticket", subject=subject, body=body, group=group,
                     name=identity["display_name"], admin_id=str(identity["id"]))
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
        changes.append("replied")
    if status and status != ticket["status"]:
        _set_status(db, ticket, status, name)
        changes.append(f"status is now {STATUS_LABELS[status]}")
    if change_group and group != ticket["assigned_group"]:
        require(identity, "tickets.manage")
        db.execute(text("update support_tickets set assigned_group=:group,updated_at=now() where id=:id"), {"group": group, "id": str(ticket_id)})
        _comment(db, ticket, "system", f"{name} assigned this ticket to the {group or 'unassigned'} group.", name)
        notify(db, audience="platform", company_id=str(ticket["company_id"]), kind="ticket", ticket_id=str(ticket_id),
               title=f"{ticket_label(ticket)} assigned to {group or 'nobody'}: {ticket['subject']}", admin_id=str(identity["id"]), name=name)
    if not changes and not change_group:
        raise HTTPException(422, "Write a reply or change the status")
    if changes:
        # The workspace owners and admins are the requestors/recipients of every tenant-facing ticket thread.
        notify(db, audience="tenant_admins", company_id=str(ticket["company_id"]), kind="ticket", ticket_id=str(ticket_id),
               title=f"Tenali team {' and '.join(changes)} on {ticket_label(ticket)}: {ticket['subject']}", body=body or "",
               admin_id=str(identity["id"]), name="Tenali team")
    db.commit()
    return get_ticket(db, ticket_id)


def broadcast(db: Session, identity: dict, company_ids: list | None, title: str, body: str) -> dict:
    if company_ids:
        companies = db.execute(text("select id from companies where id = any(cast(:ids as uuid[]))"),
                               {"ids": [str(value) for value in company_ids]}).scalars().all()
        if len(companies) != len(set(map(str, company_ids))):
            raise HTTPException(404, "One or more workspaces were not found")
    else:
        companies = db.execute(text("select id from companies where is_active")).scalars().all()
    for company in companies:
        ticket = _create(db, company_id=company, origin="announcement", subject=title, body=body, group=None,
                         name=identity["display_name"], admin_id=str(identity["id"]))
        notify(db, audience="tenant_admins", company_id=str(company), kind="announcement", ticket_id=str(ticket["id"]),
               title=title, body=body, admin_id=str(identity["id"]), name="Tenali team")
    db.commit()
    return {"sent_to": len(companies)}
