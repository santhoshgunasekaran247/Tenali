import { FormEvent, useEffect, useState } from "react";
import { Link } from "react-router-dom";
import { api } from "../api";
import { FloatingAlert } from "../components/Notifications";
import { PortalHomeLink } from "../components/PortalHomeLink";
import { useAuth } from "../features/auth";
import { StoreSelect, useStores } from "../features/stores";
import type { Purchase, PurchaseRequest, PurchaseRequestStatus } from "../types";

const STATUS_LABEL: Record<PurchaseRequestStatus, string> = {
  requested: "Waiting for approval", approved: "Approved – store can buy", rejected: "Rejected",
  purchased: "Bought", cancelled: "Cancelled",
};
const APPROVERS = new Set(["owner", "admin", "accountant"]);
const EMPTY = { title: "", description: "", quantity: "1", rate: "", needed_by: "", notes: "" };

export function PurchaseRequestsPage() {
  const { user } = useAuth();
  const canApprove = APPROVERS.has(user?.role || "");
  const { stockStores, selectedId, setSelectedId } = useStores();
  const [form, setForm] = useState(EMPTY);
  const [statusFilter, setStatusFilter] = useState("");
  const [requests, setRequests] = useState<PurchaseRequest[]>([]);
  const [bills, setBills] = useState<Purchase[]>([]);
  const [linkChoice, setLinkChoice] = useState<Record<string, string>>({});
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [message, setMessage] = useState<string | null>(null);

  const load = async () => {
    setError(null);
    try {
      const [list, purchases] = await Promise.all([
        api.purchaseRequests({ status: statusFilter }),
        api.purchases({ page_size: 100 }),
      ]);
      setRequests(list.items);
      setBills(purchases.items.filter(bill => (bill.status || "").toUpperCase() !== "CANCELLED"));
    } catch (failure) {
      setError(failure instanceof Error ? failure.message : "Unable to load purchase requests.");
    }
  };
  useEffect(() => { void load(); }, [statusFilter]);

  const act = async (work: () => Promise<unknown>, done: string) => {
    setBusy(true); setError(null); setMessage(null);
    try { await work(); setMessage(done); await load(); }
    catch (failure) { setError(failure instanceof Error ? failure.message : "Something went wrong."); }
    finally { setBusy(false); }
  };

  const submit = (event: FormEvent) => {
    event.preventDefault();
    const quantity = Number(form.quantity || 0), rate = Number(form.rate || 0);
    void act(() => api.createPurchaseRequest({
      store_id: selectedId, title: form.title,
      items: form.description ? [{ description: form.description, quantity, estimated_rate: rate }] : [],
      estimated_amount: form.description ? null : rate || 0,
      needed_by: form.needed_by || null, notes: form.notes || null,
    }).then(() => setForm(EMPTY)), "Request sent. The owner or accountant will approve it.");
  };

  const linked = new Set(requests.map(request => request.purchase_id).filter(Boolean));
  return <div className="ops-page purchase-requests-page">
    <section className="ops-hero">
      <PortalHomeLink />
      <p className="eyebrow">Operations</p>
      <h1>Store Purchase Requests</h1>
      <p>Buying stock is a company decision. A store asks here first, the owner or accountant approves it, and only
        then does the store buy and enter the supplier's bill in <Link to="/portal/purchases">Purchases</Link>.
        Finally the store links that bill to the request so everyone can see the request was completed.</p>
    </section>
    {error ? <FloatingAlert>{error}</FloatingAlert> : null}
    {message ? <FloatingAlert tone="success">{message}</FloatingAlert> : null}
    <section className="ops-grid ops-grid-single">
      <article className="ops-card">
        <div className="ops-card-head"><h2>1 · Ask to buy something</h2></div>
        <form className="ops-form" onSubmit={submit}>
          <StoreSelect label="Which store needs it?" value={selectedId} stores={stockStores} onChange={setSelectedId} />
          <label>What do you need? (short title)
            <input required minLength={2} maxLength={200} value={form.title} placeholder="e.g. Restock rice bags"
              onChange={event => setForm(prev => ({ ...prev, title: event.target.value }))} /></label>
          <label>Item (optional)
            <input maxLength={200} value={form.description} placeholder="e.g. Sona Masoori 25kg"
              onChange={event => setForm(prev => ({ ...prev, description: event.target.value }))} /></label>
          <label>Quantity
            <input type="number" min="0" step="0.001" value={form.quantity}
              onChange={event => setForm(prev => ({ ...prev, quantity: event.target.value }))} /></label>
          <label>{form.description ? "Expected price per unit" : "Expected total cost"}
            <input type="number" min="0" step="0.01" value={form.rate}
              onChange={event => setForm(prev => ({ ...prev, rate: event.target.value }))} /></label>
          <label>Needed by
            <input type="date" value={form.needed_by} onChange={event => setForm(prev => ({ ...prev, needed_by: event.target.value }))} /></label>
          <label>Why is it needed?
            <textarea rows={2} maxLength={1000} value={form.notes} onChange={event => setForm(prev => ({ ...prev, notes: event.target.value }))} /></label>
          <button className="btn" type="submit" disabled={busy || !selectedId}>Send request</button>
        </form>
      </article>
      <article className="ops-card ops-list-card">
        <div className="ops-card-head"><h2>2 · Approve, buy and link the bill</h2>
          <label>Show<select value={statusFilter} onChange={event => setStatusFilter(event.target.value)}>
            <option value="">All requests</option>
            {Object.entries(STATUS_LABEL).map(([value, label]) => <option key={value} value={value}>{label}</option>)}
          </select></label>
        </div>
        {canApprove ? <p className="ops-copy-note">You can approve or reject requests that are waiting.</p>
          : <p className="ops-copy-note">Only the owner, an administrator or the accountant can approve requests.</p>}
        <div className="ops-table-wrap"><table className="ops-table">
          <thead><tr><th>Asked on</th><th>Store</th><th>Request</th><th>Expected cost</th><th>Status</th><th>Next step</th></tr></thead>
          <tbody>{requests.length ? requests.map(request => {
            const storeBills = bills.filter(bill => bill.store_id === request.store_id && !linked.has(bill.id));
            return <tr key={request.id}>
              <td>{request.created_at.slice(0, 10)}</td>
              <td>{request.store_name}</td>
              <td><strong>{request.title}</strong>{request.items.map((item, index) =>
                <div key={index}><small>{item.description} × {item.quantity}</small></div>)}
                {request.notes ? <div><small>{request.notes}</small></div> : null}</td>
              <td>{Number(request.estimated_amount).toFixed(2)}</td>
              <td>{STATUS_LABEL[request.status]}{request.decision_note ? <div><small>{request.decision_note}</small></div> : null}
                {request.purchase_id ? <div><small>Bill {request.purchase_voucher || request.purchase_bill} · {Number(request.purchase_total || 0).toFixed(2)}</small></div> : null}</td>
              <td>
                {request.status === "requested" && canApprove ? <>
                  <button className="ops-link-btn" type="button" disabled={busy}
                    onClick={() => void act(() => api.decidePurchaseRequest(request.id, "approve"), "Approved. The store can now buy.")}>Approve</button>{" "}
                  <button className="ops-link-btn" type="button" disabled={busy}
                    onClick={() => void act(() => api.decidePurchaseRequest(request.id, "reject"), "Request rejected.")}>Reject</button>
                </> : null}
                {request.status === "approved" ? <>
                  <Link className="ops-inline-link" to="/portal/purchases">Enter the supplier bill</Link>
                  <select aria-label={`Bill for ${request.title}`} value={linkChoice[request.id] || ""}
                    onChange={event => setLinkChoice(prev => ({ ...prev, [request.id]: event.target.value }))}>
                    <option value="">Choose this store's bill…</option>
                    {storeBills.map(bill => <option key={bill.id} value={bill.id}>
                      {bill.purchase_date} · {bill.vendor_name} · {bill.voucher_number || bill.bill_number} · {Number(bill.total).toFixed(2)}</option>)}
                  </select>
                  <button className="ops-link-btn" type="button" disabled={busy || !linkChoice[request.id]}
                    onClick={() => void act(() => api.linkPurchaseRequest(request.id, linkChoice[request.id]), "Marked as bought.")}>Mark as bought</button>
                </> : null}
                {request.status === "requested" || request.status === "approved" ? <> {" "}
                  <button className="ops-link-btn" type="button" disabled={busy}
                    onClick={() => void act(() => api.cancelPurchaseRequest(request.id), "Request cancelled.")}>Cancel</button></> : null}
              </td>
            </tr>;
          }) : <tr><td colSpan={6}>No purchase requests yet.</td></tr>}</tbody>
        </table></div>
      </article>
    </section>
  </div>;
}
