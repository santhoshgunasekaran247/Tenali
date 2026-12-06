import { FormEvent, useEffect, useState } from "react";
import { Link, Navigate, useSearchParams } from "react-router-dom";
import { Check } from "lucide-react";
import { api } from "../api";
import { CompanyBooksSetup } from "../components/CompanyBooksSetup";
import { CompanyBankAccounts } from "../components/CompanyBankAccounts";
import { OpeningHoldings } from "../components/OpeningHoldings";
import { SearchSelect } from "../components/SearchSelect";
import { BOOKS_BENEFITS, BenefitList, RequestButton, SIMPLE_ACCOUNTING_COVERS, useOpenRequests } from "../components/TenantRequests";
import { useAuth } from "../features/auth";
import { SETUP_CHANGED_EVENT, plansBooks, setupComplete, type SetupLists, type useSetupProgress } from "../features/setupProgress";
import type { BooksStatus, CompanySetup, LoanTerm, Party, Store } from "../types";

const rupees = (value: number | string | null | undefined) =>
  `₹${Number(value || 0).toLocaleString("en-IN", { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;
const today = () => new Date().toLocaleDateString("en-CA");
const errorText = (failure: unknown, fallback: string) => failure instanceof Error ? failure.message : fallback;

function companyPayload(company: CompanySetup) {
  return {
    company_name: company.company_name, nickname: company.nickname || undefined, address: company.address || undefined,
    gst_number: company.gst_number || undefined, gst_registered: company.gst_registered !== false,
    whatsapp_number: company.whatsapp_number || undefined, udyam_number: company.udyam_number || undefined,
    tenant_slug: company.tenant_slug, phone: company.phone || undefined, email: company.email || undefined,
    website: company.website || undefined, logo_url: company.logo_url || undefined, social_links: company.social_links || {},
    invoice_settings: company.invoice_settings, site_theme: company.site_theme,
    storefront_template: company.storefront_template || "current", storefront_content: company.storefront_content,
    storefront_enabled: company.features?.storefront.platform_allowed ? company.storefront_enabled !== false : undefined,
    workflow_guidance_enabled: company.workflow_guidance_enabled !== false,
  };
}

/** The old wizard address now opens the First-day setup tab of Company Setup. */
export function SetupWizardPage() {
  const [params] = useSearchParams();
  const step = params.get("step");
  return <Navigate replace to={`/portal/company?tab=first-day${step ? `&step=${encodeURIComponent(step)}` : ""}`} />;
}

/** First-time, step-by-step setup of the company, its shops, its lists and its accounts (a tab of Company Setup).
 * Simple accounting and the full books have different steps; the first step explains both and records the choice. */
export function FirstDaySetup({ progress }: { progress: ReturnType<typeof useSetupProgress> }) {
  const [params, setParams] = useSearchParams();
  const { company, setCompany, stores, books, lists, error, done, steps } = progress;
  const current = Math.max(0, steps.findIndex(step => step.key === params.get("step")));
  const load = async () => { await progress.load(); window.dispatchEvent(new Event(SETUP_CHANGED_EVENT)); };
  useEffect(() => { void progress.load(); window.scrollTo({ top: 0 }); }, [current]);

  const go = (index: number) => {
    const next = new URLSearchParams(params);
    next.set("step", steps[Math.min(steps.length - 1, Math.max(0, index))].key);
    setParams(next);
  };
  const step = steps[current].key;
  const finished = setupComplete(done, books);
  const ledgers = plansBooks(books);

  return <div className="setup-wizard">
    <p className="ops-copy-note">Do these steps once, in order, on the first day. Each step explains what it is for in plain
      words. You can stop at any time and come back; finished steps show a ✓. When every step is ticked this tab disappears and
      day-to-day changes are made in the normal screens (Company details here, <Link to="/portal/stores">Stores</Link>, and the
      Accounting screens for {ledgers ? "bank accounts and ledgers" : "cash, bank and expenses"}).</p>
    <p className={`setup-mode-chip ${ledgers ? "books" : "simple"}`} role="status">{books?.books_on ? "Full books (ledgers) — on"
      : ledgers ? "Full books (ledgers) — chosen, open them in step 6" : "Simple accounting"}</p>
    <nav className="setup-wizard-steps" aria-label="Setup steps">
      {steps.map((item, index) => <button key={item.key} type="button" aria-current={index === current ? "step" : undefined}
        className={`setup-wizard-step${index === current ? " active" : ""}${done[item.key] ? " done" : ""}`} onClick={() => go(index)}>
        <span className="setup-wizard-number">{done[item.key] ? <Check size={14} aria-label="done" /> : index + 1}</span>
        {item.title}
      </button>)}
    </nav>
    {error ? <p className="ops-copy-note" role="alert">{error}</p> : null}
    <section className="company-setup-section setup-wizard-body" aria-live="polite">
      {step === "welcome" ? <Welcome books={books} onChange={load} /> : null}
      {step === "business" && company ? <BusinessStep company={company} onSaved={saved => { setCompany(saved); void load(); }} /> : null}
      {step === "shops" ? <ShopsStep stores={stores} books={books} onChange={load} /> : null}
      {step === "lists" ? <ListsStep books={books} lists={lists} onChange={load} /> : null}
      {step === "books" ? <BooksStep books={books} /> : null}
      {step === "banks" ? <BanksStep books={books} stores={stores} onChange={load} /> : null}
      {step === "money" && books ? <MoneyStep books={books} onChange={load} /> : null}
      {step === "check" && books ? <CheckStep books={books} /> : null}
      {step === "ready" ? <ReadyStep books={ledgers} /> : null}
    </section>
    <div className="setup-wizard-actions">
      <button className="btn light" type="button" disabled={current === 0} onClick={() => go(current - 1)}>← Back</button>
      <span>Step {current + 1} of {steps.length}</span>
      {current < steps.length - 1
        ? <button className="btn" type="button" onClick={() => go(current + 1)}>Next: {steps[current + 1].title} →</button>
        : finished
          ? <Link className="btn" to="/portal/company">Finish — first-day setup is complete</Link>
          : <span className="ops-copy-note">Steps without a ✓ still need doing before setup is complete.</span>}
    </div>
  </div>;
}


/** Step 1: what simple accounting and the full books are, and which one this business uses. */
function Welcome({ books, onChange }: { books: BooksStatus | null; onChange: () => Promise<void> }) {
  const { user } = useAuth();
  const manager = user?.role === "owner" || user?.role === "admin";
  const requests = useOpenRequests(manager && !!books && !books.books_on && books.platform_allowed === false);
  const [busy, setBusy] = useState(false);
  const [note, setNote] = useState("");
  const choose = async (mode: "simple" | "books") => {
    setBusy(true); setNote("");
    try { await api.chooseAccountingMode(mode); await onChange(); setNote(mode === "books"
      ? "Full books chosen. The steps now include opening the books (step 6). Press Next to continue."
      : "Simple accounting chosen. Press Next to continue."); }
    catch (failure) { setNote(errorText(failure, "Could not save your choice.")); }
    finally { setBusy(false); }
  };
  const ledgers = plansBooks(books);
  const allowed = !!books && books.available && books.platform_allowed !== false;
  return <>
    <h2>Simple accounting or full books</h2>
    <p>Tenali can keep your accounts in two ways. Both keep every bill, stock movement and rupee; the difference is how much
      accounting Tenali does for you.</p>
    <div className="setup-mode-cards">
      <article className={`setup-mode-card${!ledgers ? " chosen" : ""}`}>
        <h3>Simple accounting</h3>
        <p className="ops-copy-note"><strong>Best for:</strong> a shop that wants billing, stock, expenses and money tracking here,
          while its accountant keeps the final accounts elsewhere.</p>
        <BenefitList items={SIMPLE_ACCOUNTING_COVERS} />
      </article>
      <article className={`setup-mode-card${ledgers ? " chosen" : ""}`}>
        <h3>Full books (ledgers)</h3>
        <p className="ops-copy-note"><strong>Best for:</strong> a business that wants its complete accounts in Tenali. Everything in
          simple accounting, and every entry is also written into the ledgers by itself:</p>
        <BenefitList items={BOOKS_BENEFITS} />
      </article>
    </div>
    {books?.books_on ? <p className="ops-copy-note" role="status"><strong>✓ This business uses the full books</strong>
      {books.started_from ? `, started on ${books.started_from}` : ""}.</p>
      : !books ? <p className="ops-copy-note" role="status">Loading your accounting choice…</p>
      : !manager ? <p className="ops-copy-note">This business uses {ledgers ? "the full books" : "simple accounting"}. Only the owner or an
        administrator can change it.</p>
      : <div className="setup-mode-actions">
        <button type="button" className={ledgers ? "btn light" : "btn"} disabled={busy} onClick={() => void choose("simple")}>
          {books?.mode_choice === "simple" ? "✓ Keep simple accounting" : "Use simple accounting"}</button>
        {allowed ? <button type="button" className={ledgers ? "btn" : "btn light"} disabled={busy} onClick={() => void choose("books")}>
          {books?.mode_choice === "books" ? "✓ Full books chosen" : "Use full books"}</button>
          : <RequestButton kind="enable_books" open={requests.open} onSent={requests.reload} light />}
      </div>}
    {note ? <p className="ops-copy-note" role="status">{note}</p> : null}
    <p className="ops-copy-note">Not sure? Start with <strong>simple accounting</strong>. You can turn on the full books later: Tenali counts
      what you have that day and carries it in, without re-typing the past. Once the books are on, stopping them needs a request that two
      Tenali admins approve; your sales, purchases and payments are always kept.</p>
    <h3>Words you will see</h3>
    <dl className="setup-wizard-glossary">
      <dt>Money account</dt><dd>A place money sits: a shop's cash drawer, its UPI QR, its card machine, or a bank account.</dd>
      <dt>Opening balance</dt><dd>Money you already have on the day you start — for example ₹50,000 already in the bank.</dd>
      <dt>Owner's money (capital)</dt><dd>Money the owner puts into the business from outside. It is not income; it is what the
        business owes back to the owner.</dd>
      {ledgers ? <>
        <dt>Ledger</dt><dd>One page in the books for one thing — "Shop 1 cash drawer", "Sales", "Rent", "Loan from SBI". It shows every
          rupee that came in or went out of that thing.</dd>
        <dt>Linked</dt><dd>Each money account has its own ledger page. "Linked" means the two are joined, so when money moves in the
          account, the ledger page updates by itself. Tenali does the linking for you.</dd>
      </> : null}
    </dl>
  </>;
}

/** Step 4: the lists every dropdown picks from. Add them before the first bill so nothing has to be typed twice. */
function ListsStep({ books, lists, onChange }: { books: BooksStatus | null; lists: SetupLists | null; onChange: () => Promise<void> }) {
  const [contact, setContact] = useState({ name: "", type: "customer" as Party["party_type"], phone: "" });
  const [busy, setBusy] = useState(false);
  const [note, setNote] = useState("");
  const addContact = async (event: FormEvent) => {
    event.preventDefault(); setBusy(true); setNote("");
    try {
      await api.createParty({ party_type: contact.type, legal_name: contact.name.trim(), phone: contact.phone.trim() || undefined });
      setNote(`${contact.name.trim()} added to Contacts.`); setContact({ ...contact, name: "", phone: "" }); await onChange();
    } catch (failure) { setNote(errorText(failure, "Could not add the contact.")); }
    finally { setBusy(false); }
  };
  const money = books?.money_accounts ?? [];
  const tick = (ok: boolean) => ok ? "✓ " : "";
  return <>
    <h2>Products, contacts &amp; accounts</h2>
    <p className="ops-copy-note">Sales, purchases, expenses and loans pick from these lists. Add them first, so the dropdowns
      already have what you need. You can always add more later from the same screens.</p>
    <div className="setup-lists">
      <article>
        <h3>{tick(!!lists?.products)}Products</h3>
        <p className="ops-copy-note">{lists?.products ? "Your product list has products." : "No products yet."} Each product has its
          price, GST rate and HSN code. Stock is added by purchases (or in the next step if you already have it).</p>
        <p><Link className="btn light" to="/portal/inventory">Add products</Link>{" "}
          <Link className="ops-action-link" to="/portal/bulk-upload">Many products? Upload a spreadsheet</Link></p>
      </article>
      <article>
        <h3>{tick(!!lists?.contacts)}Customers, suppliers &amp; lenders</h3>
        <p className="ops-copy-note">Anyone you sell to on credit, buy from, borrow from or lend to. Walk-in customers need no entry.</p>
        <p><Link className="btn light" to="/portal/parties">Open Contacts</Link></p>
      </article>
      <article>
        <h3>{tick(money.some(account => account.kind === "bank"))}Money accounts</h3>
        <p className="ops-copy-note">{money.length ? `${money.length} so far: ${money.slice(0, 6).map(account => account.name).join(", ")}${money.length > 6 ? "…" : ""}.`
          : "None yet."} Each shop gets its cash drawer, UPI and card machine; add your bank accounts in the next step.</p>
        <p><Link className="btn light" to="/portal/accounts">Open Cash &amp; Bank</Link></p>
      </article>
    </div>
    <form className="ops-form" onSubmit={addContact}>
      <h3>Quick add a contact</h3>
      <div className="company-fields">
        <label>Name<input required maxLength={200} value={contact.name} onChange={event => setContact({ ...contact, name: event.target.value })} /></label>
        <label>Who is this<select value={contact.type} onChange={event => setContact({ ...contact, type: event.target.value as Party["party_type"] })}>
          <option value="customer">Customer</option><option value="vendor">Supplier</option>
          <option value="customer_vendor">Both customer and supplier</option><option value="other">Bank or lender / borrower</option>
          <option value="friend">Friend or relative</option></select></label>
        <label>Phone (optional)<input type="tel" maxLength={60} value={contact.phone} onChange={event => setContact({ ...contact, phone: event.target.value })} /></label>
      </div>
      {note ? <p className="ops-copy-note" role="status">{note}</p> : null}
      <button className="btn" disabled={busy}>{busy ? "Adding…" : "Add contact"}</button>
    </form>
  </>;
}

function BusinessStep({ company, onSaved }: { company: CompanySetup; onSaved: (company: CompanySetup) => void }) {
  const [form, setForm] = useState(company);
  const [busy, setBusy] = useState(false);
  const [note, setNote] = useState("");
  const set = (patch: Partial<CompanySetup>) => { setForm(previous => ({ ...previous, ...patch })); setNote(""); };
  const save = async (event: FormEvent) => {
    event.preventDefault(); setBusy(true); setNote("");
    try {
      const saved = await api.updateCompany(companyPayload(form));
      onSaved(saved); setForm(saved); setNote("Saved. Press Next to continue.");
      window.dispatchEvent(new Event("company-updated"));
    } catch (failure) { setNote(errorText(failure, "Could not save.")); }
    finally { setBusy(false); }
  };
  return <form className="ops-form" onSubmit={save}>
    <h2>Your business</h2>
    <p className="ops-copy-note">These details are printed on every bill. The GST number decides whether bills charge GST.
      If you are not GST registered, untick the box — your bills will then be "Bills of Supply" without GST.
      Only a GST-registered business can claim back the GST it pays on purchases, so keep the box ticked if you have a GSTIN.</p>
    <div className="company-fields">
      <label>Business name<input required maxLength={200} value={form.company_name} onChange={event => set({ company_name: event.target.value })} /></label>
      <label>Phone<input type="tel" maxLength={60} value={form.phone || ""} onChange={event => set({ phone: event.target.value })} /></label>
      <label>Email<input type="email" maxLength={254} value={form.email || ""} onChange={event => set({ email: event.target.value })} /></label>
      <label>WhatsApp number<input placeholder="+919876543210" value={form.whatsapp_number || ""} onChange={event => set({ whatsapp_number: event.target.value })} /></label>
      <label className="company-field-wide">Registered address<textarea required rows={3} maxLength={2000} value={form.address || ""} onChange={event => set({ address: event.target.value })} /></label>
      <label className="ops-toggle"><input type="checkbox" checked={form.gst_registered !== false} onChange={event => set({ gst_registered: event.target.checked })} />We are GST registered</label>
      <label>GST number (GSTIN)<input pattern="[0-9]{2}[A-Z0-9]{13}" maxLength={15} required={form.gst_registered !== false}
        disabled={form.gst_registered === false} value={form.gst_number || ""} onChange={event => set({ gst_number: event.target.value.toUpperCase() })} />
        <small>15 characters, starts with your state code (33 for Tamil Nadu).</small></label>
    </div>
    {note ? <p className="ops-copy-note" role="status">{note}</p> : null}
    <button className="btn" disabled={busy}>{busy ? "Saving…" : "Save business details"}</button>
  </form>;
}

function ShopsStep({ stores, books, onChange }: { stores: Store[]; books: BooksStatus | null; onChange: () => Promise<void> }) {
  const [form, setForm] = useState({ code: "", name: "", kind: "offline" as "offline" | "warehouse", address: "", state_code: "" });
  const [busy, setBusy] = useState(false);
  const [note, setNote] = useState("");
  const save = async (event: FormEvent) => {
    event.preventDefault(); setBusy(true); setNote("");
    try {
      await api.saveStore({
        code: form.code.trim().toUpperCase(), name: form.name.trim(), kind: form.kind, fulfilment_store_id: null,
        allows_pickup: false, address: form.address.trim() || null, state_code: form.state_code.trim() || null, pincode: null,
        latitude: null, longitude: null, gst_number: null, whatsapp_number: null, settlement_account_id: null, is_active: true,
      });
      setNote(form.kind === "offline" ? `${form.name} added with its cash drawer, UPI and card machine accounts.` : `${form.name} added.`);
      setForm({ code: "", name: "", kind: "offline", address: "", state_code: "" });
      await onChange();
    } catch (failure) { setNote(errorText(failure, "Could not add the shop.")); }
    finally { setBusy(false); }
  };
  const active = stores.filter(store => store.is_active && store.kind !== "online");
  return <>
    <h2>Shops &amp; cash counters</h2>
    <p className="ops-copy-note">Add every place you sell from (a <strong>shop</strong>) or keep stock in (a <strong>warehouse</strong>).
      Each shop automatically gets three money accounts{books?.books_on ? ", each with its own ledger page" : ""}:</p>
    <ul>
      <li><strong>Cash drawer</strong> — notes and coins taken at the counter.</li>
      <li><strong>UPI</strong> — money customers pay by scanning the shop's QR; it lands in the bank straight away.</li>
      <li><strong>Card machine</strong> — card payments. The bank pays these out a day or two later, so until then the money is shown
        as "to be received". The accounts team records the payout when it reaches the bank.</li>
    </ul>
    <p className="ops-copy-note">Your main office is treated like a shop too — it gets its own cash drawer, UPI and card machine, so money
      handled at the office is also counted.</p>
    <table className="ops-table"><thead><tr><th>Code</th><th>Name</th><th>Kind</th><th>Money accounts</th></tr></thead>
      <tbody>{active.length ? active.map(store => {
        const accounts = books?.money_accounts.filter(account => account.store_name === store.name) ?? [];
        return <tr key={store.id}><td>{store.code}{store.is_default ? " (main)" : ""}</td><td>{store.name}</td>
          <td>{store.kind === "offline" ? "Shop" : "Warehouse"}</td>
          <td>{accounts.length ? accounts.map(account => account.name).join(", ") : store.kind === "offline" ? "None yet — add them in Cash & Bank" : "None needed"}</td></tr>;
      }) : <tr><td colSpan={4}>No shops yet.</td></tr>}</tbody></table>
    <form className="ops-form" onSubmit={save}>
      <h3>Add a shop or warehouse</h3>
      <div className="company-fields">
        <label>Short code<input required maxLength={8} pattern="[A-Za-z0-9]{2,8}" value={form.code} onChange={event => setForm({ ...form, code: event.target.value.toUpperCase() })} />
          <small>2–8 letters or digits, e.g. SHOP2. Used in bill numbers.</small></label>
        <label>Name<input required maxLength={120} value={form.name} onChange={event => setForm({ ...form, name: event.target.value })} /></label>
        <label>Kind<select value={form.kind} onChange={event => setForm({ ...form, kind: event.target.value as "offline" | "warehouse" })}>
          <option value="offline">Shop (sells to customers)</option><option value="warehouse">Warehouse (stock only)</option></select></label>
        <label>GST state code<input maxLength={2} pattern="[0-9]{2}" placeholder="33" value={form.state_code} onChange={event => setForm({ ...form, state_code: event.target.value })} />
          <small>Decides CGST+SGST or IGST on this shop's bills.</small></label>
        <label className="company-field-wide">Address (printed on bills)<textarea rows={2} maxLength={1000} value={form.address} onChange={event => setForm({ ...form, address: event.target.value })} /></label>
      </div>
      {note ? <p className="ops-copy-note" role="status">{note}</p> : null}
      <button className="btn" disabled={busy}>{busy ? "Adding…" : "Add"}</button>
      <p className="ops-copy-note">Online store, pickup and other details: <Link to="/portal/stores">Stores &amp; Warehouses</Link>.</p>
    </form>
  </>;
}

function BooksStep({ books }: { books: BooksStatus | null }) {
  return <>
    <p className="ops-copy-note"><strong>Why now?</strong> Open the books <em>after</em> entering what the business already has
      (step 5) and <em>before</em> the first sale or purchase, so every rupee from day one is written in the right place. If you have
      already started selling, Tenali offers to start the books from today instead.</p>
    {books?.next_step === "start_from_today" ? <p className="ops-copy-note">You entered what the business already has, so Tenali
      offers <strong> Start the books from today</strong>: press the button, check the figures it shows, then confirm.</p> : null}
    <CompanyBooksSetup />
  </>;
}

function BanksStep({ books, stores, onChange }: { books: BooksStatus | null; stores: Store[]; onChange: () => Promise<void> }) {
  if (!books) return null;
  if (books.books_on) return <>
    <h2>What you already have</h2>
    <p className="ops-copy-note" role="status"><strong>✓ The books are open.</strong> What the business had on the start day is in the
      books. A bank account opened later can still be added here with yesterday's closing balance; everything else is recorded in the
      normal screens.</p>
    <CompanyBankAccounts embedded />
  </>;
  return <OpeningHoldings books={books} stores={stores} onChange={onChange} />;
}

function MoneyStep({ books, onChange }: { books: BooksStatus; onChange: () => Promise<void> }) {
  const [parties, setParties] = useState<Party[]>([]);
  const [loans, setLoans] = useState<LoanTerm[]>([]);
  const [capital, setCapital] = useState({ account: "", amount: "" });
  const [loan, setLoan] = useState({ name: "", direction: "borrow" as "borrow" | "lend", amount: "", account: "", date: today() });
  const [busy, setBusy] = useState(false);
  const [note, setNote] = useState("");
  const loadLoans = () => api.loanTerms().then(result => setLoans(result.items)).catch(() => {});
  useEffect(() => { api.parties({ active_only: true }).then(result => setParties(result.items)).catch(() => {}); void loadLoans(); }, []);
  const capitalLedger = books.standard_ledgers.find(ledger => ledger.code === "CAPITAL")?.id;
  const money = books.money_accounts;
  const run = async (action: () => Promise<unknown>, done: string) => {
    setBusy(true); setNote("");
    try { await action(); setNote(done); await onChange(); await loadLoans(); }
    catch (failure) { setNote(errorText(failure, "Could not save.")); }
    finally { setBusy(false); }
  };
  const addCapital = (event: FormEvent) => {
    event.preventDefault();
    void run(() => api.createAccountTransaction({
      to_account_id: capital.account, amount: Number(capital.amount), category: "capital",
      description: "Owner's money put into the business", transaction_date: today(),
      counterpart_ledger_account_id: capitalLedger ?? undefined,
    }), `${rupees(capital.amount)} recorded as owner's money.`).then(() => setCapital({ account: "", amount: "" }));
  };
  const addLoan = (event: FormEvent) => {
    event.preventDefault();
    void run(async () => {
      const name = loan.name.trim();
      const party = parties.find(item => item.legal_name.toLowerCase() === name.toLowerCase())
        ?? await api.createParty({ party_type: "other", legal_name: name });
      await api.createBorrowing({
        party_id: party.id, direction: loan.direction, amount: Number(loan.amount), transaction_date: loan.date,
        account_id: loan.account || undefined, create_account_transaction: !!loan.account,
        notes: "Recorded in the setup wizard",
      });
    }, `Loan ${loan.direction === "borrow" ? "from" : "to"} ${loan.name} recorded. Set its interest rate in Borrowing & Lending.`)
      .then(() => setLoan({ name: "", direction: "borrow", amount: "", account: "", date: today() }));
  };
  const ledgers = books.books_on;
  const ledgerFor = (loan: LoanTerm) => books.loan_accounts.find(item => item.party_id === loan.party_id
    && item.side === (loan.side === "borrow" ? "liability" : "asset"))?.ledger_name;
  return <>
    <h2>Owner's money &amp; loans</h2>
    {note ? <p className="ops-copy-note" role="status">{note}</p> : null}
    <form className="ops-form" onSubmit={addCapital}>
      <h3>1. Money the owner puts in</h3>
      <p className="ops-copy-note">Only <em>new</em> money the owner puts in from today; what the business already had was entered in the
        previous step. If the owner adds their own money — for example ₹2,00,000 put into the bank, or ₹5,000 change in a shop's cash
        drawer — record it here. It is recorded as <strong>Owner's money (capital)</strong>{ledgers ? " in the books" : ""}: the business
        has the money, and owes it back to the owner. It is <em>not</em> counted as sales or profit.</p>
      <div className="company-fields">
        <label>Put into<select required value={capital.account} onChange={event => setCapital({ ...capital, account: event.target.value })}>
          <option value="">Choose the account</option>
          {money.map(account => <option key={account.id} value={account.id}>{account.name}{account.store_name ? ` (${account.store_name})` : ""}</option>)}</select></label>
        <label>Amount (₹)<input required type="number" min="0.01" step="0.01" value={capital.amount} onChange={event => setCapital({ ...capital, amount: event.target.value })} /></label>
      </div>
      <button className="btn" disabled={busy || (ledgers && !capitalLedger)}>Record owner's money</button>
    </form>
    <form className="ops-form" onSubmit={addLoan}>
      <h3>2. New loans from today</h3>
      <p className="ops-copy-note"><strong>We borrowed</strong>: a bank or person lent the business money — the business owes it back
        (a <em>liability</em>). <strong>We lent</strong>: the business gave money to someone who must return it (an <em>asset</em>).
        {ledgers ? " Each lender or borrower gets its own ledger page automatically." : ""} Choose the account the money came into or went
        out of. Loans the business already had before today belong in the previous step ("What you already have").</p>
      <div className="company-fields">
        <label>Bank or person<SearchSelect required value={loan.name} placeholder="Type the bank's or person's name" newHint="added to Contacts"
          options={parties.map(party => ({ value: party.id, label: party.legal_name, hint: party.phone || undefined }))}
          onChange={text => setLoan({ ...loan, name: text })} /></label>
        <label>Which way<select value={loan.direction} onChange={event => setLoan({ ...loan, direction: event.target.value as "borrow" | "lend" })}>
          <option value="borrow">We borrowed (we owe them)</option><option value="lend">We lent (they owe us)</option></select></label>
        <label>Amount still owed (₹)<input required type="number" min="0.01" step="0.01" value={loan.amount} onChange={event => setLoan({ ...loan, amount: event.target.value })} /></label>
        <label>Money {loan.direction === "borrow" ? "came into" : "went out of"}<select value={loan.account} onChange={event => setLoan({ ...loan, account: event.target.value })}>
          <option value="">No account</option>
          {money.map(account => <option key={account.id} value={account.id}>{account.name}</option>)}</select></label>
        <label>Date<input type="date" value={loan.date} onChange={event => setLoan({ ...loan, date: event.target.value })} /></label>
      </div>
      <button className="btn" disabled={busy}>Record loan</button>
    </form>
    <h3>Your loans</h3>
    {loans.length ? <table className="ops-table"><thead><tr><th>Who</th><th>Which way</th><th>Still to be repaid</th><th>Interest</th>
      {ledgers ? <th>Ledger page</th> : null}</tr></thead>
      <tbody>{loans.map(item => <tr key={`${item.party_id}-${item.side}`}><td>{item.party_name}</td>
        <td>{item.side === "borrow" ? "We borrowed (we owe them)" : "We lent (they owe us)"}</td><td>{rupees(item.outstanding)}</td>
        <td>{Number(item.annual_rate) ? `${Number(item.annual_rate)}% a year` : "not set yet"}</td>
        {ledgers ? <td>{ledgerFor(item) ?? "—"}</td> : null}</tr>)}</tbody></table>
      : <p className="ops-copy-note">No loans. Skip this if the business has none.</p>}
    <p className="ops-copy-note">Interest rate and monthly instalment (EMI): <Link to="/portal/settlements">Borrowing &amp; Lending</Link>. When you
      pay an EMI, Tenali splits it into interest and the part that reduces the loan. On money you lent, it does the same for what you receive.</p>
  </>;
}

function CheckStep({ books }: { books: BooksStatus }) {
  const missing = books.money_accounts.filter(account => !account.linked);
  return <>
    <h2>Check the links</h2>
    <p className="ops-copy-note">Every money account below should show <strong>✓ linked</strong> and a ledger page name. The balance
      here and the balance on the ledger page are always the same number, because they are the same record seen two ways.</p>
    {!books.books_on ? <p className="ops-copy-note" role="alert">The books are not open yet — go back to step 6 (Open the books).</p> : null}
    {missing.length ? <p className="ops-copy-note" role="alert">{missing.length} account(s) are not linked:{" "}
      {missing.map(account => account.name).join(", ")}. This happens when an account was created with a balance before the books
      were opened. Open <Link to="/portal/general-ledger">Accounting → Setup &amp; checks</Link> to link it, or ask your accountant.</p>
      : books.books_on ? <p className="ops-copy-note" role="status"><strong>✓ All {books.money_accounts.length} money accounts are linked.</strong></p> : null}
    <table className="ops-table"><thead><tr><th>Money account</th><th>Where</th><th>Ledger page</th><th>Balance</th><th>Linked</th></tr></thead>
      <tbody>{books.money_accounts.map(account => <tr key={account.id}><td>{account.name}{account.is_main_bank ? " (main bank)" : ""}</td>
        <td>{account.store_name ?? "Company"}</td><td>{account.ledger_name ?? "—"}</td><td>{rupees(account.balance)}</td>
        <td>{account.linked ? "✓ linked" : "not yet"}</td></tr>)}</tbody></table>
    <p className="ops-copy-note">To see a ledger page, open <Link to="/portal/accounting/ledgers">Accounting → Ledgers</Link>. To see what the
      business owns and owes, open <Link to="/portal/accounting/statements">Accounting → Balance Sheet &amp; Profit</Link>.</p>
  </>;
}

function ReadyStep({ books }: { books: boolean }) {
  return <>
    <h2>You are ready. Here is the routine.</h2>
    <h3>Every day</h3>
    <ol>
      <li><strong>Sell</strong> in <Link to="/portal/billing">Sales &amp; Quotations</Link>. Pick the shop first; the shop's cash drawer, UPI and card
        machine are then offered for payment. Cash and UPI count as received at once; card is "to be received".</li>
      <li><strong>Buy</strong> in <Link to="/portal/purchases">Purchases</Link> (company level), or raise a{" "}
        <Link to="/portal/purchase-requests">Store Purchase Request</Link> for a shop.</li>
      <li><strong>Small spending</strong> (tea, courier, repairs) in <Link to="/portal/business-payments">Expenses</Link> — choose the shop or
        "company", and the kind of expense.</li>
      {books ? <li><strong>Close the day</strong> for each shop in <Link to="/portal/accounting/store-close">Store Daily Close</Link>: count the cash, and the
        day's sales are posted to the books in one summary.</li>
        : <li><strong>Count the cash</strong> at closing and compare it with the drawer's balance in{" "}
          <Link to="/portal/accounts">Cash &amp; Bank</Link>. Moving cash to the bank is a transfer there.</li>}
      <li><strong>Card payouts</strong>: when the bank pays the card money, the accounts team records it in{" "}
        <Link to="/portal/accounting/card-settlements">Card &amp; Online Payment Settlements</Link> (with the bank's fee).</li>
    </ol>
    <h3>Every month</h3>
    <ol>
      <li>Pay rent, salaries, electricity, internet in <Link to="/portal/business-payments">Expenses</Link>.</li>
      <li>Pay loan EMIs in <Link to="/portal/settlements">Borrowing &amp; Lending</Link> → Record instalment (interest is split out for you).</li>
      <li>Check GST: <Link to="/portal/reports">Reports</Link> → GST registers. GST you collected minus GST you paid suppliers is what you pay the government.</li>
      {books ? <li>Look at <Link to="/portal/accounting/statements">Profit &amp; Loss</Link>, then lock the month in{" "}
        <Link to="/portal/accounts#period-locks">Cash &amp; Bank Accounts → Lock a finished period</Link>.</li>
        : <li>Send the month's sales, purchases, expenses and GST registers from <Link to="/portal/reports">Reports &amp; Exports</Link> to
          your accountant, then lock the month in <Link to="/portal/accounts#period-locks">Cash &amp; Bank → Lock a finished period</Link>.</li>}
    </ol>
    <h3>Every year (April–March)</h3>
    <ol>
      <li>Pay yearly costs (insurance, licences, audit fees) in Expenses.</li>
      <li>Count the stock and fix differences in <Link to="/portal/inventory?view=check">Product Inventory → Stock check</Link>.</li>
      <li>{books ? "Give the balance sheet and profit & loss to your accountant, then lock the year."
        : "Give the year's reports and the stock count to your accountant, who prepares the final accounts; then lock the year."}</li>
    </ol>
    <p className="ops-copy-note">Stuck? The <Link to="/portal/accounting/guide">Accounting guide</Link> explains every accounting screen, and{" "}
      <Link to="/portal/ai">Tenali AI</Link> can answer questions.</p>
  </>;
}
