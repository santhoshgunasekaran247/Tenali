import { FormEvent, useEffect, useRef, useState } from "react";
import { useAuth } from "../features/auth";
import { ledgerRequest, type LedgerAccount } from "../features/generalLedger";
import { isUuid } from "../features/testInventoryReceipts";

type ReviewInput = {
  review_reference: string;
  receivable_account_id: string;
  revenue_account_id: string;
  cogs_account_id: string;
  inventory_account_id: string;
  notes: string;
  non_posting_review: true;
};
type SavedReview = { company: string; actor: string; input: ReviewInput };
type Review = ReviewInput & { id: string; company_id: string; reviewed_by: string; state: "review_only" };

function object(value: unknown): value is Record<string, unknown> {
  return !!value && typeof value === "object" && !Array.isArray(value);
}

function inputIsValid(value: unknown): value is ReviewInput {
  if (!object(value)) return false;
  const ids = [value.receivable_account_id, value.revenue_account_id, value.cogs_account_id, value.inventory_account_id];
  return typeof value.review_reference === "string" && value.review_reference === value.review_reference.trim()
    && value.review_reference.length > 0 && value.review_reference.length <= 200
    && typeof value.notes === "string" && value.notes === value.notes.trim()
    && value.notes.length > 0 && value.notes.length <= 1000
    && ids.every(isUuid) && new Set(ids).size === 4 && value.non_posting_review === true;
}

function savedReview(value: unknown, company: string, actor: string): SavedReview {
  if (!object(value) || value.company !== company || value.actor !== actor || !inputIsValid(value.input)) {
    throw new Error("Saved goods review details are invalid.");
  }
  return { company, actor, input: value.input };
}

function parseReview(value: unknown, company: string): Review {
  const input = object(value) ? { ...value, non_posting_review: true } : null;
  if (!object(value) || !isUuid(value.id) || value.company_id !== company || !isUuid(value.reviewed_by)
      || value.state !== "review_only" || !inputIsValid(input)) {
    throw new Error("Goods review response is incomplete or invalid.");
  }
  return { ...input, id: value.id, company_id: company, reviewed_by: value.reviewed_by, state: "review_only" };
}

export function TestGoodsSalesReview({ accounts }: { accounts: LedgerAccount[] }) {
  const { user } = useAuth();
  if (import.meta.env.VITE_TEST_GOODS_SALES_REVIEW_ENABLED !== "true" || !user
      || !["owner", "admin"].includes(user.role) || !isUuid(user.company_id) || !isUuid(user.user_id)) return null;
  return <GoodsSalesReviewPanel key={`${user.company_id}:${user.user_id}`} company={user.company_id}
    actor={user.user_id} accounts={accounts} />;
}

function GoodsSalesReviewPanel({ accounts, company, actor }: { accounts: LedgerAccount[]; company: string; actor: string }) {
  const [reference, setReference] = useState("");
  const [receivable, setReceivable] = useState("");
  const [revenue, setRevenue] = useState("");
  const [cogs, setCogs] = useState("");
  const [inventory, setInventory] = useState("");
  const [notes, setNotes] = useState("");
  const [confirmed, setConfirmed] = useState(false);
  const [pending, setPending] = useState<SavedReview | null>(null);
  const [storageReady, setStorageReady] = useState(false);
  const [storageError, setStorageError] = useState(false);
  const [reviews, setReviews] = useState<Review[] | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [message, setMessage] = useState("");
  const inFlight = useRef(false);
  const mounted = useRef(false);
  const key = `tenali-test-goods-sales-review:${company}:${actor}`;

  const refresh = async () => {
    const response = await ledgerRequest<unknown>("/test-goods-sales-mapping-reviews");
    if (!object(response) || !Array.isArray(response.items)) throw new Error("Goods review list is incomplete.");
    const rows = response.items.map(item => parseReview(item, company));
    if (mounted.current) setReviews(rows);
  };

  useEffect(() => {
    mounted.current = true;
    try {
      const raw = sessionStorage.getItem(key);
      if (raw !== null) setPending(savedReview(JSON.parse(raw), company, actor));
    } catch {
      setStorageError(true);
      setError("Saved review details could not be read. Check the evidence before clearing them.");
    }
    setStorageReady(true);
    void refresh().catch(failure => {
      if (mounted.current) setError(failure instanceof Error ? failure.message : "Could not load goods reviews.");
    });
    return () => { mounted.current = false; };
  }, [company, actor]);

  const execute = async (item: SavedReview, retry: boolean) => {
    if (inFlight.current || storageError || !storageReady) return;
    inFlight.current = true;
    setBusy(true); setError(""); setMessage("");
    try {
      const encoded = JSON.stringify(savedReview(item, company, actor));
      if (!retry) {
        if (sessionStorage.getItem(key) !== null) throw new Error("A saved review already exists.");
        sessionStorage.setItem(key, encoded);
        setPending(item);
      }
      if (sessionStorage.getItem(key) !== encoded) throw new Error("Saved review details changed or are unavailable.");
    } catch (failure) {
      setStorageError(true);
      setError(failure instanceof Error ? failure.message : "Could not save review details.");
      inFlight.current = false; setBusy(false);
      return;
    }
    try {
      const result = await ledgerRequest<unknown>("/test-goods-sales-mapping-reviews", {
        method: "POST", body: JSON.stringify(item.input),
      });
      const review = parseReview(result, company);
      if (review.reviewed_by !== actor || Object.entries(item.input).some(([field, value]) => review[field as keyof Review] !== value)
          || !object(result) || typeof result.replayed !== "boolean") {
        throw new Error("Goods review response does not match the saved request.");
      }
      if (!mounted.current) return;
      sessionStorage.removeItem(key);
      setPending(null); setConfirmed(false);
      setMessage("Goods account review saved. It does not activate or post goods accounting.");
      try { await refresh(); }
      catch { setError("The review was saved, but the list could not be refreshed."); }
    } catch (failure) {
      if (mounted.current) setError(`${failure instanceof Error ? failure.message : "Review request failed."} Outcome may be unknown; retry only the saved request or independently check the evidence.`);
    } finally {
      inFlight.current = false;
      if (mounted.current) setBusy(false);
    }
  };

  const submit = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    const input: ReviewInput = { review_reference: reference.trim(), receivable_account_id: receivable,
      revenue_account_id: revenue, cogs_account_id: cogs, inventory_account_id: inventory,
      notes: notes.trim(), non_posting_review: true };
    const validAccount = (id: string, type: LedgerAccount["account_type"]) =>
      accounts.some(account => account.id === id && account.is_active && account.account_type === type);
    if (!confirmed || !inputIsValid(input) || !validAccount(receivable, "asset")
        || !validAccount(inventory, "asset") || !validAccount(revenue, "income") || !validAccount(cogs, "expense")) {
      setError("Select four distinct active accounts of the required types and confirm the review.");
      return;
    }
    if (!pending) void execute({ company, actor, input }, false);
  };

  const clearSaved = () => {
    if (!window.confirm("Clear only after independently checking whether this review was saved. This does not undo a review. Continue?")) return;
    try { sessionStorage.removeItem(key); setPending(null); setStorageError(false); setError(""); }
    catch { setStorageError(true); setError("Saved review details could not be cleared."); }
  };
  const refreshEvidence = () => {
    setError(""); setMessage("");
    void refresh().then(() => { if (mounted.current) setMessage("Goods review evidence refreshed."); })
      .catch(failure => {
        if (mounted.current) {
          setReviews(null);
          setError(failure instanceof Error ? failure.message : "Could not refresh goods reviews.");
        }
      });
  };
  const disabled = busy || !storageReady || storageError || !!pending;
  const selectAccount = (label: string, value: string, set: (value: string) => void, type: LedgerAccount["account_type"]) =>
    <label>{label}<select required value={value} disabled={disabled} onChange={event => { set(event.target.value); setConfirmed(false); }}>
      <option value="">Select an account</option>
      {accounts.filter(account => account.is_active && account.account_type === type).map(account =>
        <option key={account.id} value={account.id}>{account.code} · {account.name}</option>)}
    </select></label>;
  return <section className="ops-card">
    <div className="ops-card-head"><h2>Goods-sales ledger review</h2></div>
    <p>Review only: this does not enable goods sales, inventory valuation or COGS, and is not accountant certification.</p>
    {error ? <p role="alert">{error}</p> : null}
    {message ? <p role="status">{message}</p> : null}
    {pending ? <p>Saved uncertain review: {pending.input.review_reference}.
      <button type="button" disabled={busy || storageError} onClick={() => void execute(pending, true)}>Retry saved review</button></p> : null}
    <button type="button" disabled={busy} onClick={refreshEvidence}>Refresh goods review evidence</button>
    {pending || storageError ? <button type="button" disabled={busy} onClick={clearSaved}>Clear after checking evidence</button> : null}
    <form onSubmit={submit}>
      <label>Review reference<input required maxLength={200} value={reference} disabled={disabled}
        onChange={event => { setReference(event.target.value); setConfirmed(false); }} /></label>
      {selectAccount("Receivable asset", receivable, setReceivable, "asset")}
      {selectAccount("Goods revenue", revenue, setRevenue, "income")}
      {selectAccount("Cost of goods expense", cogs, setCogs, "expense")}
      {selectAccount("Inventory asset", inventory, setInventory, "asset")}
      <label>Review notes<textarea required maxLength={1000} value={notes} disabled={disabled}
        onChange={event => { setNotes(event.target.value); setConfirmed(false); }} /></label>
      <label><input type="checkbox" checked={confirmed} disabled={disabled}
        onChange={event => setConfirmed(event.target.checked)} /> I reviewed these accounts; this is not a posting.</label>
      <button type="submit" disabled={disabled || !confirmed}>Save goods account review</button>
    </form>
    {reviews ? <>
      <p>{reviews.length} recent reviews shown (maximum 100); this limited list cannot prove a review is absent.</p>
      <ul>{reviews.map(review => <li key={review.id}>{review.review_reference}: receivable {review.receivable_account_id},
        revenue {review.revenue_account_id}, COGS {review.cogs_account_id}, inventory {review.inventory_account_id};
        reviewer {review.reviewed_by}; notes {review.notes}</li>)}</ul>
    </> : null}
  </section>;
}
