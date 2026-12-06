import { PaginatedTableBody } from "../components/PaginatedTableBody";
import { CursorPagination } from "../components/CursorPagination";
import { FloatingAlert } from "../components/Notifications";
import { useDraftState } from "../features/drafts";
import { FormEvent, useEffect, useMemo, useRef, useState } from "react";
import { api } from "../api";
import { testGstCollectionsEnabled } from "../features/generalLedger";
import { PortalHomeLink } from "../components/PortalHomeLink";
import { DeleteTransactionDialog } from "../components/DeleteTransactionDialog";
import { useAuth } from "../features/auth";
import { useBooksMode } from "../features/booksMode";
import { canDeleteTransactions } from "../features/deletions";
import { accountCashSides, isOwnCashBankAccount } from "../features/accountCashView";
import { CASH_BOOKS_OFF_NOTE, useCashTransactionStatus, validateCashTransaction } from "../features/cashLedger";
import { StoreSelect, useStores } from "../features/stores";
import { ACCOUNT_KINDS, channelLabel, channelOf, kindOf, ledgerGroupLabel } from "../features/moneyAccounts";
import type {
  Account,
  AccountCreateInput,
  AccountTallyResponse,
  AuditJournalBucket,
  AuditJournalEntry,
  AuditJournalPeriod,
  AccountTransaction,
  AccountTransactionCreateInput,
  AccountUpdateInput,
  PeriodLock,
} from "../types";

type FormState = {
  nickname: string;
  account_type: string;
  kind: string;
  store_id: string;
  holder_name: string;
  phone: string;
  email: string;
  opening_balance: string;
  is_company_account: boolean;
};

type TransactionFormState = {
  from_account_id: string;
  to_account_id: string;
  amount: string;
  payment_mode: string;
  reference: string;
  category: string;
  description: string;
  transaction_date: string;
};

type JournalFilterState = {
  period: AuditJournalPeriod;
  from_date: string;
  to_date: string;
  category: string;
  source_type: string;
};

type TransactionFilterState = {
  account_id: string;
  from_date: string;
  to_date: string;
  category: string;
  source_type: string;
};

type PeriodLockFormState = {
  period_start: string;
  period_end: string;
  reason: string;
};

const EMPTY_FORM: FormState = {
  nickname: "",
  account_type: "bank",
  kind: "store_cash",
  store_id: "",
  holder_name: "",
  phone: "",
  email: "",
  opening_balance: "0",
  is_company_account: false,
};

const EMPTY_TX_FORM: TransactionFormState = {
  from_account_id: "",
  to_account_id: "",
  amount: "",
  payment_mode: "",
  reference: "",
  category: "",
  description: "",
  transaction_date: "",
};

const DEFAULT_JOURNAL_FILTERS: JournalFilterState = {
  period: "daily",
  from_date: "",
  to_date: "",
  category: "",
  source_type: "",
};

const DEFAULT_TX_FILTERS: TransactionFilterState = {
  account_id: "",
  from_date: "",
  to_date: "",
  category: "",
  source_type: "",
};

const DEFAULT_PERIOD_LOCK_FORM: PeriodLockFormState = {
  period_start: "",
  period_end: "",
  reason: "",
};

function lastCompletedFinancialYearDates(today = new Date()): { period_start: string; period_end: string } {
  const endYear = today.getMonth() >= 3 ? today.getFullYear() : today.getFullYear() - 1;
  const startYear = endYear - 1;
  return {
    period_start: `${startYear}-04-01`,
    period_end: `${endYear}-03-31`,
  };
}

function formatMoney(value: number): string {
  return value.toLocaleString("en-IN", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
}

function getTransactionStatus(
  tx: Pick<AccountTransaction, "reversal_of_transaction_id" | "is_reversed" | "is_pending_refund">
): { label: string; className: string } {
  if (tx.is_pending_refund) {
    return { label: "Refund pending — no cash movement", className: "ops-status-badge reversal" };
  }
  if (tx.reversal_of_transaction_id) {
    return { label: "Reversal", className: "ops-status-badge reversal" };
  }
  if (tx.is_reversed) {
    return { label: "Reversed", className: "ops-status-badge reversed" };
  }
  return { label: "Posted", className: "ops-status-badge posted" };
}

export function AccountsPage() {
  const [accounts, setAccounts] = useState<Account[]>([]);
  const [transactions, setTransactions] = useState<AccountTransaction[]>([]);
  const [form, setForm] = useDraftState<FormState>("AccountsPage.form", EMPTY_FORM);
  const [txForm, setTxForm] = useDraftState<TransactionFormState>("AccountsPage.txForm", EMPTY_TX_FORM);
  const [txFilters, setTxFilters] = useState<TransactionFilterState>(DEFAULT_TX_FILTERS);
  const [appliedTxFilters, setAppliedTxFilters] = useState<TransactionFilterState>(DEFAULT_TX_FILTERS);
  const [cashView, setCashView] = useState(false);
  const [txPageSize, setTxPageSize] = useState(25);
  const [txCursors, setTxCursors] = useState<Array<string | null>>([null]);
  const [txPage, setTxPage] = useState(0);
  const [txNext, setTxNext] = useState<string | null>(null);
  const loadVersion = useRef(0);
  const [periodLockForm, setPeriodLockForm] = useDraftState<PeriodLockFormState>("AccountsPage.periodLockForm", DEFAULT_PERIOD_LOCK_FORM);
  const [periodLocks, setPeriodLocks] = useState<PeriodLock[]>([]);
  const [journalFilters, setJournalFilters] = useState<JournalFilterState>(
    DEFAULT_JOURNAL_FILTERS
  );
  const [appliedJournalFilters, setAppliedJournalFilters] = useState<JournalFilterState>(DEFAULT_JOURNAL_FILTERS);
  const [journalPageSize, setJournalPageSize] = useState(25);
  const [journalCursors, setJournalCursors] = useState<Array<string | null>>([null]);
  const [journalPage, setJournalPage] = useState(0);
  const [journalNext, setJournalNext] = useState<string | null>(null);
  const [journalError, setJournalError] = useState<string | null>(null);
  const journalLoadVersion = useRef(0);
  const [tally, setTally] = useState<AccountTallyResponse | null>(null);
  const [tallyLoading, setTallyLoading] = useState(false);
  const [journalEntries, setJournalEntries] = useState<AuditJournalEntry[]>([]);
  const [journalBuckets, setJournalBuckets] = useState<AuditJournalBucket[]>([]);
  const [journalLoading, setJournalLoading] = useState(false);
  const [activeOnly, setActiveOnly] = useState(true);
  const [editingId, setEditingId] = useDraftState<string | null>("AccountsPage.editingId", null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const { user } = useAuth();
  const cashLedger = useCashTransactionStatus(user);
  const { booksOn, ledgerScreens } = useBooksMode();
  const [counterpartId, setCounterpartId] = useState("");
  const cashAdministrator = user?.role === "owner" || user?.role === "admin";
  const oneSidedTransaction = !!txForm.from_account_id !== !!txForm.to_account_id;
  const canDelete = canDeleteTransactions(user?.role);
  const [deleteTarget, setDeleteTarget] = useState<AccountTransaction | null>(null);
  const [deletedMessage, setDeletedMessage] = useState("");
  const [saving, setSaving] = useState(false);
  const [txSaving, setTxSaving] = useState(false);
  const [lockSaving, setLockSaving] = useState(false);
  const { stores } = useStores();
  const storeOptions = stores.filter(store => store.is_active);
  const selectedKind = ACCOUNT_KINDS.find(option => option.value === form.kind) || ACCOUNT_KINDS[0];
  useEffect(() => {
    if (selectedKind.atStore && !form.store_id && storeOptions.length) {
      const fallback = storeOptions.find(store => store.is_default) || storeOptions[0];
      setForm(prev => ({ ...prev, store_id: fallback.id }));
    }
  }, [selectedKind.atStore, form.store_id, storeOptions.length]);

  const loadJournal = async () => {
    const version = ++journalLoadVersion.current;
    setJournalLoading(true);
    setJournalError(null);
    setJournalEntries([]);
    setJournalBuckets([]);
    setJournalNext(null);
    try {
      const response = await api.accountAuditJournal({
        period: appliedJournalFilters.period,
        from_date: appliedJournalFilters.from_date || undefined,
        to_date: appliedJournalFilters.to_date || undefined,
        category: appliedJournalFilters.category || undefined,
        source_type: appliedJournalFilters.source_type || undefined,
        page_size: journalPageSize,
        cursor: journalCursors[journalPage],
      });
      if (version !== journalLoadVersion.current) return;
      setJournalEntries(response.items);
      setJournalBuckets(response.buckets);
      setJournalNext(response.next_cursor || null);
    } catch (loadError) {
      if (version === journalLoadVersion.current) setJournalError(loadError instanceof Error ? loadError.message : "Unable to load audit journal.");
    } finally {
      if (version === journalLoadVersion.current) setJournalLoading(false);
    }
  };

  const accountOptions = useMemo(
    () => accounts.map((account) => ({ value: account.id, label: account.nickname })),
    [accounts]
  );
  const bankAccounts = accounts.filter(account => account.is_active && !account.party_id
    && ["bank", "other"].includes(channelOf(account)));
  const cashViewAccount = accounts.find(account => account.id === appliedTxFilters.account_id);
  const canShowCashView = !loading && !error && isOwnCashBankAccount(cashViewAccount);
  const showCashView = cashView && canShowCashView;

  const load = async () => {
    const version = ++loadVersion.current;
    setLoading(true);
    setTransactions([]); setTxNext(null);
    setTallyLoading(true);
    setError(null);
    try {
      const [accountsResponse, txResponse, tallyResponse, locksResponse] = await Promise.all([
        api.accounts({ active_only: activeOnly }),
        api.accountTransactions({
          page_size: txPageSize, cursor: txCursors[txPage],
          account_id: appliedTxFilters.account_id || undefined,
          from_date: appliedTxFilters.from_date || undefined,
          to_date: appliedTxFilters.to_date || undefined,
          category: appliedTxFilters.category || undefined,
          source_type: appliedTxFilters.source_type || undefined,
        }),
        api.accountTally({ as_of: appliedTxFilters.to_date || undefined }),
        api.periodLocks(false),
      ]);
      if (version !== loadVersion.current) return;
      setAccounts(accountsResponse.items);
      setTransactions(txResponse.items);
      setTxNext(txResponse.next_cursor || null);
      setTally(tallyResponse);
      setPeriodLocks(locksResponse.items);
    } catch (loadError) {
      if (version === loadVersion.current) { setTransactions([]); setTxNext(null); setError(loadError instanceof Error ? loadError.message : "Unable to load accounts."); }
    } finally {
      if (version === loadVersion.current) { setLoading(false); setTallyLoading(false); }
    }
  };

  useEffect(() => {
    void load();
  }, [activeOnly, appliedTxFilters, txPageSize, txPage, txCursors]);

  useEffect(() => {
    void loadJournal();
  }, [appliedJournalFilters, journalPageSize, journalCursors, journalPage]);

  const resetForm = () => {
    setForm(EMPTY_FORM);
    setEditingId(null);
  };

  const submitAccount = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    setSaving(true);
    setError(null);

    try {
      const kind = ACCOUNT_KINDS.find(option => option.value === form.kind) || ACCOUNT_KINDS[0];
      if (kind.atStore && !form.store_id) throw new Error("Choose which store uses this account.");
      const payload: AccountCreateInput = {
        nickname: form.nickname.trim(),
        account_type: kind.channel === "cash" ? "cash" : "bank",
        payment_channel: kind.channel,
        store_id: kind.atStore ? form.store_id : null,
        holder_name: form.holder_name || undefined,
        phone: form.phone || undefined,
        email: form.email || undefined,
        opening_balance: Number(form.opening_balance || 0),
      };
      if (!editingId && cashLedger.enabled && cashAdministrator
        && import.meta.env.VITE_EXPENSE_GL_REVIEW_ENABLED === "true" && form.is_company_account) {
        if (!["cash", "bank"].includes(payload.account_type) || payload.opening_balance !== 0) {
          throw new Error("The company expense account must be cash or bank with zero opening balance.");
        }
        payload.is_company_account = true;
      }

      if (!payload.nickname || !payload.account_type) {
        throw new Error("Nickname and account type are required.");
      }

      if (editingId) {
        const editing = accounts.find(account => account.id === editingId);
        const patch: AccountUpdateInput = { ...payload };
        if (editing && Number(editing.opening_balance) === payload.opening_balance) delete patch.opening_balance;
        if (editing?.ledger_account_id && channelOf(editing) === kind.channel) {
          delete patch.payment_channel;
          delete patch.account_type;
        }
        await api.updateAccount(editingId, patch);
      } else {
        await api.createAccount(payload);
      }

      resetForm();
      await load();
    } catch (saveError) {
      setError(saveError instanceof Error ? saveError.message : "Unable to save account.");
    } finally {
      setSaving(false);
    }
  };

  const startEdit = (account: Account) => {
    setEditingId(account.id);
    setForm({
      nickname: account.nickname,
      account_type: account.account_type,
      kind: kindOf(account),
      store_id: account.store_id || "",
      holder_name: account.holder_name || "",
      phone: account.phone || "",
      email: account.email || "",
      opening_balance: String(account.opening_balance ?? 0),
      is_company_account: account.is_company_account,
    });
  };

  const deactivateAccount = async (accountId: string) => {
    setError(null);
    try {
      await api.updateAccount(accountId, { is_active: false });
      await load();
    } catch (deactivateError) {
      setError(
        deactivateError instanceof Error
          ? deactivateError.message
          : "Unable to deactivate account."
      );
    }
  };

  const setUpiBank = async (accountId: string, bankId: string) => {
    setError(null);
    try {
      await api.updateAccount(accountId, { deposits_into_account_id: bankId || null });
      await load();
    } catch (linkError) {
      setError(linkError instanceof Error ? linkError.message : "Unable to change where UPI money goes.");
    }
  };

  const putCashInBank = (cashId: string) => {
    const bank = bankAccounts[0];
    setTxForm(prev => ({ ...prev, from_account_id: cashId, to_account_id: bank?.id || "",
      description: prev.description || "Shop cash deposited into the bank" }));
    document.getElementById("account-transaction-form")?.scrollIntoView({ behavior: "smooth" });
  };

  const capitalLedger = cashLedger.status?.counterparts.find(row => row.code === "CAPITAL");
  const ownerMoney = (direction: "in" | "out") => {
    const bank = bankAccounts[0];
    setTxForm(prev => ({ ...prev,
      from_account_id: direction === "out" ? bank?.id || "" : "",
      to_account_id: direction === "in" ? bank?.id || "" : "",
      payment_mode: prev.payment_mode || "bank transfer",
      description: direction === "in" ? "Owner invested more money (capital)" : "Owner took money out for personal use (drawings)" }));
    setCounterpartId(capitalLedger?.id || "");
    document.getElementById("account-transaction-form")?.scrollIntoView({ behavior: "smooth" });
  };

  const submitTransaction = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    setTxSaving(true);
    setError(null);

    try {
      const payload: AccountTransactionCreateInput = {
        from_account_id: txForm.from_account_id || undefined,
        to_account_id: txForm.to_account_id || undefined,
        amount: Number(txForm.amount),
        payment_mode: txForm.payment_mode || undefined,
        reference: txForm.reference || undefined,
        category: txForm.category || undefined,
        description: txForm.description || undefined,
        transaction_date: txForm.transaction_date || undefined,
      };

      if (!payload.amount || payload.amount <= 0) {
        throw new Error("Amount must be greater than zero.");
      }

      if (!payload.from_account_id && !payload.to_account_id) {
        throw new Error("Select at least one source or destination account.");
      }

      const currentCashStatus = cashLedger.enabled ? await cashLedger.refresh() : null;
      const cashFields = currentCashStatus
        ? validateCashTransaction(currentCashStatus, txForm.from_account_id, txForm.to_account_id, counterpartId) : {};
      await api.createAccountTransaction({ ...payload, ...cashFields });
      setTxForm(EMPTY_TX_FORM);
      setCounterpartId("");
      await load();
    } catch (saveError) {
      setError(
        saveError instanceof Error ? saveError.message : "Unable to record transaction."
      );
    } finally {
      setTxSaving(false);
    }
  };

  const exportJournalCsv = () => {
    void (async () => {
      try {
        const blob = await api.exportAccountJournalCsv({
          period: appliedJournalFilters.period,
          from_date: appliedJournalFilters.from_date || undefined,
          to_date: appliedJournalFilters.to_date || undefined,
          category: appliedJournalFilters.category || undefined,
          source_type: appliedJournalFilters.source_type || undefined,
          full: true,
        });
        const url = URL.createObjectURL(blob);
        const link = document.createElement("a");
        link.href = url;
        link.download = `audit_journal_${appliedJournalFilters.period}_${new Date()
          .toISOString()
          .slice(0, 10)}.csv`;
        document.body.appendChild(link);
        link.click();
        document.body.removeChild(link);
        URL.revokeObjectURL(url);
      } catch (exportError) {
        setError(exportError instanceof Error ? exportError.message : "Unable to export journal CSV.");
      }
    })();
  };

  const exportTransactionsCsv = () => {
    void (async () => {
      try {
        const blob = await api.exportAccountTransactionsCsv({
          full: true,
          account_id: appliedTxFilters.account_id || undefined,
          from_date: appliedTxFilters.from_date || undefined,
          to_date: appliedTxFilters.to_date || undefined,
          category: appliedTxFilters.category || undefined,
          source_type: appliedTxFilters.source_type || undefined,
        });
        const url = URL.createObjectURL(blob);
        const link = document.createElement("a");
        link.href = url;
        link.download = `account_transactions_${new Date().toISOString().slice(0, 10)}.csv`;
        document.body.appendChild(link);
        link.click();
        document.body.removeChild(link);
        URL.revokeObjectURL(url);
      } catch (exportError) {
        setError(
          exportError instanceof Error ? exportError.message : "Unable to export transactions CSV."
        );
      }
    })();
  };

  const reverseTransaction = async (transaction: AccountTransaction) => {
    const shouldProceed = window.confirm(
      testGstCollectionsEnabled() && transaction.source_type === "receivable_payment"
        ? "This records money leaving the original account and cannot be edited. For a GST collection, proceed only when the refund has actually been paid from that account. Continue?"
        : "This will post a reversal transaction and cannot be edited. Continue?"
    );
    if (!shouldProceed) {
      return;
    }

    setError(null);
    try {
      await api.reverseAccountTransaction(transaction.id, {
        notes: "Reversal from accounts page",
      });
      await load();
      await loadJournal();
    } catch (reverseError) {
      setError(reverseError instanceof Error ? reverseError.message : "Unable to reverse transaction.");
    }
  };

  const submitPeriodLock = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    setLockSaving(true);
    setError(null);
    try {
      if (!periodLockForm.period_start || !periodLockForm.period_end) {
        throw new Error("Select period start and end dates.");
      }
      await api.closePeriodLock({
        period_start: periodLockForm.period_start,
        period_end: periodLockForm.period_end,
        reason: periodLockForm.reason || undefined,
        closed_by: "operations_user",
      });
      setPeriodLockForm(DEFAULT_PERIOD_LOCK_FORM);
      await load();
    } catch (saveError) {
      setError(saveError instanceof Error ? saveError.message : "Unable to close period.");
    } finally {
      setLockSaving(false);
    }
  };

  const reopenPeriodLock = async (lockId: string) => {
    setError(null);
    try {
      await api.reopenPeriodLock(lockId, {
        reopened_by: "operations_user",
        reopen_reason: "Reopened from accounts page",
      });
      await load();
    } catch (reopenError) {
      setError(reopenError instanceof Error ? reopenError.message : "Unable to reopen period lock.");
    }
  };

  return (
    <div className="ops-page">
      <section className="ops-hero">
        <PortalHomeLink />
        <p className="eyebrow">Accounting</p>
        <h1>Cash &amp; Bank</h1>
        <p>
          Your cash, UPI, card and bank accounts. Record money moving between them, or money
          coming in or going out that has no screen of its own.
        </p>
        <p>
          {!cashLedger.status ? null : cashLedger.status.active
            ? "Everything recorded here is also written into the books (Accounting → Ledgers)."
            : "Simple accounting: these entries keep each account's balance and money in/out. No ledgers are written."}
        </p>
      </section>

      <section className="ops-grid">
        <article className="ops-card">
          <div className="ops-card-head">
            <h2>{editingId ? "Edit Account" : "Create Account"}</h2>
            {editingId ? (
              <button className="ops-link-btn" onClick={resetForm} type="button">
                Cancel
              </button>
            ) : null}
          </div>

          <form className="ops-form" onSubmit={submitAccount}>
            <label>
              Nickname
              <input
                value={form.nickname}
                onChange={(event) => setForm((prev) => ({ ...prev, nickname: event.target.value }))}
                required
              />
            </label>

            <label>
              What kind of account is this?
              <select
                value={form.kind}
                onChange={(event) =>
                  setForm((prev) => ({ ...prev, kind: event.target.value }))
                }
              >
                {ACCOUNT_KINDS.map(option => <option key={option.value} value={option.value}>{option.label}</option>)}
              </select>
            </label>
            <p className="ops-copy-note">{selectedKind.help}</p>
            {selectedKind.atStore
              ? <StoreSelect label="Which store uses it?" value={form.store_id} stores={storeOptions}
                  onChange={id => setForm(prev => ({ ...prev, store_id: id }))} />
              : <p className="ops-copy-note">This account belongs to the company as a whole, not to one store.</p>}
            {cashLedger.enabled
              ? <p className="ops-copy-note">The books get a matching ledger for this account automatically,
                  so every sale, expense and transfer through it is counted without extra setup.</p> : null}

            <label>
              Holder Name
              <input
                value={form.holder_name}
                onChange={(event) =>
                  setForm((prev) => ({ ...prev, holder_name: event.target.value }))
                }
              />
            </label>

            <label>
              Phone
              <input
                value={form.phone}
                onChange={(event) => setForm((prev) => ({ ...prev, phone: event.target.value }))}
              />
            </label>

            <label>
              Email
              <input
                value={form.email}
                onChange={(event) => setForm((prev) => ({ ...prev, email: event.target.value }))}
              />
            </label>

            <label>
              Opening Balance
              <input
                type="number"
                value={form.opening_balance}
                onChange={(event) =>
                  setForm((prev) => ({ ...prev, opening_balance: event.target.value }))
                }
              />
            </label>

            {!editingId && cashLedger.enabled && cashAdministrator
              && import.meta.env.VITE_EXPENSE_GL_REVIEW_ENABLED === "true" ? <>
                <label className="ops-toggle">
                  <input type="checkbox" checked={!!form.is_company_account}
                    onChange={event => setForm(prev => ({ ...prev, is_company_account: event.target.checked }))} />
                  Designate this as the company account for reviewed expenses
                </label>
                <p className="ops-copy-note">Only one company account can be designated. It must be cash or bank
                  with zero opening balance, and explicitly mapped to an asset ledger before use.</p>
              </> : null}

            <button className="btn" type="submit" disabled={saving}>
              {saving ? "Saving..." : editingId ? "Update Account" : "Create Account"}
            </button>
          </form>
        </article>

        <article className="ops-card ops-list-card">
          <div className="ops-card-head">
            <h2>Accounts</h2>
            <span className="catalog-count">{accounts.length} records</span>
          </div>

          <div className="ops-list-tools">
            <label className="ops-toggle">
              <input
                type="checkbox"
                checked={activeOnly}
                onChange={(event) => setActiveOnly(event.target.checked)}
              />
              Active only
            </label>
          </div>

          {error ? <FloatingAlert>{error}</FloatingAlert> : null}

          <div className="ops-table-wrap">
            <table className="ops-table">
              <thead>
                <tr>
                  <th>Nickname</th>
                  <th>Kind</th>
                  <th>Store</th>
                  <th>{booksOn ? "Ledger in the books" : "Pays into"}</th>
                  <th>Holder</th>
                  <th>Opening</th>
                  <th>Status</th>
                  <th>Actions</th>
                </tr>
              </thead>
              <PaginatedTableBody>
                {loading ? (
                  <tr>
                    <td colSpan={8}>Loading...</td>
                  </tr>
                ) : accounts.length === 0 ? (
                  <tr>
                    <td colSpan={8}>No accounts found.</td>
                  </tr>
                ) : (
                  accounts.map((account) => (
                    <tr key={account.id}>
                      <td>{account.nickname}</td>
                      <td>{channelLabel(account)}</td>
                      <td>{account.store_name || (account.party_id ? "-" : "Company")}</td>
                      <td>{account.ledger_name
                        ? `${account.ledger_name} (${ledgerGroupLabel(account.ledger_group)})`
                        : account.party_id ? "Belongs to a person" : booksOn ? "Not linked yet" : channelOf(account) === "upi" ? "" : "—"}
                        {channelOf(account) === "upi" && !account.party_id && account.is_active ? <label className="ops-copy-note">
                          <br />UPI money goes into{" "}
                          <select aria-label={`Bank for ${account.nickname}`} value={account.deposits_into_account_id || ""}
                            title="Choose the bank if the QR pays straight into it. Choose 'Hold until I confirm' if your UPI provider pays out later (for example next day, minus a fee)."
                            onChange={event => void setUpiBank(account.id, event.target.value)}>
                            <option value="">Hold until I confirm the payout (Card &amp; Online Payment Settlements)</option>
                            {bankAccounts.map(bank => <option key={bank.id} value={bank.id}>{bank.nickname}, straight away</option>)}
                          </select>
                        </label> : null}</td>
                      <td>{account.holder_name || "-"}</td>
                      <td>{account.opening_balance.toFixed(2)}</td>
                      <td>{account.is_active ? "Active" : "Inactive"}</td>
                      <td>
                        <button
                          className="ops-link-btn"
                          type="button"
                          onClick={() => startEdit(account)}
                        >
                          Edit
                        </button>
                        {account.is_active && !account.party_id && channelOf(account) === "cash" && bankAccounts.length ? (
                          <button className="ops-link-btn" type="button" onClick={() => putCashInBank(account.id)}>
                            Put cash into bank
                          </button>
                        ) : null}
                        {account.is_active ? (
                          <button
                            className="ops-link-btn"
                            type="button"
                            onClick={() => void deactivateAccount(account.id)}
                          >
                            Deactivate
                          </button>
                        ) : null}
                      </td>
                    </tr>
                  ))
                )}
              </PaginatedTableBody>
            </table>
          </div>
        </article>
      </section>

      <section className="ops-grid ops-grid-single">
        <article className="ops-card ops-list-card">
          <div className="ops-card-head">
            <h2>Balance of each account</h2>
            <span className="catalog-count">
              {tallyLoading || !tally ? "..." : `${tally.items.length} accounts`}
            </span>
          </div>

          <p className="ops-copy-note">
            How much should be in each account: starting balance + money in − money out.
            Money moved between your own accounts counts as money out of one and money in to the other,
            so the totals here are not sales or expenses.
            {tally ? ` As of ${tally.as_of}.` : ""}
            {" "}Only the &quot;to&quot; date in the transaction filter below changes this table.
          </p>
          <div className="ops-list-tools">
            <span>Opening: {tally ? formatMoney(tally.total_opening_balance) : "0.00"}</span>
            <span>Inflow: {tally ? formatMoney(tally.total_inflow) : "0.00"}</span>
            <span>Outflow: {tally ? formatMoney(tally.total_outflow) : "0.00"}</span>
            <span>Current: {tally ? formatMoney(tally.total_current_balance) : "0.00"}</span>
          </div>

          <div className="ops-table-wrap">
            <table className="ops-table">
              <thead>
                <tr>
                  <th>Account</th>
                  <th>Type</th>
                  <th>Opening</th>
                  <th>Inflow</th>
                  <th>Outflow</th>
                  <th>Current</th>
                  <th>Entries</th>
                  <th>Last Date</th>
                </tr>
              </thead>
              <PaginatedTableBody>
                {tallyLoading ? (
                  <tr>
                    <td colSpan={8}>Loading tally...</td>
                  </tr>
                ) : !tally || tally.items.length === 0 ? (
                  <tr>
                    <td colSpan={8}>No tally data found.</td>
                  </tr>
                ) : (
                  tally.items.map((row) => (
                    <tr key={row.account_id}>
                      <td>{row.account_name}{row.is_company_account ? " (Company)" : ""}</td>
                      <td>{row.account_type}</td>
                      <td>{formatMoney(row.opening_balance)}</td>
                      <td>{formatMoney(row.total_inflow)}</td>
                      <td>{formatMoney(row.total_outflow)}</td>
                      <td>{formatMoney(row.current_balance)}</td>
                      <td>{row.transaction_count}</td>
                      <td>{row.last_transaction_date || "-"}</td>
                    </tr>
                  ))
                )}
              </PaginatedTableBody>
            </table>
          </div>
        </article>
      </section>

      <section id="period-locks" className="ops-grid ops-grid-single">
        <article className="ops-card ops-list-card">
          <div className="ops-card-head">
            <h2>Lock a finished period</h2>
            <span className="catalog-count">{periodLocks.length} active locks</span>
          </div>
          <p className="ops-copy-note">
            When a month (or any period) is checked and finished, lock it so nobody can add, change or delete
            bills, purchases or money entries dated inside it. Reports remain available. For year-end, lock the
            financial year after review; you do not need to create new ledgers or enter opening balances again.
            Reopen a period only to fix a real mistake.
          </p>

          <form className="ops-form" onSubmit={submitPeriodLock}>
            <button
              className="ops-link-btn"
              type="button"
              onClick={() => {
                const dates = lastCompletedFinancialYearDates();
                setPeriodLockForm((prev) => ({
                  ...prev,
                  ...dates,
                  reason: `Financial year closed after review (ending 31 March ${dates.period_end.slice(0, 4)})`,
                }));
              }}
            >
              Fill last completed financial year dates (April–March)
            </button>
            <label>
              Period Start
              <input
                type="date"
                value={periodLockForm.period_start}
                onChange={(event) =>
                  setPeriodLockForm((prev) => ({ ...prev, period_start: event.target.value }))
                }
                required
              />
            </label>
            <label>
              Period End
              <input
                type="date"
                value={periodLockForm.period_end}
                onChange={(event) =>
                  setPeriodLockForm((prev) => ({ ...prev, period_end: event.target.value }))
                }
                required
              />
            </label>
            <label>
              Reason
              <input
                value={periodLockForm.reason}
                onChange={(event) =>
                  setPeriodLockForm((prev) => ({ ...prev, reason: event.target.value }))
                }
                placeholder="Month closed after audit"
              />
            </label>
            <button className="btn" type="submit" disabled={lockSaving}>
              {lockSaving ? "Saving..." : "Close Period"}
            </button>
          </form>

          <div className="ops-table-wrap">
            <table className="ops-table">
              <thead>
                <tr>
                  <th>Start</th>
                  <th>End</th>
                  <th>Reason</th>
                  <th>Closed By</th>
                  <th>Action</th>
                </tr>
              </thead>
              <PaginatedTableBody>
                {periodLocks.length === 0 ? (
                  <tr>
                    <td colSpan={5}>No active period locks.</td>
                  </tr>
                ) : (
                  periodLocks.map((lock) => (
                    <tr key={lock.id}>
                      <td>{lock.period_start}</td>
                      <td>{lock.period_end}</td>
                      <td>{lock.reason || "-"}</td>
                      <td>{lock.closed_by || "-"}</td>
                      <td>
                        <button
                          className="ops-link-btn"
                          type="button"
                          onClick={() => void reopenPeriodLock(lock.id)}
                        >
                          Reopen
                        </button>
                      </td>
                    </tr>
                  ))
                )}
              </PaginatedTableBody>
            </table>
          </div>
        </article>
      </section>

      <section className="ops-grid ops-grid-single">
        <article className="ops-card">
          <div className="ops-card-head">
            <h2>Record Transaction</h2>
          </div>

          {user?.role !== "viewer" && bankAccounts.length ? <div className="ops-inline-actions" aria-label="Owner money shortcuts">
            <button className="btn" type="button" onClick={() => ownerMoney("in")}>Owner adds more money (capital)</button>
            <button className="btn" type="button" onClick={() => ownerMoney("out")}>Owner takes money out</button>
            <p className="ops-copy-note">These fill the form for you: the money goes into (or out of) your main bank and is recorded
              against Owner's capital, so it is never counted as sales income or a business expense. Check the amount and save.
              {cashLedger.status?.active && !capitalLedger ? " Owner's capital ledger was not found; pick it under \"What was this money for?\"." : ""}</p>
          </div> : null}
          {cashLedger.enabled ? <div>
            <p role="status" className="ops-copy-note">{cashLedger.busy ? "Checking whether the books are on..." : cashLedger.status
              ? cashLedger.status.active
                ? "To move money between two of your accounts (for example cash drawer to bank), choose both From and To. "
                  + "For money coming in or going out from outside, choose one account and say what it was for. "
                  + "Pay suppliers from Purchases, loans from Loans & Borrowings, and shop costs from Expenses."
                : CASH_BOOKS_OFF_NOTE
              : "Could not check whether the books are on, so saving is paused. Press Check again."}</p>
            {cashLedger.error ? <p role="alert">{cashLedger.error}</p> : null}
            {!cashLedger.status || cashLedger.error ? <button className="btn" type="button" disabled={cashLedger.busy}
              onClick={() => { void cashLedger.refresh().catch(() => {}); }}>Check again</button> : null}
          </div> : null}
          <form className="ops-form" id="account-transaction-form" onSubmit={submitTransaction}>
            <label>
              From Account
              <select
                value={txForm.from_account_id}
                onChange={(event) => {
                  setTxForm((prev) => ({ ...prev, from_account_id: event.target.value }));
                  setCounterpartId("");
                }}
              >
                <option value="">-</option>
                {accountOptions.map((option) => (
                  <option key={option.value} value={option.value}>
                    {option.label}
                  </option>
                ))}
              </select>
            </label>

            <label>
              To Account
              <select
                value={txForm.to_account_id}
                onChange={(event) => {
                  setTxForm((prev) => ({ ...prev, to_account_id: event.target.value }));
                  setCounterpartId("");
                }}
              >
                <option value="">-</option>
                {accountOptions.map((option) => (
                  <option key={option.value} value={option.value}>
                    {option.label}
                  </option>
                ))}
              </select>
            </label>

            {cashLedger.enabled && cashLedger.status?.active && user?.role !== "viewer" ? oneSidedTransaction ? (
              <label>What was this money for?
                <select value={counterpartId} onChange={event => setCounterpartId(event.target.value)} required>
                  <option value="">Choose (for example Rent, Owner's capital, Other income)</option>
                  {cashLedger.status.counterparts.map(row => <option key={row.id} value={row.id}>
                    {row.name} ({row.account_type})
                  </option>)}
                </select>
                <span className="ops-copy-note">
                  Only one account is chosen, so the money came from or went to someone outside the business.
                  Pick the ledger that describes it; the books record both sides for you.
                  {cashLedger.status.counterparts.length === 0 ? " No ledgers are available yet; add one in Accounting → Chart of accounts." : ""}
                </span>
              </label>
            ) : <p className="ops-copy-note">Moving money between two of your own accounts needs nothing else.</p> : null}

            <label>
              Amount
              <input
                type="number"
                step="0.01"
                value={txForm.amount}
                onChange={(event) => setTxForm((prev) => ({ ...prev, amount: event.target.value }))}
                required
              />
            </label>

            <label>
              Payment Mode
              <input
                value={txForm.payment_mode}
                onChange={(event) =>
                  setTxForm((prev) => ({ ...prev, payment_mode: event.target.value }))
                }
                placeholder="cash / bank / upi"
              />
            </label>

            <label>
              Reference
              <input
                value={txForm.reference}
                onChange={(event) =>
                  setTxForm((prev) => ({ ...prev, reference: event.target.value }))
                }
              />
            </label>

            <label>
              Category
              <input
                value={txForm.category}
                onChange={(event) =>
                  setTxForm((prev) => ({ ...prev, category: event.target.value }))
                }
                placeholder="sales_collection / purchase_payment / borrow_settlement"
              />
            </label>

            <label>
              Transaction Date
              <input
                type="date"
                value={txForm.transaction_date}
                onChange={(event) =>
                  setTxForm((prev) => ({ ...prev, transaction_date: event.target.value }))
                }
              />
            </label>

            <label>
              Description
              <textarea
                rows={3}
                value={txForm.description}
                onChange={(event) =>
                  setTxForm((prev) => ({ ...prev, description: event.target.value }))
                }
              />
            </label>

            <button className="btn" type="submit" disabled={txSaving ||
              (cashLedger.enabled && (cashLedger.busy || !cashLedger.status || user?.role === "viewer"))}>
              {txSaving ? "Saving..." : "Save Transaction"}
            </button>
          </form>
        </article>

        <article className="ops-card ops-list-card">
          <div className="ops-card-head">
            <h2>Recent Transactions</h2>
            <span className="catalog-count">{transactions.length} records</span>
          </div>

          <div className="ops-list-tools">
            <select
              aria-label="Transaction account"
              value={txFilters.account_id}
              onChange={(event) =>
                setTxFilters((prev) => ({ ...prev, account_id: event.target.value }))
              }
            >
              <option value="">All accounts</option>
              {accountOptions.map((option) => (
                <option key={option.value} value={option.value}>
                  {option.label}
                </option>
              ))}
            </select>
            <input
              type="date"
              value={txFilters.from_date}
              onChange={(event) =>
                setTxFilters((prev) => ({ ...prev, from_date: event.target.value }))
              }
            />
            <input
              type="date"
              value={txFilters.to_date}
              onChange={(event) =>
                setTxFilters((prev) => ({ ...prev, to_date: event.target.value }))
              }
            />
            <input
              value={txFilters.category}
              onChange={(event) =>
                setTxFilters((prev) => ({ ...prev, category: event.target.value }))
              }
              placeholder="Category"
            />
            <input
              value={txFilters.source_type}
              onChange={(event) =>
                setTxFilters((prev) => ({ ...prev, source_type: event.target.value }))
              }
              placeholder="Source"
            />
            <button className="btn" type="button" onClick={() => { setTxCursors([null]); setTxPage(0); setAppliedTxFilters({ ...txFilters }); }}>
              Apply
            </button>
            <button
              className="btn"
              type="button"
              onClick={() => { setTxFilters(DEFAULT_TX_FILTERS); setAppliedTxFilters({ ...DEFAULT_TX_FILTERS }); setTxCursors([null]); setTxPage(0); }}
            >
              Reset
            </button>
            <button className="btn" type="button" onClick={exportTransactionsCsv}>
              Export CSV
            </button>
          </div>

          <p className="ops-copy-note">CSV export includes all transactions matching the applied filters.</p>
          <label className="ops-toggle">
            <input
              type="checkbox"
              checked={showCashView}
              disabled={!canShowCashView}
              onChange={event => setCashView(event.target.checked)}
              aria-describedby="account-cash-view-note"
            />
            Show money in / money out columns for one account
          </label>
          <p id="account-cash-view-note" className="ops-copy-note">
            {showCashView ? (
              <>
                For {cashViewAccount?.nickname}: &quot;Debit&quot; is money coming into this account and
                &quot;Credit&quot; is money going out of it. The columns cover this page only.
              </>
            ) : (
              <>
                Pick one cash or bank account in the filter above and press Apply to see its money in and
                money out as separate columns.
              </>
            )}
            {ledgerScreens ? " For the full ledger of an account, open Accounting → Ledgers." : ""}
          </p>
          <div className="ops-table-wrap">
            <table className="ops-table">
              <thead>
                <tr>
                  <th>Date</th>
                  <th>Direction</th>
                  <th>Status</th>
                  <th>From</th>
                  <th>To</th>
                  <th>Amount</th>
                  {showCashView ? <th>Debit (money in)</th> : null}
                  {showCashView ? <th>Credit (money out)</th> : null}
                  <th>Category</th>
                  <th>Source</th>
                  <th>Mode</th>
                  <th>Ref</th>
                  <th>Action</th>
                </tr>
              </thead>
              <tbody>
                {transactions.length === 0 ? (
                  <tr>
                    <td colSpan={showCashView ? 13 : 11}>{loading ? "Loading transactions..." : error ? "Unable to load transactions." : "No transactions on this page."}</td>
                  </tr>
                ) : (
                  transactions.map((item) => {
                    const status = getTransactionStatus(item);
                    const cashSides = showCashView ? accountCashSides(item, cashViewAccount) : null;
                    return (
                      <tr key={item.id}>
                        <td>{item.transaction_date}</td>
                        <td>{item.direction || "-"}</td>
                        <td>
                          <span className={status.className}>{status.label}</span>
                        </td>
                        <td>{item.from_account_name || item.from_account_id || "-"}</td>
                        <td>{item.to_account_name || item.to_account_id || "-"}</td>
                        <td>{item.amount.toFixed(2)}</td>
                        {showCashView ? <td>{cashSides?.debit ? formatMoney(cashSides.debit) : "-"}</td> : null}
                        {showCashView ? <td>{cashSides?.credit ? formatMoney(cashSides.credit) : "-"}</td> : null}
                        <td>{item.category || "-"}</td>
                        <td>{item.source_type || "-"}</td>
                        <td>{item.payment_mode || "-"}</td>
                        <td>{item.reference || "-"}</td>
                        <td>
                          {item.reversal_of_transaction_id ? (
                            <span>Reversal row</span>
                          ) : item.is_reversed ? (
                            <span>Already reversed</span>
                          ) : (
                            <button
                              className="ops-link-btn"
                              type="button"
                              onClick={() => void reverseTransaction(item)}
                            >
                              Reverse
                            </button>
                          )}
                          {canDelete ? <button className="ops-link-btn" type="button" onClick={() => setDeleteTarget(item)}>Delete</button> : null}
                        </td>
                      </tr>
                    );
                  })
                )}
              </tbody>
            </table>
          </div>
          <CursorPagination size={txPageSize} page={txPage} hasNext={!!txNext} busy={loading} onSize={size => { setTxPageSize(size); setTxCursors([null]); setTxPage(0); }} onPrevious={() => setTxPage(page => page - 1)} onNext={() => { if (txNext) { setTxCursors(previous => [...previous.slice(0, txPage + 1), txNext]); setTxPage(page => page + 1); } }} />
          {deleteTarget ? <DeleteTransactionDialog kind="account_transaction" id={deleteTarget.id}
            title={`transaction of ${deleteTarget.amount.toFixed(2)} on ${deleteTarget.transaction_date}`}
            onClose={() => setDeleteTarget(null)} onDone={async result => {
              setDeleteTarget(null); setDeletedMessage(`Deleted ${result.label}.`); await load(); await loadJournal();
            }} /> : null}
          {deletedMessage ? <FloatingAlert tone="success">{deletedMessage}</FloatingAlert> : null}
        </article>
      </section>

      <section className="ops-grid ops-grid-single">
        <article className="ops-card ops-list-card">
          <div className="ops-card-head">
            <h2>Money in and out by day, month or year</h2>
            <span className="catalog-count">{journalEntries.length} rows on this page</span>
          </div>

          <div className="ops-list-tools">
            <select
              value={journalFilters.period}
              onChange={(event) =>
                setJournalFilters((prev) => ({
                  ...prev,
                  period: event.target.value as AuditJournalPeriod,
                }))
              }
            >
              <option value="daily">Daily</option>
              <option value="weekly">Weekly</option>
              <option value="monthly">Monthly</option>
              <option value="quarterly">Quarterly</option>
              <option value="half_yearly">Half-yearly (Apr–Sep, Oct–Mar)</option>
              <option value="yearly">Yearly (Jan–Dec)</option>
              <option value="financial_yearly">Financial year (Apr–Mar)</option>
            </select>

            <input
              type="date"
              value={journalFilters.from_date}
              onChange={(event) =>
                setJournalFilters((prev) => ({ ...prev, from_date: event.target.value }))
              }
              placeholder="From"
            />

            <input
              type="date"
              value={journalFilters.to_date}
              onChange={(event) =>
                setJournalFilters((prev) => ({ ...prev, to_date: event.target.value }))
              }
              placeholder="To"
            />

            <input
              value={journalFilters.category}
              onChange={(event) =>
                setJournalFilters((prev) => ({ ...prev, category: event.target.value }))
              }
              placeholder="Category"
            />

            <input
              value={journalFilters.source_type}
              onChange={(event) =>
                setJournalFilters((prev) => ({ ...prev, source_type: event.target.value }))
              }
              placeholder="Source type"
            />

            <button className="btn" type="button" onClick={() => { setJournalCursors([null]); setJournalPage(0); setAppliedJournalFilters({ ...journalFilters }); }}>
              Apply
            </button>
            <button
              className="btn"
              type="button"
              onClick={() => { setJournalFilters(DEFAULT_JOURNAL_FILTERS); setAppliedJournalFilters({ ...DEFAULT_JOURNAL_FILTERS }); setJournalCursors([null]); setJournalPage(0); }}
            >
              Reset
            </button>
            <button className="btn" type="button" onClick={exportJournalCsv}>
              Export CSV
            </button>
          </div>

          <p className="ops-copy-note">
            A list of every money movement. For the full books with both sides of each entry, see
            Accounting → Vouchers &amp; day book. &quot;Net flow&quot; is money in minus money out; it is not profit.
            Totals and the CSV cover the whole chosen period, not just this page. Transfers between your own
            accounts are shown separately.
          </p>
          {journalError ? <FloatingAlert>{journalError}</FloatingAlert> : null}
          <div className="ops-table-wrap">
            <table className="ops-table">
              <thead>
                <tr>
                  <th>Period</th>
                  <th>Entries</th>
                  <th>Inflow</th>
                  <th>Outflow</th>
                  <th>Transfer</th>
                  <th>Net</th>
                </tr>
              </thead>
              <PaginatedTableBody>
                {journalBuckets.length === 0 ? (
                  <tr>
                    <td colSpan={6}>{journalLoading ? "Loading summary..." : journalError ? "Unable to load summary." : "No summary rows."}</td>
                  </tr>
                ) : (
                  journalBuckets.map((bucket) => (
                    <tr key={bucket.period_key}>
                      <td>{bucket.period_key}</td>
                      <td>{bucket.entry_count}</td>
                      <td>{bucket.total_inflow.toFixed(2)}</td>
                      <td>{bucket.total_outflow.toFixed(2)}</td>
                      <td>{bucket.total_transfer.toFixed(2)}</td>
                      <td>{bucket.net_flow.toFixed(2)}</td>
                    </tr>
                  ))
                )}
              </PaginatedTableBody>
            </table>
          </div>

          <p>Pending refund rows are shown for audit but excluded from money movement totals until settled.</p>
          {journalLoading ? <p>Loading journal...</p> : null}

          <div className="ops-table-wrap">
            <table className="ops-table">
              <thead>
                <tr>
                  <th>Date</th>
                  <th>Period</th>
                  <th>Direction</th>
                  <th>Amount</th>
                  <th>From</th>
                  <th>To</th>
                  <th>Category</th>
                  <th>Source</th>
                  <th>Reference</th>
                </tr>
              </thead>
              <tbody>
                {journalEntries.length === 0 ? (
                  <tr>
                    <td colSpan={9}>{journalLoading ? "Loading journal..." : journalError ? "Unable to load journal." : "No journal entries on this page."}</td>
                  </tr>
                ) : (
                  journalEntries.map((row) => (
                    <tr key={row.transaction_id}>
                      <td>{row.transaction_date}</td>
                      <td>{row.period_key}</td>
                      <td>{row.is_pending_refund ? "Refund pending — no cash movement" : row.direction}</td>
                      <td>{row.amount.toFixed(2)}</td>
                      <td>{row.from_account_name || row.from_account_id || "-"}</td>
                      <td>{row.to_account_name || row.to_account_id || "-"}</td>
                      <td>{row.category || "-"}</td>
                      <td>{row.source_type || "-"}</td>
                      <td>{row.reference || "-"}</td>
                    </tr>
                  ))
                )}
              </tbody>
            </table>
          </div>
          <CursorPagination size={journalPageSize} page={journalPage} hasNext={!!journalNext} busy={journalLoading} onSize={size => { setJournalPageSize(size); setJournalCursors([null]); setJournalPage(0); }} onPrevious={() => setJournalPage(page => page - 1)} onNext={() => { if (journalNext) { setJournalCursors(previous => [...previous.slice(0, journalPage + 1), journalNext]); setJournalPage(page => page + 1); } }} />
        </article>
      </section>
    </div>
  );
}
