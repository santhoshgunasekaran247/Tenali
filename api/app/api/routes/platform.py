import json
import secrets
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, Field
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from app.api.routes.auth import identity_db
from app.services.customer_security import ADMIN_COOKIE, ADMIN_CSRF, SHOP_COOKIE, check_write, ensure_csrf, expiry, set_cookies, verify_password
from app.services.tenant_auth import TenantAuth
from app.services.tenant_context import host_company, platform_host, SESSION_COOKIE
from app.services.tenant_security import Login, token_digest
from app.services.workspace_reset import WorkspaceReset
from app.services.federation_settings import FederationSettings, settings_for, save_settings
from app.services import platform_support as support
from app.services.platform_support import check_legacy_path, notify, permissions_for, require

router = APIRouter()


def platform_request(request: Request, db=Depends(identity_db)):
    if not platform_host(request) or host_company(db, request) or request.headers.get("X-Tenant-Slug"):
        raise HTTPException(403, "Platform administration is available only on the platform host")
    if request.cookies.get(SESSION_COOKIE):
        try:
            TenantAuth(db).identity(request.cookies[SESSION_COOKIE])
        except HTTPException as error:
            if error.status_code != 401:
                raise
        else:
            raise HTTPException(403, "Workspace accounts cannot access platform administration. Sign out of the workspace first.")
    if request.cookies.get(SHOP_COOKIE) and db.execute(text("""select 1 from shopper_sessions s
        join shopper_accounts a on a.id=s.shopper_id and a.company_id=s.company_id and a.is_active
        join companies c on c.id=s.company_id and c.is_active
        where s.token_hash=:token and s.expires_at>now()"""),
        {"token": token_digest(request.cookies[SHOP_COOKIE])}).first():
        raise HTTPException(403, "Shopper accounts cannot access platform administration. Sign out of the shopper account first.")
    check_write(request)


def admin_identity(request: Request, gate=Depends(platform_request), db=Depends(identity_db)):
    check_write(request, ADMIN_CSRF)
    row = db.execute(text("""select admin.id,admin.email,admin.display_name,admin.role from platform_sessions session
        join platform_admins admin on admin.id=session.admin_id and admin.is_active=true
        where session.token_hash=:token and session.expires_at>now()"""),
        {"token": token_digest(request.cookies.get(ADMIN_COOKIE, ""))}).mappings().first()
    if not row:
        raise HTTPException(401, "Platform administrator sign-in required")
    identity = dict(row)
    identity["permissions"] = permissions_for(db, identity["role"])
    check_legacy_path(identity, request.url.path, request.method)
    return identity


@router.get("/social-login")
def social_settings(identity=Depends(admin_identity), db=Depends(identity_db)):
    return settings_for(db)


@router.put("/social-login")
def update_social_settings(payload: FederationSettings, identity=Depends(admin_identity), db=Depends(identity_db)):
    return save_settings(db, payload, identity["id"])


@router.post("/login")
def login(payload: Login, request: Request, response: Response, gate=Depends(platform_request), db=Depends(identity_db)):
    TenantAuth(db).throttle("platform-login:" + (request.client.host if request.client else "unknown"), 15)
    row = db.execute(text("select * from platform_admins where email=:email"),
                     {"email": payload.email.strip().lower()}).mappings().first()
    verify_password(payload.password, row["password_hash"] if row and row["is_active"] else None)
    token = secrets.token_urlsafe(48)
    db.execute(text("delete from platform_sessions where expires_at<now()"))
    db.execute(text("insert into platform_sessions(token_hash,admin_id,expires_at) values(:token,:admin,:expires)"),
               {"token": token_digest(token), "admin": row["id"], "expires": expiry()})
    db.execute(text("insert into platform_audit(admin_id,action) values(:admin,'LOGIN')"), {"admin": row["id"]})
    db.commit()
    set_cookies(response, request, token, ADMIN_COOKIE, ADMIN_CSRF)
    return {"id": row["id"], "email": row["email"], "display_name": row["display_name"], "role": row["role"],
            "permissions": permissions_for(db, row["role"])}


@router.get("/session")
def session(request: Request, response: Response, identity=Depends(admin_identity)):
    ensure_csrf(response, request, ADMIN_CSRF)
    return identity


@router.post("/logout")
def logout(request: Request, response: Response, identity=Depends(admin_identity), db=Depends(identity_db)):
    db.execute(text("delete from platform_sessions where token_hash=:token"),
               {"token": token_digest(request.cookies.get(ADMIN_COOKIE, ""))})
    db.commit()
    response.delete_cookie(ADMIN_COOKIE, path="/")
    response.delete_cookie(ADMIN_CSRF, path="/")
    return {"signed_out": True}


@router.get("/workspaces")
def workspaces(offset: int = Query(0, ge=0), identity=Depends(admin_identity), db=Depends(identity_db)):
    return {"items": [dict(row) for row in db.execute(text("""select id,company_name,tenant_slug,is_active
        from companies order by company_name,id limit 50 offset :offset"""), {"offset": offset}).mappings()]}


class WorkspaceStatus(BaseModel):
    is_active: bool


@router.patch("/workspaces/{company_id}")
def workspace_status(company_id: UUID, payload: WorkspaceStatus, identity=Depends(admin_identity), db=Depends(identity_db)):
    row = db.execute(text("update companies set is_active=:active where id=:company returning id"),
                     {"company": company_id, "active": payload.is_active}).first()
    if not row:
        raise HTTPException(404, "Workspace not found")
    if not payload.is_active:
        db.execute(text("delete from tenant_sessions where company_id=:company"), {"company": company_id})
        db.execute(text("delete from shopper_sessions where company_id=:company"), {"company": company_id})
    db.execute(text("insert into platform_audit(admin_id,company_id,action) values(:admin,:company,:action)"),
               {"admin": identity["id"], "company": company_id, "action": "WORKSPACE_ENABLED" if payload.is_active else "WORKSPACE_DISABLED"})
    db.commit()
    return {"updated": True}


class WorkspaceConfirm(BaseModel):
    confirm_slug: str = Field(max_length=80)
    keep_parties: bool = False
    mode: Literal["full", "accounting_only"] = "full"
    reason: str = Field("", max_length=1000)
    # The workspace request ticket this approval answers; it is updated when the request is approved or rejected.
    ticket_id: UUID | None = None


class ApprovalDecision(BaseModel):
    confirm_slug: str = Field("", max_length=80)


ACTION_LABELS = {"start_from_scratch": "Start from scratch", "delete_workspace": "Delete workspace",
                 "remove_books": "Remove books (keep sales and purchases)"}
DONE_FOR_WORKSPACE = {
    "remove_books": "Your books have been removed. Sales, purchases, payments, stock and customers are unchanged. "
                    "You can open the books again from today in Company Setup → First-day setup.",
    "start_from_scratch": "Your workspace was started from scratch. Stock is now 0. Open the books again in "
                          "Company Setup → First-day setup before you start trading.",
}
APPROVAL_COLUMNS = """a.id,a.company_id,a.workspace_slug,a.workspace_name,a.action,a.options,a.reason,a.status,a.result,a.error,
    a.ticket_id,(select t.ticket_number from support_tickets t where t.id=a.ticket_id) as ticket_number,a.created_at,a.decided_at,a.requested_by,r.display_name as requested_by_name,d.display_name as decided_by_name"""


def _workspace(db, company_id: UUID, payload: WorkspaceConfirm) -> dict:
    row = db.execute(text("select id,tenant_slug,company_name,is_active from companies where id=:company"),
                     {"company": company_id}).mappings().first()
    if not row:
        raise HTTPException(404, "Workspace not found")
    if payload.confirm_slug.strip().lower() != row["tenant_slug"]:
        raise HTTPException(422, f"Type the workspace address {row['tenant_slug']} exactly to confirm")
    return dict(row)


def _approval(db, approval_id: UUID, lock: bool = False) -> dict:
    row = db.execute(text(f"""select {APPROVAL_COLUMNS} from platform_approvals a join platform_admins r on r.id=a.requested_by
        left join platform_admins d on d.id=a.decided_by where a.id=:id {'for update of a' if lock else ''}"""),
        {"id": approval_id}).mappings().first()
    if not row:
        raise HTTPException(404, "Approval request not found")
    return dict(row)


def _request_approval(db, identity: dict, company_id: UUID, action: str, payload: WorkspaceConfirm) -> dict:
    """Destructive workspace tools need two platform admins: this records the request; a different admin approves it."""
    require(identity, "workspaces.request_reset")
    workspace = _workspace(db, company_id, payload)
    if action == "delete_workspace" and workspace["is_active"]:
        raise HTTPException(422, "Disable the workspace before requesting deletion")
    options = {"mode": payload.mode, "keep_parties": payload.keep_parties} if action == "start_from_scratch" else {}
    ticket = None
    if payload.ticket_id:
        ticket = support.request_ticket(db, payload.ticket_id, company_id)
        expected = support.REQUEST_APPROVALS.get(ticket["request_kind"])
        if not expected or expected[0] != action or (expected[1] and expected[1] != payload.mode):
            raise HTTPException(422, f"{support.ticket_label(ticket)} asks for something else: {ticket['subject']}")
        if ticket["status"] not in {"open", "in_progress"}:
            raise HTTPException(409, f"{support.ticket_label(ticket)} is already {ticket['status']}")
    try:
        approval_id = db.execute(text("""insert into platform_approvals(company_id,workspace_slug,workspace_name,action,options,reason,
            requested_by,ticket_id) values(:company,:slug,:name,:action,cast(:options as jsonb),:reason,:admin,:ticket) returning id"""),
            {"company": company_id, "slug": workspace["tenant_slug"], "name": workspace["company_name"], "action": action,
             "options": json.dumps(options), "reason": payload.reason.strip(), "admin": identity["id"],
             "ticket": str(ticket["id"]) if ticket else None}).scalar_one()
    except IntegrityError:
        db.rollback()
        raise HTTPException(409, f"A {ACTION_LABELS[action].lower()} request for this workspace is already waiting for approval") from None
    db.execute(text("insert into platform_audit(admin_id,company_id,action) values(:admin,:company,:action)"),
               {"admin": identity["id"], "company": company_id, "action": f"{action.upper()}_REQUESTED"})
    scope = " (accounting only)" if options.get("mode") == "accounting_only" else ""
    notify(db, audience="platform", kind="approval", admin_id=str(identity["id"]), name=identity["display_name"],
           title=f"Approval needed: {ACTION_LABELS[action]}{scope} for {workspace['company_name']}",
           body=f"{identity['display_name']} asked for this. Another platform admin must approve it in Approvals."
           + (f" Reason: {payload.reason.strip()}" if payload.reason.strip() else ""))
    if ticket:
        support.update_request(db, ticket, f"{identity['display_name']} has sent this for approval. A second Tenali admin "
                               "must approve it before anything changes.", "in_progress", admin_id=str(identity["id"]))
    db.commit()
    return _approval(db, approval_id)


@router.post("/workspaces/{company_id}/start-from-scratch")
def workspace_start_from_scratch(company_id: UUID, payload: WorkspaceConfirm, identity=Depends(admin_identity),
                                 db=Depends(identity_db)):
    """Request emptying a workspace. Full: remove transactions, money accounts, contacts and the books. Accounting only:
    remove transactions, stock and the books but keep accounts, contacts and all setup. The catalog is always kept."""
    return _request_approval(db, identity, company_id, "start_from_scratch", payload)


@router.post("/workspaces/{company_id}/remove-books")
def workspace_remove_books(company_id: UUID, payload: WorkspaceConfirm, identity=Depends(admin_identity), db=Depends(identity_db)):
    """Request removing only the books: every voucher, ledger and books setting goes; sales, purchases, payments,
    stock, money accounts and contacts stay, and the workspace can open the books again from today."""
    return _request_approval(db, identity, company_id, "remove_books", payload)


@router.delete("/workspaces/{company_id}")
def workspace_delete(company_id: UUID, payload: WorkspaceConfirm, identity=Depends(admin_identity), db=Depends(identity_db)):
    return _request_approval(db, identity, company_id, "delete_workspace", payload)


@router.get("/approvals")
def approvals(identity=Depends(admin_identity), db=Depends(identity_db)):
    require(identity, "workspaces.view")
    return {"items": [dict(row) for row in db.execute(text(f"""select {APPROVAL_COLUMNS} from platform_approvals a
        join platform_admins r on r.id=a.requested_by left join platform_admins d on d.id=a.decided_by
        order by (a.status='pending') desc,a.created_at desc limit 100""")).mappings()]}


def _decide(db, approval: dict, identity: dict, status: str, result=None, error=None) -> None:
    db.execute(text("""update platform_approvals set status=:status,decided_by=:admin,decided_at=now(),
        result=cast(:result as jsonb),error=:error where id=:id"""),
        {"status": status, "admin": identity["id"], "id": approval["id"], "error": error,
         "result": json.dumps(result, default=str) if result is not None else None})


@router.post("/approvals/{approval_id}/approve")
def approve(approval_id: UUID, payload: ApprovalDecision, identity=Depends(admin_identity), db=Depends(identity_db)):
    require(identity, "workspaces.approve_reset")
    approval = _approval(db, approval_id, lock=True)
    if approval["status"] != "pending":
        raise HTTPException(409, "This request has already been decided")
    if str(approval["requested_by"]) == str(identity["id"]):
        raise HTTPException(403, "A different platform admin must approve this request")
    if payload.confirm_slug.strip().lower() != approval["workspace_slug"]:
        raise HTTPException(422, f"Type the workspace address {approval['workspace_slug']} exactly to approve")
    reset = WorkspaceReset(db, str(approval["company_id"]))
    try:
        if approval["action"] == "start_from_scratch":
            result = reset.start_from_scratch(keep_parties=bool(approval["options"].get("keep_parties")),
                                              mode=approval["options"].get("mode", "full"))
        elif approval["action"] == "remove_books":
            result = reset.remove_books()
        else:
            result = reset.delete_workspace()
    except HTTPException as failure:
        db.rollback()
        _decide(db, approval, identity, "failed", error=str(failure.detail))
        db.commit()
        raise
    _decide(db, approval, identity, "executed", result)
    db.execute(text("insert into platform_audit(admin_id,company_id,action) values(:admin,:company,:action)"),
               {"admin": identity["id"], "company": None if approval["action"] == "delete_workspace" else approval["company_id"],
                "action": f"{approval['action'].upper()}_APPROVED {approval['workspace_slug']}"})
    notify(db, audience="platform", kind="approval", admin_id=str(identity["id"]), name=identity["display_name"],
           title=f"Done: {ACTION_LABELS[approval['action']]} for {approval['workspace_name']}",
           body=f"Requested by {approval['requested_by_name']}, approved by {identity['display_name']}.")
    if approval["action"] in DONE_FOR_WORKSPACE:
        done = DONE_FOR_WORKSPACE[approval["action"]]
        ticket = support.get_ticket(db, approval["ticket_id"]) if approval["ticket_id"] else None
        if ticket:
            support.update_request(db, ticket, f"Approved by {identity['display_name']} and done. {done}", "resolved",
                                   admin_id=str(identity["id"]))
        else:
            notify(db, audience="tenant_admins", company_id=str(approval["company_id"]), kind="message", admin_id=str(identity["id"]),
                   name="Tenali team", title=f"The Tenali team finished: {ACTION_LABELS[approval['action']]}", body=done)
    db.commit()
    if approval["action"] == "delete_workspace":
        result.update(reset.purge_files())
        _decide(db, approval, identity, "executed", result)
        db.commit()
    return _approval(db, approval_id)


@router.post("/approvals/{approval_id}/reject")
def reject(approval_id: UUID, identity=Depends(admin_identity), db=Depends(identity_db)):
    approval = _approval(db, approval_id, lock=True)
    if approval["status"] != "pending":
        raise HTTPException(409, "This request has already been decided")
    own = str(approval["requested_by"]) == str(identity["id"])
    if not own:
        require(identity, "workspaces.approve_reset")
    _decide(db, approval, identity, "cancelled" if own else "rejected")
    if not own:
        notify(db, audience="platform", kind="approval", admin_id=str(identity["id"]), name=identity["display_name"],
               title=f"Rejected: {ACTION_LABELS[approval['action']]} for {approval['workspace_name']}",
               body=f"{identity['display_name']} rejected the request from {approval['requested_by_name']}.")
    if approval["ticket_id"]:
        support.update_request(db, support.get_ticket(db, approval["ticket_id"]),
                               "The approval was " + ("withdrawn" if own else f"rejected by {identity['display_name']}")
                               + ". Nothing was changed; the Tenali team will follow up on this request.", "open",
                               admin_id=str(identity["id"]))
    db.commit()
    return _approval(db, approval_id)
