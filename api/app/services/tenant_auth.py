import secrets
import json
from datetime import datetime, timedelta, timezone

from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from app.services.tenant_security import PASSWORD_ITERATIONS, Registration, password_hash, password_matches, token_digest
from app.services.pagination import cursor_page, decode_cursor
from app.services.access import ACCOUNTANT_MODULES
from app.services import role_permissions


class TenantAuth:
    def __init__(self, db):
        self.db = db

    def audit(self,company_id:str,user_id:str,action:str,entity_id:str|None=None,details:dict|None=None):
        self.db.execute(text("""insert into audit_events(company_id,actor_user_id,action,entity_type,entity_id,new_value,source_type)
            values(:company,:user,:action,'tenant_access',:entity,cast(:details as jsonb),'authentication')"""),
            {'company':company_id,'user':user_id,'action':action,'entity':entity_id,'details':json.dumps(details or {})})

    def throttle(self, bucket: str, limit: int = 20):
        attempts = self.db.execute(text("""insert into tenant_auth_attempts(bucket) values(:bucket)
            on conflict(bucket) do update set attempts=case when tenant_auth_attempts.window_start<now()-interval '15 minutes' then 1 else tenant_auth_attempts.attempts+1 end,
            window_start=case when tenant_auth_attempts.window_start<now()-interval '15 minutes' then now() else tenant_auth_attempts.window_start end
            returning attempts"""), {"bucket": token_digest(bucket)}).scalar_one()
        self.db.commit()
        if attempts > limit:
            raise HTTPException(429, "Too many attempts. Please try again later.")

    def session(self, user_id: str, company_id: str):
        token = secrets.token_urlsafe(48)
        self.db.execute(text("delete from tenant_sessions where expires_at<now()"))
        self.db.execute(text("insert into tenant_sessions(token_hash,user_id,company_id,expires_at) values(:token,:user,:company,:expires)"),
                        {"token": token_digest(token), "user": user_id, "company": company_id, "expires": datetime.now(timezone.utc)+timedelta(hours=12)})
        self.db.commit()
        return token

    def identity(self, token: str | None):
        if not token:
            raise HTTPException(401, "Sign in to your workspace")
        row = self.db.execute(text("""select account.id as user_id,account.email,account.display_name,
            case when account.supabase_uid is not null and account.password_hash is null then 'social' else 'password' end as authentication_method,
            member.company_id,member.role,member.store_ids,member.modules,member.access_role_id,member.default_store_id,
            access_role.role_key,access_role.name as role_name,
            company.company_name,company.nickname,company.logo_url,company.tenant_slug
            from tenant_sessions session join tenant_users account on account.id=session.user_id and account.is_active=true
            join tenant_memberships member on member.user_id=account.id and member.company_id=session.company_id and member.is_active=true
            join companies company on company.id=member.company_id and company.is_active=true
            left join access_roles access_role on access_role.company_id=member.company_id and access_role.id=member.access_role_id
            where session.token_hash=:token and session.expires_at>now()"""), {"token": token_digest(token)}).mappings().first()
        if not row:
            raise HTTPException(401, "Your session has expired. Please sign in again.")
        return role_permissions.attach(self.db, dict(row))

    def memberships(self, user_id: str):
        return [dict(row) for row in self.db.execute(text("""select company.id as company_id,company.company_name,company.tenant_slug,member.role
            from tenant_memberships member join companies company on company.id=member.company_id and company.is_active=true
            where member.user_id=:user and member.is_active=true order by company.company_name"""), {"user": user_id}).mappings()]

    def register(self, payload: Registration):
        try:
            slug_taken=self.db.execute(text("""select 1 from companies company where company.tenant_slug=:slug
                union all select 1 from tenant_slug_aliases alias where alias.tenant_slug=:slug limit 1"""),{"slug":payload.slug}).first()
            if slug_taken:
                raise HTTPException(409,"Email or workspace address is already registered. Sign in if you already have an account.")
            company = self.db.execute(text("insert into companies(company_name,tenant_slug) values(:name,:slug) returning id"),
                                      {"name": payload.company_name, "slug": payload.slug}).scalar_one()
            self.seed_company_defaults(str(company))
            user = self.db.execute(text("insert into tenant_users(company_id,email,display_name,password_hash) values(:company,:email,:name,:hash) returning id"),
                                   {"company": company, "email": payload.email, "name": payload.display_name, "hash": password_hash(payload.password)}).scalar_one()
            self.db.execute(text("insert into tenant_memberships(company_id,user_id,role,access_role_id) values(:company,:user,'owner',(select id from access_roles where company_id=:company and role_key='owner'))"), {"company": company, "user": user})
            self.db.commit()
        except IntegrityError as error:
            self.db.rollback()
            raise HTTPException(409, "Email or workspace address is already registered. Sign in if you already have an account.") from error
        return self.session(str(user), str(company))

    def register_federated(self, company_name: str, slug: str, social: dict):
        try:
            taken = self.db.execute(text("""select 1 from companies where tenant_slug=:slug
                union all select 1 from tenant_slug_aliases where tenant_slug=:slug limit 1"""), {"slug": slug}).first()
            if taken:
                raise HTTPException(409, "This workspace address is already registered")
            company = self.db.execute(text("insert into companies(company_name,tenant_slug,email) values(:name,:slug,:email) returning id"),
                                      {"name": company_name, "slug": slug, "email": social["email"]}).scalar_one()
            self.seed_company_defaults(str(company))
            user = self.db.execute(text("""insert into tenant_users(company_id,email,display_name,supabase_uid)
                values(:company,:email,:name,:uid) returning id"""),
                {"company": company, "email": social["email"], "name": social["name"] or social["email"], "uid": social["uid"]}).scalar_one()
            self.db.execute(text("insert into tenant_memberships(company_id,user_id,role,access_role_id) values(:company,:user,'owner',(select id from access_roles where company_id=:company and role_key='owner'))"),
                            {"company": company, "user": user})
            self.audit(str(company), str(user), "WORKSPACE_CREATED_SOCIAL", str(company))
            self.db.commit()
        except IntegrityError as error:
            self.db.rollback()
            raise HTTPException(409, "This workspace address is already registered") from error
        return self.session(str(user), str(company))

    def login_federated(self, tenant_id: str, social: dict):
        row = self.db.execute(text("""select account.id from tenant_users account
            join tenant_memberships member on member.user_id=account.id and member.company_id=account.company_id and member.is_active
            join companies company on company.id=account.company_id and company.is_active
            where account.company_id=:company and account.supabase_uid=:uid and account.is_active"""),
            {"company": tenant_id, "uid": social["uid"]}).mappings().first()
        if not row:
            raise HTTPException(403, "This social account is not linked to this workspace. Use your staff password or contact the owner.")
        return self.session(str(row["id"]), tenant_id)

    def login(self, email: str, password: str, tenant_id: str | None = None):
        if not tenant_id:
            raise HTTPException(422, "Choose your workspace address before signing in")
        row = self.db.execute(text("select id,password_hash,is_active from tenant_users where company_id=:company and email=:email"), {"company": tenant_id, "email": email.strip().lower()}).mappings().first()
        if not row:
            password_matches(password, f"pbkdf2_sha256${PASSWORD_ITERATIONS}$AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=$AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=")
        if not row or not row["is_active"] or not row["password_hash"] or not password_matches(password, row["password_hash"]):
            raise HTTPException(401, "Email or password is incorrect")
        memberships = self.memberships(str(row["id"]))
        chosen = next((member for member in memberships if str(member["company_id"]) == tenant_id), None) if tenant_id else next(iter(memberships), None)
        if not chosen:
            raise HTTPException(403, "This account does not have access to this workspace")
        return self.session(str(row["id"]), str(chosen["company_id"]))

    def switch(self, identity: dict, company_id: str):
        raise HTTPException(403, "Each workspace requires its own login. Open the destination workspace and sign in.")

    def create_workspace(self,user_id:str,name:str,slug:str,password:str):
        try:
            slug_taken=self.db.execute(text("""select 1 from companies company where company.tenant_slug=:slug
                union all select 1 from tenant_slug_aliases alias where alias.tenant_slug=:slug limit 1"""),{"slug":slug}).first()
            if slug_taken:
                raise HTTPException(409,"This workspace address is already registered")
            account=self.db.execute(text('select email,display_name from tenant_users where id=:id and is_active=true'),{'id':user_id}).mappings().one()
            company=self.db.execute(text('insert into companies(company_name,tenant_slug) values(:name,:slug) returning id'),{'name':name,'slug':slug}).scalar_one()
            self.seed_company_defaults(str(company))
            new_user=self.db.execute(text('insert into tenant_users(company_id,email,display_name,password_hash) values(:company,:email,:name,:hash) returning id'),
                {'company':company,'email':account['email'],'name':account['display_name'],'hash':password_hash(password)}).scalar_one()
            self.db.execute(text("insert into tenant_memberships(company_id,user_id,role,access_role_id) values(:company,:user,'owner',(select id from access_roles where company_id=:company and role_key='owner'))"),{'company':company,'user':new_user})
            self.db.commit()
        except IntegrityError as error:
            self.db.rollback()
            raise HTTPException(409,'This workspace address is already registered') from error
        return self.session(str(new_user),str(company))

    def seed_company_defaults(self, company_id: str) -> None:
        """Every workspace starts with a default stock-holding store and the online-shopper customer party."""
        self.db.execute(text("""insert into stores(company_id,code,name,kind,holds_stock,is_default)
            select :company,'MAIN','Main store','offline',true,true
            where not exists (select 1 from stores where company_id=:company and is_default)"""), {"company": company_id})
        self.db.execute(text("""insert into parties(company_id,party_type,legal_name,system_role)
            select :company,'customer','Online shopper','online_shopper'
            where not exists (select 1 from parties where company_id=:company and system_role='online_shopper')"""), {"company": company_id})
        role_permissions.seed_roles(self.db, company_id)

    TEAM_COLUMNS = """account.id,account.email,account.display_name,member.role,member.is_active,member.store_ids,
            member.modules,member.access_role_id as role_id,member.default_store_id,
            coalesce(access_role.name,case member.role when 'staff' then 'Staff (old)' when 'viewer' then 'Read-only (old)'
                else initcap(member.role) end) as role_name,
            coalesce(access_role.role_key,member.role) as role_key"""
    TEAM_JOIN = """left join access_roles access_role on access_role.company_id=member.company_id
            and access_role.id=member.access_role_id"""

    def team(self, company_id: str):
        return [dict(row) for row in self.db.execute(text(f"""select {self.TEAM_COLUMNS}
            from tenant_memberships member join tenant_users account on account.id=member.user_id {self.TEAM_JOIN}
            where member.company_id=:company order by member.created_at"""), {"company": company_id}).mappings()]

    def team_page(self, company_id: str, page_size: int, cursor: str | None = None, search: str = "") -> dict:
        boundary = decode_cursor(cursor, ("created_at", "id"))
        params = {"company": company_id, "search": search, "limit": page_size + 1}
        condition = ""
        if boundary:
            condition = "and (member.created_at,account.id) > (cast(:created_at as timestamptz),cast(:id as uuid))"
            params.update(boundary)
        rows = self.db.execute(text(f"""select {self.TEAM_COLUMNS},member.created_at
            from tenant_memberships member join tenant_users account on account.id=member.user_id {self.TEAM_JOIN}
            where member.company_id=:company and (:search='' or strpos(lower(account.display_name),lower(:search))>0
                or strpos(lower(account.email),lower(:search))>0 or strpos(lower(member.role),lower(:search))>0
                or strpos(lower(coalesce(access_role.name,'')),lower(:search))>0)
            {condition} order by member.created_at,account.id limit :limit"""), params).mappings().all()
        page = cursor_page(rows, page_size, ("created_at", "id"))
        for item in page["items"]:
            del item["created_at"]
        return page

    def _resolve_role(self, company_id: str, role: str | None, role_id) -> tuple[str, str | None]:
        """Return (base role stored on the membership, access role id). Old 'staff'/'viewer' have no access role."""
        if role_id:
            chosen = role_permissions.role_by_id(self.db, company_id, str(role_id))
        elif role in {"staff", "viewer"}:
            return role, None
        else:
            role_permissions.seed_roles(self.db, company_id)
            chosen = role_permissions.role_by_key(self.db, company_id, role or "")
            if not chosen:
                raise HTTPException(422, "Choose a role for this person")
        if chosen["base_role"] == "owner":
            raise HTTPException(422, "A workspace has only one owner")
        return chosen["base_role"], str(chosen["id"])

    def _resolve_stores(self, company_id: str, base_role: str, store_ids, default_store_id):
        stores = [str(store) for store in store_ids] if store_ids else None
        if base_role in {"owner", "admin", "accountant"}:
            stores = None
        wanted = [*(stores or []), *([str(default_store_id)] if default_store_id else [])]
        if wanted:
            known = self.db.execute(text("select count(*) from stores where company_id=:company and id=any(cast(:ids as uuid[]))"),
                                    {"company": company_id, "ids": sorted(set(wanted))}).scalar_one()
            if known != len(set(wanted)):
                raise HTTPException(422, "Choose stores that belong to this workspace")
        home = str(default_store_id) if default_store_id else None
        if stores and home and home not in stores:
            raise HTTPException(422, "The home store must be one of the stores this person can use")
        if stores and not home:
            home = stores[0]
        return stores, home

    def add_member(self, company_id: str, payload, actor_id:str|None=None, *, return_team: bool = True):
        base_role, role_id = self._resolve_role(company_id, getattr(payload, "role", None), getattr(payload, "role_id", None))
        stores, home = self._resolve_stores(company_id, base_role, getattr(payload, "store_ids", None),
                                            getattr(payload, "default_store_id", None))
        try:
            user_id = self.db.execute(text("insert into tenant_users(company_id,email,display_name,password_hash) values(:company,:email,:name,:password) returning id"),
                                      {"company": company_id, "email": payload.email, "name": payload.display_name.strip(), "password": password_hash(payload.password)}).scalar_one()
            self.db.execute(text("""insert into tenant_memberships(company_id,user_id,role,modules,access_role_id,store_ids,default_store_id)
                values(:company,:user,:role,cast(:modules as text[]),:role_id,cast(:stores as uuid[]),:home)"""),
                {"company": company_id, "user": user_id, "role": base_role, "role_id": role_id, "stores": stores, "home": home,
                 "modules": list(ACCOUNTANT_MODULES) if base_role == "accountant" else None})
            if actor_id:self.audit(company_id,actor_id,'TEAM_MEMBER_CREATED',str(user_id),{'role':base_role,'role_id':role_id})
            self.db.commit()
        except IntegrityError as error:
            self.db.rollback()
            raise HTTPException(409, "This email is already registered in this workspace.") from error
        return self.team(company_id) if return_team else []

    def update_member(self, company_id: str, user_id: str, role: str | None, active: bool, actor_id:str|None=None, store_ids=None, modules=None, *, return_team: bool = True, role_id=None, default_store_id=None):
        existing = self.db.execute(text("select role from tenant_memberships where company_id=:company and user_id=:user for update"), {"company": company_id, "user": user_id}).scalar_one_or_none()
        if not existing:
            raise HTTPException(404, "Team member not found")
        if existing == "owner":
            raise HTTPException(422, "The workspace owner cannot be changed through team administration")
        base_role, access_role_id = self._resolve_role(company_id, role, role_id)
        stores, home = self._resolve_stores(company_id, base_role, store_ids, default_store_id)
        if base_role == "accountant":
            modules = list(ACCOUNTANT_MODULES)
        elif access_role_id:
            modules = None
        self.db.execute(text("""update tenant_memberships set role=:role,is_active=:active,store_ids=cast(:stores as uuid[]),
            modules=cast(:modules as text[]),access_role_id=:role_id,default_store_id=:home
            where company_id=:company and user_id=:user"""),
                        {"role": base_role, "active": active, "company": company_id, "user": user_id, "role_id": access_role_id,
                         "stores": stores, "home": home,
                         "modules": list(modules) if modules and base_role not in {"owner", "admin"} else None})
        self.db.execute(text("delete from tenant_sessions where company_id=:company and user_id=:user"), {"company": company_id, "user": user_id})
        if actor_id:self.audit(company_id,actor_id,'TEAM_ACCESS_CHANGED',user_id,{'previous_role':existing,'role':base_role,'role_id':access_role_id,'is_active':active})
        self.db.commit()
        return self.team(company_id) if return_team else []