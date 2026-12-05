import { FormEvent, useEffect, useRef, useState } from "react";
import { api } from "../api";
import { useAuth } from "../features/auth";
import { tenantFetch } from "../features/tenantTransport";

type Review = { id: string; company_id: string; sales_mapping_id: string; liability_account_id: string;
  notes: string; reviewed_by: string; created_at: string };
type SalesMapping = { id: string; notes: string; receivable_account_id: string; revenue_account_id: string;
  cgst_account_id: string | null; sgst_account_id: string | null; igst_account_id: string | null };
type Liability = { id: string; code: string; name: string };
type Obligation = {
  id: string; invoice_id: string; payment_id: string; amount: string; cancellation_date: string;
  obligation_voucher_id: string; payout_id: string | null; paid_on: string | null;
  account_id: string | null; transaction_id: string | null; payout_voucher_id: string | null;
  payment_mode: string | null; reference: string | null; notes: string | null; paid_by: string | null;
  partial_paid: string | null; outstanding: string | null; partial_count: number | null;
};
type Bank = { id: string; nickname: string };
type Invoice = { id: string; invoice_number: string };
type CancelInput = { review_id: string; cancellation_date: string; reason: string; confirmation: "CREATE TEST REFUND OBLIGATIONS" };
type PayoutInput = {
  account_id: string; paid_on: string; payment_mode: string; reference: string; notes: string;
  confirmation: "RECORD ACTUAL TEST REFUND";
};
type ReviewInput = { sales_mapping_id: string; liability_account_id: string; notes: string };
type PartialInput = { request_id: string; amount: string; account_id: string; paid_on: string;
  payment_mode: string; reference: string; notes: string; confirmation: "RECORD ACTUAL TEST PARTIAL REFUND" };
type Pending = { kind: "cancel"; id: string; payload: CancelInput } | { kind: "payout"; id: string; payload: PayoutInput }
  | { kind: "review"; id: string; payload: ReviewInput } | { kind: "partial"; id: string; payload: PartialInput };
type PartialPayout = { id: string; obligation_id: string; request_id: string; amount: string; account_id: string;
  transaction_id: string; voucher_id: string; paid_on: string; payment_mode: string; reference: string;
  notes: string; paid_by: string };
type LiabilitySummary = { as_of: string; obligation_count: number; pending_count: number;
  obligations: string; paid: string; outstanding: string; limitation: string };

const uuid = (value: unknown): value is string =>
  typeof value === "string" && /^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$/i.test(value);
const record = (value: unknown): value is Record<string, unknown> =>
  !!value && typeof value === "object" && !Array.isArray(value);
const date = (value: unknown): value is string => {
  if (typeof value !== "string" || !/^\d{4}-\d{2}-\d{2}$/.test(value)) return false;
  const parsed = new Date(`${value}T00:00:00Z`);
  return !Number.isNaN(parsed.valueOf()) && parsed.toISOString().slice(0, 10) === value;
};
const text = (value: unknown, max: number): value is string =>
  typeof value === "string" && value === value.trim() && value.length > 0 && value.length <= max;
const amount = (value: unknown): value is string =>
  typeof value === "string" && /^(?:0|[1-9]\d{0,11})\.\d{2}$/.test(value) && /[1-9]/.test(value);
const nonnegativeAmount = (value: unknown): value is string => value === "0.00" || amount(value);
const aggregateAmount = (value: unknown): value is string =>
  typeof value === "string" && /^(?:0|[1-9]\d*)\.\d{2}$/.test(value);
const cents = (value: string) => BigInt(value.replace(".", ""));
export function parseLiabilitySummary(value: unknown, asOf: string): LiabilitySummary {
  if (!record(value) || value.as_of !== asOf || !Number.isSafeInteger(value.obligation_count)
      || !Number.isSafeInteger(value.pending_count) || Number(value.obligation_count) < 0
      || Number(value.pending_count) < 0 || Number(value.pending_count) > Number(value.obligation_count)
      || !aggregateAmount(value.obligations) || !aggregateAmount(value.paid)
      || !aggregateAmount(value.outstanding) || cents(value.paid) + cents(value.outstanding) !== cents(value.obligations)
      || !text(value.limitation, 1000)) throw new Error("Invalid refund liability summary.");
  return { as_of: asOf, obligation_count: Number(value.obligation_count), pending_count: Number(value.pending_count),
    obligations: value.obligations, paid: value.paid, outstanding: value.outstanding, limitation: value.limitation };
}
const today = () => {
  const d = new Date();
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`;
};

export function parseRefundReviews(value: unknown, company: string): Review[] {
  if (!record(value) || !Array.isArray(value.items) || value.items.length > 100) throw new Error("Invalid refund review list.");
  const rows = value.items;
  if (!rows.every(row => record(row) && uuid(row.id) && row.company_id === company
    && uuid(row.sales_mapping_id) && uuid(row.liability_account_id) && text(row.notes, 1000)
    && uuid(row.reviewed_by) && row.state === "review_only" && typeof row.created_at === "string")
    || new Set(rows.map(row => row.id)).size !== rows.length) throw new Error("Invalid refund review evidence.");
  return rows as Review[];
}

export function parseRefundObligations(value: unknown): Obligation[] {
  if (!record(value) || !Array.isArray(value.items) || value.items.length > 100) throw new Error("Invalid refund obligation list.");
  const rows = value.items;
  if (!rows.every(row => {
    if (!record(row) || !uuid(row.id) || !uuid(row.invoice_id) || !uuid(row.payment_id)
        || !amount(row.amount) || !date(row.cancellation_date) || !uuid(row.obligation_voucher_id)) return false;
    const links = [row.payout_id, row.account_id, row.transaction_id, row.payout_voucher_id];
    const validPayout = links.every(item => item === null) && row.paid_on === null && row.payment_mode === null
      && row.reference === null && row.notes === null && row.paid_by === null
      || links.every(uuid) && date(row.paid_on) && row.paid_on >= row.cancellation_date
        && text(row.payment_mode, 50) && text(row.reference, 200) && text(row.notes, 1000) && uuid(row.paid_by);
    if (!validPayout) return false;
    if (row.partial_paid === undefined && row.outstanding === undefined && row.partial_count === undefined) return true;
    return nonnegativeAmount(row.partial_paid) && nonnegativeAmount(row.outstanding)
      && Number.isSafeInteger(row.partial_count) && Number(row.partial_count) >= 0
      && (row.payout_id === null ? cents(row.partial_paid) + cents(row.outstanding) === cents(row.amount)
        : row.partial_paid === "0.00" && row.outstanding === "0.00" && row.partial_count === 0)
      && (row.partial_count === 0 ? row.partial_paid === "0.00" : row.partial_paid !== "0.00");
  }) || new Set(rows.map(row => row.id)).size !== rows.length) throw new Error("Invalid refund obligation evidence.");
  return rows.map(row => ({ ...row, partial_paid: row.partial_paid ?? null,
    outstanding: row.outstanding ?? null, partial_count: row.partial_count ?? null })) as Obligation[];
}

export function parsePartialPayouts(value: unknown, obligationId: string): { items: PartialPayout[]; has_more: boolean } {
  if (!record(value) || value.obligation_id !== obligationId || !Array.isArray(value.items)
      || value.items.length > 100 || typeof value.has_more !== "boolean"
      || !value.items.every((row: unknown) => record(row) && uuid(row.id) && row.obligation_id === obligationId
        && uuid(row.request_id) && amount(row.amount) && uuid(row.account_id) && uuid(row.transaction_id)
        && uuid(row.voucher_id) && date(row.paid_on) && text(row.payment_mode, 50)
        && text(row.reference, 200) && text(row.notes, 1000) && uuid(row.paid_by))
      || new Set(value.items.map(row => row.id)).size !== value.items.length) {
    throw new Error("Invalid partial refund evidence.");
  }
  return { items: value.items as PartialPayout[], has_more: value.has_more };
}

export function parseRefundReviewChoices(mappings: unknown, ledgers: unknown, company: string):
  { mappings: SalesMapping[]; liabilities: Liability[] } {
  if (!record(mappings) || !Array.isArray(mappings.items) || mappings.items.length > 100 || !Array.isArray(ledgers)
      || !mappings.items.every((item: unknown) => record(item) && uuid(item.id) && item.company_id === company
        && uuid(item.receivable_account_id) && uuid(item.revenue_account_id)
        && [item.cgst_account_id, item.sgst_account_id, item.igst_account_id].every(id => id === null || uuid(id))
        && uuid(item.reviewed_by) && item.state === "review_only" && text(item.notes, 1000)
        && typeof item.created_at === "string")
      || new Set(mappings.items.map(item => item.id)).size !== mappings.items.length
      || !ledgers.every((item: unknown) => record(item) && uuid(item.id) && typeof item.code === "string"
        && typeof item.name === "string" && typeof item.is_active === "boolean"
        && ["asset", "liability", "equity", "income", "expense"].includes(String(item.account_type)))
      || new Set(ledgers.map(item => item.id)).size !== ledgers.length) {
    throw new Error("Invalid GST mapping or ledger account choices.");
  }
  return { mappings: mappings.items as SalesMapping[],
    liabilities: ledgers.filter(item => item.is_active && item.account_type === "liability") as Liability[] };
}

export function parseRefundPending(value: unknown): Pending | null {
  if (!record(value) || !uuid(value.id) || !record(value.payload)) return null;
  const p = value.payload;
  if (value.kind === "review" && value.id === p.sales_mapping_id && uuid(p.sales_mapping_id)
      && uuid(p.liability_account_id) && text(p.notes, 1000)) return value as Pending;
  if (value.kind === "cancel" && uuid(p.review_id) && date(p.cancellation_date) && text(p.reason, 1000)
      && p.confirmation === "CREATE TEST REFUND OBLIGATIONS") return value as Pending;
  if (value.kind === "payout" && uuid(p.account_id) && date(p.paid_on) && text(p.payment_mode, 50)
      && text(p.reference, 200) && text(p.notes, 1000) && p.confirmation === "RECORD ACTUAL TEST REFUND") return value as Pending;
  if (value.kind === "partial" && uuid(p.request_id) && amount(p.amount) && uuid(p.account_id)
      && date(p.paid_on) && text(p.payment_mode, 50) && text(p.reference, 200) && text(p.notes, 1000)
      && p.confirmation === "RECORD ACTUAL TEST PARTIAL REFUND") return value as Pending;
  return null;
}

export function validateRefundResult(value: unknown, pending: Pending, company?: string, actor?: string): void {
  if (!record(value)) throw new Error("Invalid refund response.");
  if (pending.kind === "review") {
    const row = parseRefundReviews({ items: [value] }, company ?? "")[0];
    if (row.reviewed_by !== actor || row.sales_mapping_id !== pending.payload.sales_mapping_id
        || row.liability_account_id !== pending.payload.liability_account_id || row.notes !== pending.payload.notes) {
      throw new Error("Review response does not match the submitted evidence.");
    }
  } else if (pending.kind === "cancel") {
    if (value.invoice_id !== pending.id || !Array.isArray(value.obligations) || !value.obligations.length
        || !value.obligations.every((row: unknown) => record(row) && uuid(row.obligation_id)
          && uuid(row.payment_id) && amount(row.amount) && typeof row.replayed === "boolean")
        || new Set(value.obligations.map((row: { obligation_id: string }) => row.obligation_id)).size !== value.obligations.length
        || new Set(value.obligations.map((row: { payment_id: string }) => row.payment_id)).size !== value.obligations.length) {
      throw new Error("Invalid cancellation evidence.");
    }
  } else if (value.obligation_id !== pending.id || !uuid(value.payout_id) || !uuid(value.transaction_id) || !uuid(value.voucher_id)
      || (pending.kind === "partial" && (value.request_id !== pending.payload.request_id || value.amount !== pending.payload.amount))
      || typeof value.replayed !== "boolean") {
    throw new Error("Invalid payout evidence.");
  }
}

async function request(path: string, options?: RequestInit): Promise<unknown> {
  const response = await tenantFetch(`/api/general-ledger${path}`, {
    ...options, headers: { "Content-Type": "application/json", ...options?.headers },
  });
  let result: unknown;
  try { result = await response.json(); } catch { throw new Error(`Invalid refund service response (HTTP ${response.status}).`); }
  if (!response.ok) {
    const detail = record(result) ? result.detail : null;
    throw new Error(typeof detail === "string" ? detail : `Refund request failed (HTTP ${response.status}).`);
  }
  return result;
}

function choices(accounts: unknown, invoices: unknown, company: string): { banks: Bank[]; invoices: Invoice[]; more: boolean } {
  if (!record(accounts) || !Array.isArray(accounts.items) || !record(invoices) || !Array.isArray(invoices.items)
      || !(invoices.next_cursor == null || typeof invoices.next_cursor === "string")
      || !accounts.items.every((a: unknown) => record(a) && uuid(a.id) && a.company_id === company
        && typeof a.nickname === "string" && typeof a.account_type === "string" && typeof a.is_active === "boolean"
        && typeof a.opening_balance === "number" && (a.party_id == null || uuid(a.party_id)))
      || !invoices.items.every((i: unknown) => record(i) && uuid(i.id) && i.company_id === company
        && typeof i.invoice_number === "string" && typeof i.status === "string"
        && (i.test_sales_gst_voucher_id == null || uuid(i.test_sales_gst_voucher_id)))) {
    throw new Error("Invalid invoice or cash account choices.");
  }
  return {
    banks: accounts.items.filter(a => a.is_active && ["cash", "bank"].includes(a.account_type)
      && a.party_id == null && a.opening_balance === 0).map(a => ({ id: a.id, nickname: a.nickname })),
    invoices: invoices.items.filter(i => i.status === "POSTED" && uuid(i.test_sales_gst_voucher_id))
      .map(i => ({ id: i.id, invoice_number: i.invoice_number })),
    more: !!invoices.next_cursor,
  };
}

export function TestGstRefunds({ onLedgerChange }: { onLedgerChange?: () => void } = {}) {
  const { user } = useAuth();
  if (import.meta.env.VITE_TEST_GST_REFUNDS_ENABLED !== "true" || !user
      || !uuid(user.company_id) || !uuid(user.user_id) || !["owner", "admin"].includes(user.role)) return null;
  return <RefundWorkflow key={`${user.company_id}:${user.user_id}`} company={user.company_id} actor={user.user_id}
    onLedgerChange={onLedgerChange} />;
}

function RefundWorkflow({ company, actor, onLedgerChange }: { company: string; actor: string; onLedgerChange?: () => void }) {
  const partialEnabled = import.meta.env.VITE_TEST_GST_PARTIAL_REFUNDS_ENABLED === "true";
  const storageKey = `tenali-test-gst-refund:${company}:${actor}`;
  const [pending, setPending] = useState<Pending | null>(null);
  const [storageError, setStorageError] = useState(false);
  const [reviews, setReviews] = useState<Review[] | null>(null);
  const [mappings, setMappings] = useState<SalesMapping[] | null>(null);
  const [liabilities, setLiabilities] = useState<Liability[]>([]);
  const [reviewChoiceError, setReviewChoiceError] = useState("");
  const [reviewChoicesBusy, setReviewChoicesBusy] = useState(false);
  const [mappingId, setMappingId] = useState("");
  const [liabilityId, setLiabilityId] = useState("");
  const [reviewNotes, setReviewNotes] = useState("");
  const [reviewConfirmed, setReviewConfirmed] = useState(false);
  const [reviewRefreshed, setReviewRefreshed] = useState(false);
  const [rows, setRows] = useState<Obligation[] | null>(null);
  const [banks, setBanks] = useState<Bank[]>([]);
  const [invoices, setInvoices] = useState<Invoice[]>([]);
  const [more, setMore] = useState(false);
  const [invoiceId, setInvoiceId] = useState("");
  const [reviewId, setReviewId] = useState("");
  const [cancelDate, setCancelDate] = useState(today);
  const [reason, setReason] = useState("");
  const [cancelConfirmed, setCancelConfirmed] = useState(false);
  const [target, setTarget] = useState("");
  const [payoutKind, setPayoutKind] = useState<"full" | "partial">("full");
  const [partialAmount, setPartialAmount] = useState("");
  const [history, setHistory] = useState<{ id: string; items: PartialPayout[]; has_more: boolean } | null>(null);
  const [summaryDate, setSummaryDate] = useState(today);
  const [summary, setSummary] = useState<LiabilitySummary | null>(null);
  const [account, setAccount] = useState("");
  const [paidOn, setPaidOn] = useState(today);
  const [mode, setMode] = useState("");
  const [reference, setReference] = useState("");
  const [notes, setNotes] = useState("");
  const [paidConfirmed, setPaidConfirmed] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [message, setMessage] = useState("");
  const mounted = useRef(false);
  const inFlight = useRef(false);
  const choicesInFlight = useRef(false);
  const invalidateLedger = useRef(onLedgerChange);
  invalidateLedger.current = onLedgerChange;

  const load = async () => {
    const [reviewData, obligations, accounts, invoiceData] = await Promise.all([
      request("/test-gst-refund-liability-reviews"), request("/test-gst-refund-obligations"),
      api.accounts({ active_only: true }), api.invoices({ page_size: 100 }),
    ]);
    return { reviews: parseRefundReviews(reviewData, company), rows: parseRefundObligations(obligations),
      ...choices(accounts, invoiceData, company) };
  };
  const apply = (data: Awaited<ReturnType<typeof load>>) => {
    setReviews(data.reviews); setRows(data.rows); setBanks(data.banks); setInvoices(data.invoices); setMore(data.more);
  };
  const refreshReviewChoices = () => {
    if (choicesInFlight.current || inFlight.current) return;
    choicesInFlight.current = true; setReviewChoicesBusy(true); setReviewChoiceError("");
    void Promise.all([request("/test-sales-gst-mapping-reviews"), request("/accounts")])
      .then(([mappingData, ledgerData]) => parseRefundReviewChoices(mappingData, ledgerData, company))
      .then(data => { if (mounted.current) { setMappings(data.mappings); setLiabilities(data.liabilities); } })
      .catch(cause => { if (mounted.current) { setMappings(null); setLiabilities([]);
        setReviewChoiceError(cause instanceof Error ? cause.message : "Unable to load refund review choices."); } })
      .finally(() => { if (mounted.current) { choicesInFlight.current = false; setReviewChoicesBusy(false); } });
  };
  useEffect(() => {
    mounted.current = true;
    try {
      const saved = sessionStorage.getItem(storageKey);
      if (saved) {
        const parsed = parseRefundPending(JSON.parse(saved));
        if (!parsed) throw new Error("Invalid saved refund request.");
        setPending(parsed);
      }
    } catch { setStorageError(true); }
    refreshReviewChoices();
    inFlight.current = true; setBusy(true);
    void load().then(data => { if (mounted.current) apply(data); })
      .catch(cause => { if (mounted.current) setError(cause instanceof Error ? cause.message : "Unable to load test refunds."); })
      .finally(() => { if (mounted.current) { inFlight.current = false; setBusy(false); } });
    return () => { mounted.current = false; };
  }, [company, actor]);

  const refresh = () => {
    if (inFlight.current) return;
    inFlight.current = true; setBusy(true); setError(""); setMessage(""); setHistory(null);
    if (pending?.kind === "review") setReviewRefreshed(false);
    void load().then(data => { if (mounted.current) {
      apply(data); if (pending?.kind === "review") setReviewRefreshed(true);
      setMessage("Refund evidence refreshed.");
    } })
      .catch(cause => { if (mounted.current) { setRows(null); setReviews(null); setError(cause instanceof Error ? cause.message : "Refresh failed."); } })
      .finally(() => { if (mounted.current) { inFlight.current = false; setBusy(false); } });
  };

  const execute = (item: Pending, isRetry = false) => {
    if (inFlight.current || storageError || (!isRetry && pending) || (isRetry && item.kind === "review")
        || (item.kind === "partial" && !partialEnabled)) return;
    if (item.kind !== "review") {
      try { invalidateLedger.current?.(); }
      catch { setError("The ledger view could not be invalidated; no posting request was sent."); return; }
      setSummary(null);
    }
    if (!isRetry) {
      try { sessionStorage.setItem(storageKey, JSON.stringify(item)); setPending(item); }
      catch { setStorageError(true); setError("Cannot safely save retry details in this browser; no request was sent."); return; }
    }
    if (item.kind === "review") setReviewRefreshed(false);
    inFlight.current = true; setBusy(true); setError(""); setMessage("");
    let invalidationFailed = false;
    const invalidationWarning = () => invalidationFailed ? " Ledger reports could not be invalidated; refresh them manually." : "";
    const path = item.kind === "review" ? "/test-gst-refund-liability-reviews" : item.kind === "cancel"
      ? `/test-gst-refund-invoices/${encodeURIComponent(item.id)}/cancel`
      : item.kind === "partial" ? `/test-gst-refund-obligations/${encodeURIComponent(item.id)}/partial-payouts`
      : `/test-gst-refund-obligations/${encodeURIComponent(item.id)}/settle`;
    void request(path, { method: "POST", body: JSON.stringify(item.payload) }).finally(() => {
      if (item.kind !== "review") {
        if (mounted.current) setSummary(null);
        try { invalidateLedger.current?.(); }
        catch { invalidationFailed = true;
          if (mounted.current) setError(previous => `${previous}${invalidationWarning()}`.trim()); }
      }
    }).then(result => {
      validateRefundResult(result, item, company, actor);
      if (!mounted.current) return;
      sessionStorage.removeItem(storageKey);
      setPending(null); setTarget(""); setHistory(null); setPaidConfirmed(false); setCancelConfirmed(false);
      if (item.kind === "review") {
        setReviewId((result as Review).id); setReviewConfirmed(false); setReviewNotes("");
        setMessage("Refund liability review saved; it does not post or certify accounting treatment.");
      } else setMessage(item.kind === "cancel" ? "Cancellation and refund obligations recorded."
        : item.kind === "partial" ? "Partial payout recorded." : "Full payout recorded.");
      return load().then(data => { if (mounted.current) apply(data); }).catch(() => {
        if (mounted.current) setError(`The request succeeded, but the list could not be refreshed. Refresh the evidence.${invalidationWarning()}`);
      });
    }).catch(cause => {
      if (mounted.current) setError((item.kind === "review"
        ? `${cause instanceof Error ? cause.message : "Review request failed."} Outcome may be unknown. Do not retry: review creation is not idempotent and can create duplicates. Refresh and independently verify the review evidence.`
        : `${cause instanceof Error ? cause.message : "Refund request failed."} Outcome may be unknown. Refresh evidence or retry the exact saved request; do not make another payment.`) + invalidationWarning());
    }).finally(() => { if (mounted.current) { inFlight.current = false; setBusy(false); } });
  };
  const clearRetry = () => {
    if (inFlight.current || (pending?.kind === "review" && !reviewRefreshed)
        || !window.confirm(pending?.kind === "review"
          ? "Clear only after independently verifying whether this review was created. Creating another can duplicate an existing review; the limited list does not prove absence. Continue?"
          : "Clear the saved request only after independently checking the invoice and refund evidence. This does not undo or retry any posting. Continue?")) return;
    try { sessionStorage.removeItem(storageKey); setPending(null); setStorageError(false); setReviewRefreshed(false); setError(""); }
    catch { setStorageError(true); setError("The saved request could not be cleared."); }
  };
  const mapping = mappings?.find(row => row.id === mappingId);
  const eligibleLiabilities = liabilities.filter(row => mapping && ![
    mapping.receivable_account_id, mapping.revenue_account_id, mapping.cgst_account_id,
    mapping.sgst_account_id, mapping.igst_account_id,
  ].includes(row.id));
  const canReview = !!reviews && !!mapping && eligibleLiabilities.some(row => row.id === liabilityId)
    && text(reviewNotes.trim(), 1000) && reviewConfirmed;
  const createReview = (event: FormEvent) => {
    event.preventDefault();
    if (!canReview || choicesInFlight.current) return;
    execute({ kind: "review", id: mappingId, payload: { sales_mapping_id: mappingId,
      liability_account_id: liabilityId, notes: reviewNotes.trim() } });
  };
  const cancel = (event: FormEvent) => {
    event.preventDefault();
    if (!reviews || !rows || !uuid(invoiceId) || !reviews.some(row => row.id === reviewId)
        || !date(cancelDate) || cancelDate > today() || !text(reason.trim(), 1000) || !cancelConfirmed) return;
    execute({ kind: "cancel", id: invoiceId, payload: { review_id: reviewId, cancellation_date: cancelDate,
      reason: reason.trim(), confirmation: "CREATE TEST REFUND OBLIGATIONS" } });
  };
  const settle = (event: FormEvent) => {
    event.preventDefault();
    const obligation = rows?.find(row => row.id === target && row.payout_id === null);
    if (!obligation || !banks.some(bank => bank.id === account) || !date(paidOn) || paidOn < obligation.cancellation_date
        || paidOn > today() || !text(mode.trim(), 50) || !text(reference.trim(), 200) || !text(notes.trim(), 1000)
        || !paidConfirmed) return;
    if (payoutKind === "partial") {
      if (!partialEnabled || obligation.outstanding === null || !amount(partialAmount)
          || cents(partialAmount) > cents(obligation.outstanding)) return;
      let requestId: string;
      try { requestId = window.crypto.randomUUID(); }
      catch { setError("A secure unique request ID is unavailable; no payment was recorded."); return; }
      execute({ kind: "partial", id: obligation.id, payload: { request_id: requestId, amount: partialAmount,
        account_id: account, paid_on: paidOn, payment_mode: mode.trim(), reference: reference.trim(), notes: notes.trim(),
        confirmation: "RECORD ACTUAL TEST PARTIAL REFUND" } });
    } else {
      if (obligation.partial_count !== null && obligation.partial_count !== 0) return;
      execute({ kind: "payout", id: obligation.id, payload: { account_id: account, paid_on: paidOn,
        payment_mode: mode.trim(), reference: reference.trim(), notes: notes.trim(), confirmation: "RECORD ACTUAL TEST REFUND" } });
    }
  };
  const loadHistory = (obligationId: string) => {
    if (inFlight.current) return;
    inFlight.current = true; setBusy(true); setError(""); setHistory(null);
    void request(`/test-gst-refund-obligations/${encodeURIComponent(obligationId)}/partial-payouts`)
      .then(value => parsePartialPayouts(value, obligationId))
      .then(result => { if (mounted.current) setHistory({ id: obligationId, ...result }); })
      .catch(cause => { if (mounted.current) setError(cause instanceof Error ? cause.message : "Unable to load partial refunds."); })
      .finally(() => { if (mounted.current) { inFlight.current = false; setBusy(false); } });
  };
  const loadSummary = () => {
    if (inFlight.current || !date(summaryDate)) return;
    inFlight.current = true; setBusy(true); setError(""); setSummary(null);
    void request(`/test-gst-refund-liability-summary?as_of=${encodeURIComponent(summaryDate)}`)
      .then(value => parseLiabilitySummary(value, summaryDate))
      .then(result => { if (mounted.current) setSummary(result); })
      .catch(cause => { if (mounted.current) setError(cause instanceof Error ? cause.message : "Unable to load refund liability summary."); })
      .finally(() => { if (mounted.current) { inFlight.current = false; setBusy(false); } });
  };
  const selected = rows?.find(row => row.id === target && row.payout_id === null);
  const canCancel = !!reviews && uuid(invoiceId) && reviews.some(row => row.id === reviewId)
    && date(cancelDate) && cancelDate <= today() && text(reason.trim(), 1000) && cancelConfirmed;
  const canSettle = !!selected && banks.some(bank => bank.id === account) && date(paidOn)
    && paidOn >= selected.cancellation_date && paidOn <= today()
    && text(mode.trim(), 50) && text(reference.trim(), 200) && text(notes.trim(), 1000) && paidConfirmed
    && (payoutKind === "partial" ? partialEnabled && selected.outstanding !== null && amount(partialAmount)
      && cents(partialAmount) <= cents(selected.outstanding)
      : selected.partial_count === null || selected.partial_count === 0);
  const openPayout = (id: string, kind: "full" | "partial") => {
    setTarget(id); setPayoutKind(kind); setPartialAmount(""); setAccount(""); setPaidOn(today());
    setMode(""); setReference(""); setNotes(""); setPaidConfirmed(false);
  };

  return <section className="ops-card">
    <h2>GST customer refunds</h2>
    <div className="gl-critical-warning" role="note">
      <strong>Available only for companies enabled for ledger accounting.</strong>
      <p>Cancellation creates a ledger liability for each unreversed collection, without paying cash. {partialEnabled
        ? "Separately enabled partial payouts may record only money already paid; payout reversal is unsupported."
        : "Partial payouts are unavailable unless separately enabled; payout reversal is unsupported."}</p>
      <p>Record a payout only after the money actually moved. This records your attestation; it does not transfer or independently verify payment. The existing refund page and totals exclude these obligations.</p>
      <label>Liability summary date<input type="date" value={summaryDate} disabled={busy}
        onChange={event => { setSummaryDate(event.target.value); setSummary(null); }} /></label>
      <button type="button" disabled={busy || !date(summaryDate)} onClick={loadSummary}>Show test refund liability summary</button>
      {summary ? <p role="status">Through {summary.as_of}: {summary.pending_count} pending of {summary.obligation_count} obligations;
        obligations ₹{summary.obligations}, paid ₹{summary.paid}, outstanding ₹{summary.outstanding}. {summary.limitation}</p> : null}
      <p>A separately reviewed liability account for the original sales GST mapping is required. Review is an account selection, not accountant certification; the server verifies eligibility and period locks.</p>
    </div>
    {error ? <p role="alert">{error}</p> : null}
    {message ? <p role="status">{message}</p> : null}
    <button type="button" className="btn btn-secondary" disabled={busy} onClick={refresh}>Refresh test refund evidence</button>
    {(pending || storageError) ? <div role="alert">
      <p>{storageError ? "Saved retry details are unavailable or invalid. Check the evidence before clearing them; new requests are blocked."
        : pending?.kind === "review"
          ? `Review creation for mapping ${pending.payload.sales_mapping_id}, liability ${pending.payload.liability_account_id}, notes “${pending.payload.notes}” may have succeeded. Do not retry: review creation is not idempotent and can create duplicates. Refresh and independently inspect the evidence.`
          : `A ${pending?.kind === "cancel" ? "cancellation" : "payout"} request for ${pending?.id} is saved. Its outcome may be unknown. Retry only the same details; do not pay twice.`}</p>
      <p>Retry details are stored only in this browser tab and may be lost when it closes; other tabs cannot see them. Check the evidence and actual payment before taking any further action.</p>
      {pending?.kind === "partial" && !partialEnabled ? <p>Partial refund retry is disabled by the web flag; retain the saved request and independently check the payout.</p> : null}
      {pending && pending.kind !== "review" && !storageError && (pending.kind !== "partial" || partialEnabled)
        ? <button type="button" disabled={busy} onClick={() => execute(pending, true)}>Retry exact saved request</button> : null}
      {pending?.kind === "review" && !reviewRefreshed ? <p>Refresh refund evidence before clearing this request. A missing review in the latest 100 does not prove it was not created.</p> : null}
      <button type="button" disabled={busy || (pending?.kind === "review" && !reviewRefreshed)} onClick={clearRetry}>Clear saved request after checking</button>
    </div> : null}
    <h3>Review a test refund liability account</h3>
    <p role="note">Select the sales GST mapping originally used by the invoice and a distinct active liability ledger. This immutable review makes no posting, does not certify accountant qualifications, and does not activate the test flow. Review creation is not idempotent.</p>
    {reviewChoiceError ? <p role="alert">{reviewChoiceError}</p> : null}
    <button type="button" disabled={busy || reviewChoicesBusy} onClick={refreshReviewChoices}>Refresh mapping and liability choices</button>
    {!mappings ? <p>{reviewChoicesBusy ? "Loading review choices..." : "Review choices unavailable."}</p> : <form className="gl-form" onSubmit={createReview}>
      <label>Existing sales GST mapping<select required disabled={busy || !!pending || storageError || reviewChoicesBusy} value={mappingId}
        onChange={event => { setMappingId(event.target.value); setLiabilityId(""); setReviewConfirmed(false); }}>
        <option value="">Select a sales GST mapping</option>{mappings.map(row =>
          <option key={row.id} value={row.id}>{row.id} · {row.notes}</option>)}
      </select></label>
      <label>Active refund liability ledger<select required disabled={busy || !!pending || storageError || reviewChoicesBusy || !mapping} value={liabilityId}
        onChange={event => { setLiabilityId(event.target.value); setReviewConfirmed(false); }}>
        <option value="">Select a distinct liability ledger</option>{eligibleLiabilities.map(row =>
          <option key={row.id} value={row.id}>{row.code} — {row.name} · {row.id}</option>)}
      </select></label>
      <label>Liability review notes<textarea required maxLength={1000} disabled={busy || !!pending || storageError || reviewChoicesBusy} value={reviewNotes}
        onChange={event => { setReviewNotes(event.target.value); setReviewConfirmed(false); }} /></label>
      <label><input type="checkbox" disabled={busy || !!pending || storageError || reviewChoicesBusy} checked={reviewConfirmed}
        onChange={event => setReviewConfirmed(event.target.checked)} /> I reviewed this account selection for the sales ledger mapping; this creates immutable review evidence only.</label>
      <button type="submit" disabled={busy || !!pending || storageError || reviewChoicesBusy || !canReview}>Save refund liability review</button>
    </form>}
    <h4>Recent liability reviews</h4>
    <p role="note">At most 100 are shown; an identical existing review does not prove an uncertain request succeeded or failed.</p>
    {reviews?.length ? <div className="ops-table-wrap"><table className="ops-table"><thead><tr>
      <th>Review</th><th>Mapping / liability</th><th>Reviewer / time</th><th>Notes</th>
    </tr></thead><tbody>{reviews.map(row => <tr key={row.id}><td>{row.id}</td>
      <td>{row.sales_mapping_id}<br />{row.liability_account_id}</td><td>{row.reviewed_by}<br />{row.created_at}</td>
      <td>{row.notes}</td></tr>)}</tbody></table></div> : <p>{reviews ? "No recent liability reviews." : "Review evidence unavailable."}</p>}
    {!rows || !reviews ? <p>{busy ? "Loading refund evidence..." : "Refund evidence unavailable."}</p> : <>
      <form className="gl-form" onSubmit={cancel}>
        <h3>Cancel collected GST invoice</h3>
        <label>Recent GST invoice<select disabled={busy || !!pending || storageError} value={invoiceId} onChange={e => { setInvoiceId(e.target.value); setCancelConfirmed(false); }}>
          <option value="">Select a recent invoice</option>{invoices.map(i => <option key={i.id} value={i.id}>{i.invoice_number} · {i.id}</option>)}
        </select></label>
        <label>Invoice ID (for older invoices)<input disabled={busy || !!pending || storageError} value={invoiceId} onChange={e => { setInvoiceId(e.target.value.trim()); setCancelConfirmed(false); }} /></label>
        <label>Reviewed refund liability<select required disabled={busy || !!pending || storageError} value={reviewId} onChange={e => { setReviewId(e.target.value); setCancelConfirmed(false); }}>
          <option value="">Select existing review</option>{reviews.map(r => <option key={r.id} value={r.id}>Mapping {r.sales_mapping_id} · liability {r.liability_account_id} · {r.notes}</option>)}
        </select></label>
        <label>Cancellation date<input type="date" required max={today()} disabled={busy || !!pending || storageError} value={cancelDate} onChange={e => { setCancelDate(e.target.value); setCancelConfirmed(false); }} /></label>
        <label>Cancellation reason<input required maxLength={1000} disabled={busy || !!pending || storageError} value={reason} onChange={e => { setReason(e.target.value); setCancelConfirmed(false); }} /></label>
        <label><input type="checkbox" disabled={busy || !!pending || storageError} checked={cancelConfirmed} onChange={e => setCancelConfirmed(e.target.checked)} /> I confirm this cancellation creates obligations, not cash refunds.</label>
        <button type="submit" disabled={busy || !!pending || storageError || !canCancel}>Create refund obligations</button>
      </form>
      <p role="note">Invoice choices show the latest 100{more ? " (more invoices exist)" : ""}; older invoice IDs can be entered above. Review and obligation lists show at most 100 records; absence is not proof of no obligation.</p>
      <h3>Test refund obligations</h3>
      {rows.length ? <div className="ops-table-wrap"><table className="ops-table"><thead><tr>
        <th>Invoice / collection</th><th>Exact amount</th><th>Cancelled</th><th>Evidence</th><th>Action</th>
      </tr></thead><tbody>{rows.map(row => <tr key={row.id}>
        <td>{row.invoice_id}<br />Collection {row.payment_id}<br />Obligation {row.id}</td><td>₹{row.amount}</td><td>{row.cancellation_date}</td>
        <td>Obligation voucher {row.obligation_voucher_id}{row.payout_id ? <><br />Paid {row.paid_on} from account {row.account_id}<br />
          {row.payment_mode} · reference {row.reference} · notes {row.notes}<br />
          Recorded by {row.paid_by} · payout {row.payout_id} · transaction {row.transaction_id}<br />
          Payout voucher {row.payout_voucher_id}</> : <><br />{row.outstanding === "0.00" ? "Fully paid" : "Pending"}
            {row.outstanding !== null ? <> · partial paid ₹{row.partial_paid} · outstanding ₹{row.outstanding}</> : null}</>}</td>
        <td>{row.payout_id === null && row.outstanding !== "0.00" && (row.partial_count === null || row.partial_count === 0)
          ? <button type="button" disabled={busy || !!pending || storageError} onClick={() => openPayout(row.id, "full")}>Record full payout</button> : null}
          {row.payout_id === null && row.outstanding !== null && row.outstanding !== "0.00" && partialEnabled
            ? <button type="button" disabled={busy || !!pending || storageError} onClick={() => openPayout(row.id, "partial")}>Record partial payout</button> : null}
          {row.partial_count !== null && row.partial_count > 0
            ? <button type="button" disabled={busy} onClick={() => loadHistory(row.id)}>View partial payout evidence</button> : null}
          {row.partial_count !== null && row.partial_count > 0 && !partialEnabled && row.outstanding !== "0.00"
            ? <small>Partial payments have begun; the full-payout path is unavailable.</small> : null}</td>
      </tr>)}</tbody></table></div> : <p>No obligations in the latest 100 records.</p>}
      {history ? <div><h4>Partial payout evidence · {history.id}</h4>
        <p>Showing at most 100 records{history.has_more ? "; more exist" : ""}. Do not infer the total from this list.</p>
        {history.items.map(item => <p key={item.id}>₹{item.amount} · {item.paid_on} · {item.payment_mode} · {item.reference}<br />
          Account {item.account_id} · request {item.request_id} · transaction {item.transaction_id} · voucher {item.voucher_id}<br />
          Recorded by {item.paid_by} · {item.notes}</p>)}</div> : null}
      {target && rows.some(row => row.id === target && !row.payout_id) ? <form className="gl-form" onSubmit={settle}>
        <h3>{payoutKind === "partial" ? `Record actual partial payout · outstanding ₹${selected?.outstanding}`
          : `Record full actual payout · ₹${selected?.amount}`}</h3>
        {payoutKind === "partial" ? <label>Exact partial amount (two decimal places)
          <input required type="text" inputMode="decimal" disabled={busy || !!pending || storageError} value={partialAmount}
            onChange={event => { setPartialAmount(event.target.value); setPaidConfirmed(false); }} /></label> : null}
        <label>Paid from mapped cash/bank account<select required disabled={busy || !!pending || storageError} value={account} onChange={e => { setAccount(e.target.value); setPaidConfirmed(false); }}>
          <option value="">Select an account</option>{banks.map(bank => <option key={bank.id} value={bank.id}>{bank.nickname} · {bank.id}</option>)}
        </select></label>
        <label>Actual payment date<input type="date" required min={rows.find(row => row.id === target)?.cancellation_date} max={today()} disabled={busy || !!pending || storageError} value={paidOn} onChange={e => { setPaidOn(e.target.value); setPaidConfirmed(false); }} /></label>
        <label>Payment mode<input required maxLength={50} disabled={busy || !!pending || storageError} value={mode} onChange={e => { setMode(e.target.value); setPaidConfirmed(false); }} /></label>
        <label>Payment reference<input required maxLength={200} disabled={busy || !!pending || storageError} value={reference} onChange={e => { setReference(e.target.value); setPaidConfirmed(false); }} /></label>
        <label>Payment notes<textarea required maxLength={1000} disabled={busy || !!pending || storageError} value={notes} onChange={e => { setNotes(e.target.value); setPaidConfirmed(false); }} /></label>
        <label><input type="checkbox" disabled={busy || !!pending || storageError} checked={paidConfirmed} onChange={e => setPaidConfirmed(e.target.checked)} /> {payoutKind === "partial"
          ? "I confirm this exact partial amount actually moved on that date; this does not transfer money."
          : "I confirm the entire amount actually moved on that date; this does not transfer money."}</label>
        <button type="submit" disabled={busy || !!pending || storageError || !canSettle}>{payoutKind === "partial" ? "Record partial payout" : "Record full payout"}</button>
      </form> : null}
    </>}
  </section>;
}
