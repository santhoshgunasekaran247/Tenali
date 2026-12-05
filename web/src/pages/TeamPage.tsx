import { CursorPagination } from "../components/CursorPagination";
import { FloatingAlert } from "../components/Notifications";
import { FormEvent, Fragment, useCallback, useEffect, useMemo, useState } from "react";
import { Link } from "react-router-dom";
import { Plus, Power, Save, Trash2, UserPlus } from "lucide-react";
import { api } from "../api";
import { authRequest, useAuth, type Permission } from "../features/auth";
import { teamPage, useMasterTeamPage } from "../features/masterTeamPagination";
import type { Store } from "../types";

type Member = {
  id: string; email: string; display_name: string; role: string; is_active: boolean;
  store_ids: string[] | null; modules: string[] | null;
  role_id?: string | null; role_key?: string | null; role_name?: string | null; default_store_id?: string | null;
};
type Operation = keyof Permission;
type Menu = { menu_key: string; label: string; group_name: string; admin_only: boolean; operations: Operation[] };
type Role = {
  id: string; role_key: string; name: string; description: string; base_role: string; is_system: boolean;
  editable: boolean; member_count: number; permissions: Record<string, Permission>;
};
type RoleData = { roles: Role[]; menus: Menu[] };

const OPERATIONS: [Operation, string][] = [["view", "See"], ["create", "Add"], ["update", "Change"], ["delete", "Cancel / delete"]];
const ALL_STORE_ROLES = new Set(["owner", "admin", "accountant"]);
const NONE: Permission = { view: false, create: false, update: false, delete: false };
const EMPTY_MEMBER = { display_name: "", email: "", password: "", role_id: "", all_stores: true, store_ids: [] as string[], default_store_id: "" };

type Access = { role_id: string; all_stores: boolean; store_ids: string[]; default_store_id: string };

function StoresField({ stores, value, onChange, baseRole }: { stores: Store[]; value: Access; onChange: (next: Access) => void; baseRole: string }) {
  if (ALL_STORE_ROLES.has(baseRole)) {
    return <p className="ops-copy-note">This role works across every store, so there is nothing to limit.</p>;
  }
  const usable = value.all_stores ? stores : stores.filter(store => value.store_ids.includes(store.id));
  return <fieldset>
    <legend>Which stores can this person work in?</legend>
    <label className="ops-toggle"><input type="checkbox" checked={value.all_stores}
      onChange={event => onChange({ ...value, all_stores: event.target.checked })} />All stores</label>
    {!value.all_stores ? stores.map(store => <label key={store.id} className="ops-toggle">
      <input type="checkbox" checked={value.store_ids.includes(store.id)} onChange={event => {
        const store_ids = event.target.checked ? [...value.store_ids, store.id] : value.store_ids.filter(id => id !== store.id);
        onChange({ ...value, store_ids, default_store_id: store_ids.includes(value.default_store_id) ? value.default_store_id : store_ids[0] || "" });
      }} />{store.code} · {store.name}</label>) : null}
    <label>Home store (opens automatically when they sign in)
      <select value={value.default_store_id} onChange={event => onChange({ ...value, default_store_id: event.target.value })}>
        <option value="">{value.all_stores ? "No home store — they pick each time" : "First ticked store"}</option>
        {usable.map(store => <option key={store.id} value={store.id}>{store.code} · {store.name}</option>)}
      </select>
    </label>
  </fieldset>;
}

function accessPayload(access: Access, baseRole: string) {
  if (ALL_STORE_ROLES.has(baseRole)) return { store_ids: null, default_store_id: access.default_store_id || null };
  return { store_ids: access.all_stores ? null : access.store_ids, default_store_id: access.default_store_id || null };
}

export function TeamPage() {
  const auth = useAuth();
  const permitted = !!auth.user && ["owner", "admin"].includes(auth.user.role);
  const list = useMasterTeamPage(auth.user?.company_id || "", teamPage, permitted);
  const [stores, setStores] = useState<Store[]>([]);
  const [roleData, setRoleData] = useState<RoleData>({ roles: [], menus: [] });
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState("");
  const [form, setForm] = useState(EMPTY_MEMBER);
  const [editing, setEditing] = useState<Member | null>(null);
  const [access, setAccess] = useState<Access>({ role_id: "", all_stores: true, store_ids: [], default_store_id: "" });
  const [roleId, setRoleId] = useState("");
  const [draft, setDraft] = useState<Record<string, Permission>>({});
  const [newRole, setNewRole] = useState({ name: "", copy_from: "" });

  const loadRoles = useCallback(async () => {
    const data = await authRequest<RoleData>("/roles");
    setRoleData(data);
    return data;
  }, []);

  useEffect(() => {
    let active = true;
    if (!permitted) return;
    void api.stores(false).then(result => { if (active) setStores(result.items.filter(store => store.holds_stock)); })
      .catch(failure => { if (active) setError(String(failure)); });
    void loadRoles().then(data => {
      if (!active) return;
      const first = data.roles.find(role => role.editable);
      setRoleId(current => current || first?.id || "");
      setForm(current => current.role_id ? current : { ...current, role_id: data.roles.find(role => role.role_key === "sales")?.id || first?.id || "" });
    }).catch(failure => { if (active) setError(String(failure)); });
    return () => { active = false; };
  }, [auth.user?.company_id, permitted, loadRoles]);

  const selectedRole = roleData.roles.find(role => role.id === roleId);
  useEffect(() => { setDraft(selectedRole ? { ...selectedRole.permissions } : {}); }, [selectedRole]);
  const assignable = useMemo(() => roleData.roles.filter(role => role.base_role !== "owner"), [roleData.roles]);
  const baseRoleOf = (id: string) => roleData.roles.find(role => role.id === id)?.base_role || "staff";
  const groups = useMemo(() => {
    const result = new Map<string, Menu[]>();
    roleData.menus.filter(menu => !menu.admin_only).forEach(menu => result.set(menu.group_name, [...(result.get(menu.group_name) || []), menu]));
    return [...result.entries()];
  }, [roleData.menus]);

  if (!auth.user || !permitted) return <main className="loading">Administrator access required.</main>;

  const run = async (work: () => Promise<void>) => {
    setBusy(true); setError(""); setMessage("");
    try { await work(); } catch (failure) { setError(String(failure)); } finally { setBusy(false); }
  };
  const storeName = (id?: string | null) => { const store = stores.find(item => item.id === id); return store ? `${store.code} · ${store.name}` : ""; };
  const describeStores = (member: Member) => {
    if (ALL_STORE_ROLES.has(member.role)) return "All stores";
    const list = member.store_ids ? member.store_ids.map(id => stores.find(store => store.id === id)?.code || "?").join(", ") : "All stores";
    return member.default_store_id ? `${list} · home: ${storeName(member.default_store_id)}` : list;
  };

  const addMember = (event: FormEvent) => {
    event.preventDefault();
    void run(async () => {
      const base = baseRoleOf(form.role_id);
      const where = accessPayload({ role_id: form.role_id, all_stores: form.all_stores, store_ids: form.store_ids, default_store_id: form.default_store_id }, base);
      await authRequest("/team?return_team=false", { method: "POST", body: JSON.stringify({
        display_name: form.display_name, email: form.email, password: form.password, role_id: form.role_id, ...where }) });
      list.refresh(); await loadRoles();
      setForm({ ...EMPTY_MEMBER, role_id: form.role_id });
      setMessage("Team member added. Share the temporary password privately and ask them to change it after signing in.");
    });
  };
  const saveMember = (member: Member, changes: { is_active?: boolean; access?: Access }) => run(async () => {
    const chosen = changes.access?.role_id || member.role_id || "";
    const base = chosen ? baseRoleOf(chosen) : member.role;
    const where = changes.access ? accessPayload(changes.access, base) : { store_ids: member.store_ids, default_store_id: member.default_store_id || null };
    await authRequest(`/team/${member.id}?return_team=false`, { method: "PUT", body: JSON.stringify({
      ...(chosen ? { role_id: chosen } : { role: member.role }), is_active: changes.is_active ?? member.is_active,
      modules: chosen ? null : member.modules, ...where }) });
    list.refresh(); await loadRoles(); setEditing(null);
    setMessage(`${member.display_name}'s access was saved. They are signed out and see the new access next time they sign in.`);
  });
  const openMember = (member: Member) => {
    setEditing(member);
    setAccess({ role_id: member.role_id || "", all_stores: !member.store_ids, store_ids: member.store_ids || [], default_store_id: member.default_store_id || "" });
  };

  const toggle = (menu: Menu, operation: Operation, checked: boolean) => setDraft(current => {
    const grant = { ...(current[menu.menu_key] || NONE), [operation]: checked };
    if (operation === "view" && !checked) { grant.create = false; grant.update = false; grant.delete = false; }
    if (operation !== "view" && checked) grant.view = true;
    return { ...current, [menu.menu_key]: grant };
  });
  const savePermissions = () => selectedRole && run(async () => {
    await authRequest(`/roles/${selectedRole.id}/permissions`, { method: "PUT", body: JSON.stringify({ permissions: draft }) });
    await loadRoles();
    setMessage(`Saved what ${selectedRole.name} can do. People with this role get the change the next time a page loads.`);
  });
  const createRole = (event: FormEvent) => {
    event.preventDefault();
    void run(async () => {
      const created = await authRequest<RoleData & { id?: string }>("/roles", { method: "POST", body: JSON.stringify({ name: newRole.name, copy_from: newRole.copy_from || null }) });
      const data = await loadRoles();
      const role = data.roles.find(item => item.name === newRole.name.trim()) || data.roles.find(item => item.id === created.id);
      if (role) setRoleId(role.id);
      setNewRole({ name: "", copy_from: "" });
      setMessage("New role added. Tick what it can do below and press Save.");
    });
  };
  const removeRole = () => selectedRole && window.confirm(`Delete the role "${selectedRole.name}"?`) && run(async () => {
    await authRequest(`/roles/${selectedRole.id}`, { method: "DELETE" });
    const data = await loadRoles();
    setRoleId(data.roles.find(role => role.editable)?.id || "");
    setMessage("Role deleted.");
  });

  const formBase = baseRoleOf(form.role_id);
  return <main className="ops-page masters-page">
    <header className="masters-heading">
      <Link className="ops-inline-link" to="/portal">Operations Portal</Link>
      <h1>Users & Roles</h1>
      <p>Give each person a role (what they can do) and a home store (where they work). When they sign in, Tenali opens their home store
        and shows only the screens their role allows. Owner and Administrator can do everything.</p>
    </header>
    {error || list.error ? <FloatingAlert>{error || list.error}</FloatingAlert> : null}
    {message ? <FloatingAlert tone="success">{message}</FloatingAlert> : null}
    <section className="ops-grid">
      <article className="ops-card">
        <h2>Add a person</h2>
        <form className="ops-form" onSubmit={addMember}>
          <label>Name<input required maxLength={150} value={form.display_name} onChange={event => setForm({ ...form, display_name: event.target.value })} /></label>
          <label>Email<input required type="email" autoComplete="off" value={form.email} onChange={event => setForm({ ...form, email: event.target.value })} /></label>
          <label>Temporary password (at least 12 characters)<input required type="password" minLength={12} maxLength={128} autoComplete="new-password" value={form.password}
            onChange={event => setForm({ ...form, password: event.target.value })} /></label>
          <label>Role
            <select required value={form.role_id} onChange={event => setForm({ ...form, role_id: event.target.value })}>
              {assignable.map(role => <option key={role.id} value={role.id}>{role.name}</option>)}
            </select>
          </label>
          <p className="ops-copy-note">{assignable.find(role => role.id === form.role_id)?.description}</p>
          <StoresField stores={stores} baseRole={formBase}
            value={{ role_id: form.role_id, all_stores: form.all_stores, store_ids: form.store_ids, default_store_id: form.default_store_id }}
            onChange={next => setForm({ ...form, all_stores: next.all_stores, store_ids: next.store_ids, default_store_id: next.default_store_id })} />
          <button className="btn" disabled={busy || !form.role_id || (!ALL_STORE_ROLES.has(formBase) && !form.all_stores && !form.store_ids.length)}>
            <UserPlus size={16} />Add person</button>
        </form>
      </article>

      <article className="ops-card ops-list-card">
        <div className="ops-list-tools"><input type="search" maxLength={300} aria-label="Search team members" placeholder="Name, email or role"
          value={list.search} onChange={event => list.setSearch(event.target.value)} /></div>
        <div className="ops-table-wrap"><table className="ops-table">
          <thead><tr><th>Name</th><th>Email</th><th>Role</th><th>Stores</th><th>Status</th><th></th></tr></thead>
          <tbody>{list.items.map(member => <tr key={member.id}>
            <td>{member.display_name}</td><td>{member.email}</td>
            <td>{member.role_name || member.role}{!member.role_id && member.role !== "owner" ? <small className="ops-copy-note"> — old access; choose a new role</small> : null}</td>
            <td>{describeStores(member)}</td>
            <td>{member.is_active ? "Active" : "Inactive"}</td>
            <td>{member.role !== "owner" ? <>
              <button className="ops-link-btn" type="button" disabled={busy} onClick={() => openMember(member)}>Edit</button>
              <button className="ops-link-btn" type="button" title={member.is_active ? "Deactivate" : "Reactivate"}
                aria-label={`${member.is_active ? "Deactivate" : "Reactivate"} ${member.email}`} disabled={busy}
                onClick={() => void saveMember(member, { is_active: !member.is_active })}><Power size={16} /></button></> : null}</td>
          </tr>)}</tbody>
        </table></div>
        <p role="status">{list.loading ? "Loading team members..." : `${list.items.length} members on this page`}</p>
        <CursorPagination size={list.size} page={list.page} hasNext={!!list.next} busy={list.loading || busy} onSize={list.setSize} onPrevious={list.previous} onNext={list.advance} />
      </article>

      {editing ? <article className="ops-card">
        <div className="ops-card-head"><h2>Access for {editing.display_name}</h2>
          <button type="button" className="ops-link-btn" onClick={() => setEditing(null)}>Close</button></div>
        <form className="ops-form" onSubmit={event => { event.preventDefault(); void saveMember(editing, { access }); }}>
          <label>Role
            <select required value={access.role_id} onChange={event => setAccess({ ...access, role_id: event.target.value })}>
              {!access.role_id ? <option value="">{editing.role_name || editing.role} (old access) — choose a role</option> : null}
              {assignable.map(role => <option key={role.id} value={role.id}>{role.name}</option>)}
            </select>
          </label>
          <StoresField stores={stores} baseRole={access.role_id ? baseRoleOf(access.role_id) : editing.role} value={access} onChange={setAccess} />
          <button className="btn" disabled={busy || (!ALL_STORE_ROLES.has(access.role_id ? baseRoleOf(access.role_id) : editing.role) && !access.all_stores && !access.store_ids.length)}>
            <Save size={16} />Save access</button>
        </form>
      </article> : null}

      <article className="ops-card ops-list-card role-matrix-card">
        <h2>Roles &amp; permissions</h2>
        <p className="ops-copy-note">Pick a role, then tick what people with that role can do on each screen. <strong>See</strong> lets them open the screen;
          <strong> Add</strong>, <strong>Change</strong> and <strong>Cancel / delete</strong> let them make entries. A dash means that screen has no such action.</p>
        <div className="ops-form role-matrix-tools">
          <label>Role
            <select value={roleId} onChange={event => setRoleId(event.target.value)}>
              {roleData.roles.map(role => <option key={role.id} value={role.id}>{role.name}{role.member_count ? ` (${role.member_count} people)` : ""}</option>)}
            </select>
          </label>
        </div>
        {selectedRole ? <p className="ops-copy-note">{selectedRole.description}{!selectedRole.editable ? " This role always has full access and cannot be changed." : ""}</p> : null}
        <div className="ops-table-wrap"><table className="ops-table role-matrix">
          <thead><tr><th>Screen</th>{OPERATIONS.map(([key, label]) => <th key={key}>{label}</th>)}</tr></thead>
          <tbody>{groups.map(([group, menus]) => <Fragment key={group}>
            <tr className="role-matrix-group"><th colSpan={5}>{group}</th></tr>
            {menus.map(menu => <tr key={menu.menu_key}><td>{menu.label}</td>
              {OPERATIONS.map(([operation, label]) => <td key={operation}>{menu.operations.includes(operation)
                ? <input type="checkbox" aria-label={`${label} ${menu.label}`} disabled={!selectedRole?.editable || busy}
                    checked={Boolean(draft[menu.menu_key]?.[operation])} onChange={event => toggle(menu, operation, event.target.checked)} />
                : <span aria-hidden="true">—</span>}</td>)}
            </tr>)}
          </Fragment>)}</tbody>
        </table></div>
        {selectedRole?.editable ? <div className="role-matrix-actions">
          <button className="btn" type="button" disabled={busy} onClick={() => void savePermissions()}><Save size={16} />Save {selectedRole.name}</button>
          {!selectedRole.is_system ? <button className="btn" type="button" disabled={busy || selectedRole.member_count > 0}
            title={selectedRole.member_count > 0 ? "Move people to another role first" : undefined} onClick={() => void removeRole()}>
            <Trash2 size={16} />Delete role</button> : null}
        </div> : null}
        <form className="ops-form role-matrix-new" onSubmit={createRole}>
          <h3>Add your own role</h3>
          <label>Role name<input required maxLength={60} value={newRole.name} placeholder="e.g. Store manager" onChange={event => setNewRole({ ...newRole, name: event.target.value })} /></label>
          <label>Start from
            <select value={newRole.copy_from} onChange={event => setNewRole({ ...newRole, copy_from: event.target.value })}>
              <option value="">Nothing ticked</option>
              {roleData.roles.filter(role => role.editable).map(role => <option key={role.id} value={role.id}>{role.name}</option>)}
            </select>
          </label>
          <button className="btn" disabled={busy}><Plus size={16} />Add role</button>
        </form>
      </article>
    </section>
  </main>;
}
