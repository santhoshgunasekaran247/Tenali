import { CursorPagination } from "../components/CursorPagination";
import { ALL_DATES, HistoryDateFilter } from "../components/HistoryDateFilter";
import { FormEvent, useEffect, useRef, useState } from "react";
import { Link } from "react-router-dom";
import { api } from "../api";
import { FloatingAlert } from "../components/Notifications";
import { PortalHomeLink } from "../components/PortalHomeLink";
import { refundDirectionLabel } from "../features/cancellation";
import type { Account, RefundAsOfSummary, RefundSettlement, RefundSummary } from "../types";

const money = (value: number) => `₹${Number(value).toLocaleString("en-IN", { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;
const today = () => new Date().toLocaleDateString("en-CA");
const MODES = ["cash", "bank", "upi", "card", "cheque", "other"];

type SettleForm = { account_id: string; settled_on: string; payment_mode: string; reference: string; notes: string };

/** Pending refunds from cancelled paid invoices (pay the customer) and bills (vendor pays back), confirmed once settled. */
export function RefundSettlementsPage() {
  const [status, setStatus] = useState<"PENDING" | "SETTLED">("PENDING");
  const [items, setItems] = useState<RefundSettlement[]>([]);
  const [size, setSize] = useState(25);
  const [cursors, setCursors] = useState<Array<string | null>>([null]);
  const [page, setPage] = useState(0);
  const [next, setNext] = useState<string | null>(null);
  const [historyDates, setHistoryDates] = useState(ALL_DATES);
  const [summary, setSummary] = useState<RefundSummary | null>(null);
  const [reportDate, setReportDate] = useState(today());
  const [report, setReport] = useState<RefundAsOfSummary | null>(null);
  const [reportError, setReportError] = useState<string | null>(null);
  const [reportLoading, setReportLoading] = useState(false);
  const [accounts, setAccounts] = useState<Account[]>([]);
  const [target, setTarget] = useState<RefundSettlement | null>(null);
  const [form, setForm] = useState<SettleForm>({ account_id: "", settled_on: today(), payment_mode: "", reference: "", notes: "" });
  const [confirmed, setConfirmed] = useState(false);
  const [loading, setLoading] = useState(true);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [message, setMessage] = useState<string | null>(null);
  const version = useRef(0);
  const reportVersion = useRef(0);

  const load = async () => {
    const current = ++version.current;
    setLoading(true); setError(null); setItems([]); setNext(null);
    try {
      const [refunds, accountList] = await Promise.all([api.refunds(status, size, cursors[page], historyDates.from, historyDates.to), api.accounts({ active_only: true })]);
      if (current !== version.current) return;
      setItems(refunds.items); setSummary(refunds.summary); setAccounts(accountList.items); setNext(refunds.next_cursor || null);
    } catch (failure) {
      if (current === version.current) setError(failure instanceof Error ? failure.message : "Unable to load refunds.");
    } finally {
      if (current === version.current) setLoading(false);
    }
  };
  useEffect(() => { void load(); return () => { version.current++; }; }, [status, size, cursors, page, historyDates]);
  useEffect(() => () => { reportVersion.current++; }, []);
  const formCard = useRef<HTMLElement>(null);
  useEffect(() => {
    if (!target || !formCard.current) return;
    formCard.current.scrollIntoView({ behavior: "instant" as ScrollBehavior, block: "start" });
    formCard.current.querySelector("select")?.focus({ preventScroll: true });
  }, [target]);

  const open = (item: RefundSettlement) => {
    setTarget(item); setMessage(null); setError(null);
    setConfirmed(false);
    setForm({ account_id: item.account_id || item.original_account_id || "", settled_on: today(),
      payment_mode: item.reversal_payment_mode || item.original_payment_mode || "", reference: "", notes: "" });
  };

  const submit = async (event: FormEvent) => {
    event.preventDefault();
    if (!target || !form.account_id || !confirmed) return;
    setBusy(true); setError(null);
    try {
      await api.settleRefund(target.id, { account_id: form.account_id, settled_on: form.settled_on || undefined,
        payment_mode: form.payment_mode || undefined, reference: form.reference || undefined, notes: form.notes || undefined });
      reportVersion.current++; setReport(null); setReportLoading(false); setReportError(null);
      setMessage(`Refund of ${money(target.amount)} for ${target.document_number || "the cancelled document"} confirmed.`);
      setTarget(null);
      await load();
    } catch (failure) {
      setError(failure instanceof Error ? failure.message : "Unable to confirm this refund.");
    } finally { setBusy(false); }
  };

  const loadReport = async (event: FormEvent) => {
    event.preventDefault();
    const current = ++reportVersion.current;
    setReportLoading(true); setReportError(null); setReport(null);
    try {
      const result = await api.refundSummaryAsOf(reportDate);
      if (current === reportVersion.current) setReport(result);
    } catch (failure) {
      if (current === reportVersion.current) setReportError(failure instanceof Error ? failure.message : "Unable to load the refund report.");
    } finally {
      if (current === reportVersion.current) setReportLoading(false);
    }
  };

  return <div className="ops-page">
    <section className="ops-hero">
      <PortalHomeLink />
      <p className="eyebrow">Accounting</p>
      <h1>Refunds</h1>
      <p>Where supported, cancelling a paid invoice or bill creates a pending refund. No cash movement is recorded until you confirm the full refund after the money has actually moved. Confirmation records the movement; it does not transfer money.</p>
      <p><Link className="ops-inline-link" to="/portal/settlements">Borrowing &amp; Settlements</Link></p>
    </section>
    {error ? <FloatingAlert>{error}</FloatingAlert> : null}
    {message ? <FloatingAlert tone="success">{message}</FloatingAlert> : null}
    {summary ? <div className="portal-kpi-grid">
      <div className="portal-kpi-card"><p>To pay back to customers</p><strong>{money(summary.customer_amount)}</strong><span className="dashboard-caption">{summary.customer_count} pending</span></div>
      <div className="portal-kpi-card"><p>To receive back from suppliers</p><strong>{money(summary.vendor_amount)}</strong><span className="dashboard-caption">{summary.vendor_count} pending</span></div>
    </div> : null}
    <section className="ops-card">
      <h2>Recorded refunds outstanding by date</h2>
      <p className="ops-copy-note">A dated view of supported recorded refunds only, not a general-ledger balance.</p>
      <form className="ops-form" onSubmit={event => void loadReport(event)}>
        <label>As of<input type="date" required max={today()} value={reportDate} onChange={event => {
          reportVersion.current++; setReportDate(event.target.value); setReport(null); setReportError(null); setReportLoading(false);
        }} /></label>
        <button className="btn" disabled={reportLoading || !reportDate}>{reportLoading ? "Loading..." : "Show refund report"}</button>
      </form>
      {reportError ? <p role="alert">{reportError}</p> : null}
      {report ? <div>
        <p>As of {report.as_of}: customer refunds {money(report.customer_amount)} ({report.customer_count}); supplier refunds {money(report.vendor_amount)} ({report.vendor_count}).</p>
        <p role="note">{report.limitation}</p>
        {report.excluded_invalid_count ? <p role="alert">{report.excluded_invalid_count} refund record(s) excluded because details need review.</p> : null}
      </div> : null}
    </section>
    <section className="ops-grid ops-grid-single">
      <article className="ops-card ops-list-card">
        <div className="ops-card-head"><h2>{status === "PENDING" ? "Pending refunds" : "Settled refunds"}</h2>
          <div className="ops-list-tools"><select aria-label="Refund status" value={status} onChange={event => { setStatus(event.target.value as "PENDING" | "SETTLED"); setCursors([null]); setPage(0); }}>
            <option value="PENDING">Pending</option><option value="SETTLED">Settled</option></select></div></div>
        <HistoryDateFilter onChange={range => { setCursors([null]); setPage(0); setHistoryDates(range); }} />
        <p className="ops-copy-note">Date filter uses the date the refund was created. Pending totals above cover all dates.</p>
        <div className="ops-table-wrap"><table className="ops-table"><thead><tr>
          <th>Document</th><th>Contact</th><th>Direction</th><th>Amount</th><th>Originally</th><th>{status === "PENDING" ? "Cancelled on" : "Settled"}</th><th></th></tr></thead>
          <tbody>{loading ? <tr><td colSpan={7}>Loading refunds...</td></tr> : error ? <tr><td colSpan={7}>Unable to load refunds.</td></tr> : !items.length ? <tr><td colSpan={7}>{status === "PENDING" ? "No refunds are waiting for confirmation on this page." : "No settled refunds on this page."}</td></tr> :
            items.map(item => <tr key={item.id}>
              <td><Link className="ops-inline-link" to={item.document_type === "invoice" ? "/portal/billing" : "/portal/purchases"}>{item.document_type === "invoice" ? "Invoice" : "Bill"} {item.document_number || ""}</Link>{item.reason ? <><br /><small>{item.reason}</small></> : null}</td>
              <td>{item.party_name || "-"}</td>
              <td>{refundDirectionLabel(item.direction)}</td>
              <td>{money(item.amount)}</td>
              <td>{item.original_account_name || "-"} · {item.original_payment_mode || "-"}<br /><small>{item.paid_on}</small></td>
              <td>{status === "PENDING" ? item.reversal_date : <>{item.settled_on} · {item.account_name} · {item.payment_mode || "-"}{item.reference ? <><br /><small>Ref {item.reference}</small></> : null}</>}</td>
              <td>{item.status === "PENDING" ? <button type="button" className="ops-link-btn" onClick={() => open(item)}>Settle / change account</button> : null}</td>
            </tr>)}</tbody></table></div>
        <CursorPagination size={size} page={page} hasNext={!!next} busy={loading || busy} onSize={value => { setSize(value); setCursors([null]); setPage(0); }} onPrevious={() => setPage(value => value - 1)} onNext={() => { if (next) { setCursors(previous => [...previous.slice(0, page + 1), next]); setPage(value => value + 1); } }} />
      </article>
      {target ? <article className="ops-card" ref={formCard}>
        <div className="ops-card-head"><h2>Confirm refund · {money(target.amount)}</h2>
          <button type="button" className="ops-link-btn" disabled={busy} onClick={() => setTarget(null)}>Close</button></div>
        <p className="ops-copy-note">{refundDirectionLabel(target.direction)} for {target.document_type === "invoice" ? "invoice" : "bill"} {target.document_number}. It was originally {target.direction === "PAY_CUSTOMER" ? "received into" : "paid from"} {target.original_account_name || "an account"} by {target.original_payment_mode || "an unrecorded mode"}. Confirm only after the full amount has moved; partial refunds are not supported. Correct the account and mode if the refund moved differently.</p>
        <form className="ops-form refund-settle-form" onSubmit={submit}>
          <label>{target.direction === "PAY_CUSTOMER" ? "Paid from account" : "Received into account"}
            <select required value={form.account_id} onChange={event => setForm({ ...form, account_id: event.target.value })}>
              <option value="">Select account</option>{accounts.map(account => <option key={account.id} value={account.id}>{account.nickname}</option>)}</select></label>
          <label>Mode<select value={form.payment_mode} onChange={event => setForm({ ...form, payment_mode: event.target.value })}>
            <option value="">Same as original</option>{MODES.map(mode => <option key={mode} value={mode}>{mode.toUpperCase()}</option>)}</select></label>
          <label>Settled on<input required type="date" min={target.reversal_date} max={today()} value={form.settled_on} onChange={event => setForm({ ...form, settled_on: event.target.value })} /></label>
          <label>Reference<input maxLength={200} value={form.reference} onChange={event => setForm({ ...form, reference: event.target.value })} placeholder="UTR, cheque or receipt number" /></label>
          <label>Notes<textarea maxLength={1000} value={form.notes} onChange={event => setForm({ ...form, notes: event.target.value })} /></label>
          <label><input type="checkbox" checked={confirmed} onChange={event => setConfirmed(event.target.checked)} /> I confirm the full refund has already moved. This does not transfer money.</label>
          <div className="shop-actions"><button className="btn" disabled={busy || !form.account_id || !confirmed}>{busy ? "Saving..." : "Confirm settled"}</button></div>
        </form>
      </article> : null}
    </section>
  </div>;
}
