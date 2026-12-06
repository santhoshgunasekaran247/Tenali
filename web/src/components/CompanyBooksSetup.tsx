import { FormEvent, useEffect, useState } from "react";
import { Link } from "react-router-dom";
import { api } from "../api";
import { todayLabel, yesterdayLabel } from "../features/setupProgress";
import type { BooksStartPreview, BooksStatus, LoanTerm } from "../types";
import { BOOKS_BENEFITS, BenefitList, RequestButton, useOpenRequests } from "./TenantRequests";

const rupees = (value: number | string | null | undefined) =>
  `₹${Number(value || 0).toLocaleString("en-IN", { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;

const TYPE_LABEL: Record<string, string> = {
  asset: "Things we own",
  liability: "Money we owe",
  equity: "Owner's money",
  income: "Money we earn",
  expense: "Money we spend",
};

const KIND_LABEL: Record<string, string> = { cash: "Cash", upi: "UPI", card: "Card machine", bank: "Bank" };

/** Company setup: open the books for a new company, or start them from today for a company that already trades. */
export function CompanyBooksSetup() {
  const [status, setStatus] = useState<BooksStatus | null>(null);
  const [preview, setPreview] = useState<BooksStartPreview | null>(null);
  const [typed, setTyped] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [message, setMessage] = useState("");
  const [loans, setLoans] = useState<LoanTerm[]>([]);
  const requests = useOpenRequests(Boolean(status?.can_manage));

  const load = async () => {
    try {
      setStatus(await api.booksStatus());
    } catch (failure) {
      setError(failure instanceof Error ? failure.message : "Could not load the books.");
    }
  };
  useEffect(() => {
    void load();
    api.loanTerms().then(result => setLoans(result.items)).catch(() => setLoans([]));
  }, []);

  const run = async (action: () => Promise<BooksStatus>, done: string) => {
    setBusy(true); setError(""); setMessage("");
    try {
      setStatus(await action());
      setPreview(null); setTyped("");
      setMessage(done);
    } catch (failure) {
      setError(failure instanceof Error ? failure.message : "Something went wrong. Nothing was changed.");
      await load();
    } finally {
      setBusy(false);
    }
  };

  const showPreview = async () => {
    setBusy(true); setError(""); setMessage("");
    try {
      setPreview(await api.booksStartPreview());
    } catch (failure) {
      setError(failure instanceof Error ? failure.message : "Could not work out today's balances.");
    } finally {
      setBusy(false);
    }
  };

  const start = (event: FormEvent) => {
    event.preventDefault();
    if (!preview) return;
    void run(() => api.startBooks(typed.trim()), "Your books have started. Today's balances were carried in.");
  };

  if (!status) {
    return <section id="books" className="company-setup-section"><h2>Accounts &amp; Ledgers</h2>
      {error ? <p className="ops-copy-note" role="alert">{error}</p> : <p className="ops-copy-note">Loading…</p>}</section>;
  }

  const canStart = status.available && status.platform_allowed !== false && status.can_manage;
  const groups = Object.keys(TYPE_LABEL).map(type => ({
    type, items: status.standard_ledgers.filter(ledger => ledger.type === type),
  })).filter(group => group.items.length);

  const ledgers = status.books_on;
  const ledgerFor = (loan: LoanTerm) => status.loan_accounts.find(item => item.party_id === loan.party_id
    && item.side === (loan.side === "borrow" ? "liability" : "asset"));

  return <section id="books" className="company-setup-section">
    <h2>{ledgers ? <>Accounts &amp; Ledgers</> : <>Money accounts &amp; loans</>}</h2>
    {!ledgers ? <p className="ops-copy-note">
      This business uses <strong>simple accounting</strong>: Tenali keeps the balance of every cash drawer, UPI, card machine and bank
      account, and what is still owed on each loan. There are no ledgers. Turn on the full books below if you want profit &amp; loss,
      a balance sheet and GST reports from Tenali.
    </p> : <p className="ops-copy-note">
      The <strong>books</strong> are the record of every rupee that comes in or goes out. A <strong>ledger</strong> is one page
      in the books for one thing: a bank account, the shop cash drawer, a loan, sales, rent and so on. Once the books are on,
      every sale, purchase, payment and loan writes itself into the right pages automatically, and the reports in
      {" "}<Link to="/portal/accounting/guide">Accounting</Link> show what you own, what you owe and your profit.
          </p>}
    {error ? <p className="ops-copy-note" role="alert">{error}</p> : null}
    {message ? <p className="ops-copy-note" role="status">{message}</p> : null}

    {!status.books_on && status.next_step !== "finish" ? <div className="ops-copy-note">
      <p><strong>Why switch on the books?</strong> Sales, purchases, stock and payments already work without them. The books add:</p>
      <BenefitList items={BOOKS_BENEFITS} />
    </div> : null}
    {!status.books_on && status.platform_allowed === false ? <div className="ops-copy-note">
      <p><strong>The books are not switched on for this workspace yet.</strong>{status.can_manage
        ? " Send a request and the Tenali team will make them available. You get a notification when it is done."
        : " Ask your owner or admin to request them."}</p>
      {status.can_manage ? <RequestButton kind="enable_books" open={requests.open} onSent={requests.reload} /> : null}
    </div> : !status.available && !status.books_on
      ? <p className="ops-copy-note"><strong>The books are not offered on this Tenali server yet.</strong> Nothing to do on your side.</p>
      : null}
    {status.available && status.platform_allowed !== false && !status.can_manage && !status.books_on
      ? <p className="ops-copy-note">Only the owner or an administrator can switch on the books.</p> : null}

    {status.next_step === "done" ? <p className="ops-copy-note"><strong>✓ Your books are on.</strong>{" "}
      {status.started_from ? `They started on ${status.started_from}; balances from before that date were carried in as opening balances.`
        : "Everything the business does is being written into the books."}</p> : null}

    {status.next_step === "open" && canStart ? <div className="ops-copy-note">
      <p><strong>Step 1 — Open your accounts in the books.</strong> Your company has no sales, purchases or money entries yet,
        so this is the easiest moment. One click will:</p>
      <ul>
        <li>create the standard ledgers (sales, stock, suppliers, customers, GST, rent, salaries, interest…),</li>
        <li>create the cash drawer, UPI and card-machine accounts for your main office{status.main_store ? ` (${status.main_store.name})` : ""} and link them,</li>
        <li>link every bank account you have added below, and every one you add later,</li>
        <li>link each lender or borrower automatically the first time you record a loan.</li>
      </ul>
      <p>Add your bank accounts in <Link to="/portal/accounting/bank-accounts">Bank accounts &amp; opening balances</Link> after this
        step, with each bank's closing balance as on yesterday. Put the money you start with into the bank as <em>Owner's money
        (capital)</em> in Accounts.</p>
      <button className="btn" type="button" disabled={busy} onClick={() => { if (window.confirm("Open the books now?\n\nFrom now on every sale, purchase, payment and loan is also written into the books. The books cannot simply be switched off later: stopping them needs a request that two Tenali admins approve.")) void run(api.openBooks, "Your books are open. All accounts are linked."); }}>
        {busy ? "Opening…" : "Open my accounts in the books"}</button>
    </div> : null}

    {status.next_step === "start_from_today" && canStart ? <div className="ops-copy-note">
      <p><strong>Start your books from today.</strong> This company already has sales, purchases, stock or money entries.
        Instead of re-entering the past, Tenali counts what you have <em>today</em> and writes it in as opening balances:</p>
      <ul>
        <li>money in each cash drawer, UPI and bank account,</li>
        <li>stock in each shop (valued at the last buying price),</li>
        <li>what customers still owe you, and what you still owe suppliers,</li>
        <li>loans you took and loans you gave.</li>
      </ul>
      <p>Old bills keep working: when a customer pays an old bill, or you pay an old supplier bill, it is matched against these opening
        balances. Past sales and purchases are not re-written, so your profit report starts from today.</p>
      <p><strong>Do this first thing in the morning, before the first sale or payment of the day.</strong> Then the amounts counted
        are yesterday's closing balances ({yesterdayLabel()}), and they become today's opening balances ({todayLabel()}).</p>
      {!preview ? <button className="btn" type="button" disabled={busy} onClick={() => void showPreview()}>
        {busy ? "Counting…" : "Show me what will be carried in"}</button> : null}
    </div> : null}

    {status.next_step === "finish" && status.can_manage ? <div className="ops-copy-note">
      <p><strong>Almost done.</strong> The opening balances were saved but the last step did not finish. Press the button to finish
        switching on the books. It is safe to press it again.</p>
      <button className="btn" type="button" disabled={busy} onClick={() => void run(api.finishBooks, "Your books are on.")}>
        {busy ? "Finishing…" : "Finish switching on the books"}</button>
    </div> : null}

    {preview ? <form className="ops-copy-note" onSubmit={start}>
      <h3>Opening balances for {preview.start_date} (= closing balances at the end of the day before)</h3>
      <table className="ops-table">
        <tbody>
          <tr><th scope="row">Things we own</th><td>{rupees(preview.what_we_own)}</td></tr>
          <tr><th scope="row">Money we owe</th><td>{rupees(preview.what_we_owe)}</td></tr>
          <tr><th scope="row">Owner's share (what is left)</th><td><strong>{rupees(preview.owners_share)}</strong></td></tr>
        </tbody>
      </table>
      <h4>Money</h4>
      {preview.money_accounts.length ? <ul>{preview.money_accounts.map(account => <li key={account.id}>
        {account.name}{account.store_name ? ` (${account.store_name})` : ""}: {rupees(account.balance)}
        {account.replace ? " — a fresh copy of this account will be made for the books; the old one is kept for history" : ""}</li>)}</ul>
        : <p>No cash or bank accounts.</p>}
      <h4>Stock</h4>
      {preview.stock.length ? <ul>{preview.stock.map((line, index) => <li key={index}>
        {line.product_name} at {line.store_name}: {Number(line.quantity)} × {rupees(line.unit_cost)} = {rupees(line.value)}</li>)}</ul>
        : <p>No stock.</p>}
      <p>Customers still owe us: <strong>{rupees(preview.customer_dues)}</strong>. We still owe suppliers: <strong>{rupees(preview.supplier_dues)}</strong>.</p>
      <h4>Loans</h4>
      {preview.loans.length ? <ul>{preview.loans.map(loan => <li key={`${loan.party_id}-${loan.side}`}>
        {loan.side === "borrow" ? `We owe ${loan.party_name}` : `${loan.party_name} owes us`}: {rupees(loan.outstanding)}</li>)}</ul>
        : <p>No loans.</p>}
      {preview.problems.length ? <div role="alert"><strong>Please fix these first:</strong>
        <ul>{preview.problems.map(problem => <li key={problem}>{problem}</li>)}</ul></div> : <>
        <p>If these figures look right, type <strong>{preview.confirmation}</strong> and press Start. This is done once and cannot be undone.</p>
        <label>Type to confirm<input value={typed} onChange={event => setTyped(event.target.value)} placeholder={preview.confirmation} /></label>
        <button className="btn" disabled={busy || typed.trim() !== preview.confirmation}>{busy ? "Starting…" : "Start my books"}</button>
      </>}
      <button className="btn light" type="button" disabled={busy} onClick={() => setPreview(null)}>Close</button>
    </form> : null}

    <h3>Money accounts</h3>
    <p className="ops-copy-note">Every cash drawer, UPI, card machine and bank account.{ledgers ? " A ✓ means it has its own ledger page." : ""}</p>
    {status.money_accounts.length ? <table className="ops-table">
      <thead><tr><th>Account</th><th>Type</th><th>Where</th><th>Balance</th>{ledgers ? <th>In the books</th> : null}</tr></thead>
      <tbody>{status.money_accounts.map(account => <tr key={account.id}>
        <td>{account.name}{account.is_main_bank ? " (main bank)" : ""}</td>
        <td>{KIND_LABEL[account.kind] ?? account.kind}</td>
        <td>{account.store_name ?? "Company"}</td>
        <td>{rupees(account.balance)}</td>
        {ledgers ? <td>{account.linked ? "✓ linked" : "not yet"}</td> : null}
      </tr>)}</tbody>
    </table> : <p className="ops-copy-note">No money accounts yet.</p>}

    <h3>Loans</h3>
    <p className="ops-copy-note">Money the business borrowed from a bank or person, and money it lent to someone.
      {ledgers ? " Each lender and borrower gets its own ledger page the first time a loan is recorded." : ""} Record a new loan, set
      the interest rate and record instalments in <Link to="/portal/settlements">Borrowing &amp; Lending</Link>.</p>
    {loans.length ? <table className="ops-table">
      <thead><tr><th>Who</th><th>Which way</th><th>Still to be repaid</th><th>Interest</th>{ledgers ? <th>Ledger page</th> : null}</tr></thead>
      <tbody>{loans.map(loan => <tr key={`${loan.party_id}-${loan.side}`}>
        <td>{loan.party_name}</td>
        <td>{loan.side === "borrow" ? "We borrowed (we owe them)" : "We lent (they owe us)"}</td>
        <td>{rupees(loan.outstanding)}</td>
        <td>{Number(loan.annual_rate) ? `${Number(loan.annual_rate)}% a year` : "not set yet"}</td>
        {ledgers ? <td>{ledgerFor(loan)?.ledger_name ?? "—"}</td> : null}
      </tr>)}</tbody>
    </table> : <p className="ops-copy-note">No loans yet. <Link to="/portal/settlements">Record a loan</Link></p>}

    {ledgers ? <details>
      <summary>Standard ledgers ({status.standard_ledgers.filter(ledger => ledger.ready).length} of {status.standard_ledgers.length} ready)</summary>
      {groups.map(group => <div key={group.type}>
        <h4>{TYPE_LABEL[group.type]}</h4>
        <ul>{group.items.map(ledger => <li key={ledger.code}>{ledger.name}{ledger.ready ? "" : " (created when the books are opened)"}</li>)}</ul>
      </div>)}
    </details> : null}

    {status.can_manage && (status.books_on || status.has_history) ? <div className="ops-copy-note">
      <h3>{ledgers ? "Stop the books or start again" : "Start again"}</h3>
      <p>These ask the Tenali team to do it for you. A ticket is raised, two Tenali admins must approve, and you get a notification when it is done.</p>
      {status.books_on ? <>
        <p><strong>Stop using the books.</strong> Removes only the accounting records. Sales, purchases, payments, stock and money balances stay
          as they are and keep working. You can open the books again later; they would start from that day.</p>
        <RequestButton kind="remove_books" open={requests.open} onSent={requests.reload} light />
      </> : null}
      <p><strong>Clear all accounting, keep the setup.</strong> Deletes every sale, purchase, payment and stock movement; stock becomes 0.
        The product catalog and every setting (website, domain, Razorpay, sign-in, shipping, store design) stay.</p>
      <RequestButton kind="accounting_only" open={requests.open} onSent={requests.reload} light />
      <p><strong>Start from scratch.</strong> Also removes money accounts, customers and suppliers. Only the catalog, stores, team and website stay.</p>
      <RequestButton kind="start_from_scratch" open={requests.open} onSent={requests.reload} light />
    </div> : null}
  </section>;
}
