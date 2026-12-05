import { FormEvent, useEffect, useRef, useState } from "react";
import { useAuth } from "../features/auth";
import { ledgerRequest } from "../features/generalLedger";
import { postingKey } from "../features/postingKey";
import { isUuid } from "../features/testInventoryReceipts";
import { parseGoodsMappings, parseSavedGoodsInvoice, validGoodsInput, validateGoodsResult,
  type GoodsInvoiceInput, type GoodsMapping, type SavedGoodsInvoice } from "../features/testGoodsInvoice";
import { indiaDateKey } from "../features/workflowDates";
import type { InventoryProduct, Party, Store } from "../types";

type Props = {
  customers: Party[]; products: InventoryProduct[]; stores: Store[]; supplyStates: string[];
  onInvoiceChange?: () => void;
};
type Pending = { saved: SavedGoodsInvoice; encoded: string };

export function TestGoodsInvoice(props: Props) {
  const { user } = useAuth();
  if (import.meta.env.VITE_TEST_GOODS_INVOICE_ENABLED !== "true" || !user
      || !["owner", "admin"].includes(user.role) || !isUuid(user.company_id) || !isUuid(user.user_id)) return null;
  return <GoodsInvoicePanel key={`${user.company_id}:${user.user_id}`} {...props}
    company={user.company_id} actor={user.user_id} />;
}

function GoodsInvoicePanel({ customers, products, stores, supplyStates, onInvoiceChange, company, actor }:
  Props & { company: string; actor: string }) {
  const [customer, setCustomer] = useState("");
  const [store, setStore] = useState("");
  const [product, setProduct] = useState("");
  const [variant, setVariant] = useState("");
  const [mapping, setMapping] = useState("");
  const [date, setDate] = useState(indiaDateKey);
  const [supply, setSupply] = useState("");
  const [quantity, setQuantity] = useState("");
  const [rate, setRate] = useState("");
  const [confirmed, setConfirmed] = useState(false);
  const [mappings, setMappings] = useState<GoodsMapping[] | null>(null);
  const [mappingError, setMappingError] = useState("");
  const [pending, setPending] = useState<Pending | null>(null);
  const [ready, setReady] = useState(false);
  const [storageError, setStorageError] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [message, setMessage] = useState("");
  const inFlight = useRef(false);
  const mounted = useRef(false);
  const key = `tenali-test-goods-invoice:${company}:${actor}`;
  const chosenProduct = products.find(item => item.id === product && item.is_active && !item.is_draft);
  const variants = chosenProduct?.variants.filter(item => item.is_active) || [];

  const refreshMappings = async () => {
    const result = parseGoodsMappings(await ledgerRequest<unknown>("/test-goods-sales-mapping-reviews"), company);
    if (mounted.current) { setMappings(result); setMappingError(""); }
  };
  useEffect(() => {
    mounted.current = true;
    try {
      const encoded = sessionStorage.getItem(key);
      if (encoded !== null) setPending({ saved: parseSavedGoodsInvoice(JSON.parse(encoded), company, actor), encoded });
    } catch {
      setStorageError(true);
      setError("Saved invoice evidence cannot be validated. Independently check the invoice before clearing it.");
    }
    setReady(true);
    void refreshMappings().catch(failure => {
      if (mounted.current) setMappingError(failure instanceof Error ? failure.message : "Could not load reviewed mappings.");
    });
    return () => { mounted.current = false; };
  }, [company, actor]);

  const execute = async (item: Pending, retry: boolean) => {
    if (inFlight.current || storageError || !ready) return;
    inFlight.current = true; setBusy(true); setError(""); setMessage("");
    try {
      if (parseSavedGoodsInvoice(JSON.parse(item.encoded), company, actor).body !== item.saved.body) {
        throw new Error("Saved invoice request does not match its evidence.");
      }
      if (!retry) {
        if (sessionStorage.getItem(key) !== null) throw new Error("An earlier invoice request is already saved.");
        sessionStorage.setItem(key, item.encoded);
        setPending(item);
      }
      if (sessionStorage.getItem(key) !== item.encoded) throw new Error("Saved invoice evidence changed or is unavailable.");
    } catch (failure) {
      setStorageError(true);
      setError(failure instanceof Error ? failure.message : "Could not safely save invoice evidence.");
      inFlight.current = false; setBusy(false); return;
    }
    try {
      onInvoiceChange?.();
      const result = await ledgerRequest<unknown>("/test-goods-sales-invoices", {
        method: "POST", body: item.saved.body,
      });
      const input: unknown = JSON.parse(item.saved.body);
      if (!validGoodsInput(input)) throw new Error("Saved invoice request is invalid.");
      const number = validateGoodsResult(result, company, input);
      if (!mounted.current) return;
      if (sessionStorage.getItem(key) !== item.encoded) {
        setStorageError(true);
        throw new Error("Saved invoice evidence changed before response verification.");
      }
      sessionStorage.removeItem(key);
      setPending(null); setConfirmed(false);
      setMessage(`Goods invoice ${number} posted with linked stock, valuation and ledger evidence.`);
    } catch (failure) {
      if (mounted.current) setError(`${failure instanceof Error ? failure.message : "Invoice request failed."} Outcome may be unknown. Retry only the saved request or independently check invoice and ledger evidence.`);
    } finally {
      onInvoiceChange?.();
      inFlight.current = false;
      if (mounted.current) setBusy(false);
    }
  };

  const submit = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    if (inFlight.current || pending || storageError || !ready) return;
    const selected = chosenProduct;
    if (!selected || !customers.some(item => item.id === customer && item.is_active && item.party_type !== "vendor")
        || !stores.some(item => item.id === store && item.is_active && item.holds_stock)
        || !mappings?.some(item => item.id === mapping) || !supplyStates.includes(supply)
        || (variants.length ? !variants.some(item => item.id === variant) : !!variant) || !confirmed) {
      setError("Select active customer, stock store, product, required variant and reviewed mapping; confirm the restrictions.");
      return;
    }
    const input: GoodsInvoiceInput = {
      mapping_id: mapping, confirm_zero_tax_unpaid_goods: true,
      invoice: { idempotency_key: postingKey(), customer_party_id: customer, store_id: store, stock_store_id: store,
        invoice_date: date, place_of_supply: supply, amount_received: "0", auto_create_receivable: true,
        lines: [{ product_id: product, variant_id: variant || null, description: selected.name,
          quantity, rate, gst_rate: "0" }] },
    };
    if (!validGoodsInput(input)) {
      setError("Enter a valid date, positive exact quantity (up to 3 decimals) and rate (up to 2 decimals), with a positive supported total.");
      return;
    }
    const saved: SavedGoodsInvoice = { version: 1, company, actor, body: JSON.stringify(input) };
    void execute({ saved, encoded: JSON.stringify(saved) }, false);
  };
  const clearSaved = () => {
    if (!window.confirm("Clear only after independently checking the invoice and ledger evidence. This does not undo a posting. Continue?")) return;
    try {
      sessionStorage.removeItem(key);
      if (sessionStorage.getItem(key) !== null) throw new Error("Saved evidence remains in storage.");
      setPending(null); setStorageError(false); setError("");
    } catch { setStorageError(true); setError("Saved invoice evidence could not be cleared."); }
  };
  const disabled = busy || !ready || storageError || !!pending;
  return <section className="ops-card">
    <div className="ops-card-head"><h2>Goods invoice and COGS</h2></div>
    <p><strong>Test only: one unpaid, zero-tax goods line. Collections, cancellation, returns and reversal are blocked.</strong></p>
    <p>Requires a reviewed mapping and reconciled, valued stock in the selected store. For GST-registered sellers the product HSN must be zero-rated. The server independently checks all gates.</p>
    {error ? <p role="alert">{error}</p> : null}
    {message ? <p role="status">{message}</p> : null}
    {mappingError ? <p role="alert">Mappings unavailable: {mappingError} The separately gated mapping-review service must be enabled.</p> : null}
    <button type="button" disabled={busy} onClick={() => void refreshMappings().catch(failure => {
      if (mounted.current) { setMappings(null); setMappingError(failure instanceof Error ? failure.message : "Could not load mappings."); }
    })}>Refresh goods mappings</button>
    {pending ? <p>Saved uncertain invoice request. Do not submit a replacement.
      <button type="button" disabled={busy || storageError} onClick={() => void execute(pending, true)}>Retry saved goods invoice</button></p> : null}
    {pending || storageError ? <button type="button" disabled={busy} onClick={clearSaved}>Clear after checking evidence</button> : null}
    <form onSubmit={submit}>
      <label>Customer<select required value={customer} disabled={disabled} onChange={event => { setCustomer(event.target.value); setConfirmed(false); }}>
        <option value="">Select a customer</option>{customers.filter(item => item.is_active && item.party_type !== "vendor").map(item =>
          <option value={item.id} key={item.id}>{item.legal_name}</option>)}</select></label>
      <label>Stock-holding invoice store<select required value={store} disabled={disabled} onChange={event => { setStore(event.target.value); setConfirmed(false); }}>
        <option value="">Select a store</option>{stores.filter(item => item.is_active && item.holds_stock).map(item =>
          <option value={item.id} key={item.id}>{item.code} · {item.name}</option>)}</select></label>
      <label>Product<select required value={product} disabled={disabled} onChange={event => { setProduct(event.target.value); setVariant(""); setConfirmed(false); }}>
        <option value="">Select a product</option>{products.filter(item => item.is_active && !item.is_draft).map(item =>
          <option value={item.id} key={item.id}>{item.name}</option>)}</select></label>
      {variants.length ? <label>Variant<select required value={variant} disabled={disabled} onChange={event => { setVariant(event.target.value); setConfirmed(false); }}>
        <option value="">Select a variant</option>{variants.map(item => <option value={item.id} key={item.id}>{item.variant_name}</option>)}</select></label> : null}
      <label>Reviewed goods mapping<select required value={mapping} disabled={disabled || !mappings} onChange={event => { setMapping(event.target.value); setConfirmed(false); }}>
        <option value="">Select a review</option>{mappings?.map(item => <option value={item.id} key={item.id}>{item.review_reference} · {item.notes}</option>)}</select></label>
      <label>Invoice date<input type="date" required value={date} disabled={disabled} onChange={event => { setDate(event.target.value); setConfirmed(false); }} /></label>
      <label>Place of supply<select required value={supply} disabled={disabled} onChange={event => { setSupply(event.target.value); setConfirmed(false); }}>
        <option value="">Select a state</option>{supplyStates.map(item => <option value={item} key={item}>{item}</option>)}</select></label>
      <label>Quantity (up to 3 decimal places)<input type="text" inputMode="decimal" required value={quantity} disabled={disabled} onChange={event => { setQuantity(event.target.value); setConfirmed(false); }} /></label>
      <label>Rate (up to 2 decimal places)<input type="text" inputMode="decimal" required value={rate} disabled={disabled} onChange={event => { setRate(event.target.value); setConfirmed(false); }} /></label>
      <label><input type="checkbox" checked={confirmed} disabled={disabled} onChange={event => setConfirmed(event.target.checked)} /> I confirm this is one unpaid zero-tax line and that collections, cancellation, returns and reversal are blocked.</label>
      <button type="submit" disabled={disabled || !mappings || !confirmed}>Post goods invoice</button>
    </form>
  </section>;
}
