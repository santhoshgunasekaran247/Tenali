import { FormEvent, useEffect, useRef, useState } from "react";
import type { Account } from "../types";
import { tenantFetch } from "../features/tenantTransport";
import { ledgerRequest, type LedgerAccount } from "../features/generalLedger";
import { cashLedgerRequest, type CashConfiguration } from "../features/cashLedger";

type Review = { id: string; category: string; ledger_account_id: string; notes: string };
type Approval = { category: string; ledger_account_id: string; review_id: string };
type Status = { posting_available: boolean; category_reviews: Review[]; category_approvals: Approval[] };
type Draft = {
  id: string; category: string; account_id: string; amount: string; expense_date: string;
  description: string; transaction_id: string | null; voucher_id: string | null; reversed: boolean;
};
type DraftPage = { items: Draft[]; next_cursor: string | null };

async function expenseRequest<T>(path: string, options?: RequestInit): Promise<T> {
  const response = await tenantFetch(`/api/accounts/expense-gl/review${path}`, {
    ...options, headers: { "Content-Type": "application/json", ...options?.headers },
  });
  let body: unknown;
  try { body = await response.json(); }
  catch { throw new Error(`Expense service returned an invalid response (HTTP ${response.status}).`); }
  if (!response.ok) {
    const detail = body && typeof body === "object" && "detail" in body ? body.detail : null;
    const message = Array.isArray(detail) ? detail.map(item =>
      item && typeof item.msg === "string" ? item.msg : "Invalid input").join(" ") : detail;
    throw new Error(typeof message === "string" ? message : `Expense request failed (HTTP ${response.status}).`);
  }
  return body as T;
}

export function ExperimentalExpenseLedger({ accounts, scope, onChanged }: {
  accounts: Account[]; scope: string; onChanged: () => Promise<unknown>;
}) {
  const [status, setStatus] = useState<Status | null>(null);
  const [config, setConfig] = useState<CashConfiguration | null>(null);
  const [ledgers, setLedgers] = useState<LedgerAccount[]>([]);
  const [drafts, setDrafts] = useState<Draft[]>([]);
  const [cursor, setCursor] = useState<string | null>(null);
  const [category, setCategory] = useState("");
  const [ledger, setLedger] = useState("");
  const [notes, setNotes] = useState("");
  const [draftCategory, setDraftCategory] = useState("");
  const [account, setAccount] = useState("");
  const [amount, setAmount] = useState("");
  const [day, setDay] = useState("");
  const [description, setDescription] = useState("");
  const [zeroTax, setZeroTax] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [message, setMessage] = useState("");
  const inFlight = useRef(false);
  const draftKey = useRef<string | null>(null);

  const load = async () => {
    const [nextStatus, nextConfig, nextLedgers, page] = await Promise.all([
      expenseRequest<Status>(""), cashLedgerRequest<CashConfiguration>(""),
      ledgerRequest<LedgerAccount[]>("/accounts"), expenseRequest<DraftPage>("/drafts"),
    ]);
    if (typeof nextStatus?.posting_available !== "boolean" || !Array.isArray(nextStatus.category_reviews)
      || !Array.isArray(nextStatus.category_approvals) || !Array.isArray(nextConfig?.mappings)
      || !Array.isArray(nextLedgers) || !Array.isArray(page?.items)
      || (page.next_cursor !== null && typeof page.next_cursor !== "string")) {
      throw new Error("Invalid expense review response.");
    }
    return { nextStatus, nextConfig, nextLedgers, page };
  };
  const apply = (data: Awaited<ReturnType<typeof load>>) => {
    setStatus(data.nextStatus); setConfig(data.nextConfig); setLedgers(data.nextLedgers);
    setDrafts(data.page.items); setCursor(data.page.next_cursor);
  };
  useEffect(() => {
    let cancelled = false;
    setBusy(true); setError("");
    load().then(data => { if (!cancelled) apply(data); })
      .catch(cause => { if (!cancelled) setError(cause instanceof Error ? cause.message : "Unable to load expense reviews."); })
      .finally(() => { if (!cancelled) setBusy(false); });
    return () => { cancelled = true; };
  }, [scope]);

  const run = async (operation: () => Promise<unknown>, success: string, changed = false) => {
    if (inFlight.current) return;
    inFlight.current = true; setBusy(true); setError(""); setMessage("");
    try {
      await operation();
      setMessage(success);
      apply(await load());
      if (changed) await onChanged();
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : "Expense operation failed.");
    } finally {
      inFlight.current = false; setBusy(false);
    }
  };
  const invalidateDraftKey = () => { draftKey.current = null; };
  const ledgerLabel = (id: string) => {
    const selected = ledgers.find(item => item.id === id);
    return selected ? `${selected.code} — ${selected.name}` : id;
  };
  const review = (event: FormEvent) => {
    event.preventDefault();
    if (busy || !status || !category.trim() || !ledger || !notes.trim()) return;
    void run(() => expenseRequest("/categories", {
      method: "POST", body: JSON.stringify({ category: category.trim(), ledger_account_id: ledger, notes }),
    }), "Category review saved. It is not approved yet.");
  };
  const approve = (row: Review) => {
    if (!window.confirm(`Permanently approve "${row.category}" for ${ledgerLabel(row.ledger_account_id)}? This reserves the ledger for reviewed expenses.`)) return;
    void run(() => expenseRequest("/approvals", {
      method: "POST", body: JSON.stringify({ review_id: row.id }),
    }), "Category approved and ledger reserved.");
  };
  const saveDraft = (event: FormEvent) => {
    event.preventDefault();
    if (busy || !status || !draftCategory || !account || !amount || !day || !description.trim() || !zeroTax) return;
    draftKey.current ||= crypto.randomUUID();
    const payload = { category: draftCategory, account_id: account, amount, expense_date: day,
      description: description.trim(), zero_tax_confirmation: "ZERO TAX", idempotency_key: draftKey.current };
    void run(async () => {
      await expenseRequest("/drafts", { method: "POST", body: JSON.stringify(payload) });
      draftKey.current = null;
      setAmount(""); setDescription(""); setZeroTax(false);
    }, "Draft saved. Review it below before posting.");
  };
  const post = (draft: Draft) => {
    if (!status?.posting_available || draft.transaction_id) return;
    const approval = status.category_approvals.find(item => item.category === draft.category);
    const ledgerName = approval ? ledgerLabel(approval.ledger_account_id) : "unavailable";
    const accountName = accounts.find(item => item.id === draft.account_id)?.nickname || draft.account_id;
    if (!window.confirm(`Post zero-tax expense ${draft.amount} for "${draft.description}" on ${draft.expense_date}?\n` +
      `Category: ${draft.category}\nExpense ledger: ${ledgerName}\nPay from: ${accountName}\n` +
      "This records an expense and cash payment.")) return;
    void run(() => expenseRequest(`/drafts/${encodeURIComponent(draft.id)}/post`, { method: "POST" }),
      "Expense posted. Use transaction reversal to undo it.", true);
  };
  const more = () => {
    if (!cursor || inFlight.current) return;
    inFlight.current = true; setBusy(true); setError("");
    void expenseRequest<DraftPage>(`/drafts?before=${encodeURIComponent(cursor)}`).then(page => {
      if (!Array.isArray(page?.items) || (page.next_cursor !== null && typeof page.next_cursor !== "string")) {
        throw new Error("Invalid expense draft response.");
      }
      setDrafts(previous => [...previous, ...page.items]); setCursor(page.next_cursor);
    }).catch(cause => setError(cause instanceof Error ? cause.message : "Unable to load more drafts."))
      .finally(() => { inFlight.current = false; setBusy(false); });
  };
  const approvedIds = new Set(status?.category_approvals.map(item => item.review_id));
  const eligibleAccounts = accounts.filter(item => item.is_company_account && item.is_active && !item.party_id
    && item.opening_balance === 0 && (item.account_type === "cash" || item.account_type === "bank")
    && config?.mappings.some(mapping => mapping.account_id === item.id));

  return <section className="ops-grid ops-grid-single"><article className="ops-card">
    <h2>Expense approvals (optional, owners only)</h2>
    <p role="note">Most expenses should be recorded on the Expenses screen. Use this only if an owner wants to approve an
      expense before it is paid from a company cash or bank account: first approve the kind of expense (for example
      "Office rent") and the ledger it goes to, then save the expense as a draft, check it, and post it. Expenses with
      GST are not handled here; record them as purchases.</p>
    {error ? <p role="alert">{error}</p> : null}
    {message ? <p role="status">{message}</p> : null}
    <button className="btn" type="button" disabled={busy} onClick={() => void run(async () => {}, "Expense reviews refreshed.")}>Refresh</button>
    {!status ? <p>{busy ? "Loading expense reviews..." : "Expense reviews unavailable."}</p> : <>
      <p>{status.posting_available ? "You can approve and post expenses here." : "You can approve expense kinds here, but posting is turned off for this company."}</p>
      <form className="ops-form" onSubmit={review}>
        <h3>1. Review an expense category</h3>
        <label>Exact category name<input value={category} maxLength={120} required disabled={busy} onChange={event => setCategory(event.target.value)} /></label>
        <label>Expense ledger<select value={ledger} required disabled={busy} onChange={event => setLedger(event.target.value)}>
          <option value="">Select an unused expense ledger</option>
          {ledgers.filter(item => item.is_active && item.account_type === "expense").map(item =>
            <option key={item.id} value={item.id}>{item.code} — {item.name}</option>)}
        </select></label>
        <label>Review notes<input value={notes} maxLength={1000} required disabled={busy} onChange={event => setNotes(event.target.value)} /></label>
        <button className="btn" type="submit" disabled={busy}>Save category review</button>
      </form>
      <h3>2. Approve a reviewed category</h3>
      {status.category_reviews.length === 0 ? <p>No category reviews yet.</p> : <div className="ops-table-wrap"><table className="ops-table">
        <thead><tr><th>Category</th><th>Ledger</th><th>Notes</th><th>Action</th></tr></thead>
        <tbody>{status.category_reviews.map(row => <tr key={row.id}>
          <td>{row.category}</td><td>{ledgerLabel(row.ledger_account_id)}</td>
          <td>{row.notes}</td><td>{approvedIds.has(row.id) ? "Approved" : <button type="button" className="btn"
            disabled={busy || status.category_approvals.some(item => item.category === row.category)}
            onClick={() => approve(row)}>Approve</button>}</td>
        </tr>)}</tbody>
      </table></div>}
      <form className="ops-form" onSubmit={saveDraft}>
        <h3>3. Review an expense draft</h3>
        <label>Approved category<select value={draftCategory} required disabled={busy} onChange={event => { setDraftCategory(event.target.value); invalidateDraftKey(); }}>
          <option value="">Select an approved category</option>
          {status.category_approvals.map(item => <option key={item.category} value={item.category}>{item.category}</option>)}
        </select></label>
        <label>Company cash/bank account<select value={account} required disabled={busy} onChange={event => { setAccount(event.target.value); invalidateDraftKey(); }}>
          <option value="">Select a mapped company account</option>
          {eligibleAccounts.map(item => <option key={item.id} value={item.id}>{item.nickname}</option>)}
        </select></label>
        <label>Amount<input type="number" min="0.01" step="0.01" value={amount} required disabled={busy} onChange={event => { setAmount(event.target.value); invalidateDraftKey(); }} /></label>
        <label>Expense date<input type="date" value={day} required disabled={busy} onChange={event => { setDay(event.target.value); invalidateDraftKey(); }} /></label>
        <label>Description<input value={description} maxLength={500} required disabled={busy} onChange={event => { setDescription(event.target.value); invalidateDraftKey(); }} /></label>
        <label className="ops-toggle"><input type="checkbox" checked={zeroTax} disabled={busy} onChange={event => { setZeroTax(event.target.checked); invalidateDraftKey(); }} />
          I have verified that this expense has zero tax.
        </label>
        <button className="btn" type="submit" disabled={busy || !zeroTax}>Save draft for review</button>
      </form>
      <h3>4. Review and post saved drafts</h3>
      <p>If a request is interrupted, refresh this list before creating another draft. Retrying a saved draft cannot post it twice.</p>
      {drafts.length === 0 ? <p>No saved expense drafts.</p> : <div className="ops-table-wrap"><table className="ops-table">
        <thead><tr><th>Date</th><th>Category</th><th>Description</th><th>Account</th><th>Amount (zero tax)</th><th>Status</th><th>Action</th></tr></thead>
        <tbody>{drafts.map(row => <tr key={row.id}><td>{row.expense_date}</td><td>{row.category}</td><td>{row.description}</td>
          <td>{accounts.find(item => item.id === row.account_id)?.nickname ?? row.account_id}</td><td>{row.amount}</td>
          <td>{row.reversed ? "Reversed" : row.transaction_id ? "Posted" : "Reviewed draft"}</td>
          <td>{!row.transaction_id ? <button className="btn" type="button" disabled={busy || !status.posting_available}
            onClick={() => post(row)}>Post reviewed expense</button> : null}</td></tr>)}</tbody>
      </table></div>}
      {cursor ? <button className="btn" type="button" disabled={busy} onClick={more}>Load older drafts</button> : null}
    </>}
  </article></section>;
}
