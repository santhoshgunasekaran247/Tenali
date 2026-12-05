import { FormEvent, useEffect, useState } from "react";
import type { Account } from "../types";
import type { LedgerAccount } from "../features/generalLedger";
import { ledgerRequest } from "../features/generalLedger";
import {
  CASH_BOOKS_OFF_NOTE, CASH_BOOKS_ON_NOTE, canMapCashAccount, cashLedgerRequest,
  type CashConfiguration,
} from "../features/cashLedger";

const BOOKS_ON_PHRASE = "SWITCH ON THE BOOKS";

export function ExperimentalCashLedger({
  accounts, scope, onChanged,
}: { accounts: Account[]; scope: string; onChanged: () => Promise<unknown> }) {
  const [configuration, setConfiguration] = useState<CashConfiguration | null>(null);
  const [ledgers, setLedgers] = useState<LedgerAccount[]>([]);
  const [accountId, setAccountId] = useState("");
  const [ledgerId, setLedgerId] = useState("");
  const [confirmation, setConfirmation] = useState("");
  const [acknowledged, setAcknowledged] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [message, setMessage] = useState("");

  const load = async () => {
    const [config, rows] = await Promise.all([
      cashLedgerRequest<CashConfiguration>(""),
      ledgerRequest<LedgerAccount[]>("/accounts"),
    ]);
    if (typeof config?.active !== "boolean" || !Array.isArray(config.mappings) || !Array.isArray(rows)) {
      throw new Error("Invalid cash ledger configuration response.");
    }
    setConfiguration(config); setLedgers(rows);
  };
  useEffect(() => {
    let cancelled = false;
    setBusy(true); setError(""); setConfiguration(null);
    Promise.all([cashLedgerRequest<CashConfiguration>(""), ledgerRequest<LedgerAccount[]>("/accounts")])
      .then(([config, rows]) => {
        if (typeof config?.active !== "boolean" || !Array.isArray(config.mappings) || !Array.isArray(rows)) {
          throw new Error("Invalid cash ledger configuration response.");
        }
        if (!cancelled) { setConfiguration(config); setLedgers(rows); }
      })
      .catch(error => { if (!cancelled) setError(error instanceof Error ? error.message : "Unable to load cash ledger configuration."); })
      .finally(() => { if (!cancelled) setBusy(false); });
    return () => { cancelled = true; };
  }, [scope]);

  const mutate = async (operation: () => Promise<unknown>, success: string) => {
    setBusy(true); setError(""); setMessage("");
    try {
      await operation();
      setMessage(success);
      setConfiguration(null);
      await Promise.all([load(), onChanged()]);
    } catch (error) {
      setError(error instanceof Error ? error.message : "Cash ledger operation failed.");
    } finally {
      setBusy(false);
    }
  };
  const map = (event: FormEvent) => {
    event.preventDefault();
    if (!accountId || !ledgerId || busy || !configuration) return;
    void mutate(() => cashLedgerRequest(`/mappings/${encodeURIComponent(accountId)}`, {
      method: "PUT", body: JSON.stringify({ ledger_account_id: ledgerId }),
    }), "Account linked to its ledger.");
  };
  const activate = (event: FormEvent) => {
    event.preventDefault();
    if (busy || !configuration || configuration.active || !acknowledged || confirmation !== BOOKS_ON_PHRASE) return;
    void mutate(() => cashLedgerRequest("/activate", {
      method: "POST", body: JSON.stringify({ confirmation }),
    }), "The books are now switched on.");
  };
  const mappingTable = <div className="ops-table-wrap">
    <table className="ops-table">
      <thead><tr><th>Your account</th><th>Its ledger in the books</th></tr></thead>
      <tbody>{configuration?.mappings.map(row => <tr key={row.account_id}>
        <td>{row.nickname}</td><td>{row.name} ({row.code})</td>
      </tr>)}</tbody>
    </table>
  </div>;
  const mappingForm = <form className="ops-form" onSubmit={map}>
    <p className="ops-copy-note">New accounts are linked to a ledger automatically. Use this only for an older
      account that is missing from the list above. The account must have a starting balance of zero and no entries
      yet, and the ledger must be an unused asset ledger. Once money has moved, the link cannot be changed.</p>
    <label>Account to link
      <select value={accountId} onChange={event => { setAccountId(event.target.value); setLedgerId(""); }} required>
        <option value="">Select an account</option>
        {accounts.filter(canMapCashAccount).map(account => <option key={account.id} value={account.id}>{account.nickname}</option>)}
      </select>
    </label>
    <label>Ledger to use
      <select value={ledgerId} onChange={event => setLedgerId(event.target.value)} required>
        <option value="">Select a ledger</option>
        {ledgers.filter(row => row.is_active && row.account_type === "asset" &&
          !configuration?.mappings.some(mapping => mapping.ledger_account_id === row.id && mapping.account_id !== accountId))
          .map(row => <option key={row.id} value={row.id}>{row.name} ({row.code})</option>)}
      </select>
    </label>
    <button className="btn" type="submit" disabled={busy || !configuration || !accountId || !ledgerId}>Link account</button>
  </form>;
  const isActive = configuration?.active === true;
  return (
    <section className="ops-grid ops-grid-single">
      <article className="ops-card">
        <h2>{!configuration ? "Money accounts and the books" : isActive
          ? "Your money accounts are in the books" : "Put your money accounts in the books"}</h2>
        {configuration ? <p role="note" className="ops-copy-note">{isActive ? CASH_BOOKS_ON_NOTE : CASH_BOOKS_OFF_NOTE}</p> : null}
        {error ? <p role="alert">{error}</p> : null}
        {message ? <p role="status">{message}</p> : null}
        <p>{busy ? "Checking..." : configuration ? isActive
          ? "Status: switched on. This stays on so the books are always complete."
          : "Status: not switched on yet." : "Status could not be checked. Press Check again."}</p>
        <button className="btn" type="button" disabled={busy} onClick={() => {
          setBusy(true); setError(""); setConfiguration(null);
          void Promise.all([load(), onChanged()]).catch(error => setError(error instanceof Error ? error.message : "Unable to check the books."))
            .finally(() => setBusy(false));
        }}>Check again</button>
        {isActive ? <>
          <details>
            <summary>See which ledger each account uses ({configuration?.mappings.length ?? 0})</summary>
            {mappingTable}
          </details>
          <details>
            <summary>Link an older account by hand (rarely needed)</summary>
            {mappingForm}
          </details>
        </> : configuration ? <>
          {mappingTable}
          {mappingForm}
        </> : null}
        {configuration && !configuration.active ? <form className="ops-form" onSubmit={activate}>
          <label className="ops-toggle"><input type="checkbox" checked={acknowledged}
            onChange={event => setAcknowledged(event.target.checked)} />
            I understand this is permanent, and this company has no sales, purchases, stock or money entries yet.
          </label>
          <label>{`Type ${BOOKS_ON_PHRASE} to confirm`}
            <input value={confirmation} onChange={event => setConfirmation(event.target.value)} autoComplete="off" />
          </label>
          <button className="btn" type="submit"
            disabled={busy || !acknowledged || confirmation !== BOOKS_ON_PHRASE}>Switch on the books</button>
        </form> : null}
      </article>
    </section>
  );
}
