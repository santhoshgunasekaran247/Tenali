import { FormEvent, useEffect, useRef, useState } from "react";
import { useAuth } from "../features/auth";
import { tenantFetch } from "../features/tenantTransport";

type Review = { id: string; company_id: string; purchase_id: string; receivable_account_id: string;
  reviewed_by: string; notes: string; state: "review_only"; created_at: string };
type Receivable = { id: string; purchase_id: string; payment_id: string; amount: string; cancellation_date: string;
  voucher_id: string; review_id: string; receipt_id: string | null; received_on: string | null;
  account_id: string | null; transaction_id: string | null; receipt_voucher_id: string | null;
  payment_mode: string | null; reference: string | null; notes: string | null; received_by: string | null };
type ReviewInput = { purchase_id: string; receivable_account_id: string; notes: string };
type CancelInput = { review_id: string; cancellation_date: string; reason: string;
  confirmation: "CREATE TEST VENDOR REFUND RECEIVABLES" };
type ReceiptInput = { account_id: string; received_on: string; payment_mode: string; reference: string; notes: string;
  confirmation: "RECORD ACTUAL TEST VENDOR REFUND" };
type Pending = { kind: "review"; id: string; payload: ReviewInput }
  | { kind: "cancel"; id: string; payload: CancelInput } | { kind: "receipt"; id: string; payload: ReceiptInput };

const uuid = (v: unknown): v is string => typeof v === "string"
  && /^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$/i.test(v);
const record = (v: unknown): v is Record<string, unknown> => !!v && typeof v === "object" && !Array.isArray(v);
const text = (v: unknown, max: number): v is string => typeof v === "string"
  && v === v.trim() && v.length > 0 && v.length <= max;
const amount = (v: unknown): v is string => typeof v === "string"
  && /^(?:0|[1-9]\d{0,11})\.\d{2}$/.test(v) && /[1-9]/.test(v);
const day = (v: unknown): v is string => {
  if (typeof v !== "string" || !/^\d{4}-\d{2}-\d{2}$/.test(v)) return false;
  const parsed = new Date(`${v}T00:00:00Z`);
  return !Number.isNaN(parsed.valueOf()) && parsed.toISOString().slice(0, 10) === v;
};
const today = () => {
  const d = new Date();
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`;
};

export function parseVendorReviews(value: unknown, company: string): Review[] {
  if (!record(value) || !Array.isArray(value.items) || value.items.length > 100
      || !value.items.every(row => record(row) && uuid(row.id) && row.company_id === company
        && uuid(row.purchase_id) && uuid(row.receivable_account_id) && uuid(row.reviewed_by)
        && text(row.notes, 1000) && row.state === "review_only" && typeof row.created_at === "string")
      || new Set(value.items.map(row => row.id)).size !== value.items.length) throw new Error("Invalid supplier refund reviews.");
  return value.items as Review[];
}

export function parseVendorReceivables(value: unknown): Receivable[] {
  if (!record(value) || !Array.isArray(value.items) || value.items.length > 100
      || !value.items.every(row => {
        if (!record(row) || !uuid(row.id) || !uuid(row.purchase_id) || !uuid(row.payment_id)
            || !amount(row.amount) || !day(row.cancellation_date) || !uuid(row.voucher_id) || !uuid(row.review_id)) return false;
        const ids = [row.receipt_id, row.account_id, row.transaction_id, row.receipt_voucher_id, row.received_by];
        return ids.every(id => id === null) && row.received_on === null && row.payment_mode === null
          && row.reference === null && row.notes === null
          || ids.every(uuid) && day(row.received_on) && row.received_on >= row.cancellation_date
            && text(row.payment_mode, 50) && text(row.reference, 200) && text(row.notes, 1000);
      }) || new Set(value.items.map(row => row.id)).size !== value.items.length) throw new Error("Invalid supplier refund evidence.");
  return value.items as Receivable[];
}

export function parseVendorPending(value: unknown): Pending | null {
  if (!record(value) || !uuid(value.id) || !record(value.payload)) return null;
  const p = value.payload;
  if (value.kind === "review" && p.purchase_id === value.id && uuid(p.receivable_account_id) && text(p.notes, 1000)) return value as Pending;
  if (value.kind === "cancel" && uuid(p.review_id) && day(p.cancellation_date) && text(p.reason, 1000)
      && p.confirmation === "CREATE TEST VENDOR REFUND RECEIVABLES") return value as Pending;
  if (value.kind === "receipt" && uuid(p.account_id) && day(p.received_on) && text(p.payment_mode, 50)
      && text(p.reference, 200) && text(p.notes, 1000) && p.confirmation === "RECORD ACTUAL TEST VENDOR REFUND") return value as Pending;
  return null;
}

export function validateVendorResult(value: unknown, pending: Pending, company: string, actor: string): void {
  if (!record(value)) throw new Error("Invalid supplier refund response.");
  if (pending.kind === "review") {
    const row = parseVendorReviews({ items: [value] }, company)[0];
    if (row.purchase_id !== pending.id || row.receivable_account_id !== pending.payload.receivable_account_id
        || row.notes !== pending.payload.notes || row.reviewed_by !== actor) throw new Error("Review response does not match.");
  } else if (pending.kind === "cancel") {
    if (value.purchase_id !== pending.id || !Array.isArray(value.receivables) || value.receivables.length === 0
        || !value.receivables.every((row: unknown) => record(row) && uuid(row.receivable_id)
          && uuid(row.payment_id) && amount(row.amount) && typeof row.replayed === "boolean")
        || new Set(value.receivables.map((row: { receivable_id: string }) => row.receivable_id)).size !== value.receivables.length
        || new Set(value.receivables.map((row: { payment_id: string }) => row.payment_id)).size !== value.receivables.length)
      throw new Error("Invalid supplier cancellation evidence.");
  } else if (value.receivable_id !== pending.id || !uuid(value.receipt_id) || !uuid(value.transaction_id)
      || !uuid(value.voucher_id) || typeof value.replayed !== "boolean") throw new Error("Invalid supplier receipt evidence.");
}

async function request(path: string, options?: RequestInit): Promise<unknown> {
  const response = await tenantFetch(`/api/general-ledger${path}`, {
    ...options, headers: { "Content-Type": "application/json", ...options?.headers },
  });
  let value: unknown;
  try { value = await response.json(); } catch { throw new Error(`Invalid service response (HTTP ${response.status}).`); }
  if (!response.ok) throw new Error(record(value) && typeof value.detail === "string" ? value.detail : `Request failed (HTTP ${response.status}).`);
  return value;
}

export function TestVendorRefunds({ onLedgerChange }: { onLedgerChange?: () => void } = {}) {
  const { user } = useAuth();
  if (import.meta.env.VITE_TEST_VENDOR_REFUNDS_ENABLED !== "true" || !user
      || !uuid(user.company_id) || !uuid(user.user_id) || !["owner", "admin"].includes(user.role)) return null;
  return <VendorWorkflow key={`${user.company_id}:${user.user_id}`} company={user.company_id}
    actor={user.user_id} onLedgerChange={onLedgerChange} />;
}

function VendorWorkflow({ company, actor, onLedgerChange }: { company: string; actor: string; onLedgerChange?: () => void }) {
  const key = `tenali-test-vendor-refund:${company}:${actor}`;
  const [pending, setPending] = useState<Pending | null>(null);
  const [storageError, setStorageError] = useState(false);
  const [reviews, setReviews] = useState<Review[] | null>(null);
  const [rows, setRows] = useState<Receivable[] | null>(null);
  const [purchase, setPurchase] = useState("");
  const [asset, setAsset] = useState("");
  const [reviewNotes, setReviewNotes] = useState("");
  const [reviewId, setReviewId] = useState("");
  const [cancelDay, setCancelDay] = useState(today);
  const [reason, setReason] = useState("");
  const [target, setTarget] = useState("");
  const [bank, setBank] = useState("");
  const [receivedOn, setReceivedOn] = useState(today);
  const [mode, setMode] = useState("");
  const [reference, setReference] = useState("");
  const [notes, setNotes] = useState("");
  const [cancelConfirmed, setCancelConfirmed] = useState(false);
  const [receiptConfirmed, setReceiptConfirmed] = useState(false);
  const [reviewConfirmed, setReviewConfirmed] = useState(false);
  const [reviewRefreshed, setReviewRefreshed] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [message, setMessage] = useState("");
  const mounted = useRef(false);
  const inFlight = useRef(false);
  const invalidate = useRef(onLedgerChange);
  invalidate.current = onLedgerChange;

  const load = async () => {
    const [reviewData, receivableData] = await Promise.all([
      request("/test-vendor-refund-receivable-reviews"), request("/test-vendor-refund-receivables"),
    ]);
    return { reviews: parseVendorReviews(reviewData, company), rows: parseVendorReceivables(receivableData) };
  };
  const refresh = () => {
    if (inFlight.current) return;
    inFlight.current = true; setBusy(true);
    void load().then(data => { if (mounted.current) {
      setReviews(data.reviews); setRows(data.rows);
      if (pending?.kind === "review") setReviewRefreshed(true);
    } })
      .catch(cause => { if (mounted.current) setError(cause instanceof Error ? cause.message : "Refresh failed."); })
      .finally(() => { if (mounted.current) { inFlight.current = false; setBusy(false); } });
  };
  useEffect(() => {
    mounted.current = true;
    try {
      const saved = sessionStorage.getItem(key);
      if (saved) {
        const parsed = parseVendorPending(JSON.parse(saved));
        if (!parsed) throw new Error("Invalid saved request");
        setPending(parsed);
      }
    } catch { setStorageError(true); }
    refresh();
    return () => { mounted.current = false; };
  }, [key]);

  const execute = (item: Pending, retry = false) => {
    if (inFlight.current || storageError || (!retry && pending) || (retry && item.kind === "review")) return;
    if (item.kind !== "review") {
      try { invalidate.current?.(); } catch { setError("Ledger invalidation failed; no request sent."); return; }
    }
    if (!retry) {
      try { sessionStorage.setItem(key, JSON.stringify(item)); setPending(item); }
      catch { setStorageError(true); setError("Cannot save retry evidence; no request sent."); return; }
    }
    if (item.kind === "review") setReviewRefreshed(false);
    inFlight.current = true; setBusy(true); setError(""); setMessage("");
    let invalidationFailed = false;
    const warning = () => invalidationFailed ? " Ledger reports could not be invalidated; refresh them manually." : "";
    const path = item.kind === "review" ? "/test-vendor-refund-receivable-reviews"
      : item.kind === "cancel" ? `/test-vendor-refund-purchases/${encodeURIComponent(item.id)}/cancel`
      : `/test-vendor-refund-receivables/${encodeURIComponent(item.id)}/receive`;
    void request(path, { method: "POST", body: JSON.stringify(item.payload) }).finally(() => {
      if (item.kind !== "review") {
        try { invalidate.current?.(); } catch { invalidationFailed = true;
          if (mounted.current) setError(previous => `${previous}${warning()}`.trim()); }
      }
    }).then(result => {
      validateVendorResult(result, item, company, actor);
      if (!mounted.current) return;
      sessionStorage.removeItem(key); setPending(null); setCancelConfirmed(false); setReceiptConfirmed(false);
      setReviewConfirmed(false); setTarget("");
      setMessage(item.kind === "review" ? "Review saved; no accounting or payment was posted."
        : item.kind === "cancel" ? "Purchase cancelled and refund receivable recorded; no cash received."
        : "Actual supplier receipt recorded.");
      return load().then(data => { if (mounted.current) { setReviews(data.reviews); setRows(data.rows); } })
        .catch(() => { if (mounted.current) setError(`Request succeeded; refresh evidence.${warning()}`); });
    }).catch(cause => {
      if (mounted.current) setError(`${cause instanceof Error ? cause.message : "Request failed."} Outcome may be unknown. ${
        item.kind === "review" ? "Do not retry: review creation is not idempotent. Verify evidence independently."
          : "Verify evidence or retry only the exact saved request; do not record another receipt."}${warning()}`);
    }).finally(() => { if (mounted.current) { inFlight.current = false; setBusy(false); } });
  };
  const clearPending = () => {
    if (inFlight.current || (pending?.kind === "review" && !reviewRefreshed)
        || !window.confirm("Clear only after independently checking the purchase and refund evidence. The limited list does not prove absence. This does not undo a posting. Continue?")) return;
    try { sessionStorage.removeItem(key); setPending(null); setStorageError(false); setReviewRefreshed(false); setError(""); }
    catch { setStorageError(true); setError("Saved evidence could not be cleared."); }
  };
  const submitReview = (e: FormEvent) => {
    e.preventDefault();
    if (!uuid(purchase) || !uuid(asset) || !text(reviewNotes.trim(), 1000) || !reviewConfirmed) return;
    execute({ kind: "review", id: purchase, payload: { purchase_id: purchase, receivable_account_id: asset, notes: reviewNotes.trim() } });
  };
  const submitCancel = (e: FormEvent) => {
    e.preventDefault();
    const review = reviews?.find(row => row.id === reviewId);
    if (!review || !day(cancelDay) || cancelDay > today() || !text(reason.trim(), 1000) || !cancelConfirmed) return;
    execute({ kind: "cancel", id: review.purchase_id, payload: { review_id: review.id, cancellation_date: cancelDay,
      reason: reason.trim(), confirmation: "CREATE TEST VENDOR REFUND RECEIVABLES" } });
  };
  const submitReceipt = (e: FormEvent) => {
    e.preventDefault();
    const row = rows?.find(item => item.id === target && item.receipt_id === null);
    if (!row || !uuid(bank) || !day(receivedOn) || receivedOn < row.cancellation_date || receivedOn > today()
        || !text(mode.trim(), 50) || !text(reference.trim(), 200) || !text(notes.trim(), 1000) || !receiptConfirmed) return;
    execute({ kind: "receipt", id: row.id, payload: { account_id: bank, received_on: receivedOn,
      payment_mode: mode.trim(), reference: reference.trim(), notes: notes.trim(), confirmation: "RECORD ACTUAL TEST VENDOR REFUND" } });
  };
  const disabled = busy || !!pending || storageError;
  return <section>
    <h2>Supplier GST refunds</h2>
    <p>Cancellation reverses the purchase and records a supplier receivable, not cash. Record money only after it actually arrives.
      Whole receipts only; partial receipts and reversal are unsupported. This is not accountant approval.</p>
    <p>Use the exact purchase, asset-ledger and mapped cash-account IDs from the test workspace. Lists are limited to 100 rows.</p>
    {error ? <p role="alert">{error}</p> : null}{message ? <p role="status">{message}</p> : null}
    {storageError ? <p role="alert">Retry storage is unavailable or invalid; all writes are disabled.</p> : null}
    {pending ? <div><p>Saved {pending.kind} request: {pending.id}. Check evidence before clearing.</p>
      {pending.kind !== "review" ? <button type="button" disabled={busy || storageError} onClick={() => execute(pending, true)}>Retry exact saved request</button> : null}
      <button type="button" disabled={busy || (pending.kind === "review" && !reviewRefreshed)}
        onClick={clearPending}>Clear after independent verification</button></div> : null}
    <button type="button" disabled={busy} onClick={refresh}>Refresh supplier evidence</button>
    <form onSubmit={submitReview}><h3>Review a refund receivable account</h3>
      <label>Purchase ID <input value={purchase} onChange={e => { setPurchase(e.target.value); setReviewConfirmed(false); }} disabled={disabled} /></label>
      <label>Asset ledger ID <input value={asset} onChange={e => { setAsset(e.target.value); setReviewConfirmed(false); }} disabled={disabled} /></label>
      <label>Review notes <input value={reviewNotes} onChange={e => { setReviewNotes(e.target.value); setReviewConfirmed(false); }} disabled={disabled} /></label>
      <label><input type="checkbox" checked={reviewConfirmed} onChange={e => setReviewConfirmed(e.target.checked)} disabled={disabled} />
        I reviewed these test account details; this is not CA certification.</label>
      <button disabled={disabled || !uuid(purchase) || !uuid(asset) || !text(reviewNotes.trim(), 1000) || !reviewConfirmed}>Save review</button>
    </form>
    <form onSubmit={submitCancel}><h3>Cancel paid purchase</h3>
      <label>Review <select value={reviewId} onChange={e => { setReviewId(e.target.value); setCancelConfirmed(false); }} disabled={disabled}>
        <option value="">Select review</option>{reviews?.map(r => <option key={r.id} value={r.id}>{r.purchase_id} · {r.receivable_account_id}</option>)}</select></label>
      <label>Cancellation date <input type="date" value={cancelDay} onChange={e => { setCancelDay(e.target.value); setCancelConfirmed(false); }} disabled={disabled} /></label>
      <label>Reason <input value={reason} onChange={e => { setReason(e.target.value); setCancelConfirmed(false); }} disabled={disabled} /></label>
      <label><input type="checkbox" checked={cancelConfirmed} onChange={e => setCancelConfirmed(e.target.checked)} disabled={disabled} />
        Cancel this purchase and create receivables without recording cash.</label>
      <button disabled={disabled || !reviews?.some(r => r.id === reviewId) || !day(cancelDay) || cancelDay > today()
        || !text(reason.trim(), 1000) || !cancelConfirmed}>Cancel and record receivable</button>
    </form>
    <h3>Supplier refund receivables</h3>
    <table><thead><tr><th>Purchase / payment</th><th>Amount</th><th>Status</th><th /></tr></thead><tbody>
      {rows?.map(row => <tr key={row.id}><td>{row.purchase_id} / {row.payment_id}</td><td>₹{row.amount}</td>
        <td>{row.receipt_id ? `Received ${row.received_on} · ${row.reference}` : "Pending — no cash recorded"}</td>
        <td>{!row.receipt_id ? <button type="button" disabled={disabled} onClick={() => { setTarget(row.id); setReceiptConfirmed(false); }}>Record whole receipt</button> : null}</td></tr>)}</tbody></table>
    {target ? <form onSubmit={submitReceipt}><h3>Record actual whole receipt · ₹{rows?.find(row => row.id === target)?.amount}</h3>
      <label>Mapped cash account ID <input value={bank} onChange={e => { setBank(e.target.value); setReceiptConfirmed(false); }} disabled={disabled} /></label>
      <label>Receipt date <input type="date" value={receivedOn} onChange={e => { setReceivedOn(e.target.value); setReceiptConfirmed(false); }} disabled={disabled} /></label>
      <label>Payment mode <input value={mode} onChange={e => { setMode(e.target.value); setReceiptConfirmed(false); }} disabled={disabled} /></label>
      <label>Reference <input value={reference} onChange={e => { setReference(e.target.value); setReceiptConfirmed(false); }} disabled={disabled} /></label>
      <label>Notes <input value={notes} onChange={e => { setNotes(e.target.value); setReceiptConfirmed(false); }} disabled={disabled} /></label>
      <label><input type="checkbox" checked={receiptConfirmed} onChange={e => setReceiptConfirmed(e.target.checked)} disabled={disabled} />
        I confirm the full amount was actually received on this date; this does not transfer money.</label>
      <button disabled={disabled || !uuid(bank) || !day(receivedOn) || receivedOn > today()
        || receivedOn < (rows?.find(row => row.id === target)?.cancellation_date || "9999")
        || !text(mode.trim(), 50) || !text(reference.trim(), 200) || !text(notes.trim(), 1000) || !receiptConfirmed}>Record actual receipt</button>
    </form> : null}
  </section>;
}
