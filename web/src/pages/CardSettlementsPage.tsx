import { FormEvent, useCallback, useEffect, useMemo, useState } from "react";
import { PortalHomeLink } from "../components/PortalHomeLink";
import { AccountingHelp, type HelpContent } from "../components/AccountingHelp";
import { FloatingAlert } from "../components/Notifications";
import { api } from "../api";
import { channelOf } from "../features/moneyAccounts";
import type { Account, CardSettlementPending } from "../types";
import "../styles/general-ledger.css";
import "../styles/accounting.css";

const today = () => { const now = new Date(); return new Date(now.getTime() - now.getTimezoneOffset() * 60000).toISOString().slice(0, 10); };
const rupees = (value: number | string) => `₹${Number(value || 0).toLocaleString("en-IN", { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;

const help: HelpContent = {
  what: "When a customer pays by card at a shop (or online through Razorpay), the sale is counted the same day, but the money reaches your bank a day or two later. Until then it waits here as \"money to be received\".",
  when: "Whenever your bank statement shows a card or Razorpay payout. Only the accounts team does this, because only they can see the bank statement.",
  steps: [
    "Find the store's card machine (or the online store's Razorpay account) in the list below. It shows how much the bank still owes you.",
    "Look at the bank statement: note the amount actually paid in, and the fee the bank or Razorpay kept (usually 1–2%).",
    "Choose the bank account the money landed in, type the amount paid in and the fee, add the bank's reference number, and save.",
    "The amount paid in moves to the bank account, the fee is booked as \"Bank charges & card fees\" (an expense), and the waiting amount goes down.",
  ],
  tip: "Example: card sales of ₹1,000 yesterday; the bank paid in ₹980 today. Enter ₹980 received and ₹20 fee. Nothing is left waiting.",
};

export function CardSettlementsPage() {
  const [pending, setPending] = useState<CardSettlementPending | null>(null);
  const [banks, setBanks] = useState<Account[]>([]);
  const [cardAccount, setCardAccount] = useState("");
  const [bankAccount, setBankAccount] = useState("");
  const [received, setReceived] = useState("");
  const [fee, setFee] = useState("");
  const [date, setDate] = useState(today());
  const [reference, setReference] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [message, setMessage] = useState("");

  const load = useCallback(async () => {
    setError("");
    try {
      const [waiting, accounts] = await Promise.all([api.cardSettlements(), api.accounts({ active_only: true })]);
      setPending(waiting);
      setBanks(accounts.items.filter(account => !account.party_id && ["bank", "upi", "other"].includes(channelOf(account))));
    } catch (failure) {
      setError(failure instanceof Error ? failure.message : "Could not load card payments.");
    }
  }, []);
  useEffect(() => { void load(); }, [load]);

  const selected = useMemo(() => pending?.items.find(item => item.id === cardAccount), [pending, cardAccount]);
  const left = selected ? Number(selected.to_receive) - Number(received || 0) - Number(fee || 0) : 0;

  const pick = (id: string) => {
    setCardAccount(id);
    const item = pending?.items.find(row => row.id === id);
    if (item) { setReceived(String(Number(item.to_receive))); setFee(""); }
  };

  const submit = async (event: FormEvent) => {
    event.preventDefault();
    setBusy(true); setError(""); setMessage("");
    try {
      const result = await api.settleCardPayments({
        card_account_id: cardAccount, bank_account_id: Number(received) > 0 ? bankAccount : null,
        amount_received: Number(received || 0), fee: Number(fee || 0), settlement_date: date, reference: reference || null,
      });
      setMessage(`Saved. ${rupees(received || 0)} moved to the bank${Number(fee) > 0 ? ` and ${rupees(fee)} booked as bank charges` : ""}. Still waiting: ${rupees(result.still_to_receive)}.`);
      setReceived(""); setFee(""); setReference(""); setCardAccount("");
      await load();
    } catch (failure) {
      setError(failure instanceof Error ? failure.message : "Could not save the settlement.");
    } finally {
      setBusy(false);
    }
  };

  return <main className="ops-page general-ledger-page">
    <section className="ops-hero">
      <PortalHomeLink />
      <p className="eyebrow">Accounting</p>
      <h1>Card &amp; Online Payment Settlements</h1>
      <p>Card, UPI and online payments that have not reached your bank ledger yet, and a place to record each payout when it arrives. UPI accounts linked to a bank send money straight there and only show here if an older balance is left.</p>
    </section>
    <AccountingHelp help={help} open />
    {error ? <FloatingAlert>{error}</FloatingAlert> : null}
    {message ? <FloatingAlert tone="success">{message}</FloatingAlert> : null}
    <section className="ops-card">
      <h2>Money the bank still owes you</h2>
      {pending ? <>
        <p><strong>Total waiting: {rupees(pending.total_to_receive)}</strong></p>
        {pending.items.length ? <div className="ops-table-wrap"><table className="ops-table">
          <thead><tr><th>Store</th><th>Account</th><th>Waiting to be received</th><th>Last payout recorded</th><th /></tr></thead>
          <tbody>{pending.items.map(item => <tr key={item.id}>
            <td>{item.store_name || "Company"}</td><td>{item.nickname}</td><td>{rupees(item.to_receive)}</td>
            <td>{item.last_settled_on || "Never"}</td>
            <td><button type="button" className="btn light" disabled={Number(item.to_receive) <= 0} onClick={() => pick(item.id)}>Record payout</button></td>
          </tr>)}</tbody></table></div>
          : <p>No card machine or online-payment accounts yet. A new shop gets a card machine account automatically; for older shops add a "Store card machine" in Cash &amp; Bank Accounts.</p>}
      </> : <p>Loading…</p>}
    </section>
    <section className="ops-card">
      <h2>Record a payout from the bank statement</h2>
      <form className="ops-form" onSubmit={submit}>
        <label>Card machine / online-payment account<select required value={cardAccount} onChange={event => pick(event.target.value)}>
          <option value="">Choose</option>
          {pending?.items.map(item => <option key={item.id} value={item.id}>{item.store_name ? `${item.store_name} — ` : ""}{item.nickname} ({rupees(item.to_receive)} waiting)</option>)}
        </select></label>
        <label>Paid into bank account<select required={Number(received) > 0} value={bankAccount} onChange={event => setBankAccount(event.target.value)}>
          <option value="">Choose</option>
          {banks.map(account => <option key={account.id} value={account.id}>{account.nickname}</option>)}
        </select><small>The bank account where this money appears on the statement.</small></label>
        <label>Amount paid in (₹)<input type="number" min="0" step="0.01" value={received} onChange={event => setReceived(event.target.value)} /></label>
        <label>Fee kept by the bank / Razorpay (₹)<input type="number" min="0" step="0.01" value={fee} onChange={event => setFee(event.target.value)} />
          <small>Booked as an expense called "Bank charges &amp; card fees". Leave blank if none.</small></label>
        <label>Date on the bank statement<input type="date" required value={date} max={today()} onChange={event => setDate(event.target.value)} /></label>
        <label>Bank reference (optional)<input maxLength={120} value={reference} onChange={event => setReference(event.target.value)} /></label>
        {selected ? <p className="ops-copy-note">{left >= 0
          ? `After saving, ${rupees(left)} will still be waiting in ${selected.nickname}.`
          : `That is ${rupees(-left)} more than the ${rupees(selected.to_receive)} waiting. Check the amounts.`}</p> : null}
        <button className="btn" disabled={busy || !cardAccount || left < 0 || Number(received || 0) + Number(fee || 0) <= 0}>Save payout</button>
      </form>
    </section>
  </main>;
}
