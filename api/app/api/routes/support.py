from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from app.api.routes.auth import administrator, current_identity, identity_db
from app.api.routes.platform import admin_identity
from app.services import platform_support as support
from app.services.tenant_security import Registration, password_hash

platform_router = APIRouter()
tenant_router = APIRouter()

Status = Literal["open", "in_progress", "resolved", "closed"]
Group = Literal["support", "admin"]


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class Message(Strict):
    title: str = Field(min_length=1, max_length=200)
    body: str = Field("", max_length=5000)


class NewThread(Strict):
    subject: str = Field(min_length=1, max_length=200)
    body: str = Field(min_length=1, max_length=5000)


class Post(Strict):
    body: str = Field(min_length=1, max_length=5000)


class PlatformTicket(NewThread):
    company_id: UUID
    assigned_group: Group | None = "support"


class PlatformReply(Strict):
    body: str = Field("", max_length=5000)
    status: Status | None = None
    assigned_group: Group | None = None
    change_group: bool = False


class Broadcast(Message):
    company_ids: list[UUID] = Field(default_factory=list, max_length=500)
    all_workspaces: bool = False


class PlatformUserCreate(Strict):
    email: str = Field(max_length=254)
    display_name: str = Field(min_length=1, max_length=150)
    password: str = Field(min_length=12, max_length=128)
    role: Literal["admin", "support"]
    _email = field_validator("email")(Registration.clean_email.__func__)


class PlatformUserUpdate(Strict):
    display_name: str | None = Field(None, min_length=1, max_length=150)
    password: str | None = Field(None, min_length=12, max_length=128)
    role: Literal["owner", "admin", "support"] | None = None
    is_active: bool | None = None


class TenantRequest(Strict):
    kind: Literal["enable_books", "enable_ai", "enable_storefront", "remove_books", "start_from_scratch", "accounting_only"]
    note: str = Field("", max_length=2000)


class RolePermissions(Strict):
    permissions: list[str] = Field(max_length=100)


# -------------------------------------------------------------------------------------------- platform: notifications

@platform_router.get("/notifications")
def platform_notifications(unread: bool = False, identity=Depends(admin_identity), db=Depends(identity_db)):
    support.close_stale_queries(db)
    return support.platform_notifications(db, identity, unread)


@platform_router.post("/notifications/read")
def platform_read_all(identity=Depends(admin_identity), db=Depends(identity_db)):
    return support.platform_mark_read(db, identity)


@platform_router.post("/notifications/{notification_id}/read")
def platform_read(notification_id: UUID, identity=Depends(admin_identity), db=Depends(identity_db)):
    return support.platform_mark_read(db, identity, str(notification_id))


@platform_router.post("/broadcasts")
def platform_broadcast(payload: Broadcast, identity=Depends(admin_identity), db=Depends(identity_db)):
    support.require(identity, "notifications.broadcast")
    if not payload.all_workspaces and not payload.company_ids:
        raise HTTPException(422, "Choose one or more workspaces, or send to all workspaces")
    return support.broadcast(db, identity, None if payload.all_workspaces else payload.company_ids, payload.title, payload.body)


# -------------------------------------------------------------------------------------------------- platform: queries

@platform_router.get("/queries")
def platform_queries(status: Literal["open", "closed"] | None = None, company_id: UUID | None = None,
                     identity=Depends(admin_identity), db=Depends(identity_db)):
    support.close_stale_queries(db)
    support.require(identity, "queries.view")
    return {"items": support.list_queries(db, company_id, status)}


@platform_router.get("/queries/{query_id}")
def platform_query(query_id: UUID, identity=Depends(admin_identity), db=Depends(identity_db)):
    support.close_stale_queries(db)
    support.require(identity, "queries.view")
    return support.get_query(db, query_id)


@platform_router.post("/queries/{query_id}/messages")
def platform_query_message(query_id: UUID, payload: Post, identity=Depends(admin_identity), db=Depends(identity_db)):
    support.close_stale_queries(db)
    support.require(identity, "queries.reply")
    return support.platform_query_message(db, identity, query_id, payload.body)


@platform_router.post("/queries/{query_id}/close")
def platform_close_query(query_id: UUID, identity=Depends(admin_identity), db=Depends(identity_db)):
    support.close_stale_queries(db)
    support.require(identity, "queries.close")
    return support.close_query(db, query_id, name=identity["display_name"], admin_id=str(identity["id"]))


# -------------------------------------------------------------------------------------------------- platform: tickets

@platform_router.get("/tickets")
def platform_tickets(status: Status | None = None, group: Group | None = None, company_id: UUID | None = None,
                     identity=Depends(admin_identity), db=Depends(identity_db)):
    support.require(identity, "tickets.view")
    return {"items": support.list_tickets(db, company_id, status, group)}


@platform_router.get("/tickets/{ticket_id}")
def platform_ticket(ticket_id: UUID, identity=Depends(admin_identity), db=Depends(identity_db)):
    support.require(identity, "tickets.view")
    return support.get_ticket(db, ticket_id)


@platform_router.post("/tickets")
def platform_raise(payload: PlatformTicket, identity=Depends(admin_identity), db=Depends(identity_db)):
    support.require(identity, "tickets.create")
    return support.platform_raise_ticket(db, identity, payload.company_id, payload.subject, payload.body, payload.assigned_group)


@platform_router.post("/tickets/{ticket_id}/comments")
def platform_reply(ticket_id: UUID, payload: PlatformReply, identity=Depends(admin_identity), db=Depends(identity_db)):
    support.require(identity, "tickets.reply")
    return support.platform_update_ticket(db, identity, ticket_id, payload.body, payload.status, payload.assigned_group, payload.change_group)


# -------------------------------------------------------------------------------------------- platform: users & roles

USER_COLUMNS = "id,email,display_name,role,is_active,created_at"


def _owners(db) -> int:
    return db.execute(text("select count(*) from platform_admins where role='owner' and is_active")).scalar_one()


@platform_router.get("/users")
def platform_users(identity=Depends(admin_identity), db=Depends(identity_db)):
    support.require(identity, "users.view")
    return {"items": [dict(row) for row in db.execute(text(f"select {USER_COLUMNS} from platform_admins order by role,display_name")).mappings()]}


@platform_router.post("/users")
def create_platform_user(payload: PlatformUserCreate, identity=Depends(admin_identity), db=Depends(identity_db)):
    support.require(identity, "users.manage")
    try:
        row = db.execute(text(f"""insert into platform_admins(email,display_name,password_hash,role)
            values(:email,:name,:hash,:role) returning {USER_COLUMNS}"""),
            {"email": payload.email, "name": payload.display_name, "hash": password_hash(payload.password), "role": payload.role}).mappings().one()
    except IntegrityError:
        db.rollback()
        raise HTTPException(409, "A platform user with this email already exists") from None
    db.execute(text("insert into platform_audit(admin_id,action) values(:admin,:action)"),
               {"admin": identity["id"], "action": f"PLATFORM_USER_CREATED {payload.email} {payload.role}"})
    db.commit()
    return dict(row)


@platform_router.patch("/users/{user_id}")
def update_platform_user(user_id: UUID, payload: PlatformUserUpdate, identity=Depends(admin_identity), db=Depends(identity_db)):
    support.require(identity, "users.manage")
    target = db.execute(text("select id,role,is_active from platform_admins where id=:id for update"), {"id": user_id}).mappings().first()
    if not target:
        raise HTTPException(404, "Platform user not found")
    if (payload.role == "owner" or target["role"] == "owner") and identity["role"] != "owner":
        raise HTTPException(403, "Only the platform owner can grant or change the owner role")
    if str(user_id) == str(identity["id"]) and (payload.is_active is False or (payload.role and payload.role != identity["role"])):
        raise HTTPException(422, "You cannot disable yourself or change your own role")
    changes = payload.model_dump(exclude_none=True)
    if "password" in changes:
        changes["password_hash"] = password_hash(changes.pop("password"))
    if not changes:
        raise HTTPException(422, "Nothing to change")
    db.execute(text(f"update platform_admins set {','.join(f'{key}=:{key}' for key in changes)} where id=:id"), {**changes, "id": user_id})
    if _owners(db) < 1:
        db.rollback()
        raise HTTPException(422, "Keep at least one active platform owner")
    if payload.is_active is False or payload.password or payload.role:
        db.execute(text("delete from platform_sessions where admin_id=:id"), {"id": user_id})
    db.execute(text("insert into platform_audit(admin_id,action) values(:admin,:action)"),
               {"admin": identity["id"], "action": f"PLATFORM_USER_UPDATED {user_id} {sorted(changes)}"})
    db.commit()
    return dict(db.execute(text(f"select {USER_COLUMNS} from platform_admins where id=:id"), {"id": user_id}).mappings().one())


@platform_router.get("/roles")
def platform_roles(identity=Depends(admin_identity), db=Depends(identity_db)):
    support.require(identity, "users.view")
    return {"catalog": support.PERMISSION_CATALOG, "roles": {
        "owner": support.permissions_for(db, "owner"), "admin": support.permissions_for(db, "admin"),
        "support": support.permissions_for(db, "support")}}


@platform_router.put("/roles/{role}")
def update_platform_role(role: Literal["admin", "support"], payload: RolePermissions, identity=Depends(admin_identity),
                         db=Depends(identity_db)):
    support.require(identity, "users.manage")
    if identity["role"] != "owner":
        raise HTTPException(403, "Only the platform owner can change role permissions")
    unknown = set(payload.permissions) - set(support.ALL_PERMISSIONS)
    if unknown:
        raise HTTPException(422, "Unknown permissions: " + ", ".join(sorted(unknown)))
    db.execute(text("delete from platform_role_permissions where role=:role"), {"role": role})
    for permission in sorted(set(payload.permissions)):
        db.execute(text("insert into platform_role_permissions(role,permission) values(:role,:permission)"), {"role": role, "permission": permission})
    db.execute(text("insert into platform_audit(admin_id,action) values(:admin,:action)"),
               {"admin": identity["id"], "action": f"PLATFORM_ROLE_UPDATED {role}"})
    db.commit()
    return platform_roles(identity, db)


# ------------------------------------------------------------------------------------------- tenant: notifications

@tenant_router.get("/notifications")
def tenant_notifications(unread: bool = False, identity=Depends(current_identity), db=Depends(identity_db)):
    support.close_stale_queries(db)
    return support.tenant_notifications(db, identity, unread)


@tenant_router.post("/notifications/read")
def tenant_read_all(identity=Depends(current_identity), db=Depends(identity_db)):
    return support.tenant_mark_read(db, identity)


@tenant_router.post("/notifications/{notification_id}/read")
def tenant_read(notification_id: UUID, identity=Depends(current_identity), db=Depends(identity_db)):
    return support.tenant_mark_read(db, identity, str(notification_id))


@tenant_router.post("/notifications")
def tenant_post(payload: Message, identity=Depends(administrator), db=Depends(identity_db)):
    return support.tenant_post(db, identity, payload.title, payload.body)


@tenant_router.delete("/notifications/{notification_id}")
def tenant_delete(notification_id: UUID, identity=Depends(administrator), db=Depends(identity_db)):
    return support.tenant_delete(db, identity, str(notification_id))


# ------------------------------------------------------------------------------------------------- tenant: queries

@tenant_router.get("/queries")
def tenant_queries(status: Literal["open", "closed"] | None = None, identity=Depends(administrator), db=Depends(identity_db)):
    support.close_stale_queries(db)
    return {"items": support.list_queries(db, identity["company_id"], status)}


@tenant_router.post("/queries")
def tenant_raise_query(payload: NewThread, identity=Depends(administrator), db=Depends(identity_db)):
    return support.tenant_raise_query(db, identity, payload.subject, payload.body)


@tenant_router.get("/queries/{query_id}")
def tenant_query(query_id: UUID, identity=Depends(administrator), db=Depends(identity_db)):
    support.close_stale_queries(db)
    return support.get_query(db, query_id, identity["company_id"])


@tenant_router.post("/queries/{query_id}/messages")
def tenant_query_message(query_id: UUID, payload: Post, identity=Depends(administrator), db=Depends(identity_db)):
    support.close_stale_queries(db)
    return support.tenant_query_message(db, identity, query_id, payload.body)


@tenant_router.post("/queries/{query_id}/close")
def tenant_close_query(query_id: UUID, identity=Depends(administrator), db=Depends(identity_db)):
    support.close_stale_queries(db)
    return support.close_query(db, query_id, name=identity.get("display_name") or identity.get("email") or "",
                               company_id=identity["company_id"], user_id=str(identity["user_id"]))


# ------------------------------------------------------------------------------------------------- tenant: tickets

@tenant_router.get("/tickets")
def tenant_tickets(status: Status | None = None, identity=Depends(administrator), db=Depends(identity_db)):
    return {"items": support.list_tickets(db, identity["company_id"], status)}


@tenant_router.get("/tickets/{ticket_id}")
def tenant_ticket(ticket_id: UUID, identity=Depends(administrator), db=Depends(identity_db)):
    return support.get_ticket(db, ticket_id, identity["company_id"])


@tenant_router.post("/tickets/{ticket_id}/comments")
def tenant_reply(ticket_id: UUID, payload: Post, identity=Depends(administrator), db=Depends(identity_db)):
    return support.tenant_comment(db, identity, ticket_id, payload.body)


# ------------------------------------------------------------------------------------------------ tenant: requests

@tenant_router.get("/requests")
def tenant_requests(identity=Depends(administrator), db=Depends(identity_db)):
    """Requests this workspace has open with the Tenali team, keyed by kind."""
    return {"open": support.open_requests(db, identity["company_id"])}


@tenant_router.post("/requests")
def tenant_raise_request(payload: TenantRequest, identity=Depends(administrator), db=Depends(identity_db)):
    return support.tenant_request(db, identity, payload.kind, payload.note)
