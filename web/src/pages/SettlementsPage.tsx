import { PaginatedTableBody } from "../components/PaginatedTableBody";
import { CursorPagination } from "../components/CursorPagination";
import { ALL_DATES, HistoryDateFilter } from "../components/HistoryDateFilter";
import { FloatingAlert } from "../components/Notifications";
import { useDraftState } from "../features/drafts";
import { FormEvent, useEffect, useRef, useState } from "react";
import { api } from "../api";
import { PortalHomeLink } from "../components/PortalHomeLink";
import { PartySelect } from "../components/PartySelect";
import { LoanInterestPanel } from "../components/LoanInterestPanel";
import { useBooksMode } from "../features/booksMode";
import type {
  Account,
  BorrowingDirection,
  BorrowingEntry,
  BorrowingSummary,
  Party,
} from "../types";

type BorrowingForm = {
  party_id: string;
  direction: BorrowingDirection;
  amount: string;
  transaction_date: string;
  account_id: string;
  reference: string;
  notes: string;
  create_account_transaction: boolean;
};

const EMPTY_FORM: BorrowingForm = {
  party_id: "",
  direction: "borrow",
  amount: "",
  transaction_date: "",
  account_id: "",
  reference: "",
  notes: "",
  create_account_transaction: true,
};

function formatMoney(value: number): string {
  return Number(value).toLocaleString("en-IN", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
}

const DIRECTION_LABELS: Record<BorrowingDirection, string> = {
  borrow: "We took a loan (money came in)",
  repay: "We repaid a loan (money went out)",
  lend: "We gave a loan (money went out)",
  collect: "We were repaid (money came in)",
};

export function SettlementsPage() {
  const [parties, setParties] = useState<Party[]>([]);
  const [accounts, setAccounts] = useState<Account[]>([]);
  const [entries, setEntries] = useState<BorrowingEntry[]>([]);
  const [summary, setSummary] = useState<BorrowingSummary[]>([]);
  const [form, setForm] = useDraftState<BorrowingForm>("SettlementsPage.form", EMPTY_FORM);
  const [selectedParty, setSelectedParty] = useState("");
  const [pageSize, setPageSize] = useState(25);
  const [cursors, setCursors] = useState<Array<string | null>>([null]);
  const [page, setPage] = useState(0);
  const [next, setNext] = useState<string | null>(null);
  const [historyDates, setHistoryDates] = useState(ALL_DATES);
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [loanRefresh, setLoanRefresh] = useState(0);
  const loadVersion = useRef(0);

  const load = async () => {
    const version = ++loadVersion.current;
    setLoading(true);
    setEntries([]); setNext(null);
    setError(null);
    try {
      const [partyResponse, accountResponse, summaryResponse, entriesResponse] = await Promise.all([
        api.parties({ active_only: true }),
        api.accounts({ active_only: true }),
        api.borrowingSummary(),
        api.borrowings({ party_id: selectedParty || undefined, page_size: pageSize, cursor: cursors[page],
          from_date: historyDates.from || undefined, to_date: historyDates.to || undefined }),
      ]);
      if (version !== loadVersion.current) return;
      setParties(partyResponse.items);
      setAccounts(accountResponse.items);
      setSummary(summaryResponse.items);
      setEntries(entriesResponse.items);
      setNext(entriesResponse.next_cursor || null);
    } catch (loadError) {
      if (version === loadVersion.current) {
        setEntries([]); setNext(null);
        setError(loadError instanceof Error ? loadError.message : "Unable to load settlements.");
      }
    } finally {
      if (version === loadVersion.current) setLoading(false);
    }
  };

  useEffect(() => {
    void load();
    return () => { loadVersion.current++; };
  }, [selectedParty, pageSize, cursors, page, historyDates]);

  const submit = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    setError(null);
    setSaving(true);

    try {
      if (!form.party_id) throw new Error("Select a party.");
      const amount = Number(form.amount);
      if (!amount || amount <= 0) throw new Error("Amount must be greater than zero.");

      await api.createBorrowing({
        party_id: form.party_id,
        direction: form.direction,
        amount,
        transaction_date: form.transaction_date || undefined,
        account_id: form.account_id || undefined,
        reference: form.reference || undefined,
        notes: form.notes || undefined,
        create_account_transaction: form.create_account_transaction,
      });

      setForm(EMPTY_FORM);
      setLoanRefresh(value => value + 1);
      await load();
    } catch (saveError) {
      setError(saveError instanceof Error ? saveError.message : "Unable to save settlement record.");
    } finally {
      setSaving(false);
    }
  };

  const { booksOn } = useBooksMode();
  return (
    <div className="ops-page finance-ops-page">
      <section className="ops-hero">
        <PortalHomeLink />
        <p className="eyebrow">Accounting</p>
        <h1>Borrowing & Lending</h1>
        <p>
          Loans the business took (from a bank, a relative or a lender) and loans it gave (to a friend, a worker or another
          business). Record the money when it moves{booksOn ? "; each lender or borrower gets its own page in the books automatically" : ""}.
        </p>
      </section>

      <section className="ops-grid">
        <article className="ops-card">
          <div className="ops-card-head">
            <h2>Record Borrow / Lend</h2>
          </div>
          <form className="ops-form" onSubmit={submit}>
            <PartySelect parties={parties} value={form.party_id} label="Contact" required
              onChange={id => setForm(previous => ({ ...previous, party_id: id }))} />

            <label>
              Direction
              <select
                value={form.direction}
                onChange={(event) =>
                  setForm((prev) => ({ ...prev, direction: event.target.value as BorrowingDirection }))
                }
              >
                {Object.entries(DIRECTION_LABELS).map(([value, label]) => <option key={value} value={value}>{label}</option>)}
              </select>
            </label>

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
              Account (optional)
              <select
                value={form.account_id}
                onChange={(event) => setForm((prev) => ({ ...prev, account_id: event.target.value }))}
              >
                <option value="">No linked account transaction</option>
                {accounts.map((account) => (
                  <option key={account.id} value={account.id}>
                    {account.nickname} ({account.account_type})
                  </option>
                ))}
              </select>
            </label>

            <label>
              Reference
              <input
                value={form.reference}
                onChange={(event) => setForm((prev) => ({ ...prev, reference: event.target.value }))}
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
                checked={form.create_account_transaction}
                onChange={(event) =>
                  setForm((prev) => ({ ...prev, create_account_transaction: event.target.checked }))
                }
              />
              Also post to account transactions when account is selected
            </label>

            <button className="btn" type="submit" disabled={saving}>
              {saving ? "Saving..." : "Save Entry"}
            </button>
          </form>
        </article>

        <article className="ops-card ops-list-card">
          <div className="ops-card-head">
            <h2>Outstanding by Party</h2>
            <span className="catalog-count">{summary.length} contacts</span>
          </div>

          {error ? <FloatingAlert>{error}</FloatingAlert> : null}

          <div className="ops-list-tools">
            <PartySelect parties={parties} value={selectedParty} onChange={value => { setSelectedParty(value); setCursors([null]); setPage(0); }} label="Contact filter" placeholder="All contacts" />
            <button className="btn" type="button" onClick={() => void load()}>
              Refresh
            </button>
          </div>

          <div className="ops-table-wrap">
            <table className="ops-table">
              <thead>
                <tr>
                  <th>Contact</th>
                  <th>Borrowed</th>
                  <th>Repaid</th>
                  <th>You owe</th>
                  <th>Lent</th>
                  <th>Collected</th>
                  <th>They owe you</th>
                </tr>
              </thead>
              <PaginatedTableBody>
                {loading ? (
                  <tr>
                    <td colSpan={7}>Loading...</td>
                  </tr>
                ) : summary.length === 0 ? (
                  <tr>
                    <td colSpan={7}>No borrowing or lending records yet.</td>
                  </tr>
                ) : (
                  summary.map((row) => (
                    <tr key={row.party_id}>
                      <td>{row.party_name}</td>
                      <td>{formatMoney(row.borrowed_amount)}</td>
                      <td>{formatMoney(row.repaid_amount)}</td>
                      <td>{formatMoney(row.net_outstanding)}</td>
                      <td>{formatMoney(row.lent_amount ?? 0)}</td>
                      <td>{formatMoney(row.collected_amount ?? 0)}</td>
                      <td>{formatMoney(row.net_receivable ?? 0)}</td>
                    </tr>
                  ))
                )}
              </PaginatedTableBody>
            </table>
          </div>
        </article>
      </section>

      <section className="ops-grid ops-grid-single">
        <LoanInterestPanel accounts={accounts} refreshKey={loanRefresh} onChanged={() => void load()} />
      </section>

      <section className="ops-grid ops-grid-single">
        <article className="ops-card ops-list-card">
          <div className="ops-card-head">
            <h2>Borrowing &amp; Lending Timeline</h2>
            <span className="catalog-count">{entries.length} entries</span>
          </div>
          <HistoryDateFilter onChange={range => { setCursors([null]); setPage(0); setHistoryDates(range); }} />

          <div className="ops-table-wrap">
            <table className="ops-table">
              <thead>
                <tr>
                  <th>Date</th>
                  <th>Contact</th>
                  <th>Direction</th>
                  <th>Amount</th>
                  <th>Reference</th>
                  <th>Notes</th>
                </tr>
              </thead>
              <tbody>
                {entries.length === 0 ? (
                  <tr>
                    <td colSpan={6}>{loading ? "Loading entries..." : error ? "Unable to load entries." : "No entries on this page."}</td>
                  </tr>
                ) : (
                  entries.map((entry) => (
                    <tr key={entry.id}>
                      <td>{entry.transaction_date}</td>
                      <td>{entry.party_name}</td>
                      <td>{DIRECTION_LABELS[entry.direction] || entry.direction}{entry.is_reversed ? " (reversed)" : ""}</td>
                      <td>{formatMoney(entry.amount)}</td>
                      <td>{entry.reference || "-"}</td>
                      <td>{entry.notes || "-"}</td>
                    </tr>
                  ))
                )}
              </tbody>
            </table>
          </div>
          <CursorPagination size={pageSize} page={page} hasNext={!!next} busy={loading} onSize={size => { setPageSize(size); setCursors([null]); setPage(0); }} onPrevious={() => setPage(value => value - 1)} onNext={() => { if (next) { setCursors(previous => [...previous.slice(0, page + 1), next]); setPage(value => value + 1); } }} />
        </article>
      </section>
    </div>
  );
}
