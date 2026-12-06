import { createContext,ReactNode,useContext,useEffect,useState } from "react";
import { Navigate,Outlet,useLocation } from "react-router-dom";
import { tenantApiOrigin,tenantBase,tenantFetch,tenantSlug } from "./tenantTransport";
import type { SiteTheme,StorefrontContent,StorefrontTemplate } from "../types";
import { PlatformHomePage } from "../pages/PlatformHomePage";
import { WorkspaceDraftProvider } from "./drafts";
import { WorkflowGuide } from "../components/WorkflowGuide";
import { PortalNavigation, TenaliLauncher } from "../components/PortalNavigation";
import { can, canSeePortalEntry, entryForPath } from "./portalNavigation";
import { applyHomeStore } from "./homeStore";
import { BooksChoiceGate, useLoadBooksStatus } from "../components/BooksChoiceGate";

export type Workspace={company_id:string;company_name:string;tenant_slug:string;role:'owner'|'admin'|'accountant'|'staff'|'viewer'};
export type Permission={view:boolean;create:boolean;update:boolean;delete:boolean};
export type Identity=Workspace&{user_id:string;email:string;display_name:string;authentication_method?:'social'|'password';nickname?:string;logo_url?:string;store_ids?:string[]|null;modules?:string[]|null;
  role_key?:string|null;role_name?:string|null;default_store_id?:string|null;permissions?:Record<string,Permission>};
export type PublicCompany={id:string;company_name:string;tenant_slug:string;logo_url?:string;nickname?:string;phone?:string;email?:string;site_theme:SiteTheme;storefront_template:StorefrontTemplate;storefront_content:StorefrontContent;storefront_enabled?:boolean;storefront_platform_allowed?:boolean};
type Session={user:Identity;workspaces:Workspace[]};

export async function authRequest<T>(path:string,options?:RequestInit):Promise<T>{
  const response=await tenantFetch('/api/auth'+path,{...options,headers:{'Content-Type':'application/json',...options?.headers}});
  let body:unknown;
  try{body=await response.json();}catch(failure){
    if(!(failure instanceof SyntaxError))throw failure;
    throw new Error(response.ok?'The authentication service returned an invalid response. Please try again.':`The authentication request failed (HTTP ${response.status}). The server returned an invalid response. Please try again.`);
  }
  if(!response.ok){
    const detail=body&&typeof body==='object'&&'detail' in body?body.detail:null;
    throw new Error(typeof detail==='string'?detail:Array.isArray(detail)?detail.map((entry:unknown)=>{
      const message=entry&&typeof entry==='object'&&'msg' in entry&&typeof entry.msg==='string'?entry.msg:'Invalid input';
      return message.replace('Value error, ','');
    }).join(' '):`Unable to complete this request (HTTP ${response.status}).`);
  }
  return body as T;
}

type AuthState={user:Identity|null;workspaces:Workspace[];storefront:PublicCompany|null;loading:boolean;error:string;refresh:()=>Promise<void>;
  login:(email:string,password:string,workspace?:string)=>Promise<Identity>;register:(payload:{company_name:string;slug:string;email:string;display_name:string;password:string})=>Promise<Identity>;
  logout:()=>Promise<void>;switchWorkspace:(id:string)=>Promise<void>};
const Context=createContext<AuthState|null>(null);

export function AuthProvider({children}:{children:ReactNode}){
  const [session,setSession]=useState<Session|null>(null);const[storefront,setStorefront]=useState<PublicCompany|null>(null);
  const [loading,setLoading]=useState(true);const[error,setError]=useState('');
  const refresh=async()=>{setLoading(true);setError('');try{
    const publicCompanyRequest=tenantFetch('/api/catalog/company').then(async response=>response.ok?await response.json() as PublicCompany:null).catch(()=>null);
    const response=await tenantFetch('/api/auth/session');
    if([401,403].includes(response.status)){setSession(null);setStorefront(await publicCompanyRequest);return;}
    if(!response.ok)throw new Error('Unable to connect to the workspace service.');
    const identity=await response.json() as Session;
    applyHomeStore(identity.user);
    setSession(identity);
    // The storefront comes only from the URL (/c/<slug>) or a verified tenant domain. Never infer it from the
    // signed-in user, or platform URLs would render workspace pages without the workspace path.
    setStorefront(await publicCompanyRequest);
  }catch(failure){setSession(null);setError(failure instanceof Error?failure.message:'Unable to connect.');}finally{setLoading(false);}};
  useEffect(()=>{void refresh();},[]);
  useEffect(()=>{
    const updateCompany=()=>{void tenantFetch('/api/catalog/company').then(async response=>{
      if(response.ok)setStorefront(await response.json() as PublicCompany);
    }).catch(()=>{});};
    window.addEventListener('company-updated',updateCompany);
    return ()=>window.removeEventListener('company-updated',updateCompany);
  },[]);
  const accept=(result:Session)=>{applyHomeStore(result.user);setSession(result);setError('');window.dispatchEvent(new Event('auth-updated'));};
  return <Context.Provider value={{user:session?.user||null,workspaces:session?.workspaces||[],storefront,loading,error,refresh,
    login:async(email,password,workspace)=>{const result=await authRequest<Session>('/login',{method:'POST',headers:workspace?{'X-Tenant-Slug':workspace}:{},body:JSON.stringify({email,password})});accept(result);return result.user;},
    register:async payload=>{const result=await authRequest<Session>('/register',{method:'POST',body:JSON.stringify(payload)});accept(result);return result.user;},
    logout:async()=>{await authRequest('/logout',{method:'POST'});setSession(null);window.dispatchEvent(new Event('auth-updated'));},
    switchWorkspace:async()=>{throw new Error('Each workspace requires its own login. Open the destination workspace and sign in.');},
  }}><WorkspaceDraftProvider key={session ? `${session.user.company_id}:${session.user.user_id}` : "anonymous"}>{children}</WorkspaceDraftProvider></Context.Provider>;
}

export function useAuth(){const context=useContext(Context);if(!context)throw new Error('AuthProvider missing');return context;}

/** What the signed-in member may do on one menu screen (see Users & Roles). */
export function usePermission(key:string):Permission{
  const {user}=useAuth();
  return {view:can(user,key,'view'),create:can(user,key,'create'),update:can(user,key,'update'),delete:can(user,key,'delete')};
}

const VIEW_ONLY_SCREENS=new Set(['dashboard','ai','acc_dashboard','acc_guide','ledgers','statements','reports','audit']);

function screenAccess(user:Identity,pathname:string){
  const entry=entryForPath(pathname);
  if(!entry?.key)return {blocked:false,readOnly:false,label:''};
  const blocked=!canSeePortalEntry(user,{...entry,ledger:false});
  const readOnly=!blocked&&Boolean(user.permissions)&&!VIEW_ONLY_SCREENS.has(entry.key)&&
    !(['create','update','delete'] as const).some(operation=>can(user,entry.key!,operation));
  return {blocked,readOnly,label:entry.label};
}

export function TenantRedirect({to}:{to:string}){
  useEffect(()=>{window.location.replace(to);},[to]);
  return <main className="loading">Opening workspace...</main>;
}

export function RequireWorkspace(){
  const auth=useAuth();const location=useLocation();
  useLoadBooksStatus(auth.loading?null:auth.user);
  if(auth.loading)return <main className="loading">Loading workspace...</main>;
  if(!auth.user)return <Navigate to="/login" replace state={{next:location.pathname+location.search}}/>;
  if(!auth.storefront&&!tenantBase()&&location.pathname!=="/portal/new-workspace")return <TenantRedirect to={`/c/${auth.user.tenant_slug}${location.pathname}${location.search}`}/>;
  if(auth.storefront&&auth.storefront.id!==auth.user.company_id&&tenantBase())return <TenantRedirect to={`/c/${auth.user.tenant_slug}${location.pathname}${location.search}`}/>;
  const portalHome = location.pathname.replace(/\/+$/, "") === "/portal";
  const access = screenAccess(auth.user, location.pathname);
  return <><WorkflowGuide/><div className={`portal-shell${portalHome ? " portal-shell-home" : ""}`}><aside><PortalNavigation/></aside>
    <div className="portal-content">{access.blocked
      ? <section className="ops-page" role="alert"><h1>You don't have access to {access.label}</h1>
          <p className="ops-copy-note">Your role ({auth.user.role_name || auth.user.role}) does not include this screen. Ask an administrator to give your role access in Users &amp; Roles.</p></section>
      : <>{access.readOnly ? <p className="ops-copy-note perm-readonly" role="status">You can look at {access.label} but not change anything here. Ask an administrator if you need to make changes.</p> : null}<BooksChoiceGate user={auth.user}><Outlet/></BooksChoiceGate></>}</div></div>
    {location.pathname !== "/portal/ai" ? <TenaliLauncher/> : null}</>;
}

export function StorefrontRoot({children}:{children:ReactNode}){
  const auth=useAuth();if(auth.loading)return <main className="loading">Loading...</main>;
  if(!auth.storefront&&!tenantBase()&&!tenantApiOrigin())return <PlatformHomePage/>;
  if(!auth.storefront)return auth.user?(tenantBase()?<Navigate to="/portal" replace/>:<TenantRedirect to={`/c/${auth.user.tenant_slug}/portal`}/>):<PlatformHomePage/>;
  return <>{children}</>;
}

export function CanonicalTenantUrl({children}:{children:ReactNode}){
  const auth=useAuth();
  const current=tenantSlug();
  const canonical=auth.user?.tenant_slug||auth.storefront?.tenant_slug;
  if(!auth.loading&&current&&canonical&&current!==canonical){
    const remaining=window.location.pathname.slice(tenantBase().length)||"/";
    return <TenantRedirect to={`/c/${canonical}${remaining}${window.location.search}${window.location.hash}`}/>;
  }
  return <>{children}</>;
}