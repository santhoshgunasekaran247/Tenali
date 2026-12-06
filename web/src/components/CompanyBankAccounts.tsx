import { FormEvent, useEffect, useState } from "react";
import { Link } from "react-router-dom";
import { api } from "../api";
import { useBooksMode } from "../features/booksMode";
import { channelOf } from "../features/moneyAccounts";
import { todayLabel, yesterdayLabel } from "../features/setupProgress";
import type { Account } from "../types";

const rupees = (value: number | string) => `₹${Number(value || 0).toLocaleString("en-IN", { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;

/** The business's own bank accounts; each gets its own ledger when the books are on. */
export function CompanyBankAccounts({ embedded = false }: { embedded?: boolean } = {}) {
  const [accounts, setAccounts] = useState<Account[]>([]);
  const [name, setName] = useState("");
  const [opening, setOpening] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [message, setMessage] = useState("");
  const { ledgerScreens } = useBooksMode();

  const load = async () => {
    try {
      const list = await api.accounts({ active_only: true });
      setAccounts(list.items.filter(account => !account.party_id && !account.store_id && channelOf(account) === "bank"));
    } catch (failure) {
      setError(failure instanceof Error ? failure.message : "Could not load bank accounts.");
    }
  };
  useEffect(() => { void load(); }, []);

  const add = async (event: FormEvent) => {
    event.preventDefault();
    setBusy(true); setError(""); setMessage("");
    try {
      const created = await api.createAccount({
        nickname: name.trim(), account_type: "bank", payment_channel: "bank", store_id: null,
        opening_balance: Number(opening || 0), is_company_account: !accounts.some(account => account.is_company_account),
      });
      setMessage(created.ledger_account_id ? `${name.trim()} added and linked to the books.`
        : `${name.trim()} added. It is carried into the books when you open them.`);
      setName(""); setOpening("");
      await load();
    } catch (failure) {
      setError(failure instanceof Error ? failure.message : "Could not add the bank account.");
    } finally {
      setBusy(false);
    }
  };

  return <section id="bank-accounts" className={embedded ? "company-bank-accounts-embedded" : "company-setup-section"}>
    {embedded ? <h3>Your bank accounts</h3> : <>
    <h2>Bank Accounts</h2>
    <p className="ops-copy-note">Add every bank account the business uses     (savings, current, overdraft).
          {ledgerScreens ? " Each one is linked to its own ledger automatically, so" : " Tenali keeps its balance, and"} purchases, loans, expenses and card payouts can be paid from or into it. Shop cash drawers, UPI and
      card machines are created with each shop in <Link to="/portal/stores">Stores &amp; Warehouses</Link>.</p>
    <p className="ops-copy-note"><strong>Opening balance = yesterday's closing balance.</strong> Type the balance at the end of
      yesterday ({yesterdayLabel()}) from the bank statement or passbook. It becomes the account's opening balance for today
      ({todayLabel()}). Money received or paid today is recorded normally afterwards, so do not include it here.</p>
    </>}
    {error ? <p className="ops-copy-note" role="alert">{error}</p> : null}
    {message ? <p className="ops-copy-note" role="status">{message}</p> : null}
    {accounts.length ? <ul>{accounts.map(account => <li key={account.id}>
      <strong>{account.nickname}</strong>{ledgerScreens && account.ledger_name ? ` — ledger: ${account.ledger_name}` : ""}
      {Number(account.opening_balance) ? ` · opening ${rupees(account.opening_balance)}` : ""}</li>)}</ul>
      : <p><strong>No bank accounts yet.</strong> Add your main business bank account first.</p>}
    <form className="ops-form company-fields" onSubmit={add}>
      <label>Bank account name<input required maxLength={200} placeholder="e.g. HDFC Current A/c 1234" value={name} onChange={event => setName(event.target.value)} /></label>
      <label>Closing balance on {yesterdayLabel()} (₹)<input type="number" step="0.01" value={opening} onChange={event => setOpening(event.target.value)} />
        <small>Last line of yesterday's bank statement. It becomes today's opening balance. Leave blank for a new, empty account.</small></label>
      <button className="btn" disabled={busy || !name.trim()}>Add bank account</button>
    </form>
  </section>;
}
