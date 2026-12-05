import { FormEvent, useEffect, useRef, useState } from "react";
import { api } from "../api";
import { useAuth } from "../features/auth";
import { ledgerRequest, type LedgerAccount } from "../features/generalLedger";
import {
  exactPositiveDecimal, isUuid, parseCreatedReview, parsePostedReceipt, parseReceiptList, receiptRequest,
  parseSavedReceipt, validateSavedPostRow, testInventoryReceiptsEnabled,
  type ReceiptReview, type ReceiptReviewInput, type SavedReceipt,
} from "../features/testInventoryReceipts";

type StoreChoice = { id: string; company_id: string; code: string; name: string; is_active: boolean; holds_stock: boolean };
type VariantChoice = { id: string; product_id: string; variant_name: string; is_active: boolean };
type ProductChoice = { id: string; company_id: string; name: string; is_active: boolean; variants: VariantChoice[] };

function isObject(value: unknown): value is Record<string, unknown> {
  return !!value && typeof value === "object" && !Array.isArray(value);
}

function validateChoices(storeResponse: unknown, productResponse: unknown, ledgerResponse: unknown, company: string) {
  if (!isObject(storeResponse) || !Array.isArray(storeResponse.items)
      || !storeResponse.items.every((item: unknown) => isObject(item) && isUuid(item.id)
        && item.company_id === company && typeof item.name === "string" && typeof item.code === "string"
        && typeof item.is_active === "boolean" && typeof item.holds_stock === "boolean")
      || !isObject(productResponse) || !Array.isArray(productResponse.items)
      || !productResponse.items.every((item: unknown) => isObject(item) && isUuid(item.id)
        && item.company_id === company && typeof item.name === "string" && typeof item.is_active === "boolean"
        && Array.isArray(item.variants) && item.variants.every((variant: unknown) => isObject(variant)
          && isUuid(variant.id) && variant.product_id === item.id && typeof variant.variant_name === "string"
          && typeof variant.is_active === "boolean"))
      || !Array.isArray(ledgerResponse) || !ledgerResponse.every(item => isObject(item) && isUuid(item.id)
        && typeof item.code === "string" && typeof item.name === "string" && typeof item.is_active === "boolean"
        && ["asset", "liability", "equity", "income", "expense"].includes(String(item.account_type)))) {
    throw new Error("Invalid store, product or ledger response. Refresh before continuing.");
  }
  return {
    stores: storeResponse.items as StoreChoice[],
    products: productResponse.items as ProductChoice[],
    ledgers: ledgerResponse as LedgerAccount[],
  };
}

function localToday(): string {
  const date = new Date();
  return `${date.getFullYear()}-${String(date.getMonth() + 1).padStart(2, "0")}-${String(date.getDate()).padStart(2, "0")}`;
}

export function TestInventoryReceipts({ onLedgerChange }: { onLedgerChange?: () => void } = {}) {
  const { user } = useAuth();
  if (!testInventoryReceiptsEnabled() || !user || !["owner", "admin"].includes(user.role)
      || !isUuid(user.company_id) || !isUuid(user.user_id)) return null;
  return <TestInventoryReceiptsPanel key={`${user.company_id}:${user.user_id}`} companyId={user.company_id}
    actorId={user.user_id} onLedgerChange={onLedgerChange} />;
}

function TestInventoryReceiptsPanel({ companyId, actorId, onLedgerChange }: {
  companyId: string; actorId: string; onLedgerChange?: () => void;
}) {
  const [stores, setStores] = useState<StoreChoice[]>([]);
  const [products, setProducts] = useState<ProductChoice[]>([]);
  const [ledgers, setLedgers] = useState<LedgerAccount[]>([]);
  const [reviews, setReviews] = useState<ReceiptReview[] | null>(null);
  const [reference, setReference] = useState("");
  const [storeId, setStoreId] = useState("");
  const [productId, setProductId] = useState("");
  const [variantId, setVariantId] = useState("");
  const [receiptDate, setReceiptDate] = useState(localToday);
  const [quantity, setQuantity] = useState("");
  const [totalCost, setTotalCost] = useState("");
  const [liabilityId, setLiabilityId] = useState("");
  const [notes, setNotes] = useState("");
  const [standalone, setStandalone] = useState(false);
  const [noTax, setNoTax] = useState(false);
  const [pendingReview, setPendingReview] = useState<ReceiptReviewInput | null>(null);
  const [pendingPost, setPendingPost] = useState<string | null>(null);
  const [storageReady, setStorageReady] = useState(false);
  const [storageError, setStorageError] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [message, setMessage] = useState("");
  const inFlight = useRef(false);
  const mounted = useRef(false);
  const pendingPostRow = useRef<ReceiptReview | null>(null);
  const storageKey = `tenali-test-inventory-receipt:${companyId}:${actorId}`;

  const persist = (saved: SavedReceipt): boolean => {
    try {
      parseSavedReceipt(saved, companyId, actorId);
      const encoded = JSON.stringify(saved);
      if (sessionStorage.getItem(storageKey) !== null) throw new Error("Saved request already exists.");
      sessionStorage.setItem(storageKey, encoded);
      if (sessionStorage.getItem(storageKey) !== encoded) throw new Error("Unable to verify saved request.");
      return true;
    } catch {
      setStorageError(true);
      setError("Receipt retry details could not be saved or validated. No new request was sent; check the evidence before clearing.");
      return false;
    }
  };
  const verifySaved = (expected: SavedReceipt): boolean => {
    try {
      const raw = sessionStorage.getItem(storageKey);
      if (raw === null || JSON.stringify(parseSavedReceipt(JSON.parse(raw), companyId, actorId))
          !== JSON.stringify(parseSavedReceipt(expected, companyId, actorId))) throw new Error("Saved details changed.");
      return true;
    } catch {
      setStorageError(true);
      setError("Saved receipt retry details are unavailable or invalid. Check the evidence before clearing; new requests are blocked.");
      return false;
    }
  };
  const replaceSaved = (expected: SavedReceipt, replacement: SavedReceipt): boolean => {
    if (!verifySaved(expected)) return false;
    try {
      parseSavedReceipt(replacement, companyId, actorId);
      const encoded = JSON.stringify(replacement);
      sessionStorage.setItem(storageKey, encoded);
      if (sessionStorage.getItem(storageKey) !== encoded) throw new Error("Unable to verify saved request.");
      return true;
    } catch {
      setStorageError(true);
      setError("Receipt retry details could not be saved or validated. Check the evidence before clearing.");
      return false;
    }
  };
  const clearSaved = (): boolean => {
    try {
      sessionStorage.removeItem(storageKey);
      if (sessionStorage.getItem(storageKey) !== null) throw new Error("Unable to clear saved request.");
      setPendingReview(null); setPendingPost(null); pendingPostRow.current = null; setStorageError(false);
      return true;
    } catch {
      setStorageError(true);
      setError("Receipt retry details could not be cleared. New requests remain blocked.");
      return false;
    }
  };
  const clearAfterChecking = () => {
    if (inFlight.current || !window.confirm("Clear the saved request only after independently checking the receipt review, stock, valuation and voucher evidence. This does not undo or retry any posting. Continue?")) return;
    if (clearSaved()) { setError(""); setMessage("Saved retry details cleared after checking."); }
  };
  const retainPendingPost = (rows: ReceiptReview[], saved: ReceiptReview) => {
    const found = rows.find(row => row.id === saved.id);
    if (found) {
      try { validateSavedPostRow(found, saved, companyId); }
      catch (cause) { setStorageError(true); throw cause; }
    } else rows.unshift({ ...saved, statusUnknown: true });
  };

  const load = async () => {
    const [reviewResponse, storeResponse, productResponse, ledgerResponse] = await Promise.all([
      receiptRequest(""), api.stores(false), api.inventoryProducts(), ledgerRequest<unknown>("/accounts"),
    ]);
    return { reviews: parseReceiptList(reviewResponse, companyId),
      ...validateChoices(storeResponse, productResponse, ledgerResponse, companyId) };
  };
  const apply = (data: Awaited<ReturnType<typeof load>>) => {
    setReviews(data.reviews); setStores(data.stores); setProducts(data.products); setLedgers(data.ledgers);
  };
  useEffect(() => {
    mounted.current = true;
    let saved: SavedReceipt | null = null;
    try {
      const raw = sessionStorage.getItem(storageKey);
      if (raw !== null) saved = parseSavedReceipt(JSON.parse(raw), companyId, actorId);
      if (saved?.kind === "review") {
        const input = saved.input;
        setPendingReview(input); setReference(input.external_reference); setStoreId(input.store_id);
        setProductId(input.product_id); setVariantId(input.variant_id ?? ""); setReceiptDate(input.receipt_date);
        setQuantity(input.quantity); setTotalCost(input.total_cost); setLiabilityId(input.liability_account_id);
        setNotes(input.notes); setStandalone(true); setNoTax(true);
      } else if (saved?.kind === "post") {
        setPendingPost(saved.row.id); pendingPostRow.current = saved.row;
      }
    } catch {
      setStorageError(true);
      setError("Saved receipt retry details are unavailable or invalid. Check the evidence before clearing; new requests are blocked.");
    }
    setStorageReady(true);
    inFlight.current = true; setBusy(true); setReviews(null);
    void load().then(data => {
      if (mounted.current) {
        if (saved?.kind === "post") retainPendingPost(data.reviews, saved.row);
        apply(data);
      }
    })
      .catch(cause => { if (mounted.current) setError(cause instanceof Error ? cause.message : "Unable to load test receipts."); })
      .finally(() => { if (mounted.current) { inFlight.current = false; setBusy(false); } });
    return () => { mounted.current = false; };
  }, [companyId, actorId]);

  const refresh = () => {
    if (inFlight.current) return;
    inFlight.current = true; setBusy(true); setError(""); setMessage("");
    void load().then(data => {
      if (!mounted.current) return;
      if (pendingReview) {
        if (!verifySaved({ version: 1, company: companyId, actor: actorId, kind: "review", input: pendingReview })) {
          apply(data); return;
        }
        const found = data.reviews.find(item => item.external_reference.toLowerCase() === pendingReview.external_reference.toLowerCase());
        if (found) {
          try { parseCreatedReview({ ...found, replayed: true }, companyId, pendingReview); }
          catch (cause) { setStorageError(true); throw cause; }
          clearSaved();
        }
      }
      if (pendingPost) {
        const found = data.reviews.find(item => item.id === pendingPost);
        const previous = pendingPostRow.current;
        if (!previous) { setStorageError(true); throw new Error("Saved posting evidence is unavailable."); }
        if (!verifySaved({ version: 1, company: companyId, actor: actorId, kind: "post", row: previous })) {
          apply(data); return;
        }
        retainPendingPost(data.reviews, previous);
        if (found?.voucher_id) clearSaved();
      }
      apply(data); setMessage("Receipt reviews refreshed.");
    })
      .catch(cause => { if (mounted.current) { setReviews(null); setError(cause instanceof Error ? cause.message : "Unable to refresh reviews."); } })
      .finally(() => { if (mounted.current) { inFlight.current = false; setBusy(false); } });
  };
  const selectedProduct = products.find(item => item.id === productId && item.is_active);
  const activeVariants = selectedProduct?.variants.filter(item => item.is_active) ?? [];
  const eligible = !!reviews && reference.trim().length > 0 && reference.trim().length <= 200
    && stores.some(item => item.id === storeId && item.is_active && item.holds_stock)
    && !!selectedProduct && (activeVariants.length ? activeVariants.some(item => item.id === variantId) : !variantId)
    && /^\d{4}-\d{2}-\d{2}$/.test(receiptDate)
    && exactPositiveDecimal(quantity, 11, 3) && exactPositiveDecimal(totalCost, 12, 2)
    && ledgers.some(item => item.id === liabilityId && item.is_active && item.account_type === "liability")
    && notes.trim().length > 0 && notes.trim().length <= 1000 && standalone && noTax;
  const locked = busy || !storageReady || storageError || !!pendingReview || !!pendingPost;

  const save = (event: FormEvent) => {
    event.preventDefault();
    if (inFlight.current || !storageReady || storageError || pendingPost || (!pendingReview && !eligible)) return;
    const input: ReceiptReviewInput = pendingReview ?? {
      external_reference: reference.trim(), store_id: storeId, product_id: productId,
      variant_id: variantId || null, receipt_date: receiptDate, quantity, total_cost: totalCost,
      liability_account_id: liabilityId, notes: notes.trim(), no_tax_or_landed_cost: true,
      standalone_unlinked_receipt: true,
    };
    const saved: SavedReceipt = { version: 1, company: companyId, actor: actorId, kind: "review", input };
    if (!(pendingReview ? verifySaved(saved) : persist(saved))) return;
    inFlight.current = true; setPendingReview(input); setBusy(true); setError(""); setMessage("");
    void receiptRequest("", { method: "POST", body: JSON.stringify(input) })
      .then(value => {
        const row = parseCreatedReview(value, companyId, input);
        if (!mounted.current) return;
        // A replay can refer to an already-posted review; reload rather than assuming it is unposted.
        return load().then(data => {
          if (!mounted.current) return;
          const listed = data.reviews.find(item => item.id === row.id);
          if (listed) {
            try { parseCreatedReview({ ...listed, replayed: true }, companyId, input); }
            catch (cause) { setStorageError(true); throw cause; }
          }
          else {
            const posting: SavedReceipt = { version: 1, company: companyId, actor: actorId, kind: "post", row };
            if (!replaceSaved(saved, posting)) return;
            setPendingReview(null); setPendingPost(row.id); pendingPostRow.current = row;
            data.reviews = [{ ...row, statusUnknown: true }, ...data.reviews];
          }
          apply(data);
          if (listed && !clearSaved()) return;
          setMessage(listed ? `Review ${row.external_reference} saved. Check its status below before posting.`
            : `Review ${row.external_reference} is outside the latest 100. Its posting status is unknown; use its original review below.`);
        });
      })
      .catch(cause => {
        if (!mounted.current) return;
        setError(`${cause instanceof Error ? cause.message : "Review request failed."} Outcome may be unknown. Refresh or retry the same reference and values.`);
      })
      .finally(() => { if (mounted.current) { inFlight.current = false; setBusy(false); } });
  };
  const post = (row: ReceiptReview) => {
    if (inFlight.current || !storageReady || storageError || pendingReview || (pendingPost && pendingPost !== row.id) || row.voucher_id) return;
    const item = products.find(product => product.id === row.product_id);
    const store = stores.find(option => option.id === row.store_id);
    const ledger = ledgers.find(option => option.id === row.liability_account_id);
    const variant = item?.variants.find(option => option.id === row.variant_id);
    if (!window.confirm(`Post standalone test receipt ${row.external_reference}?\n` +
      `Item: ${item?.name ?? row.product_id}${variant ? ` / ${variant.variant_name}` : ""}\n` +
      `Store: ${store?.name ?? row.store_id}\nQuantity: ${row.quantity}; exact cost: ${row.total_cost}\n` +
      `Credit liability: ${ledger ? `${ledger.code} — ${ledger.name}` : row.liability_account_id}\n` +
      `Review notes: ${row.notes}\n` +
      "No tax or landed costs. This may post the receipt or return its existing posting. Receipt and voucher reversal are unsupported.")) return;
    const savedRow = pendingPostRow.current ?? row;
    const saved: SavedReceipt = { version: 1, company: companyId, actor: actorId, kind: "post", row: savedRow };
    if (!(pendingPost ? verifySaved(saved) : persist(saved))) return;
    if (pendingPost) {
      try { validateSavedPostRow(row, savedRow, companyId); }
      catch { setStorageError(true); setError("The listed receipt does not match saved posting evidence. Check before clearing."); return; }
    }
    inFlight.current = true; pendingPostRow.current = savedRow; setPendingPost(row.id); setBusy(true); setError(""); setMessage("");
    try { onLedgerChange?.(); }
    catch {
      inFlight.current = false; setBusy(false);
      setError("Ledger refresh notification failed. The saved posting request was not sent; retry after checking.");
      return;
    }
    void receiptRequest(`/${encodeURIComponent(row.id)}/post`, { method: "POST" })
      .then(value => {
        const result = parsePostedReceipt(value, row.id);
        if (!mounted.current) return;
        setReviews(previous => previous?.map(item => item.id === row.id ? {
          ...item, movement_id: result.movement_id, valuation_request_id: result.valuation_request_id,
          voucher_id: result.voucher_id, statusUnknown: false,
        } : item) ?? null);
        if (!clearSaved()) return;
        setMessage(result.replayed ? "Receipt was already posted; existing evidence returned." : "Receipt, valuation and ledger voucher posted.");
      })
      .catch(cause => {
        if (!mounted.current) return;
        setError(`${cause instanceof Error ? cause.message : "Posting failed."} Outcome may be unknown. Refresh or retry this same review; do not create a replacement.`);
      })
      .finally(() => {
        try { onLedgerChange?.(); } catch { /* Posting evidence remains authoritative. */ }
        if (mounted.current) { inFlight.current = false; setBusy(false); }
      });
  };

  return <section className="ops-card">
    <h2>Standalone goods receipts</h2>
    <div className="gl-critical-warning" role="note">
      <strong>Available only for companies enabled for ledger accounting.</strong>
      <p>One item per reviewed receipt. This is standalone and must not duplicate or link to an ordinary purchase.
        The exact reviewed cost must exclude all tax and landed costs. The receipt date must be today according to the server.
        An explicit reconciled inventory opening and
        an open period are required; the server decides eligibility.</p>
      <p>Ordinary purchases, payments, receipt or voucher reversals, returns and sales/COGS are unsupported.
        The liability is a ledger account, not a supplier payable or payment record.</p>
    </div>
    {error ? <p role="alert">{error}</p> : null}
    {message ? <p role="status">{message}</p> : null}
    {(pendingReview || pendingPost || storageError) ? <div role="alert">
      <p>{storageError ? "Saved receipt retry details cannot be validated. Check the evidence; new requests are blocked."
        : pendingReview ? `Review ${pendingReview.external_reference} is saved; retry only the same details.`
          : `Posting for review ${pendingPost} is saved; retry only that review.`}</p>
      <button type="button" disabled={busy} onClick={clearAfterChecking}>Clear saved request after checking</button>
    </div> : null}
    <button className="btn btn-secondary" type="button" disabled={busy} onClick={refresh}>Refresh receipt reviews</button>
    {!reviews ? <p>{busy ? "Loading test receipts..." : "Receipt reviews unavailable."}</p> : <>
      <form className="gl-form" onSubmit={save}>
        <label>Unique external reference<input required maxLength={200} disabled={locked} value={reference}
          onChange={event => setReference(event.target.value)} /></label>
        <label>Stock-holding store<select required disabled={locked} value={storeId} onChange={event => setStoreId(event.target.value)}>
          <option value="">Select a store</option>
          {stores.filter(item => item.is_active && item.holds_stock).map(item =>
            <option key={item.id} value={item.id}>{item.code} — {item.name}</option>)}
        </select></label>
        <label>Product<select required disabled={locked} value={productId} onChange={event => { setProductId(event.target.value); setVariantId(""); }}>
          <option value="">Select a product</option>
          {products.filter(item => item.is_active).map(item => <option key={item.id} value={item.id}>{item.name}</option>)}
        </select></label>
        {activeVariants.length ? <label>Variant<select required disabled={locked} value={variantId} onChange={event => setVariantId(event.target.value)}>
          <option value="">Select a variant</option>
          {activeVariants.map(item => <option key={item.id} value={item.id}>{item.variant_name}</option>)}
        </select></label> : null}
        <label>Receipt date<input type="date" required disabled={locked} value={receiptDate} onChange={event => setReceiptDate(event.target.value)} /></label>
        <label>Quantity (up to 3 decimal places)<input type="text" inputMode="decimal" required disabled={locked}
          value={quantity} onChange={event => setQuantity(event.target.value)} /></label>
        <label>Exact total cost (up to 2 decimal places)<input type="text" inputMode="decimal" required disabled={locked}
          value={totalCost} onChange={event => setTotalCost(event.target.value)} /></label>
        <label>Credit liability ledger<select required disabled={locked} value={liabilityId} onChange={event => setLiabilityId(event.target.value)}>
          <option value="">Select a liability ledger</option>
          {ledgers.filter(item => item.is_active && item.account_type === "liability").map(item =>
            <option key={item.id} value={item.id}>{item.code} — {item.name}</option>)}
        </select></label>
        <label>Review notes<input required maxLength={1000} disabled={locked} value={notes} onChange={event => setNotes(event.target.value)} /></label>
        <label className="ops-toggle"><input type="checkbox" checked={standalone} disabled={locked}
          onChange={event => setStandalone(event.target.checked)} /> I verified this is standalone and does not duplicate or link to a purchase.</label>
        <label className="ops-toggle"><input type="checkbox" checked={noTax} disabled={locked}
          onChange={event => setNoTax(event.target.checked)} /> I verified the exact total has no tax or landed costs.</label>
        <button className="btn" type="submit" disabled={busy || !storageReady || storageError || !!pendingPost || (!pendingReview && !eligible)}>
          {pendingReview ? "Retry same review" : "Save receipt review"}</button>
      </form>
      <p role="note">For an interrupted request, refresh or retry with the same reference and unchanged values.
        Posting retries use the same review. Do not create a replacement while an outcome is unknown.
        The list shows at most the latest 100 reviews.</p>
      <h3>Reviewed receipts</h3>
      {reviews.length ? <div className="ops-table-wrap"><table className="ops-table">
        <thead><tr><th>Reference</th><th>Date</th><th>Item / store</th><th>Quantity</th><th>Total cost</th><th>Liability</th><th>Review notes</th><th>Status</th><th>Action</th></tr></thead>
        <tbody>{reviews.map(row => {
          const item = products.find(product => product.id === row.product_id);
          const variant = item?.variants.find(option => option.id === row.variant_id);
          const store = stores.find(option => option.id === row.store_id);
          const ledger = ledgers.find(option => option.id === row.liability_account_id);
          return <tr key={row.id}><td>{row.external_reference}</td><td>{row.receipt_date}</td>
            <td>{item?.name ?? row.product_id}{variant ? ` / ${variant.variant_name}` : row.variant_id ? ` / ${row.variant_id}` : ""} / {store?.name ?? row.store_id}</td>
            <td>{row.quantity}</td><td>{row.total_cost}</td><td>{ledger ? `${ledger.code} — ${ledger.name}` : row.liability_account_id}</td>
            <td>{row.notes}</td>
            <td>{row.voucher_id ? `Posted — voucher ${row.voucher_id}` : row.statusUnknown ? "Posting status unknown" : "Reviewed, not posted"}</td>
            <td>{!row.voucher_id ? <button className="btn" type="button"
              disabled={busy || !storageReady || storageError || !!pendingReview || (!!pendingPost && pendingPost !== row.id)} onClick={() => post(row)}>
              {pendingPost === row.id ? "Retry posting" : row.statusUnknown ? "Post or retry receipt" : "Post reviewed receipt"}</button> : null}</td>
          </tr>;
        })}</tbody>
      </table></div> : <p>No receipt reviews.</p>}
    </>}
  </section>;
}
