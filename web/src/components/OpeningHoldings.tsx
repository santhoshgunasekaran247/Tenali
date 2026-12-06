import { FormEvent, useEffect, useState } from "react";
import { Link } from "react-router-dom";
import { api } from "../api";
import { CompanyBankAccounts } from "./CompanyBankAccounts";
import { SearchSelect, type SearchOption } from "./SearchSelect";
import { yesterdayLabel } from "../features/setupProgress";
import type { BooksStartPreview, BooksStatus, InventoryProduct, Party, Store } from "../types";

const rupees = (value: number | string | null | undefined) =>
  `₹${Number(value || 0).toLocaleString("en-IN", { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;
const yesterday = () => { const day = new Date(); day.setDate(day.getDate() - 1); return day.toLocaleDateString("en-CA"); };
const key = (prefix: string) => `${prefix}-${Date.now()}-${Math.random().toString(36).slice(2, 10)}`;
const errorText = (failure: unknown) => failure instanceof Error ? failure.message : "Could not save.";

const PARTY_KIND: Record<string, string> = { customer: "Customer", vendor: "Supplier", customer_vendor: "Customer & supplier",
  friend: "Friend", employee: "Employee", other: "Other contact" };

/** What the business already owns and owes on its first day. With simple accounting these are the starting balances of
 * each screen; when the full books are opened later, they are carried into the books on the start day. */
export function OpeningHoldings({ books, stores, onChange }: { books: BooksStatus; stores: Store[]; onChange: () => Promise<void> }) {
  const planBooks = books.mode_choice === "books";
  const [products, setProducts] = useState<InventoryProduct[]>([]);
  const [parties, setParties] = useState<Party[]>([]);
  const [preview, setPreview] = useState<BooksStartPreview | null>(null);
  const [cash, setCash] = useState<Record<string, string>>({});
  const [stock, setStock] = useState({ item: "", store: "", quantity: "", cost: "" });
  const [customer, setCustomer] = useState({ name: "", amount: "", reference: "" });
  const [supplier, setSupplier] = useState({ name: "", amount: "", bill: "", date: yesterday() });
  const [loan, setLoan] = useState({ name: "", direction: "borrow" as "borrow" | "lend", amount: "" });
  const [stockName, setStockName] = useState("");
  const [busy, setBusy] = useState("");
  const [note, setNote] = useState<{ section: string; text: string } | null>(null);

  const refresh = async () => {
    const [previewResult, partyResult] = await Promise.allSettled([api.booksStartPreview(), api.parties({ active_only: true })]);
    if (previewResult.status === "fulfilled") setPreview(previewResult.value);
    if (partyResult.status === "fulfilled") setParties(partyResult.value.items);
  };
  useEffect(() => {
    api.inventoryProducts().then(result => setProducts(result.items)).catch(() => {});
    void (async () => {
      if (books.can_manage && !books.money_accounts.some(account => account.store_name === books.main_store?.name)) {
        try { await api.prepareBooks(); await onChange(); } catch { /* the main office may be a warehouse */ }
      }
      await refresh();
    })();
  }, []);

  const run = async (section: string, action: () => Promise<unknown>, done: string, reset: () => void) => {
    setBusy(section); setNote(null);
    try { await action(); reset(); setNote({ section, text: done }); await onChange(); await refresh(); }
    catch (failure) { setNote({ section, text: errorText(failure) }); }
    finally { setBusy(""); }
  };
  const party = async (name: string, type: "customer" | "vendor" | "other") => {
    const trimmed = name.trim();
    return parties.find(item => item.legal_name.toLowerCase() === trimmed.toLowerCase())
      ?? await api.createParty({ party_type: type, legal_name: trimmed });
  };
  const message = (section: string) => note?.section === section ? <p className="ops-copy-note" role="status">{note.text}</p> : null;

  const drawers = books.money_accounts.filter(account => account.kind === "cash");
  const items: SearchOption[] = products.flatMap(product => product.variants?.length
    ? product.variants.map(variant => ({ value: `${product.id}|${variant.id}`, label: `${product.name} — ${variant.variant_name}` }))
    : [{ value: `${product.id}|`, label: product.name }]);
  const partyOptions = (types: string[]): SearchOption[] => parties
    .filter(item => !types.length || types.includes(item.party_type))
    .map(item => ({ value: item.id, label: item.legal_name, hint: [PARTY_KIND[item.party_type], item.phone].filter(Boolean).join(" · ") }));
  const stockStores = stores.filter(store => store.is_active && store.kind !== "online");

  const saveCash = (event: FormEvent, accountId: string, name: string) => {
    event.preventDefault();
    void run("cash", () => api.updateAccount(accountId, { opening_balance: Number(cash[accountId] || 0) }),
      `${name}: ${rupees(cash[accountId])} saved.`, () => setCash(previous => ({ ...previous, [accountId]: "" })));
  };
  const saveStock = (event: FormEvent) => {
    event.preventDefault();
    if (!stock.item) { setNote({ section: "stock", text: "Choose a product from the list. New products are added in Product Inventory." }); return; }
    const [product, variant] = stock.item.split("|");
    void run("stock", () => api.inventoryAdjustStock(product, {
      store_id: stock.store || null, variant_id: variant || null, direction: "IN", quantity: Number(stock.quantity),
      unit_cost: Number(stock.cost), notes: "Stock on the shelf on the first day", idempotency_key: key("opening-stock"),
    }), "Stock saved at its cost.", () => { setStock({ ...stock, item: "", quantity: "", cost: "" }); setStockName(""); });
  };
  const saveCustomer = (event: FormEvent) => {
    event.preventDefault();
    void run("customer", async () => {
      const found = await party(customer.name, "customer");
      await api.createReceivable({ party_id: found.id, amount_due: Number(customer.amount),
        reference: customer.reference.trim() || undefined, notes: "Owed to us before we started with Tenali" });
    }, `${customer.name.trim()} owes ${rupees(customer.amount)} — saved.`, () => setCustomer({ name: "", amount: "", reference: "" }));
  };
  const saveSupplier = (event: FormEvent) => {
    event.preventDefault();
    void run("supplier", async () => {
      const found = await party(supplier.name, "vendor");
      const amount = Number(supplier.amount);
      await api.createPurchase({ idempotency_key: key("opening-due"), vendor_party_id: found.id, bill_number: supplier.bill.trim(),
        purchase_date: supplier.date || undefined, subtotal: amount, gst_total: 0, total: amount, amount_paid: 0,
        receipt_type: "SERVICE", lines: [], notes: "Owed to the supplier before we started with Tenali" });
    }, `We owe ${supplier.name.trim()} ${rupees(supplier.amount)} — saved. Pay it later from Purchases.`,
      () => setSupplier({ name: "", amount: "", bill: "", date: yesterday() }));
  };
  const saveLoan = (event: FormEvent) => {
    event.preventDefault();
    void run("loan", async () => {
      const found = await party(loan.name, "other");
      await api.createBorrowing({ party_id: found.id, direction: loan.direction, amount: Number(loan.amount),
        transaction_date: yesterday(), notes: "Loan balance before we started with Tenali" });
    }, `Loan ${loan.direction === "borrow" ? "from" : "to"} ${loan.name.trim()} saved.`, () => setLoan({ name: "", direction: "borrow", amount: "" }));
  };

  return <div className="opening-holdings">
    <h2>What you already have</h2>
    <p className="ops-copy-note">If the business was running before Tenali, tell Tenali what it <strong>owns</strong> and
      <strong> owes</strong> at the end of yesterday ({yesterdayLabel()}). {planBooks
        ? "When you open the books in the next step, all of it is carried in as the starting point."
        : "These become the starting balances in Cash & Bank, Product Inventory, Customer collections, Purchases and Borrowing & Lending."}{" "}
      A brand-new business with nothing yet can skip to the next step.</p>

    <section className="opening-holdings-section">
      <h3>1. Cash in each drawer</h3>
      <p className="ops-copy-note">Count the notes and coins in each shop's drawer at closing time yesterday.</p>
      {drawers.length ? drawers.map(account => <form key={account.id} className="ops-form opening-holdings-row" onSubmit={event => saveCash(event, account.id, account.name)}>
        <label>{account.name} <small>now {rupees(account.balance)}</small>
          <input type="number" min="0" step="0.01" required value={cash[account.id] ?? ""} placeholder="0"
            onChange={event => setCash(previous => ({ ...previous, [account.id]: event.target.value }))} /></label>
        <button className="btn light" disabled={busy === "cash"}>Save</button>
      </form>) : <p className="ops-copy-note">No cash drawers yet — add a shop in the previous step.</p>}
      {message("cash")}
    </section>

    <section className="opening-holdings-section">
      <h3>2. Money in the bank</h3>
      <CompanyBankAccounts embedded />
    </section>

    <section className="opening-holdings-section">
      <h3>3. Stock on your shelves</h3>
      <p className="ops-copy-note">For each product, type how many you have and what <strong>one</strong> cost you to buy (not the
        selling price). Products must exist first — add them in <Link to="/portal/inventory">Product Inventory</Link>.</p>
      <form className="ops-form company-fields" onSubmit={saveStock}>
        <label>Product<SearchSelect required value={stockName} options={items} placeholder="Type the product name"
          emptyText="No products yet. Add them in Product Inventory first."
          onChange={(text, option) => { setStockName(text); setStock({ ...stock, item: option?.value ?? "" }); }} /></label>
        <label>Where<select value={stock.store} onChange={event => setStock({ ...stock, store: event.target.value })}>
          <option value="">Main shop</option>{stockStores.map(store => <option key={store.id} value={store.id}>{store.name}</option>)}</select></label>
        <label>How many<input required type="number" min="0.001" step="any" value={stock.quantity} onChange={event => setStock({ ...stock, quantity: event.target.value })} /></label>
        <label>Cost of one (₹)<input required type="number" min="0.01" step="0.01" value={stock.cost} onChange={event => setStock({ ...stock, cost: event.target.value })} /></label>
        <button className="btn" disabled={busy === "stock"}>Add stock</button>
      </form>
      {message("stock")}
    </section>

    <section className="opening-holdings-section">
      <h3>4. Customers who owe you</h3>
      <p className="ops-copy-note">Unpaid bills from before. Collect them later in Accounting → Customer collections.</p>
      <form className="ops-form company-fields" onSubmit={saveCustomer}>
        <label>Customer<SearchSelect required value={customer.name} options={partyOptions(["customer", "customer_vendor"])}
          placeholder="Type the customer's name" newHint="added to Contacts as a new customer"
          onChange={text => setCustomer({ ...customer, name: text })} /></label>
        <label>Amount they owe (₹)<input required type="number" min="0.01" step="0.01" value={customer.amount} onChange={event => setCustomer({ ...customer, amount: event.target.value })} /></label>
        <label>Old bill number (optional)<input maxLength={100} value={customer.reference} onChange={event => setCustomer({ ...customer, reference: event.target.value })} /></label>
        <button className="btn" disabled={busy === "customer"}>Add</button>
      </form>
      {message("customer")}
    </section>

    <section className="opening-holdings-section">
      <h3>5. Suppliers you owe</h3>
      <p className="ops-copy-note">Supplier bills not yet paid. The goods are already in your stock above, so only the money owed is
        entered here. Pay them later with the Pay button in Purchases.</p>
      <form className="ops-form company-fields" onSubmit={saveSupplier}>
        <label>Supplier<SearchSelect required value={supplier.name} options={partyOptions(["vendor", "customer_vendor"])}
          placeholder="Type the supplier's name" newHint="added to Contacts as a new supplier"
          onChange={text => setSupplier({ ...supplier, name: text })} /></label>
        <label>Amount we owe (₹)<input required type="number" min="0.01" step="0.01" value={supplier.amount} onChange={event => setSupplier({ ...supplier, amount: event.target.value })} /></label>
        <label>Their bill number<input required maxLength={100} value={supplier.bill} onChange={event => setSupplier({ ...supplier, bill: event.target.value })} /></label>
        <label>Bill date<input type="date" max={yesterday()} value={supplier.date} onChange={event => setSupplier({ ...supplier, date: event.target.value })} /></label>
        <button className="btn" disabled={busy === "supplier"}>Add</button>
      </form>
      {message("supplier")}
    </section>

    <section className="opening-holdings-section">
      <h3>6. Loans</h3>
      <p className="ops-copy-note">Only the amount <strong>still to be repaid</strong>. The loan money itself is already inside your
        bank or cash balance above, so it is not added again. Interest rate and EMI are set in the next step or in Borrowing &amp; Lending.</p>
      <form className="ops-form company-fields" onSubmit={saveLoan}>
        <label>Bank or person<SearchSelect required value={loan.name} options={partyOptions([])}
          placeholder="Type the bank's or person's name" newHint="added to Contacts"
          onChange={text => setLoan({ ...loan, name: text })} /></label>
        <label>Which way<select value={loan.direction} onChange={event => setLoan({ ...loan, direction: event.target.value as "borrow" | "lend" })}>
          <option value="borrow">We borrowed (we owe them)</option><option value="lend">We lent (they owe us)</option></select></label>
        <label>Still to be repaid (₹)<input required type="number" min="0.01" step="0.01" value={loan.amount} onChange={event => setLoan({ ...loan, amount: event.target.value })} /></label>
        <button className="btn" disabled={busy === "loan"}>Add loan</button>
      </form>
      {message("loan")}
    </section>

    {preview ? <section className="opening-holdings-section opening-holdings-summary">
      <h3>{planBooks ? "What will be carried into the books" : "Your starting position"}</h3>
      <table className="ops-table"><tbody>
        <tr><td>Cash and bank</td><td>{rupees(preview.money_accounts.reduce((sum, item) => sum + Number(item.balance), 0))}</td></tr>
        <tr><td>Stock (at cost)</td><td>{rupees(preview.stock.reduce((sum, item) => sum + Number(item.value), 0))}</td></tr>
        <tr><td>Customers owe us</td><td>{rupees(preview.customer_dues)}</td></tr>
        <tr><td>Loans we gave</td><td>{rupees(preview.loans.filter(item => item.side === "lend").reduce((sum, item) => sum + Number(item.outstanding), 0))}</td></tr>
        <tr><th>What we own</th><th>{rupees(preview.what_we_own)}</th></tr>
        <tr><td>We owe suppliers</td><td>{rupees(preview.supplier_dues)}</td></tr>
        <tr><td>Loans we took</td><td>{rupees(preview.loans.filter(item => item.side === "borrow").reduce((sum, item) => sum + Number(item.outstanding), 0))}</td></tr>
        <tr><th>What we owe</th><th>{rupees(preview.what_we_owe)}</th></tr>
        <tr><th>Owner's share (own − owe)</th><th>{rupees(preview.owners_share)}</th></tr>
      </tbody></table>
      <p className="ops-copy-note">{planBooks ? "The owner's share becomes \"Opening balances\" in the books, so the balance sheet balances from day one."
        : "If you turn on the full books later, these figures (as they stand on that day) are carried into the books."}</p>
      {preview.problems.length ? <ul className="ops-error" role="alert">{preview.problems.map(problem => <li key={problem}>{problem}</li>)}</ul> : null}
    </section> : null}
  </div>;
}
