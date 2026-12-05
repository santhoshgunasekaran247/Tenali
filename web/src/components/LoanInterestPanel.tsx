import { useEffect, useState } from "react";
import { api } from "../api";
import type { Account, LoanTerm } from "../types";

const rupees = (value: number | string | null | undefined) =>
  `₹${Number(value || 0).toLocaleString("en-IN", { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;

type Draft = { rate: string; instalment: string; account: string; principal: string; interest: string; date: string };

const key = (term: LoanTerm) => `${term.party_id}:${term.side}`;

/** Interest rate and monthly instalment per loan; recording an instalment splits it into principal and interest. */
export function LoanInterestPanel({ accounts, refreshKey, onChanged }: { accounts: Account[]; refreshKey: number; onChanged: () => void }) {
  const [terms, setTerms] = useState<LoanTerm[]>([]);
  const [drafts, setDrafts] = useState<Record<string, Draft>>({});
  const [busy, setBusy] = useState("");
  const [error, setError] = useState("");
  const [message, setMessage] = useState("");
  const money = accounts.filter(account => !account.party_id && ["cash", "bank"].includes(account.account_type));

  const load = async () => {
    try {
      const items = (await api.loanTerms()).items;
      setTerms(items);
      setDrafts(Object.fromEntries(items.map(term => [key(term), {
        rate: term.annual_rate ? String(Number(term.annual_rate)) : "",
        instalment: term.monthly_instalment ? String(Number(term.monthly_instalment)) : "",
        account: "",
        principal: term.suggested_principal != null ? String(Number(term.suggested_principal)) : "",
        interest: String(Number(term.suggested_interest ?? term.interest_this_month ?? 0)),
        date: "",
      }])));
    } catch (failure) {
      setError(failure instanceof Error ? failure.message : "Could not load loans.");
    }
  };
  useEffect(() => { void load(); }, [refreshKey]);

  const edit = (term: LoanTerm, change: Partial<Draft>) =>
    setDrafts(previous => ({ ...previous, [key(term)]: { ...previous[key(term)], ...change } }));

  const act = async (term: LoanTerm, work: () => Promise<unknown>, done: string) => {
    setBusy(key(term)); setError(""); setMessage("");
    try {
      await work();
      setMessage(done);
      await load();
      onChanged();
    } catch (failure) {
      setError(failure instanceof Error ? failure.message : "Could not save. Nothing was changed.");
    } finally {
      setBusy("");
    }
  };

  const saveTerms = (term: LoanTerm) => {
    const draft = drafts[key(term)];
    void act(term, () => api.saveLoanTerms({
      party_id: term.party_id, side: term.side, annual_rate: Number(draft.rate || 0),
      monthly_instalment: draft.instalment ? Number(draft.instalment) : null,
    }), `Interest rate saved for ${term.party_name}.`);
  };

  const record = (term: LoanTerm) => {
    const draft = drafts[key(term)];
    void act(term, () => api.recordLoanInstalment({
      party_id: term.party_id, side: term.side, account_id: draft.account,
      principal: Number(draft.principal || 0), interest: Number(draft.interest || 0),
      payment_date: draft.date || undefined, idempotency_key: crypto.randomUUID(),
    }), term.side === "borrow" ? `Instalment paid to ${term.party_name} recorded.` : `Instalment received from ${term.party_name} recorded.`);
  };

  return <article className="ops-card ops-list-card">
    <div className="ops-card-head"><h2>Loan Interest &amp; Monthly Instalments</h2></div>
    <p className="ops-copy-note">
      Enter each loan's yearly interest rate and the monthly instalment (EMI). Interest is <strong>not</strong> added on its own every
      month — that would go wrong whenever a payment is early, late or different. Instead, when you pay (or receive) an instalment,
      press <strong>Record instalment</strong>. Tenali works out this month's interest on what is still owed, and the rest reduces the loan.
      Check the split against the bank's loan statement and change it if the bank's figures differ.
    </p>
    <p className="ops-copy-note">Interest on loans <em>we took</em> is an expense (Interest paid). Interest on loans <em>we gave</em> is income (Interest received).</p>
    {error ? <p className="ops-copy-note" role="alert">{error}</p> : null}
    {message ? <p className="ops-copy-note" role="status">{message}</p> : null}
    {!terms.length ? <p className="ops-copy-note">No loans yet. Record a loan with “Record Borrow / Lend” above first.</p> : null}
    {terms.map(term => {
      const draft = drafts[key(term)];
      if (!draft) return null;
      const working = busy === key(term);
      return <fieldset key={key(term)} className="ops-form" disabled={working}>
        <legend>{term.side === "borrow" ? `Loan we took from ${term.party_name}` : `Loan we gave to ${term.party_name}`}
          {" "}— {term.side === "borrow" ? "we still owe" : "they still owe us"} {rupees(term.outstanding)}</legend>
        <label>Interest rate (% a year)<input type="number" min="0" max="100" step="0.001" value={draft.rate}
          onChange={event => edit(term, { rate: event.target.value })} /></label>
        <label>Monthly instalment (₹, optional)<input type="number" min="0" step="0.01" value={draft.instalment}
          onChange={event => edit(term, { instalment: event.target.value })} /></label>
        <button className="btn light" type="button" onClick={() => saveTerms(term)}>Save rate</button>
        <p className="ops-copy-note">This month's interest at {Number(term.annual_rate)}%: <strong>{rupees(term.interest_this_month)}</strong>
          {term.suggested_principal != null ? ` · suggested split of ${rupees(term.monthly_instalment)}: ${rupees(term.suggested_principal)} loan + ${rupees(term.suggested_interest)} interest` : ""}</p>
        <label>{term.side === "borrow" ? "Paid from" : "Received into"}<select required value={draft.account}
          onChange={event => edit(term, { account: event.target.value })}>
          <option value="">Choose cash or bank account</option>
          {money.map(account => <option key={account.id} value={account.id}>{account.nickname}</option>)}
        </select></label>
        <label>Towards the loan (₹)<input type="number" min="0" step="0.01" value={draft.principal}
          onChange={event => edit(term, { principal: event.target.value })} /></label>
        <label>Interest (₹)<input type="number" min="0" step="0.01" value={draft.interest}
          onChange={event => edit(term, { interest: event.target.value })} /></label>
        <label>Date<input type="date" value={draft.date} onChange={event => edit(term, { date: event.target.value })} /></label>
        <button className="btn" type="button" disabled={!draft.account || Number(draft.principal || 0) + Number(draft.interest || 0) <= 0}
          onClick={() => record(term)}>{working ? "Saving…" : "Record instalment"}</button>
      </fieldset>;
    })}
  </article>;
}
