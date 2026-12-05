import { Plus, Trash2 } from "lucide-react";
import { useState } from "react";
import { Link } from "react-router-dom";
import { api } from "../api";
import { calculateLineTotals } from "../features/taxTotals";
import type { HsnMaster, InvoiceLineInput, InventoryProduct } from "../types";

export const newTaxLine = (): InvoiceLineInput => ({ description: "", hsn: "", quantity: 1, rate: 0, gst_rate: 0 });
const NEW_PRODUCT = "__new__";
const GST_RATES = ["0", "5", "12", "18", "28"];

export function TaxLinesEditor({ lines, masters, onChange, disabled = false, products = [], vendorId, pricesIncludeGst = false, gstRegistered = true, onHsnCreated }: {
  lines: InvoiceLineInput[];
  masters: HsnMaster[];
  onChange: (lines: InvoiceLineInput[]) => void;
  disabled?: boolean;
  products?: InventoryProduct[];
  vendorId?: string;
  /** Sales lines: rates are shelf prices including GST; purchases keep vendor-exclusive rates. */
  pricesIncludeGst?: boolean;
  /** False for businesses below the GST threshold: every line is shown and posted with 0% GST. */
  gstRegistered?: boolean;
  /** When given, an HSN code can be added right here; the new code is passed back and picked for that item. */
  onHsnCreated?: (master: HsnMaster) => void;
}) {
  const [hsnDraft, setHsnDraft] = useState<{ line: number; code: string; description: string; rate: string } | null>(null);
  const [hsnSaving, setHsnSaving] = useState(false);
  const [hsnError, setHsnError] = useState("");
  const updateLine = (index: number, patch: Partial<InvoiceLineInput>) => {
    onChange(lines.map((line, position) => position === index ? { ...line, ...patch } : line));
  };
  const saveHsn = async () => {
    if (!hsnDraft || !onHsnCreated) return;
    const code = hsnDraft.code.trim();
    if (!/^\d{4,8}$/.test(code)) { setHsnError("HSN / SAC code is 4 to 8 digits."); return; }
    if (!hsnDraft.description.trim()) { setHsnError("Describe the goods, e.g. 'Brass sheets'."); return; }
    setHsnSaving(true); setHsnError("");
    try {
      const created = await api.createHsnMaster({ code, description: hsnDraft.description.trim(), gst_rate: Number(hsnDraft.rate), is_active: true });
      onHsnCreated(created);
      updateLine(hsnDraft.line, { hsn: created.code, gst_rate: Number(created.gst_rate) });
      setHsnDraft(null);
    } catch (failure) {
      setHsnError(failure instanceof Error ? failure.message : "Could not add the HSN code.");
    } finally {
      setHsnSaving(false);
    }
  };
  const effectiveLines = gstRegistered ? lines : lines.map(line => ({ ...line, gst_rate: 0 }));
  const { subtotal, gstTotal, total } = calculateLineTotals(effectiveLines, pricesIncludeGst);
  const formatTotal = (value: number) => Number.isFinite(value) ? `INR ${value.toFixed(2)}` : "Invalid amount";
  const availableProducts = products.filter(product => product.is_active && (vendorId ? true : !product.is_draft) && (!vendorId ||
    (product.variants.some(variant => variant.is_active)
      ? product.variants.some(variant => variant.is_active && variant.offers.some(offer => offer.vendor_id === vendorId && offer.is_active))
      : product.offers.some(offer => offer.vendor_id === vendorId && offer.is_active))));
  return <>
    <fieldset className="invoice-lines" disabled={disabled}>
      <legend>Items</legend>
      {gstRegistered ? <Link className="ops-action-link" to="/portal/masters/hsn">Manage HSN / GST codes</Link> : null}
      {vendorId ? <p className="ops-copy-note">
        {availableProducts.length ? "The Product list shows items you buy from this supplier." : "You have not bought any product from this supplier yet — choose '+ New product' for each item."}{" "}
        <Link to="/portal/inventory">Link more products to this supplier</Link> in Product Inventory. Your purchase draft is kept.
      </p> : !products.some(product => product.is_active) ? <p className="ops-copy-note">No active inventory products available. <Link to="/portal/inventory">Open Product Inventory</Link> to add or activate products.</p> : null}
      {lines.map((line, index) => { const lineProduct = line.product_id ? products.find(item => item.id === line.product_id) : undefined; return <div className="invoice-line" key={index}>
        <div className="invoice-line-heading">
          <strong>Item {index + 1}</strong>
          <button className="ops-link-btn" type="button" title="Remove item" aria-label={`Remove item ${index + 1}`}
            disabled={lines.length === 1} onClick={() => onChange(lines.filter((_, position) => position !== index))}>
            <Trash2 size={16} aria-hidden="true" />
          </button>
        </div>
        <label>Product
          <select value={line.new_product?NEW_PRODUCT:line.product_id||""} onChange={event=>{
            if(event.target.value===NEW_PRODUCT){updateLine(index,{product_id:null,variant_id:null,new_product:true,price_includes_gst:undefined});return;}
            const product=products.find(item=>item.id===event.target.value);
            const offer=product?.offers.find(item=>item.vendor_id===vendorId&&item.is_active);
            updateLine(index,product?{product_id:product.id,variant_id:null,new_product:false,description:product.name,hsn:product.hsn_code||"",gst_rate:Number(masters.find(item=>item.code===product.hsn_code)?.gst_rate||0),rate:Number(vendorId?offer?.buying_price||0:product.catalog_price||0)}:{product_id:null,variant_id:null,new_product:false,description:"",hsn:"",gst_rate:0,rate:0});
          }}><option value="">{vendorId?"Not a stock item (service or other)":"Not a stock item"}</option>{vendorId?<option value={NEW_PRODUCT}>+ New product (adds it to Product Inventory)</option>:null}{availableProducts.map(product=><option key={product.id} value={product.id}>{product.name} ({product.portal_product_id}){product.is_draft?" - draft":""}</option>)}</select>
        </label>
        <label>{line.new_product ? "New product name" : "Description"}
          <input required maxLength={500} value={line.description} onChange={(event) => updateLine(index, { description: event.target.value })} />
        </label>
        {line.new_product?<p className="ops-copy-note">This name is added to Product Inventory as a draft and linked to this supplier. Set its selling price there before selling.</p>
          :vendorId&&!line.product_id?<p className="ops-copy-note">Not added to stock. To stock it, pick a product above or '+ New product'.</p>:null}
        {line.product_id&&products.find(item=>item.id===line.product_id)?.variants.some(variant=>variant.is_active)?<label>Variant
          <select required value={line.variant_id||""} onChange={event=>{
            const product=products.find(item=>item.id===line.product_id)!;const variant=product.variants.find(item=>item.id===event.target.value);
            const offer=variant?.offers.find(item=>item.vendor_id===vendorId&&item.is_active);
            updateLine(index,{variant_id:variant?.id||null,description:`${product.name}${variant?` - ${variant.variant_name}`:""}`,rate:Number(vendorId?offer?.buying_price||0:variant?.catalog_price||0)});
          }}><option value="">Select variant</option>{products.find(item=>item.id===line.product_id)!.variants.filter(variant=>variant.is_active&&(!vendorId||variant.offers.some(offer=>offer.vendor_id===vendorId&&offer.is_active))).map(variant=><option key={variant.id} value={variant.id}>{variant.variant_name}</option>)}</select>
        </label>:null}
        <label>HSN / SAC
          <select required={gstRegistered} disabled={!!lineProduct?.hsn_code} value={line.hsn} onChange={(event) => {
            const selected = masters.find((master) => master.code === event.target.value);
            updateLine(index, { hsn: selected?.code || "", gst_rate: selected ? Number(selected.gst_rate) : 0 });
          }}>
            <option value="">{masters.length ? "Select HSN / SAC" : "No active HSN / SAC codes"}</option>
            {line.hsn && !masters.some((master) => master.code === line.hsn) ? <option value={line.hsn} disabled>{line.hsn} (unavailable)</option> : null}
            {masters.map((master) => <option value={master.code} key={master.id}>{master.code} - {master.description} ({Number(master.gst_rate)}%)</option>)}
          </select>
          {lineProduct && !lineProduct.hsn_code ? <small className="ops-copy-note">This product has no HSN yet. The code you choose is saved to the product.</small> : null}
          {onHsnCreated && gstRegistered && !lineProduct?.hsn_code && hsnDraft?.line !== index ? <button type="button" className="ops-action-link"
            onClick={() => { setHsnError(""); setHsnDraft({ line: index, code: "", description: line.description, rate: "18" }); }}>+ New HSN code</button> : null}
        </label>
        {hsnDraft?.line === index ? <div className="purchase-inline-create" role="group" aria-label="New HSN code" onKeyDown={event => { if (event.key === "Enter") { event.preventDefault(); void saveHsn(); } }}>
          <strong>New HSN / SAC code</strong>
          <label>Code (from the supplier's bill)<input inputMode="numeric" maxLength={8} value={hsnDraft.code}
            onChange={event => setHsnDraft(previous => previous && ({ ...previous, code: event.target.value.replace(/\D/g, "") }))} /></label>
          <label>What goods<input maxLength={200} value={hsnDraft.description}
            onChange={event => setHsnDraft(previous => previous && ({ ...previous, description: event.target.value }))} /></label>
          <label>GST rate
            <select value={hsnDraft.rate} onChange={event => setHsnDraft(previous => previous && ({ ...previous, rate: event.target.value }))}>
              {GST_RATES.map(rate => <option key={rate} value={rate}>{rate}%</option>)}
            </select>
          </label>
          {hsnError ? <p className="ops-error" role="alert">{hsnError}</p> : null}
          <div className="purchase-inline-actions">
            <button type="button" className="btn" disabled={hsnSaving} onClick={() => void saveHsn()}>{hsnSaving ? "Adding..." : "Add HSN code"}</button>
            <button type="button" className="btn light" disabled={hsnSaving} onClick={() => setHsnDraft(null)}>Cancel</button>
          </div>
        </div> : null}
        <div className="invoice-line-values">
          <label>Quantity<input required type="number" min="0.001" step="0.001" value={line.quantity} onChange={(event) => updateLine(index, { quantity: Number(event.target.value) })} /></label>
          <label>{gstRegistered ? ((line.price_includes_gst ?? pricesIncludeGst) ? "Price incl. GST (INR)" : "Rate excl. GST (INR)") : "Price (INR)"}<input required type="number" min="0" step="0.01" value={line.rate} onChange={(event) => updateLine(index, { rate: Number(event.target.value) })} /></label>
          {gstRegistered ? <label>GST %<input type="number" readOnly value={line.gst_rate} /></label> : null}
          {gstRegistered && !line.product_id ? <label className="ops-toggle"><input type="checkbox" checked={line.price_includes_gst ?? pricesIncludeGst} onChange={(event) => updateLine(index, { price_includes_gst: event.target.checked })} />Incl. GST</label> : null}
        </div>
      </div>; })}
      <button className="ops-link-btn" type="button" disabled={lines.length >= 200} onClick={() => onChange([...lines, newTaxLine()])}>
        <Plus size={16} aria-hidden="true" /> Add Item
      </button>
    </fieldset>
    <dl className="invoice-totals">
      <div><dt>{gstRegistered ? "Taxable Value" : "Subtotal"}</dt><dd>{formatTotal(subtotal)}</dd></div>
      {gstRegistered ? <div><dt>Total GST</dt><dd>{formatTotal(gstTotal)}</dd></div> : null}
      <div><dt>Total</dt><dd>{formatTotal(total)}</dd></div>
    </dl>
  </>;
}