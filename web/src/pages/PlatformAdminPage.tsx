import { FloatingAlert } from "../components/Notifications";
import { FormEvent, useEffect, useState } from "react";
import { createPortal } from "react-dom";
import { Link, Navigate, useLocation, useNavigate } from "react-router-dom";
import { ArrowLeft, Bell, Building2, CheckSquare, LifeBuoy, LogOut, MessagesSquare, ShieldCheck, Users } from "lucide-react";
import { accountRequest } from "../features/shop";
import { tenantBase, tenantFetch } from "../features/tenantTransport";
import { SocialLoginSettings } from "../components/SocialLoginSettings";
import { PolicyEditor } from "../components/PolicyEditor";
import { TenantRedirect, useAuth } from "../features/auth";
import { PlatformAISettings } from "../components/PlatformAISettings";
import { PlatformWorkspaceFeatures } from "../components/PlatformWorkspaceFeatures";
import { NotificationBell, NotificationsPanel, PlatformApprovals, PlatformBroadcast, PlatformUsers, QueriesPanel, TicketsPanel } from "../components/SupportCenter";

type Admin = { id: string; email: string; display_name: string; role: "owner" | "admin" | "support"; permissions: string[] };
type Workspace = { id: string; company_name: string; tenant_slug: string; is_active: boolean };
type ResetRequest = { workspace: Workspace; action: "start_from_scratch" | "delete_workspace"; mode: "full" | "accounting_only" | "books_only"; keep_parties: boolean; reason: string; confirm_slug: string };
type Section = "clients" | "ai" | "authentication" | "policies" | "queries" | "tickets" | "notifications" | "approvals" | "users";
const SECTIONS: Record<Section, { path: string; title: string; text: string; permission: string }> = {
  clients: { path: "/platform", title: "Client administration", text: "Manage client workspaces and their availability.", permission: "workspaces.view" },
  approvals: { path: "/platform/approvals", title: "Approvals", text: "Two-person approval for removing a workspace's books, starting it from scratch or deleting it.", permission: "workspaces.view" },
  queries: { path: "/platform/queries", title: "Queries", text: "Questions from workspace owners and admins. Reply in the chat; close a query when it is answered. A query closes automatically if the workspace does not answer your reply within 2 days.", permission: "queries.view" },
  tickets: { path: "/platform/tickets", title: "Tickets", text: "Tickets the Tenali team raises for a workspace, with comments and status.", permission: "tickets.view" },
  notifications: { path: "/platform/notifications", title: "Notifications", text: "Platform alerts and notifications sent to workspaces.", permission: "notifications.view" },
  ai: { path: "/platform/ai", title: "Tenali AI", text: "Configure AI availability and limits for every workspace.", permission: "ai.view" },
  authentication: { path: "/platform/authentication", title: "Authentication", text: "One secure sign-in configuration for every workspace and storefront.", permission: "authentication.view" },
  policies: { path: "/platform/policies", title: "Public policies", text: "Review and publish Tenali platform policies.", permission: "policies.view" },
  users: { path: "/platform/users", title: "Platform users", text: "Platform owner, admin and support accounts and what each role can do.", permission: "users.view" },
};
const ICONS: Record<Section, typeof Building2> = { clients: Building2, approvals: CheckSquare, queries: MessagesSquare, tickets: LifeBuoy, notifications: Bell, ai: ShieldCheck, authentication: ShieldCheck, policies: ShieldCheck, users: Users };

export function PlatformAdminPage() {
  const auth = useAuth();
  const location = useLocation();
  const navigate = useNavigate();
  const section = (Object.keys(SECTIONS) as Section[]).find(key => SECTIONS[key].path === location.pathname) || "clients";
  const [expandedWorkspace, setExpandedWorkspace] = useState("");
  const [admin, setAdmin] = useState<Admin | null>(null);
  // The bell lives in the site header, next to the Tenali logo, rather than in the page title area.
  const [headerSlot, setHeaderSlot] = useState<HTMLElement | null>(null);
  useEffect(() => setHeaderSlot(document.getElementById("header-platform-slot")), []);
  const [workspaces, setWorkspaces] = useState<Workspace[]>([]);
  const [offset, setOffset] = useState(0);
  const [form, setForm] = useState({ email: "", password: "" });
  const [reset, setReset] = useState<ResetRequest | null>(null);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const [busy, setBusy] = useState(false);
  const [checking, setChecking] = useState(true);
  const [denied, setDenied] = useState(false);
  const unavailable = !!tenantBase() || !!auth.user || !!auth.storefront || denied;
  const can = (permission: string) => !!admin?.permissions?.includes(permission);
  const refresh = async () => setWorkspaces((await accountRequest<{ items: Workspace[] }>(`/workspaces?offset=${section === "clients" ? offset : 0}`, undefined, "platform")).items);
  useEffect(() => {
    if (auth.loading) return;
    if (unavailable) { setChecking(false); return; }
    let active = true;
    tenantFetch("/api/platform/session", { headers: { "X-Tenant-Slug": "" } }).then(async response => {
      if (response.status === 401) return;
      if (response.status === 403) { if (active) setDenied(true); return; }
      const body = await response.json();
      if (!response.ok) throw new Error(body.detail || "Unable to load platform session");
      if (active) setAdmin(body);
    }).catch(failure => { if (active) setError(String(failure)); }).finally(() => { if (active) setChecking(false); });
    return () => { active = false; };
  }, [unavailable, auth.loading]);
  useEffect(() => {
    if (location.hash === "#social-login") navigate("/platform/authentication", { replace: true });
  }, [location.hash, navigate]);
  useEffect(() => {
    if (admin && can("workspaces.view") && ["clients", "tickets", "notifications"].includes(section)) void refresh().catch(failure => setError(String(failure)));
  }, [admin?.id, offset, section]);
  const submit = async (event: FormEvent) => {
    event.preventDefault(); setBusy(true); setError("");
    try { setAdmin(await accountRequest<Admin>("/login", { method: "POST", body: JSON.stringify(form) }, "platform")); setForm({ email: "", password: "" }); }
    catch (failure) { setError(String(failure)); } finally { setBusy(false); }
  };
  const sendReset = (event: FormEvent) => {
    event.preventDefault();
    if (!reset) return;
    const { workspace, action } = reset;
    const booksOnly = action === "start_from_scratch" && reset.mode === "books_only";
    const body = action === "start_from_scratch" && !booksOnly
      ? { confirm_slug: reset.confirm_slug, mode: reset.mode, keep_parties: reset.keep_parties, reason: reset.reason }
      : { confirm_slug: reset.confirm_slug, reason: reset.reason };
    const path = booksOnly ? `/workspaces/${workspace.id}/remove-books`
      : action === "start_from_scratch" ? `/workspaces/${workspace.id}/start-from-scratch` : `/workspaces/${workspace.id}`;
    setBusy(true); setError(""); setNotice("");
    void accountRequest(path, { method: action === "delete_workspace" ? "DELETE" : "POST", body: JSON.stringify(body) }, "platform")
      .then(() => { setReset(null); setNotice(`Request sent for ${workspace.company_name}. Nothing changes until a different platform admin approves it under Approvals.`); })
      .catch(failure => setError(String(failure))).finally(() => setBusy(false));
  };
  if (!auth.loading && auth.user) return tenantBase() ? <Navigate to="/portal" replace /> : <TenantRedirect to={`/c/${auth.user.tenant_slug}/portal`} />;
  if (!auth.loading && (tenantBase() || auth.storefront)) return <Navigate to="/" replace />;
  const current = SECTIONS[section];
  const roleLabel = admin?.role === "owner" ? "Platform owner" : admin?.role === "support" ? "Support" : "Admin";
  return <main className="platform-console"><header className="platform-console-header"><div><span className="platform-eyebrow">TENALI PLATFORM</span><h1>{current.title}</h1><p>{current.text}</p></div>
    <div className="platform-header-actions"><Link className="btn light" to="/"><ArrowLeft size={15} />Tenali home</Link></div></header>
    {admin && headerSlot ? createPortal(<NotificationBell scope="platform" />, headerSlot) : null}<div className="platform-console-body">
    {auth.loading ? <p>Checking access...</p> : unavailable ? <section className="settings-card" role="alert"><h2>Platform access restricted</h2><p>Tenant and shopper accounts cannot access platform administration. Use your Operations Portal for workspace tasks.</p>{auth.user ? <Link className="btn" to="/portal">Go to Operations Portal</Link> : <Link to="/login">Back to workspace sign-in</Link>}</section> : checking ? <p>Checking platform session...</p> : <>
      {error ? <FloatingAlert>{error}</FloatingAlert> : null}
      {!admin ? <form className="ops-form access-panel platform-login" onSubmit={submit}><ShieldCheck size={30}/><h2>Platform administrator sign-in</h2><p>Use your platform credentials. Client and shopper accounts cannot access this console.</p><label>Platform Email<input type="email" required autoComplete="username" value={form.email} onChange={event => setForm({ ...form, email: event.target.value })} /></label><label>Platform Password<input type="password" required maxLength={128} autoComplete="current-password" value={form.password} onChange={event => setForm({ ...form, password: event.target.value })} /></label><button className="btn" disabled={busy}>Sign In as Platform Administrator</button></form> : <div className="platform-layout">
        <aside className="platform-sidebar"><nav aria-label="Platform sections">{(Object.keys(SECTIONS) as Section[]).filter(key => can(SECTIONS[key].permission)).map(key => {
          const Icon = ICONS[key];
          return <Link key={key} to={SECTIONS[key].path} aria-current={section === key ? "page" : undefined}><Icon size={18}/>{SECTIONS[key].title}</Link>;
        })}</nav>
        <div className="platform-operator"><strong>{admin.display_name}</strong><span>{admin.email}</span><span className="platform-status">{roleLabel}</span><button className="ops-link-btn" disabled={busy} onClick={() => {
          setBusy(true); setError("");
          void accountRequest("/logout", { method: "POST" }, "platform").then(() => { setAdmin(null); setWorkspaces([]); })
            .catch(failure => setError(String(failure))).finally(() => setBusy(false));
        }}><LogOut size={15}/>Sign out</button></div></aside>
        <div className="platform-section">{!can(current.permission) ? <section className="settings-card" role="alert"><h2>Not available for your role</h2><p>Ask the platform owner if you need access to {current.title}.</p></section>
        : section === "ai" ? <PlatformAISettings key={admin.id} /> : section === "policies" ? <PolicyEditor key={admin.id} scope="platform" /> : section === "authentication" ? <SocialLoginSettings key={admin.id} />
        : section === "queries" ? <QueriesPanel key={admin.id} scope="platform" permissions={admin.permissions} />
        : section === "tickets" ? <TicketsPanel key={admin.id} scope="platform" permissions={admin.permissions} workspaces={workspaces} />
        : section === "notifications" ? <>{can("notifications.broadcast") ? <PlatformBroadcast workspaces={workspaces} /> : null}<NotificationsPanel key={admin.id} scope="platform" canPost={false} /></>
        : section === "approvals" ? <PlatformApprovals key={admin.id} adminId={admin.id} permissions={admin.permissions} />
        : section === "users" ? <PlatformUsers key={admin.id} admin={admin} />
        : <section aria-labelledby="platform-clients-heading">
        <div className="platform-section-title"><h2 id="platform-clients-heading">Client workspaces</h2><p>Disabling a client hides its storefront and revokes its staff and shopper sessions. A workspace must be disabled before it can be deleted. Remove books, start from scratch and delete need a second platform admin to approve under Approvals.</p></div>
        {notice ? <p className="social-caption" role="status">{notice} {notice.startsWith("Request sent") ? <Link to="/platform/approvals">Open Approvals</Link> : null}</p> : null}
        <div className="platform-client-list">{workspaces.map(workspace => <article key={workspace.id} className="platform-client-card"><div><h3>{workspace.company_name}</h3><p>{workspace.tenant_slug}</p></div><span className={`platform-status ${workspace.is_active ? "is-enabled" : ""}`}>{workspace.is_active ? "Active" : "Disabled"}</span>
        {can("workspaces.manage") ? <button disabled={busy} className="btn light" onClick={() => {
          setBusy(true); setError("");
          void accountRequest(`/workspaces/${workspace.id}`, { method: "PATCH", body: JSON.stringify({ is_active: !workspace.is_active }) }, "platform")
            .then(refresh).catch(failure => setError(String(failure))).finally(() => setBusy(false));
        }}>{workspace.is_active ? "Disable Workspace" : "Enable Workspace"}</button> : null}
        {can("workspaces.request_reset") ? <button type="button" disabled={busy} className="btn light" onClick={() => setReset({ workspace, action: "start_from_scratch", mode: "accounting_only", keep_parties: true, reason: "", confirm_slug: "" })}>Remove Books / Start From Scratch</button> : null}
        {can("workspaces.request_reset") && !workspace.is_active ? <button type="button" disabled={busy} className="btn light" onClick={() => setReset({ workspace, action: "delete_workspace", mode: "full", keep_parties: false, reason: "", confirm_slug: "" })}>Delete Workspace</button> : null}
        {can("ai.view") ? <button type="button" className="btn light" aria-expanded={expandedWorkspace === workspace.id} onClick={() => setExpandedWorkspace(expandedWorkspace === workspace.id ? "" : workspace.id)}>Feature controls</button> : null}
        {reset?.workspace.id === workspace.id ? <form className="ops-form platform-reset-form" onSubmit={sendReset}>
          <h4>{reset.action === "start_from_scratch" ? `Request: clear ${workspace.company_name}` : `Request: delete ${workspace.company_name} forever`}</h4>
          {reset.action === "start_from_scratch" ? <fieldset><legend>What to clear</legend>
            <label className="checkbox-label"><input type="radio" name="reset-mode" checked={reset.mode === "books_only"} onChange={() => setReset({ ...reset, mode: "books_only" })} />
              <span><strong>Books only.</strong> Remove the ledgers, vouchers, opening balances and day-end closings. Keep every sale, purchase, payment, stock, money account, customer, supplier and setting. The owner can open the books again later, starting from that day.</span></label>
            <label className="checkbox-label"><input type="radio" name="reset-mode" checked={reset.mode === "accounting_only"} onChange={() => setReset({ ...reset, mode: "accounting_only" })} />
              <span><strong>Accounting only.</strong> Remove every sale, purchase, payment, expense, stock movement and the books; set all stock to 0. Keep the catalog, money accounts, customers, suppliers, stores, team, domain, Razorpay, sign-in, shipping and store design.</span></label>
            <label className="checkbox-label"><input type="radio" name="reset-mode" checked={reset.mode === "full"} onChange={() => setReset({ ...reset, mode: "full" })} />
              <span><strong>Full.</strong> Also remove the money accounts{reset.keep_parties ? "" : ", customers and suppliers"}; the owner opens the books again from Company setup. Catalog, stores, team and website are kept.</span></label>
            {reset.mode === "full" ? <label className="checkbox-label"><input type="checkbox" checked={reset.keep_parties} onChange={event => setReset({ ...reset, keep_parties: event.target.checked })} />Keep customers and suppliers</label> : null}
          </fieldset> : <p className="social-caption">The workspace, its products, website, team, customers, every record and all uploaded images and files are removed and cannot be recovered.</p>}
          <label>Reason (shown to the approver)<input maxLength={500} value={reset.reason} onChange={event => setReset({ ...reset, reason: event.target.value })} /></label>
          <label>Type the workspace address "{workspace.tenant_slug}" to confirm<input required value={reset.confirm_slug} onChange={event => setReset({ ...reset, confirm_slug: event.target.value })} /></label>
          <p className="social-caption">This only sends a request. A different platform admin or the owner must approve it before anything is removed.</p>
          <div className="shop-actions"><button className="btn" disabled={busy || reset.confirm_slug !== workspace.tenant_slug}>Send for approval</button><button type="button" className="btn light" onClick={() => setReset(null)}>Cancel</button></div>
        </form> : null}
        {expandedWorkspace === workspace.id ? <PlatformWorkspaceFeatures key={workspace.id} companyId={workspace.id} /> : null}
        </article>)}</div>
        {!workspaces.length ? <p className="social-caption">No client workspaces on this page.</p> : null}
        <div className="shop-actions"><button disabled={offset === 0 || busy} onClick={() => setOffset(Math.max(0, offset - 50))}>Previous</button><button disabled={workspaces.length < 50 || busy} onClick={() => setOffset(offset + 50)}>Next</button></div>
        </section>}</div>
      </div>}
    </>}
  </div></main>;
}
