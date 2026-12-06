import { CursorPagination } from "../components/CursorPagination";
import { ALL_DATES, HistoryDateFilter } from "../components/HistoryDateFilter";
import { FloatingAlert } from "../components/Notifications";
import { useDraftState } from "../features/drafts";
import { FormEvent, useEffect, useRef, useState } from "react";
import { Paperclip } from "lucide-react";
import { AttachmentManager, AttachmentPicker } from "../components/Attachments";
import { PortalHomeLink } from "../components/PortalHomeLink";
import { PartySelect } from "../components/PartySelect";
import { api } from "../api";
import { useAuth } from "../features/auth";
import { useCashTransactionStatus } from "../features/cashLedger";
import { postingKey } from "../features/postingKey";
import { channelLabel, paymentModeFor } from "../features/moneyAccounts";
import { payOutAccounts } from "../features/payOutAccounts";
import type { Account, AccountTransaction, AttachmentInput, Party, SpendingSummary } from "../types";
import "../styles/accounting.css";

const PURPOSE_LABELS: Record<string, string> = {
  business_expense: "expense",
  business_purchase: "supplier payment",
  business_billing: "billing",
  card_fees: "card / bank fee",
  bank_charges: "card / bank fee",
  loan_interest: "loan interest",
  loan_interest_paid: "loan interest paid",
  loan_interest_received: "interest received",
  sales_refund: "sales refund",
};
const purposeLabel = (category?: string | null) =>
  category ? PURPOSE_LABELS[category] || category.replace("business_", "").replace(/_/g, " ") : "";

function monthRange() {
  const now = new Date();
  const pad = (value: number) => String(value).padStart(2, "0");
  const from = `${now.getFullYear()}-${pad(now.getMonth() + 1)}-01`;
  const to = `${now.getFullYear()}-${pad(now.getMonth() + 1)}-${pad(now.getDate())}`;
  return { from, to };
}
const rupees = (value: number | string) => `₹${Number(value).toLocaleString("en-IN", { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;

function SpendingSummaryCard() {
  const [summary, setSummary] = useState<SpendingSummary | null>(null);
  useEffect(() => {
    const { from, to } = monthRange();
    api.spendingSummary(from, to).then(setSummary).catch(() => setSummary(null));
  }, []);
  if (!summary) return null;
  return <section className="ops-card" aria-label="Spending this month">
    <div className="ops-card-head"><h2>Spending this month</h2></div>
    <div className="acct-kpis">
      {summary.items.map(item => <div className="acct-kpi" key={item.kind}><span>{item.label}</span>
        <strong>{rupees(item.total)}</strong><small>{item.entries} {item.entries === 1 ? "entry" : "entries"}</small></div>)}
      <div className="acct-kpi"><span>Total money spent</span><strong>{rupees(summary.total_spent)}</strong>
        <small>Interest received is not subtracted</small></div>
    </div>
    <p className="ops-copy-note">Card machine and bank fees and loan interest are counted here automatically when you record them on the account or loan screens.</p>
  </section>;
}

type PaymentForm = {
  from_account_id: string;
  amount: string;
  purpose: "purchase" | "billing" | "expense";
  related_party_id: string;
  payment_mode: string;
  reference: string;
  notes: string;
  transaction_date: string;
  create_borrowing: boolean;
  expense_ledger_account_id: string;
};

const EMPTY_FORM: PaymentForm = {
  from_account_id: "",
  amount: "",
  purpose: "expense",
  related_party_id: "",
  payment_mode: "",
  reference: "",
  notes: "",
  transaction_date: "",
  create_borrowing: true,
  expense_ledger_account_id: "",
};

export function BusinessPaymentsPage() {
  const { user } = useAuth();
  const cashLedger = useCashTransactionStatus(user);
  const ledgerPosting = !!cashLedger.status?.active;
  const expenseLedgers = (cashLedger.status?.counterparts || []).filter(account => account.account_type === "expense");
  const [accounts, setAccounts] = useState<Account[]>([]);
  const [parties, setParties] = useState<Party[]>([]);
  const [form, setForm] = useDraftState<PaymentForm>("BusinessPaymentsPage.form", EMPTY_FORM);
  const [requestKey,setRequestKey]=useDraftState("BusinessPaymentsPage.requestKey", postingKey);
  const [attachments, setAttachments] = useDraftState<AttachmentInput[]>("BusinessPaymentsPage.attachments", []);
  const [attachmentReading, setAttachmentReading] = useState(false);
  const [payments, setPayments] = useState<AccountTransaction[]>([]);
  const [pageSize, setPageSize] = useState(25);
  const [cursors, setCursors] = useState<Array<string | null>>([null]);
  const [page, setPage] = useState(0);
  const [next, setNext] = useState<string | null>(null);
  const [historyDates, setHistoryDates] = useState(ALL_DATES);
  const loadVersion = useRef(0);
  const [attachmentTarget, setAttachmentTarget] = useState<AccountTransaction | null>(null);
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [message, setMessage] = useState<string | null>(null);
  const paidFrom = accounts.find(account => account.id === form.from_account_id) || null;

  const load = async () => {
    const version = ++loadVersion.current;
    setLoading(true);
    setPayments([]); setNext(null);
    setError(null);
    try {
      const [accountResponse, partyResponse, paymentResponse] = await Promise.all([
        api.accounts({ active_only: true }),
        api.parties({ active_only: true }),
        api.businessPayments(pageSize, cursors[page], historyDates.from, historyDates.to),
      ]);
      if (version !== loadVersion.current) return;
      setAccounts(accountResponse.items);
      setParties(partyResponse.items);
      setPayments(paymentResponse.items);
      setNext(paymentResponse.next_cursor || null);
    } catch (loadError) {
      if (version === loadVersion.current) { setPayments([]); setNext(null); setError(loadError instanceof Error ? loadError.message : "Unable to load accounts."); }
    } finally {
      if (version === loadVersion.current) setLoading(false);
    }
  };

  useEffect(() => {
    void load();
    return () => { loadVersion.current++; };
  }, [pageSize, cursors, page, historyDates]);

  const submit = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    setError(null);
    setMessage(null);
    setSaving(true);

    try {
      const amount = Number(form.amount);
      if (!form.from_account_id) throw new Error("Select source account");
      if (!amount || amount <= 0) throw new Error("Amount must be greater than zero");
      if ((form.purpose === "purchase" || form.purpose === "billing") && !form.related_party_id) {
        throw new Error("Select a related contact for purchase or billing payments.");
      }
      if (ledgerPosting && (form.purpose !== "expense" || !form.expense_ledger_account_id)) {
        throw new Error("With ledger posting active, record an expense with an expense ledger. Pay suppliers from Purchases.");
      }

      const result = await api.createBusinessPayment({
        idempotency_key:requestKey,
        attachments,
        from_account_id: form.from_account_id,
        amount,
        purpose: form.purpose,
        related_party_id: form.related_party_id || undefined,
        payment_mode: form.payment_mode || undefined,
        reference: form.reference || undefined,
        notes: form.notes || undefined,
        transaction_date: form.transaction_date || undefined,
        create_borrowing: ledgerPosting ? false : form.create_borrowing,
        expense_ledger_account_id: ledgerPosting ? form.expense_ledger_account_id : undefined,
      });

      if (result.borrowing_id) {
        setMessage(
          `Payment posted and borrowing auto-captured. Borrowing ID: ${result.borrowing_id}`
        );
      } else {
        setMessage("Payment posted from company account (no borrowing created).");
      }
      setForm(EMPTY_FORM);
      setRequestKey(postingKey());
      setAttachments([]);
      setAttachmentTarget(result.account_transaction);
      await load();
    } catch (saveError) {
      setError(saveError instanceof Error ? saveError.message : "Unable to record business payment.");
    } finally {
      setSaving(false);
    }
  };

  return (
    <div className="ops-page business-payments-page">
      <section className="ops-hero">
        <PortalHomeLink />
        <p className="eyebrow">Accounting</p>
        <h1>Expenses</h1>
        <p>
          Record money the business spends — rent, electricity, salaries, tea, transport. Pay from a store's
          account and it becomes that store's expense (it shows up in the store's daily close). Pay from a company
          account and it is a company-level expense. If the money came from someone's personal account, the
          business owes it back and that is recorded as borrowing automatically.
        </p>
      </section>

      <SpendingSummaryCard />

      <section className="ops-grid ops-grid-single">
        <article className="ops-card">
          <div className="ops-card-head">
            <h2>Record an expense</h2>
          </div>

          {loading ? <p>Loading accounts...</p> : null}
          {error ? <FloatingAlert>{error}</FloatingAlert> : null}
          {message ? <FloatingAlert tone="success">{message}</FloatingAlert> : null}

          <form className="ops-form" onSubmit={submit}>
            <label>
              Paid from
              <select
                value={form.from_account_id}
                onChange={(event) => {
                  const chosen = accounts.find(account => account.id === event.target.value);
                  setForm((prev) => ({ ...prev, from_account_id: event.target.value, payment_mode: paymentModeFor(chosen) }));
                }}
                required
              >
                <option value="">Select account</option>
                {payOutAccounts(accounts).map((account) => (
                  <option key={account.id} value={account.id}>
                    {account.nickname} · {channelLabel(account)} · {account.store_name || (account.party_id ? "personal" : "company")}
                  </option>
                ))}
              </select>
            </label>
            {paidFrom ? <p className="ops-copy-note">{paidFrom.store_name
              ? `This will be counted as an expense of ${paidFrom.store_name}.`
              : paidFrom.party_id ? "This is someone's personal account: the business will owe them this amount."
                : "This will be counted as a company-level expense (not tied to one store)."}</p> : null}

            <label>
              What is it for?
              <select
                value={form.purpose}
                onChange={(event) =>
                  setForm((prev) => ({
                    ...prev,
                    purpose: event.target.value as "purchase" | "billing" | "expense",
                  }))
                }
              >
                <option value="expense">Running expense (rent, salary, electricity, transport…)</option>
                <option value="purchase">Paying a supplier for goods</option>
                <option value="billing">Paying a supplier's bill</option>
              </select>
            </label>

            <PartySelect parties={parties} value={form.related_party_id} label="Related contact"
              required={form.purpose === "purchase" || form.purpose === "billing"}
              onChange={id => setForm(previous => ({ ...previous, related_party_id: id }))} />

            {ledgerPosting && form.purpose === "expense" ? <label>
              Type of expense (expense ledger)
              <select value={form.expense_ledger_account_id} required
                onChange={event => setForm(prev => ({ ...prev, expense_ledger_account_id: event.target.value }))}>
                <option value="">Select expense type</option>
                {expenseLedgers.map(account => <option key={account.id} value={account.id}>{account.code} · {account.name}</option>)}
              </select>
            </label> : null}
            {ledgerPosting && form.purpose !== "expense" ? <p className="ops-note">
              Supplier payments are made from Purchases so the amount owed to the supplier goes down in the books.
            </p> : null}

            <label>
              Amount
              <input
                type="number"
                step="0.01"
                value={form.amount}
                onChange={(event) => setForm((prev) => ({ ...prev, amount: event.target.value }))}
                required
              />
            </label>

            <label>
              Mode (filled from the account)
              <input
                value={form.payment_mode}
                onChange={(event) =>
                  setForm((prev) => ({ ...prev, payment_mode: event.target.value }))
                }
                placeholder="cash / bank / upi"
              />
            </label>

            <label>
              Reference
              <input
                value={form.reference}
                onChange={(event) => setForm((prev) => ({ ...prev, reference: event.target.value }))}
              />
            </label>

            <label>
              Date
              <input
                type="date"
                value={form.transaction_date}
                onChange={(event) =>
                  setForm((prev) => ({ ...prev, transaction_date: event.target.value }))
                }
              />
            </label>

            <label>
              Notes
              <textarea
                rows={3}
                value={form.notes}
                onChange={(event) => setForm((prev) => ({ ...prev, notes: event.target.value }))}
              />
            </label>

            <label className="ops-toggle">
              <input
                type="checkbox"
                checked={form.create_borrowing}
                onChange={(event) =>
                  setForm((prev) => ({ ...prev, create_borrowing: event.target.checked }))
                }
              />
              Auto-capture borrowing for non-company accounts
            </label>

            <AttachmentPicker value={attachments} onChange={setAttachments} disabled={saving} onBusyChange={setAttachmentReading} />
            <button className="btn" type="submit" disabled={saving || loading || attachmentReading}>
              {saving ? "Saving..." : "Save Expense"}
            </button>
          </form>
        </article>
        <article className="ops-card ops-list-card">
          <div className="ops-card-head"><h2>Recent expenses and supplier payments</h2>
            <button className="ops-link-btn" type="button" onClick={() => void load()} disabled={loading}>Refresh</button>
          </div>
          <HistoryDateFilter onChange={range => { setCursors([null]); setPage(0); setHistoryDates(range); }} />
          <div className="ops-table-wrap"><table className="ops-table">
            <thead><tr><th>Date</th><th>Account</th><th>Purpose</th><th>Reference</th><th>Amount</th><th>Status</th><th>Files</th></tr></thead>
            <tbody>{payments.length ? payments.map((payment) => <tr key={payment.id}>
              <td>{payment.transaction_date}</td><td>{payment.from_account_name || "-"}</td>
              <td>{purposeLabel(payment.category)}</td><td>{payment.reference || payment.description || "-"}</td>
              <td>{payment.amount.toFixed(2)}</td><td>{payment.is_reversed ? "Reversed" : "Posted"}</td>
              <td><button className="ops-link-btn" type="button" title="Receipts and bills" aria-label={`Attachments for payment ${payment.reference || payment.id}`}
                onClick={() => setAttachmentTarget(payment)}><Paperclip size={16} aria-hidden="true" /></button></td>
            </tr>) : <tr><td colSpan={7}>{loading ? "Loading..." : error ? "Unable to load business payments." : "No business payments on this page."}</td></tr>}</tbody>
          </table></div>
          <CursorPagination size={pageSize} page={page} hasNext={!!next} busy={loading} onSize={size => { setPageSize(size); setCursors([null]); setPage(0); }} onPrevious={() => setPage(value => value - 1)} onNext={() => { if (next) { setCursors(previous => [...previous.slice(0, page + 1), next]); setPage(value => value + 1); } }} />
          {attachmentTarget ? <AttachmentManager key={attachmentTarget.id} entity="business_payment" recordId={attachmentTarget.id}
            title={attachmentTarget.reference || attachmentTarget.id} onClose={() => setAttachmentTarget(null)} /> : null}
        </article>
      </section>
    </div>
  );
}
