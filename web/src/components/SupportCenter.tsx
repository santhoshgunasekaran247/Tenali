import { FormEvent, useCallback, useEffect, useRef, useState } from "react";
import { Link, useNavigate, useSearchParams } from "react-router-dom";
import { Bell, CheckCheck, Send, Trash2 } from "lucide-react";
import { FloatingAlert } from "./Notifications";
import { accountRequest } from "../features/shop";
import { tenantFetch } from "../features/tenantTransport";
import { useDismissOutside } from "../features/useDismissOutside";

export type Scope = "tenant" | "platform";
export type NotificationItem = {
  id: string; kind: string; title: string; body: string; ticket_id: string | null; ticket_number: number | null;
  created_by_name: string; created_at: string; is_read: boolean; posted_by_workspace?: boolean; company_name?: string | null;
};
type NotificationList = { items: NotificationItem[]; unread: number };
export type Ticket = {
  id: string; ticket_number: number; company_id: string; company_name: string; tenant_slug: string; origin: string; subject: string;
  status: TicketStatus; assigned_group: "support" | "admin" | null; created_by_name: string; raised_by_platform: boolean;
  created_at: string; updated_at: string; comment_count: number;
  comments?: Array<{ id: string; author_kind: "tenant" | "platform" | "system"; author_name: string; body: string; created_at: string }>;
};
type TicketStatus = "open" | "in_progress" | "resolved" | "closed";
export const STATUS_LABELS: Record<TicketStatus, string> = { open: "Open", in_progress: "In progress", resolved: "Resolved", closed: "Closed" };
const ORIGIN_LABELS: Record<string, string> = { tenant_query: "Query", platform_ticket: "Ticket", announcement: "Announcement" };
export const NOTIFICATIONS_CHANGED = "tenali:notifications-changed";

export async function supportRequest<T>(scope: Scope, path: string, init?: RequestInit): Promise<T> {
  if (scope === "platform") return accountRequest<T>(path, init, "platform");
  const response = await tenantFetch(`/api/company/support${path}`, { ...init, headers: { "Content-Type": "application/json", ...init?.headers } });
  const body = await response.json().catch(() => ({}));
  if (!response.ok) {
    const detail = (body as { detail?: unknown }).detail;
    throw new Error(typeof detail === "string" ? detail : Array.isArray(detail) ? detail.map(item => item?.msg ?? String(item)).join("; ") : `Request failed (${response.status})`);
  }
  return body as T;
}

const when = (value: string) => new Date(value).toLocaleString("en-IN", { dateStyle: "medium", timeStyle: "short" });
const ticketHref = (scope: Scope, id: string) => scope === "platform" ? `/platform/tickets?ticket=${id}` : `/portal/support?ticket=${id}`;
const changed = () => window.dispatchEvent(new Event(NOTIFICATIONS_CHANGED));

/** Bell with the unread count. Used only in the Operations Portal header and the Platform console. */
export function NotificationBell({ scope }: { scope: Scope }) {
  const [data, setData] = useState<NotificationList>({ items: [], unread: 0 });
  const menu = useRef<HTMLDetailsElement>(null);
  const navigate = useNavigate();
  useDismissOutside(menu, () => { if (menu.current) menu.current.open = false; });
  const load = useCallback(() => supportRequest<NotificationList>(scope, "/notifications?unread=true").then(setData).catch(() => undefined), [scope]);
  useEffect(() => {
    void load();
    const timer = window.setInterval(() => { if (document.visibilityState === "visible") void load(); }, 60000);
    window.addEventListener("focus", load); window.addEventListener(NOTIFICATIONS_CHANGED, load);
    return () => { window.clearInterval(timer); window.removeEventListener("focus", load); window.removeEventListener(NOTIFICATIONS_CHANGED, load); };
  }, [load]);
  const open = async (item: NotificationItem) => {
    if (menu.current) menu.current.open = false;
    setData(await supportRequest<NotificationList>(scope, `/notifications/${item.id}/read`, { method: "POST" }).then(() =>
      supportRequest<NotificationList>(scope, "/notifications?unread=true")).catch(() => data));
    changed();
    navigate(item.ticket_id ? ticketHref(scope, item.ticket_id) : scope === "platform" ? "/platform/notifications" : "/portal/notifications");
  };
  const all = scope === "platform" ? "/platform/notifications" : "/portal/notifications";
  return <details ref={menu} className="notification-bell">
    <summary aria-label={data.unread ? `Notifications, ${data.unread} unread` : "Notifications"}><Bell size={18} />
      {data.unread ? <span className="notification-badge">{data.unread > 99 ? "99+" : data.unread}</span> : null}</summary>
    <div className="notification-panel">
      <div className="notification-panel-head"><strong>Unread notifications</strong>
        {data.unread ? <button type="button" className="ops-link-btn" onClick={() => void supportRequest<NotificationList>(scope, "/notifications/read", { method: "POST" })
          .then(() => { setData({ items: [], unread: 0 }); changed(); })}><CheckCheck size={14} />Mark all read</button> : null}</div>
      {data.items.length ? <ul>{data.items.slice(0, 8).map(item => <li key={item.id}><button type="button" onClick={() => void open(item)}>
        <strong>{item.title}</strong>{item.body ? <span>{item.body.slice(0, 140)}</span> : null}
        <small>{item.company_name ? `${item.company_name} · ` : ""}{when(item.created_at)}</small></button></li>)}</ul>
        : <p className="social-caption">You are all caught up.</p>}
      <Link to={all} onClick={() => { if (menu.current) menu.current.open = false; }}>See all notifications</Link>
    </div>
  </details>;
}

/** Full notification list. Workspace owners/admins can post notices to their team and delete them. */
export function NotificationsPanel({ scope, canPost }: { scope: Scope; canPost: boolean }) {
  const [data, setData] = useState<NotificationList>({ items: [], unread: 0 });
  const [form, setForm] = useState({ title: "", body: "" });
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const run = (work: Promise<NotificationList>) => { setBusy(true); setError(""); return work.then(result => { setData(result); changed(); }).catch(failure => setError(String(failure instanceof Error ? failure.message : failure))).finally(() => setBusy(false)); };
  useEffect(() => { void run(supportRequest<NotificationList>(scope, "/notifications")); }, [scope]);
  const post = (event: FormEvent) => {
    event.preventDefault();
    void run(supportRequest<NotificationList>(scope, "/notifications", { method: "POST", body: JSON.stringify(form) })).then(() => setForm({ title: "", body: "" }));
  };
  return <section className="ops-card support-panel" aria-labelledby={`${scope}-notifications-heading`}>
    {error ? <FloatingAlert>{error}</FloatingAlert> : null}
    <div className="support-panel-head"><h2 id={`${scope}-notifications-heading`}>Notifications</h2>
      <button type="button" className="btn light" disabled={busy || !data.unread} onClick={() => void run(supportRequest<NotificationList>(scope, "/notifications/read", { method: "POST" }))}><CheckCheck size={15} />Mark all read ({data.unread})</button></div>
    {canPost && scope === "tenant" ? <form className="ops-form support-compose" onSubmit={post}>
      <h3>Post a notice to your team</h3><p className="social-caption">Everyone in this workspace sees it under the bell in the Operations Portal.</p>
      <label>Title<input required maxLength={200} value={form.title} onChange={event => setForm({ ...form, title: event.target.value })} /></label>
      <label>Message<textarea maxLength={5000} rows={3} value={form.body} onChange={event => setForm({ ...form, body: event.target.value })} /></label>
      <button className="btn" disabled={busy}><Send size={15} />Post notice</button></form> : null}
    <ul className="support-list">{data.items.map(item => <li key={item.id} className={item.is_read ? "" : "is-unread"}>
      <div><strong>{item.title}</strong>{item.body ? <p>{item.body}</p> : null}
        <small>{item.company_name ? `${item.company_name} · ` : ""}{item.created_by_name ? `${item.created_by_name} · ` : ""}{when(item.created_at)}</small></div>
      <div className="support-list-actions">
        {item.ticket_id ? <Link className="btn light" to={ticketHref(scope, item.ticket_id)}>Open {item.ticket_number ? `T-${item.ticket_number}` : "thread"}</Link> : null}
        {!item.is_read ? <button type="button" className="btn light" disabled={busy} onClick={() => void run(supportRequest<NotificationList>(scope, `/notifications/${item.id}/read`, { method: "POST" }).then(() => supportRequest<NotificationList>(scope, "/notifications")))}>Mark read</button> : null}
        {canPost && scope === "tenant" && item.posted_by_workspace ? <button type="button" className="btn light" disabled={busy} aria-label={`Delete ${item.title}`} onClick={() => {
          if (window.confirm(`Delete the notice "${item.title}" for everyone?`)) void run(supportRequest<NotificationList>(scope, `/notifications/${item.id}`, { method: "DELETE" }));
        }}><Trash2 size={15} />Delete</button> : null}
      </div></li>)}</ul>
    {!data.items.length ? <p className="social-caption">No notifications yet.</p> : null}
  </section>;
}

type Workspace = { id: string; company_name: string; tenant_slug: string };

/** Ticket list and thread. Tenants see only their own workspace's tickets; the platform sees all. */
export function TicketsPanel({ scope, permissions = [], workspaces = [] }: { scope: Scope; permissions?: string[]; workspaces?: Workspace[] }) {
  const [params, setParams] = useSearchParams();
  const selected = params.get("ticket") || "";
  const [filter, setFilter] = useState<"" | TicketStatus>("");
  const [items, setItems] = useState<Ticket[]>([]);
  const [ticket, setTicket] = useState<Ticket | null>(null);
  const [reply, setReply] = useState({ body: "", status: "" });
  const [raise, setRaise] = useState({ subject: "", body: "", company_id: "", assigned_group: "support" });
  const [raising, setRaising] = useState(false);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const can = (permission: string) => scope === "tenant" || permissions.includes(permission);
  const fail = (failure: unknown) => setError(failure instanceof Error ? failure.message : String(failure));
  const loadList = useCallback(() => supportRequest<{ items: Ticket[] }>(scope, `/tickets${filter ? `?status=${filter}` : ""}`).then(result => setItems(result.items)).catch(fail), [scope, filter]);
  useEffect(() => { void loadList(); }, [loadList]);
  useEffect(() => {
    if (!selected) { setTicket(null); return; }
    void supportRequest<Ticket>(scope, `/tickets/${selected}`).then(setTicket).catch(fail);
  }, [scope, selected]);
  const select = (id: string) => { const next = new URLSearchParams(params); if (id) next.set("ticket", id); else next.delete("ticket"); setParams(next); };
  const act = async (work: () => Promise<Ticket>) => {
    setBusy(true); setError("");
    try { const result = await work(); setTicket(result); setReply({ body: "", status: "" }); await loadList(); changed(); return result; }
    catch (failure) { fail(failure); return null; } finally { setBusy(false); }
  };
  const submitReply = (event: FormEvent) => {
    event.preventDefault();
    if (!ticket) return;
    void act(() => supportRequest<Ticket>(scope, `/tickets/${ticket.id}/comments`, { method: "POST", body: JSON.stringify({ body: reply.body, ...(reply.status ? { status: reply.status } : {}) }) }));
  };
  const submitRaise = (event: FormEvent) => {
    event.preventDefault();
    const body = scope === "tenant" ? { subject: raise.subject, body: raise.body }
      : { subject: raise.subject, body: raise.body, company_id: raise.company_id, assigned_group: raise.assigned_group || null };
    void act(() => supportRequest<Ticket>(scope, "/tickets", { method: "POST", body: JSON.stringify(body) })).then(result => {
      if (result) { setRaising(false); setRaise({ subject: "", body: "", company_id: "", assigned_group: "support" }); select(result.id); }
    });
  };
  const statusChoices: TicketStatus[] = scope === "tenant" ? (ticket?.status === "closed" ? ["open"] : ["closed"]) : ["open", "in_progress", "resolved", "closed"];
  return <section className="support-tickets" aria-label="Tickets">
    {error ? <FloatingAlert>{error}</FloatingAlert> : null}
    <div className="support-panel-head">
      <label className="support-filter">Status<select value={filter} onChange={event => setFilter(event.target.value as "" | TicketStatus)}><option value="">All</option>
        {(Object.keys(STATUS_LABELS) as TicketStatus[]).map(status => <option key={status} value={status}>{STATUS_LABELS[status]}</option>)}</select></label>
      {can("tickets.create") ? <button type="button" className="btn" onClick={() => setRaising(!raising)}>{scope === "tenant" ? "Ask the Tenali team" : "Raise a ticket"}</button> : null}
    </div>
    {raising ? <form className="ops-form ops-card support-compose" onSubmit={submitRaise}>
      <h3>{scope === "tenant" ? "New query for the Tenali team" : "New ticket for a workspace"}</h3>
      {scope === "platform" ? <><label>Workspace<select required value={raise.company_id} onChange={event => setRaise({ ...raise, company_id: event.target.value })}>
        <option value="">Choose a workspace</option>{workspaces.map(workspace => <option key={workspace.id} value={workspace.id}>{workspace.company_name} ({workspace.tenant_slug})</option>)}</select></label>
        <label>Assign to<select value={raise.assigned_group} onChange={event => setRaise({ ...raise, assigned_group: event.target.value })}><option value="support">Support group</option><option value="admin">Admin group</option></select></label></> : null}
      <label>Subject<input required maxLength={200} value={raise.subject} onChange={event => setRaise({ ...raise, subject: event.target.value })} /></label>
      <label>Details<textarea required maxLength={5000} rows={4} value={raise.body} onChange={event => setRaise({ ...raise, body: event.target.value })} /></label>
      <p className="social-caption">{scope === "tenant" ? "Every Tenali support, admin and owner user is notified. Replies appear here and under the bell." : "The workspace owners and admins are notified and can reply in the thread."}</p>
      <div className="shop-actions"><button className="btn" disabled={busy}><Send size={15} />Send</button><button type="button" className="btn light" onClick={() => setRaising(false)}>Cancel</button></div>
    </form> : null}
    <div className="support-layout">
      <ul className="support-list support-ticket-list">{items.map(item => <li key={item.id} className={item.id === selected ? "is-selected" : ""}>
        <button type="button" onClick={() => select(item.id)}>
          <strong>T-{item.ticket_number} · {item.subject}</strong>
          <small>{ORIGIN_LABELS[item.origin]}{scope === "platform" ? ` · ${item.company_name}` : ""}{item.assigned_group ? ` · ${item.assigned_group} group` : ""} · {when(item.updated_at)}</small>
          <span className={`platform-status ticket-${item.status}`}>{STATUS_LABELS[item.status]}</span>
        </button></li>)}
        {!items.length ? <li><p className="social-caption">No tickets{filter ? " with this status" : " yet"}.</p></li> : null}</ul>
      {ticket ? <article className="ops-card support-thread" aria-label={`Ticket T-${ticket.ticket_number}`}>
        <header><h3>T-{ticket.ticket_number} · {ticket.subject}</h3>
          <p className="social-caption">{ORIGIN_LABELS[ticket.origin]} · {ticket.company_name} · raised by {ticket.raised_by_platform ? `${ticket.created_by_name} (Tenali team)` : ticket.created_by_name} · <span className={`platform-status ticket-${ticket.status}`}>{STATUS_LABELS[ticket.status]}</span>
            {ticket.assigned_group ? ` · ${ticket.assigned_group} group` : ""}</p>
          {scope === "platform" && can("tickets.manage") ? <label className="support-filter">Assigned group<select value={ticket.assigned_group || ""} disabled={busy}
            onChange={event => void act(() => supportRequest<Ticket>(scope, `/tickets/${ticket.id}/comments`, { method: "POST", body: JSON.stringify({ assigned_group: event.target.value || null, change_group: true }) }))}>
            <option value="">Unassigned</option><option value="support">Support</option><option value="admin">Admin</option></select></label> : null}
        </header>
        <ol className="support-comments">{(ticket.comments || []).map(comment => <li key={comment.id} className={`comment-${comment.author_kind}`}>
          <small>{comment.author_kind === "system" ? "Update" : comment.author_kind === "platform" ? `${comment.author_name} · Tenali team` : comment.author_name} · {when(comment.created_at)}</small>
          <p>{comment.body}</p></li>)}</ol>
        {can("tickets.reply") ? <form className="ops-form support-compose" onSubmit={submitReply}>
          <label>Reply<textarea maxLength={5000} rows={3} value={reply.body} onChange={event => setReply({ ...reply, body: event.target.value })} /></label>
          <label>Change status<select value={reply.status} onChange={event => setReply({ ...reply, status: event.target.value })}><option value="">Keep {STATUS_LABELS[ticket.status]}</option>
            {statusChoices.filter(status => status !== ticket.status).map(status => <option key={status} value={status}>{scope === "tenant" && status === "open" ? "Reopen" : STATUS_LABELS[status]}</option>)}</select></label>
          <button className="btn" disabled={busy || (!reply.body.trim() && !reply.status)}><Send size={15} />Send</button>
        </form> : <p className="social-caption">Your role can read tickets but not reply.</p>}
      </article> : <p className="social-caption support-thread-empty">Choose a ticket to read the thread.</p>}
    </div>
  </section>;
}

type Approval = {
  id: string; workspace_slug: string; workspace_name: string; action: "start_from_scratch" | "delete_workspace"; options: { mode?: string; keep_parties?: boolean };
  reason: string; status: string; result: Record<string, unknown> | null; error: string | null; created_at: string; decided_at: string | null;
  requested_by: string; requested_by_name: string; decided_by_name: string | null;
};
const ACTION_TEXT = { start_from_scratch: "Start from scratch", delete_workspace: "Delete workspace" };

export function PlatformApprovals({ adminId, permissions }: { adminId: string; permissions: string[] }) {
  const [items, setItems] = useState<Approval[]>([]);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const load = () => accountRequest<{ items: Approval[] }>("/approvals", undefined, "platform").then(result => setItems(result.items)).catch(failure => setError(String(failure)));
  useEffect(() => { void load(); }, []);
  const decide = (approval: Approval, approve: boolean) => {
    let body = {};
    if (approve) {
      const typed = window.prompt(`APPROVE: ${ACTION_TEXT[approval.action]} for ${approval.workspace_name}\n\nThis runs immediately and cannot be undone.\n\nType the workspace address "${approval.workspace_slug}" to approve:`);
      if (typed === null) return;
      body = { confirm_slug: typed };
    }
    setBusy(true); setError("");
    void accountRequest(`/approvals/${approval.id}/${approve ? "approve" : "reject"}`, { method: "POST", body: JSON.stringify(body) }, "platform")
      .then(() => { changed(); return load(); }).catch(failure => { setError(String(failure)); void load(); }).finally(() => setBusy(false));
  };
  const describe = (approval: Approval) => approval.action === "start_from_scratch"
    ? approval.options.mode === "accounting_only" ? "Accounting only: remove sales, purchases, payments, stock and the books; keep money accounts, contacts, catalog and all setup."
      : `Full: remove all transactions, money accounts${approval.options.keep_parties ? "" : ", customers and suppliers"} and the books; keep the catalog, stores, team and website.`
    : "Delete the workspace, every record and its uploaded files permanently.";
  return <section aria-labelledby="platform-approvals-heading">
    {error ? <FloatingAlert>{error}</FloatingAlert> : null}
    <div className="platform-section-title"><h2 id="platform-approvals-heading">Approvals</h2><p>Start from scratch and workspace deletion need two people: one platform admin requests it from Client administration and a different admin or the owner approves it here.</p></div>
    <div className="platform-client-list">{items.map(approval => <article key={approval.id} className="platform-client-card">
      <div><h3>{ACTION_TEXT[approval.action]} · {approval.workspace_name}</h3><p>{describe(approval)}</p>
        <p className="social-caption">Requested by {approval.requested_by_name} on {when(approval.created_at)}{approval.reason ? ` · Reason: ${approval.reason}` : ""}
          {approval.decided_by_name ? ` · ${approval.status} by ${approval.decided_by_name} on ${when(approval.decided_at || approval.created_at)}` : ""}</p>
        {approval.error ? <p className="social-caption" role="alert">Failed: {approval.error}</p> : null}
        {approval.result && Array.isArray(approval.result.file_errors) && approval.result.file_errors.length ? <p className="social-caption" role="alert">File storage clean-up problems: {(approval.result.file_errors as string[]).join("; ")}</p> : null}
        {approval.result && typeof approval.result.files_removed === "number" ? <p className="social-caption">{String(approval.result.files_removed)} stored files removed.</p> : null}</div>
      <span className={`platform-status ${approval.status === "executed" ? "is-enabled" : ""}`}>{approval.status}</span>
      {approval.status === "pending" ? approval.requested_by === adminId
        ? <button type="button" className="btn light" disabled={busy} onClick={() => decide(approval, false)}>Cancel my request</button>
        : permissions.includes("workspaces.approve_reset") ? <>
          <button type="button" className="btn" disabled={busy} onClick={() => decide(approval, true)}>Approve &amp; run</button>
          <button type="button" className="btn light" disabled={busy} onClick={() => decide(approval, false)}>Reject</button></> : <span className="social-caption">Waiting for an admin</span> : null}
    </article>)}</div>
    {!items.length ? <p className="social-caption">No approval requests yet.</p> : null}
  </section>;
}

type PlatformUser = { id: string; email: string; display_name: string; role: "owner" | "admin" | "support"; is_active: boolean };
type RoleMatrix = { catalog: Record<string, { label: string; functions: Record<string, string> }>; roles: Record<"owner" | "admin" | "support", string[]> };

export function PlatformUsers({ admin }: { admin: { id: string; role: string; permissions: string[] } }) {
  const [users, setUsers] = useState<PlatformUser[]>([]);
  const [matrix, setMatrix] = useState<RoleMatrix | null>(null);
  const [form, setForm] = useState({ email: "", display_name: "", password: "", role: "support" });
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const [busy, setBusy] = useState(false);
  const manage = admin.permissions.includes("users.manage");
  const owner = admin.role === "owner";
  const load = () => Promise.all([accountRequest<{ items: PlatformUser[] }>("/users", undefined, "platform"), accountRequest<RoleMatrix>("/roles", undefined, "platform")])
    .then(([list, roles]) => { setUsers(list.items); setMatrix(roles); }).catch(failure => setError(String(failure)));
  useEffect(() => { void load(); }, []);
  const run = (work: Promise<unknown>, message: string) => { setBusy(true); setError(""); setNotice(""); return work.then(() => { setNotice(message); return load(); }).catch(failure => setError(String(failure))).finally(() => setBusy(false)); };
  const toggle = (role: "admin" | "support", permission: string) => {
    if (!matrix) return;
    const current = matrix.roles[role];
    setMatrix({ ...matrix, roles: { ...matrix.roles, [role]: current.includes(permission) ? current.filter(item => item !== permission) : [...current, permission] } });
  };
  return <section aria-labelledby="platform-users-heading">
    {error ? <FloatingAlert>{error}</FloatingAlert> : null}
    <div className="platform-section-title"><h2 id="platform-users-heading">Platform users &amp; roles</h2><p>Platform owner: everything. Admin: runs the platform. Support: reads everything and answers tickets. The owner decides exactly what each role can do below.</p></div>
    {notice ? <p className="social-caption" role="status">{notice}</p> : null}
    <div className="platform-client-list">{users.map(user => <article key={user.id} className="platform-client-card">
      <div><h3>{user.display_name}</h3><p>{user.email}</p></div>
      <span className={`platform-status ${user.is_active ? "is-enabled" : ""}`}>{user.is_active ? "Active" : "Disabled"}</span>
      {manage && user.id !== admin.id && (owner || user.role !== "owner") ? <>
        <select aria-label={`Role for ${user.display_name}`} value={user.role} disabled={busy} onChange={event => void run(accountRequest(`/users/${user.id}`, { method: "PATCH", body: JSON.stringify({ role: event.target.value }) }, "platform"), `${user.display_name} is now ${event.target.value}.`)}>
          {owner ? <option value="owner">Platform owner</option> : null}<option value="admin">Admin</option><option value="support">Support</option></select>
        <button type="button" className="btn light" disabled={busy} onClick={() => void run(accountRequest(`/users/${user.id}`, { method: "PATCH", body: JSON.stringify({ is_active: !user.is_active }) }, "platform"), `${user.display_name} ${user.is_active ? "disabled" : "enabled"}.`)}>{user.is_active ? "Disable" : "Enable"}</button>
        <button type="button" className="btn light" disabled={busy} onClick={() => {
          const password = window.prompt(`New password for ${user.display_name} (at least 12 characters):`);
          if (password) void run(accountRequest(`/users/${user.id}`, { method: "PATCH", body: JSON.stringify({ password }) }, "platform"), "Password changed. They must sign in again.");
        }}>Reset password</button></> : <span className="platform-status">{user.role === "owner" ? "Platform owner" : user.role === "admin" ? "Admin" : "Support"}</span>}
    </article>)}</div>
    {manage ? <form className="ops-form ops-card support-compose" onSubmit={event => { event.preventDefault(); void run(accountRequest("/users", { method: "POST", body: JSON.stringify(form) }, "platform"), `${form.display_name} added.`).then(() => setForm({ email: "", display_name: "", password: "", role: "support" })); }}>
      <h3>Add a platform user</h3>
      <label>Name<input required maxLength={150} value={form.display_name} onChange={event => setForm({ ...form, display_name: event.target.value })} /></label>
      <label>Email<input required type="email" value={form.email} onChange={event => setForm({ ...form, email: event.target.value })} /></label>
      <label>Temporary password<input required minLength={12} maxLength={128} type="password" autoComplete="new-password" value={form.password} onChange={event => setForm({ ...form, password: event.target.value })} /></label>
      <label>Role<select value={form.role} onChange={event => setForm({ ...form, role: event.target.value })}><option value="support">Support</option><option value="admin">Admin</option></select></label>
      <button className="btn" disabled={busy}>Add user</button></form> : null}
    {matrix ? <div className="ops-card"><h3>What each role can do</h3>
      <div className="ops-table-wrap"><table className="ops-table support-matrix"><thead><tr><th>Menu</th><th>Function</th><th>Owner</th><th>Admin</th><th>Support</th></tr></thead>
        <tbody>{Object.entries(matrix.catalog).flatMap(([menu, spec]) => Object.entries(spec.functions).map(([fn, label], index) => {
          const permission = `${menu}.${fn}`;
          return <tr key={permission}><td>{index === 0 ? spec.label : ""}</td><td>{label}</td><td>✓</td>
            {(["admin", "support"] as const).map(role => <td key={role}><input type="checkbox" aria-label={`${role}: ${label}`} disabled={!owner || busy}
              checked={matrix.roles[role].includes(permission)} onChange={() => toggle(role, permission)} /></td>)}</tr>;
        }))}</tbody></table></div>
      {owner ? <div className="shop-actions"><button type="button" className="btn" disabled={busy} onClick={() => void run(Promise.all((["admin", "support"] as const).map(role =>
        accountRequest(`/roles/${role}`, { method: "PUT", body: JSON.stringify({ permissions: matrix.roles[role] }) }, "platform"))), "Role permissions saved. They apply on each user's next request.")}>Save role permissions</button></div>
        : <p className="social-caption">Only the platform owner can change role permissions.</p>}
    </div> : null}
  </section>;
}

export function PlatformBroadcast({ workspaces }: { workspaces: Workspace[] }) {
  const [form, setForm] = useState({ title: "", body: "", all: true, company_ids: [] as string[] });
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const [busy, setBusy] = useState(false);
  const send = (event: FormEvent) => {
    event.preventDefault(); setBusy(true); setError(""); setNotice("");
    void accountRequest<{ sent_to: number }>("/broadcasts", { method: "POST", body: JSON.stringify({ title: form.title, body: form.body, all_workspaces: form.all, company_ids: form.all ? [] : form.company_ids }) }, "platform")
      .then(result => { setNotice(`Sent to ${result.sent_to} workspace${result.sent_to === 1 ? "" : "s"}. Each workspace replies in its own private thread under Tickets.`); setForm({ title: "", body: "", all: true, company_ids: [] }); })
      .catch(failure => setError(String(failure))).finally(() => setBusy(false));
  };
  return <form className="ops-form ops-card support-compose" onSubmit={send}>
    {error ? <FloatingAlert>{error}</FloatingAlert> : null}
    <h3>Send a notification to workspaces</h3><p className="social-caption">Workspace owners and admins see it under their bell and can reply. Workspaces never see each other's replies.</p>
    {notice ? <p className="social-caption" role="status">{notice}</p> : null}
    <label className="checkbox-label"><input type="checkbox" checked={form.all} onChange={event => setForm({ ...form, all: event.target.checked })} />All active workspaces</label>
    {!form.all ? <fieldset className="support-workspace-picks"><legend>Workspaces</legend>{workspaces.map(workspace => <label key={workspace.id} className="checkbox-label">
      <input type="checkbox" checked={form.company_ids.includes(workspace.id)} onChange={event => setForm({ ...form, company_ids: event.target.checked ? [...form.company_ids, workspace.id] : form.company_ids.filter(id => id !== workspace.id) })} />
      {workspace.company_name}</label>)}</fieldset> : null}
    <label>Title<input required maxLength={200} value={form.title} onChange={event => setForm({ ...form, title: event.target.value })} /></label>
    <label>Message<textarea maxLength={5000} rows={4} value={form.body} onChange={event => setForm({ ...form, body: event.target.value })} /></label>
    <button className="btn" disabled={busy || (!form.all && !form.company_ids.length)}><Send size={15} />Send notification</button>
  </form>;
}
