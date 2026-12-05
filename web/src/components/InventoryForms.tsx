import { FloatingAlert } from "./Notifications";
import { useClearDrafts, useDraftState } from "../features/drafts";
import { FormEvent, useState } from "react";
import { Plus, Save, Sparkles, Trash2, X } from "lucide-react";
import { api } from "../api";
import { PartySelect } from "./PartySelect";
import { toAssetUrl } from "../features/catalog/utils";
import { ImageCropEditor } from "./ImageCropEditor";
import type { HsnMaster, InventoryItemInput, InventoryLookups, InventoryOffer, InventoryOfferInput, InventoryProduct, InventoryProductInput, InventoryVariant } from "../types";

const EMPTY_ITEM: InventoryItemInput = {
  item_name: "", description: "", size: "", colour: "", weight: null, height: null, width: null, length: null,
  attributes: {}, sku: "", pricing_mode: "price", selling_price: null, discount_percent: 0,
  preferred_vendor_id: null, reorder_level: 0, reorder_target: 0, reorder_enabled: false,
  reorder_reminder_date: null, is_active: true,
};
const ITEM_KEYS = Object.keys(EMPTY_ITEM) as Array<keyof InventoryItemInput>;

export function itemPayload(item: InventoryItemInput): InventoryItemInput {
  return Object.fromEntries(ITEM_KEYS.map((key) => [key, item[key] ?? EMPTY_ITEM[key]])) as InventoryItemInput;
}

export function productPayload(product: InventoryProduct): InventoryProductInput {
  return { ...itemPayload(product), name: product.name, brand_id: product.brand_id, category_id: product.category_id,
    category_ids: product.category_ids || (product.category_id ? [product.category_id] : []),
    tags: product.tags || [],
    minimum_order_quantity: product.minimum_order_quantity,
    hsn_code: product.hsn_code, image_url: product.image_url, image_urls: (product.image_urls || "").split("|").filter(Boolean),
    image_background: product.image_background || "#ffffff",
    catalog_visible: product.catalog_visible, best_seller: product.best_seller, sru_special: product.sru_special, home_order: product.home_order,
    inventory_purpose: product.inventory_purpose || "for_sale" };
}

export const inventoryMoney = (value: number | null | undefined) => value == null ? "-" : `INR ${Number(value).toLocaleString("en-IN", {minimumFractionDigits:2,maximumFractionDigits:2})}`;

export function ProductEditor({ product, variant, variantMode = false, lookups, hsn, gstRegistered, onSaved, onClose }: {
  product?: InventoryProduct; variant?: InventoryVariant; variantMode?: boolean; lookups: InventoryLookups; hsn: HsnMaster[];
  gstRegistered: boolean;
  onSaved: (product: InventoryProduct) => void; onClose: () => void;
}) {
  const draftKey = `inventory.product.${product?.id || "new"}.${variantMode ? variant?.id || "new-variant" : "base"}.`;
  const clearDrafts = useClearDrafts();
  const [draft, setDraft] = useDraftState<InventoryProductInput & {variant_name:string}>(`${draftKey}form`, () => ({
    ...EMPTY_ITEM, name: "", brand_id: null, category_id: null, category_ids: [], hsn_code: null, image_url: null, image_urls: [], image_background: "#ffffff",
    tags: [],
    catalog_visible: false, best_seller: false, sru_special: false, home_order: 999, minimum_order_quantity: 1,
    ...(product && !variantMode ? productPayload(product) : {}),
    ...(variantMode ? { pricing_mode: "inherit" as const, image_url: variant?.image_url || null, ...(variant ? itemPayload(variant) : {}) } : {}),
    variant_name: variant?.variant_name || "",
  }));
  const [newTag, setNewTag] = useState("");
  const [brandDescription, setBrandDescription] = useDraftState(`${draftKey}brandDescription`, "");
  const [attributes, setAttributes] = useDraftState<Array<[string,string]>>(`${draftKey}attributes`, Object.entries(variant?.attributes || (!variantMode ? product?.attributes : {}) || {}));
  const [gallery, setGallery] = useDraftState(`${draftKey}gallery`, (!variantMode ? product?.image_urls : "")?.split("|").join("\n") || "");
  const [createdLookups, setCreatedLookups] = useState<Pick<InventoryLookups, "brands" | "categories">>({ brands: [], categories: [] });
  const [createdHsn, setCreatedHsn] = useState<HsnMaster[]>([]);
  const [showNewHsn, setShowNewHsn] = useState(false);
  const [newHsn, setNewHsn] = useState({ code: "", description: "", gst_rate: "" });
  const hsnOptions = [...hsn, ...createdHsn];
  const lookupOptions = {
    brands: [...lookups.brands, ...createdLookups.brands],
    categories: [...lookups.categories, ...createdLookups.categories],
  };
  const tagOptions = Array.from(new Map([...(lookups.tags || []), ...(draft.tags || [])]
    .map(tag => [tag.toLocaleLowerCase(), tag])).values()).sort((a, b) => a.localeCompare(b));
  const [lookupNames, setLookupNames] = useDraftState(`${draftKey}lookupNames`, {
    brands: lookups.brands.find(item => item.id === draft.brand_id)?.name ||
      (draft.brand_id && draft.brand_id === product?.brand_id ? product.brand_name : "") || "",
    categories: lookups.categories.find(item => item.id === draft.category_id)?.name ||
      (draft.category_id && draft.category_id === product?.category_id ? product.category_name : "") || "",
  });
  const [saving, setSaving] = useState(false);
  const [imageBusy, setImageBusy] = useState(false);
  const [error, setError] = useState("");
  const [fixingImage, setFixingImage] = useState("");
  const [imageNotice, setImageNotice] = useState("");
  const [cropImage, setCropImage] = useState<string | null>(null);
  const [savedImages, setSavedImages] = useState(() => ({
    urls: new Set([product?.image_url, ...(product?.image_urls || "").split("|")].filter((value): value is string => !!value)),
    originals: product?.image_originals || {},
  }));
  const offers = (variantMode ? variant?.offers : product?.offers) || [];
  const parentImage = product?.image_urls?.split("|").map(image => image.trim()).find(Boolean) || product?.image_url;
  const current = variantMode ? variant : product;
  const selectedOffer = offers.find((offer) => offer.vendor_id === draft.preferred_vendor_id && offer.is_active && offer.vendor_active);
  const mrp = selectedOffer?.mrp ?? (draft.preferred_vendor_id === current?.preferred_vendor_id ? current?.effective_mrp : null);
  const buyingPrice = selectedOffer ? selectedOffer.buying_price : draft.preferred_vendor_id === current?.preferred_vendor_id ? current?.effective_buying_price : null;
  const previewMode = draft.pricing_mode === "inherit" ? product?.pricing_mode : draft.pricing_mode;
  const previewPrice = draft.pricing_mode === "inherit" ? product?.selling_price : draft.selling_price;
  const previewDiscount = draft.pricing_mode === "inherit" ? product?.discount_percent : draft.discount_percent;
  const price = previewMode === "discount" ? (mrp != null ? Math.round(mrp * (1 - Number(previewDiscount) / 100) * 100) / 100 : null) : previewPrice;
  const discount = previewMode === "price" && mrp && price != null ? Math.round((mrp - price) * 10000 / mrp) / 100 : previewDiscount;
  const patch = (values: Partial<typeof draft>) => setDraft((previous) => ({...previous,...values}));
  const createHsn = async () => {
    setSaving(true); setError("");
    try {
      if (!/^(?:\d{4}|\d{6}|\d{8})$/.test(newHsn.code) || !newHsn.description.trim() ||
          newHsn.gst_rate.trim() === "" || !Number.isFinite(Number(newHsn.gst_rate)) ||
          Number(newHsn.gst_rate) < 0 || Number(newHsn.gst_rate) > 100) {
        throw new Error("Enter a 4, 6 or 8 digit HSN/SAC, description and GST rate between 0 and 100.");
      }
      const master = await api.createHsnMaster({ code: newHsn.code, description: newHsn.description.trim(), gst_rate: Number(newHsn.gst_rate), is_active: true });
      setCreatedHsn(previous => [...previous, master]);
      patch({ hsn_code: master.code });
      setShowNewHsn(false);
      setNewHsn({ code: "", description: "", gst_rate: "" });
      window.dispatchEvent(new Event("hsn-master-updated"));
    } catch (failure) { setError(failure instanceof Error ? failure.message : "Unable to create HSN/SAC."); }
    finally { setSaving(false); }
  };
  const submit = async (event: FormEvent) => {
    event.preventDefault(); setSaving(true); setError("");
    try {
      const entries = attributes.filter(([key,value]) => key.trim() || value.trim());
      if (entries.some(([key]) => !key.trim()) || new Set(entries.map(([key])=>key.trim())).size !== entries.length) throw new Error("Custom attributes need unique, non-empty names.");
      const item = itemPayload({...draft, attributes:Object.fromEntries(entries.map(([key,value])=>[key.trim(),value.trim()]))});
      const lookupIds = { brand_id: draft.brand_id, category_id: draft.category_id };
      let categoryIds = draft.category_ids || [];
      if (!variantMode) {
        for (const [kind, field] of [["brands", "brand_id"], ["categories", "category_id"]] as const) {
          const name = lookupNames[kind].trim();
          const existing = lookupOptions[kind].find(entry => entry.name.toLowerCase() === name.toLowerCase());
          let id = !name ? draft[field] || null : existing?.id || draft[field];
          if (name && !id) {
            const created = kind === "brands" && brandDescription.trim()
              ? await api.inventoryCreateLookup(kind, name, { description: brandDescription.trim(), is_active: true })
              : await api.inventoryCreateLookup(kind, name);
            id = created.id;
            setCreatedLookups(previous => ({ ...previous, [kind]: [...previous[kind], created] }));
          }
          lookupIds[field] = id || null;
          patch({ [field]: lookupIds[field] });
        }
        categoryIds = [...new Set([...(lookupIds.category_id ? [lookupIds.category_id] : []), ...categoryIds])];
        lookupIds.category_id = lookupIds.category_id || categoryIds[0] || null;
        patch({ category_id: lookupIds.category_id, category_ids: categoryIds });
      }
      const result = variantMode && product
        ? await api.inventorySaveVariant(product.id,{...item,image_url:draft.image_url,variant_name:draft.variant_name.trim() || [draft.size,draft.colour].filter(Boolean).join(" / ")},variant?.id)
        : await api.inventorySaveProduct({...draft,...item,...lookupIds,category_ids:categoryIds,image_urls:[...new Set([draft.image_url,...gallery.split(/\r?\n/)].filter((value):value is string=>!!value?.trim()).map(value=>value.trim()))], variant_name:undefined} as InventoryProductInput,product?.id);
      clearDrafts(draftKey);
      onSaved(result);
    } catch (failure) { setError(failure instanceof Error ? failure.message : "Unable to save product."); }
    finally { setSaving(false); }
  };
  const imageUpload = async (file?:File) => {
    if (!file) return;
    setImageBusy(true);setError("");
    try {
      if (!['image/png','image/jpeg','image/webp'].includes(file.type) || file.size>1024*1024) throw new Error("Use a PNG, JPEG or WebP image under 1 MB.");
      const data = await new Promise<string>((resolve,reject)=>{const reader=new FileReader();reader.onload=()=>resolve(String(reader.result));reader.onerror=()=>reject(new Error("Unable to read image."));reader.readAsDataURL(file);});
      patch({image_url:data});
    } catch(failure){setError(failure instanceof Error?failure.message:"Unable to upload image.");}
    finally{setImageBusy(false);}
  };
  const draftImages = [...new Set([draft.image_url, ...gallery.split(/\r?\n/)].map(value => value?.trim()).filter((value): value is string => !!value))];
  const fixImage = async (imageUrl: string) => {
    if (!product) return;
    setFixingImage(imageUrl); setError(""); setImageNotice("");
    try {
      const result = await api.inventoryEnhanceImage(product.id, imageUrl);
      const swap = (value: string) => value.trim() === imageUrl ? result.image_url : value;
      if (draft.image_url === imageUrl) patch({ image_url: result.image_url });
      setGallery(previous => previous.split(/\r?\n/).map(swap).join("\n"));
      setSavedImages({
        urls: new Set([result.product.image_url, ...(result.product.image_urls || "").split("|")].filter((value): value is string => !!value)),
        originals: result.product.image_originals || {},
      });
      setImageNotice(result.ai_models
        ? "Image fixed with the AI photo models: background removed, upscaled and cleaned. The original upload is kept."
        : "Image cleaned up (trim, tone and sharpen). AI background removal is off on this server (TENALI_IMAGE_AI); the original upload is kept.");
    } catch (failure) { setError(failure instanceof Error ? failure.message : "Unable to fix the image."); }
    finally { setFixingImage(""); }
  };
  return <section className="inventory-editor" aria-label={variantMode ? "Variant editor" : "Product editor"}>
    <div className="inventory-section-head"><h2>{variantMode ? variant ? "Edit Variant" : "Add Variant" : product ? "Edit Product" : "Add Product"}</h2><button className="ops-link-btn" type="button" title="Close editor" aria-label="Close product editor" disabled={saving} onClick={() => { clearDrafts(draftKey); onClose(); }}><X size={18}/></button></div>
    {error?<FloatingAlert>{error}</FloatingAlert>:null}
    {cropImage ? <ImageCropEditor source={cropImage} label={variantMode ? "variant image" : "product image"}
      onClose={() => setCropImage(null)} onApply={image => {
        patch({ image_url: draft.image_url === cropImage || !draft.image_url ? image : draft.image_url });
        setGallery(previous => previous.split(/\r?\n/).map(url => url.trim() === cropImage ? image : url).join("\n"));
      }} /> : null}
    <form className="ops-form" onSubmit={submit}><fieldset disabled={saving} className="inventory-fields">
      <label>{variantMode?"Variant Name":"Product Name"}<input required={!variantMode} maxLength={200} value={variantMode?draft.variant_name:draft.name} onChange={event=>patch(variantMode?{variant_name:event.target.value}:{name:event.target.value})}/></label>
      <label>Item Name<input maxLength={200} value={draft.item_name||""} onChange={event=>patch({item_name:event.target.value})}/></label>
      <label>SKU<input maxLength={100} value={draft.sku||""} onChange={event=>patch({sku:event.target.value})}/></label>
      {!variantMode?<label>What is this item for?<select value={draft.inventory_purpose||"for_sale"}
        onChange={event=>patch(event.target.value==="own_use"
          ?{inventory_purpose:"own_use",catalog_visible:false,best_seller:false,sru_special:false}
          :{inventory_purpose:"for_sale"})}>
        <option value="for_sale">For sale to customers</option>
        <option value="own_use">For our own use (furniture, tools, supplies) — not sold</option>
      </select><small>Own-use items are still counted in each store's stock so you know what you have, but they
        cannot be billed and never show on the website.</small></label>:null}
      {!variantMode?<div className="inventory-wide inventory-chip-group" role="group" aria-label="Product labels">
        <strong>Product labels</strong>
        <div className="inventory-chips">
          {[...tagOptions, ...(draft.tags || []).filter(tag=>!tagOptions.some(option=>option.toLocaleLowerCase()===tag.toLocaleLowerCase()))].map(tag=>{
            const checked = (draft.tags || []).some(selected=>selected.toLocaleLowerCase()===tag.toLocaleLowerCase());
            return <label key={tag.toLocaleLowerCase()} className="inventory-chip"><input type="checkbox" checked={checked}
              onChange={event=>{
                const current = draft.tags || [];
                if (event.target.checked && current.length >= 30) { setError("Select at most 30 product labels."); return; }
                setError(""); patch({tags: event.target.checked ? [...current, tag] : current.filter(selected=>selected.toLocaleLowerCase()!==tag.toLocaleLowerCase())});
              }} />{tag}</label>;
          })}
          {!tagOptions.length && !(draft.tags || []).length ? <span className="ops-copy-note">No labels yet.</span> : null}
        </div>
        <div className="inventory-inline-add">
          <input aria-label="New label" placeholder="New label, e.g. Festive" maxLength={80} value={newTag} onChange={event=>setNewTag(event.target.value)} />
          <button type="button" className="btn light" disabled={!newTag.trim() || (draft.tags || []).length >= 30}
            onClick={()=>{
              const name = newTag.trim();
              const existing = tagOptions.find(tag=>tag.toLocaleLowerCase()===name.toLocaleLowerCase()) || name;
              if (!(draft.tags || []).some(tag=>tag.toLocaleLowerCase()===existing.toLocaleLowerCase())) patch({tags:[...(draft.tags || []), existing]});
              setNewTag("");
            }}>Add label</button>
        </div>
        <small>Tick up to 30 labels. New labels are created when the product is saved. In Storefront Design a label can become a home page section (like “Best seller”) and a menu link.</small>
      </div>:null}
      {!variantMode?<>{([["brands", "brand_id", "Brand"], ["categories", "category_id", "Category"]] as const).map(([kind, field, label]) =>
        <label key={kind}>{label}<input list={`${draftKey}${kind}`} maxLength={150} value={lookupNames[kind]}
          placeholder={`Select or type a new ${label.toLowerCase()}`} onChange={event => {
            const name = event.target.value;
            if (kind === "brands" && name.trim().toLowerCase() !== lookupNames.brands.trim().toLowerCase()) setBrandDescription("");
            setLookupNames(previous => ({ ...previous, [kind]: name }));
            const id = lookupOptions[kind].find(entry => entry.name.toLowerCase() === name.trim().toLowerCase())?.id || null;
            patch(kind === "categories" ? { category_id: id, category_ids: id
              ? [...new Set([id, ...(draft.category_ids || [])])]
              : (draft.category_ids || []).filter(category => category !== draft.category_id) }
              : { [field]: id });
          }} /><datalist id={`${draftKey}${kind}`}>{lookupOptions[kind].map(entry => <option key={entry.id} value={entry.name}/>)}</datalist>
          <small>New {label.toLowerCase()} names are created when you save the product.</small></label>)}
        <div className="inventory-field-with-action">
          <label>HSN / SAC{gstRegistered && !product ? " (required)" : ""}<select required={gstRegistered && !product} value={draft.hsn_code||""} onChange={event=>patch({hsn_code:event.target.value||null})}><option value="">Not set</option>{draft.hsn_code&&!hsnOptions.some(item=>item.code===draft.hsn_code)?<option value={draft.hsn_code}>{draft.hsn_code} (inactive)</option>:null}{hsnOptions.map(item=><option key={item.id} value={item.code}>{item.code} - {item.description} ({item.gst_rate}%)</option>)}</select></label>
          <button type="button" className="ops-link-btn" onClick={()=>setShowNewHsn(!showNewHsn)}>{showNewHsn ? "Cancel new HSN / SAC" : "+ Create HSN / SAC"}</button>
        </div>
        {lookupNames.brands.trim() && !lookupOptions.brands.some(entry => entry.name.toLowerCase() === lookupNames.brands.trim().toLowerCase()) && !draft.brand_id ?
          <label className="inventory-wide">New brand description (optional)<textarea rows={2} maxLength={2000} value={brandDescription} onChange={event=>setBrandDescription(event.target.value)}/></label> : null}
        {showNewHsn ? <div className="inventory-wide inventory-inline-form">
          <label>HSN / SAC code<input inputMode="numeric" maxLength={8} value={newHsn.code} onChange={event=>setNewHsn({...newHsn,code:event.target.value})}/></label>
          <label>Description<input maxLength={300} value={newHsn.description} onChange={event=>setNewHsn({...newHsn,description:event.target.value})}/></label>
          <label>GST rate (%)<input type="number" min="0" max="100" step="0.01" value={newHsn.gst_rate} onChange={event=>setNewHsn({...newHsn,gst_rate:event.target.value})}/></label>
          <button type="button" className="btn light" onClick={()=>void createHsn()}>Create and select</button>
        </div> : null}
        <div className="inventory-wide inventory-chip-group" role="group" aria-label="Additional categories">
          <strong>Additional categories</strong>
          <div className="inventory-chips">
            {[...(draft.category_ids || []).filter(id=>!lookupOptions.categories.some(entry=>entry.id===id)).map(id=>({ id, name: `${id} (inactive)` })),
              ...lookupOptions.categories].map(entry=>{
              const current = draft.category_ids || [];
              return <label key={entry.id} className="inventory-chip"><input type="checkbox" checked={current.includes(entry.id)}
                onChange={event=>{
                  const ids = event.target.checked ? [...current, entry.id] : current.filter(id=>id!==entry.id);
                  if (ids.length > 30) { setError("Select at most 30 categories."); return; }
                  const primary = ids.includes(draft.category_id || "") ? draft.category_id : ids[0] || null;
                  setError(""); patch({ category_id: primary, category_ids: ids });
                  setLookupNames(previous => ({ ...previous, categories: lookupOptions.categories.find(item=>item.id===primary)?.name || "" }));
                }} />{entry.name}{entry.id === draft.category_id ? " (main)" : ""}</label>;
            })}
            {!lookupOptions.categories.length ? <span className="ops-copy-note">No categories yet. Type one in Category above.</span> : null}
          </div>
          <small>Tick every category this product should also appear under. The Category above is the main one.</small>
        </div></>:null}
      <label>Size<input maxLength={100} value={draft.size||""} onChange={event=>patch({size:event.target.value})}/></label>
      <label>Colour<input maxLength={100} value={draft.colour||""} onChange={event=>patch({colour:event.target.value})}/></label>
      {([["weight","Weight (kg)"],["height","Height (cm)"],["width","Width (cm)"],["length","Length (cm)"]] as const).map(([key,label])=><label key={key}>{label}<input type="number" min="0" step="0.001" value={draft[key]??""} onChange={event=>patch({[key]:event.target.value===""?null:Number(event.target.value)})}/></label>)}
      <label className="inventory-wide">Description<textarea rows={3} maxLength={6000} value={draft.description||""} onChange={event=>patch({description:event.target.value})}/></label>
      <PartySelect parties={offers.filter(offer => offer.is_active && offer.vendor_active).map(offer => ({
        id: offer.vendor_id, legal_name: offer.vendor_name,
        phone: lookups.vendors.find(vendor => vendor.id === offer.vendor_id)?.phone,
        email: lookups.vendors.find(vendor => vendor.id === offer.vendor_id)?.email,
      }))} value={draft.preferred_vendor_id || ""} label="Preferred supplier"
        placeholder={variantMode ? "Use parent preference" : "Not selected"} onChange={id => patch({ preferred_vendor_id: id || null })}
        emptyHint="Only suppliers mapped to this product can be preferred. Map one first in the Supplier Offers tab (Map Supplier)." />
      <label>Pricing Rule<select value={draft.pricing_mode} onChange={event=>patch({pricing_mode:event.target.value as InventoryItemInput['pricing_mode'],selling_price:price??null,discount_percent:Number(discount||0)})}>{variantMode?<option value="inherit">Use parent pricing</option>:null}<option value="price">Keep catalog price</option><option value="discount">Keep discount %</option></select></label>
      <label>Catalog Price (INR)<input type="number" min="0" step="0.01" disabled={draft.pricing_mode==="inherit"} value={price??""} onChange={event=>patch({pricing_mode:"price",selling_price:event.target.value===""?null:Number(event.target.value)})}/></label>
      <label>Discount %<input type="number" min="0" max="100" step="0.01" disabled={draft.pricing_mode==="inherit"} value={discount??""} onChange={event=>patch({pricing_mode:"discount",discount_percent:Number(event.target.value)})}/></label>
      <div className="inventory-price-reference"><span>Preferred supplier MRP</span><strong>{inventoryMoney(mrp)}</strong><span>Buying price</span><strong>{inventoryMoney(buyingPrice)}</strong></div>
      <label className="inventory-check"><input type="checkbox" checked={draft.is_active} onChange={event=>patch({is_active:event.target.checked})}/>Active</label>
      {variantMode ? <div className="inventory-wide">
        <label>Variant Image URL / Asset Path<input aria-label="Variant image URL or asset path" value={draft.image_url?.startsWith('data:')?"":draft.image_url||""} placeholder={draft.image_url?.startsWith('data:')?"Uploaded image":"https://example.com/image.jpg"} onChange={event=>patch({image_url:event.target.value||null})}/></label>
        <label>Variant image<input type="file" accept="image/png,image/jpeg,image/webp" onChange={event=>{void imageUpload(event.target.files?.[0]);event.target.value="";}} /></label>
        <p className="social-caption">{draft.image_url ? "This variant uses its own image." : "Using the main product image. Upload a photo to replace it for this variant."} Recommended 1000 x 1000 px; PNG, JPEG or WebP up to 1 MB. Fits without stretching.</p>
        {(draft.image_url || parentImage) ? <img className="inventory-image-preview" src={toAssetUrl(draft.image_url || parentImage || "")} alt={draft.image_url ? "Variant image preview" : "Main product image preview"} /> : null}
        {draft.image_url ? <button className="ops-link-btn" type="button" onClick={()=>patch({image_url:null})}>Use main product image</button> : null}
        {variant?.image_original_url && draft.image_url === variant.image_url ? <a className="social-caption" href={variant.image_original_url} target="_blank" rel="noreferrer">View original upload</a> : null}
      </div> : null}
      {!variantMode?<><label>Product image background<select value={draft.image_background || "#ffffff"} onChange={event=>patch({image_background:event.target.value})}>
        {![null, undefined, "#ffffff", "#000000", "#f5f5dc", "#fffff0", "#add8e6", "#d3d3d3"].includes(draft.image_background) ? <option value={draft.image_background || "#ffffff"}>Custom saved colour</option> : null}
        <option value="#ffffff">White</option><option value="#000000">Black</option><option value="#f5f5dc">Beige</option><option value="#fffff0">Ivory</option><option value="#add8e6">Light blue</option><option value="#d3d3d3">Light grey</option>
        </select>
        <small>Saved with the product. A non-white background requires a transparent photo or AI background removal. Existing uploaded photos are re-rendered on save; external image links must be uploaded first.</small></label>
        <label>Primary Image URL / Asset Path<input aria-label="Primary image URL or asset path" value={draft.image_url?.startsWith('data:')?"":draft.image_url||""} placeholder={draft.image_url?.startsWith('data:')?"Uploaded image":""} onChange={event=>patch({image_url:event.target.value||null})}/></label>
        <label>Product Image<input type="file" accept="image/png,image/jpeg,image/webp" onChange={event=>{void imageUpload(event.target.files?.[0]);event.target.value="";}}/>        {draft.image_url?<img className="inventory-image-preview" src={toAssetUrl(draft.image_url)} alt="Product preview"/>:null}{draft.image_url&&savedImages.originals[draft.image_url]?<a className="social-caption" href={savedImages.originals[draft.image_url]} target="_blank" rel="noreferrer">View original upload</a>:null}<span className="social-caption">On save, uploads are enhanced into a 1000×1000 WebP for the website; the original is kept too. Up to 1 MB.</span></label>
        <label className="inventory-wide">Gallery Image URLs<textarea rows={2} value={gallery} onChange={event=>setGallery(event.target.value)}/></label>
        {product&&draftImages.length?<div className="inventory-wide inventory-image-fixes" aria-label="Fix product images with AI">
          <strong>Fix images with AI</strong>
          <span className="social-caption">Re-runs the AI photo models on a saved image (from its original upload when kept): removes the background, upscales small photos and cleans tone. The website image is replaced right away.</span>
          <ul>{draftImages.map(image => {
            const saved = savedImages.urls.has(image);
            return <li key={image}>
              <img src={toAssetUrl(image)} alt="" loading="lazy"/>
              <button type="button" className="btn light" disabled={!saved || !!fixingImage || imageBusy || (draft.image_background || "#ffffff") !== (product.image_background || "#ffffff")} aria-busy={fixingImage === image || undefined}
                title={saved ? "Fix this image with AI" : "Save the product first, then fix this image"} onClick={() => void fixImage(image)}>
                <Sparkles size={14} aria-hidden="true"/>{fixingImage === image ? "Fixing..." : "Fix with AI"}</button>
              {!saved?<small>Save first</small>:null}
            </li>;
          })}</ul>
          {imageNotice?<p className="social-caption" role="status">{imageNotice}</p>:null}
        </div>:null}
        <label className="inventory-check"><input type="checkbox" checked={draft.catalog_visible} disabled={draft.inventory_purpose==="own_use"} onChange={event=>patch({catalog_visible:event.target.checked})}/>Visible in customer catalog</label>
        <label>Minimum online order quantity<input required type="number" min={1} max={100} step={1} value={draft.minimum_order_quantity} onChange={event=>patch({minimum_order_quantity:Number(event.target.value)})}/><small>Starts the cart at this quantity. Applies separately to each size / colour. Use 1 for no bulk minimum; online checkout supports up to 100 units per item.</small></label>
        <p className="inventory-wide ops-copy-note">To show this product in a home page section (for example “Best seller” or “Specials”), tick or add that label above. Then, in Storefront design, add a section for the label and set the order.</p>
        <label>Catalog Order<input type="number" min="0" max="99999" value={draft.home_order} onChange={event=>patch({home_order:Number(event.target.value)})}/></label></>:null}
      <label className="inventory-check"><input type="checkbox" checked={draft.reorder_enabled} onChange={event=>patch({reorder_enabled:event.target.checked,...(event.target.checked&&draft.reorder_target<draft.reorder_level?{reorder_target:draft.reorder_level}:{})})}/>Reorder alerts enabled</label>
      <label>Reorder At / Below<input type="number" required min="0" step="0.001" value={draft.reorder_level} onChange={event=>{const level=Number(event.target.value);patch(level>0&&!draft.reorder_enabled?{reorder_level:level,reorder_enabled:true,reorder_target:Math.max(draft.reorder_target,level)}:{reorder_level:level});}}/>
        {!draft.reorder_enabled&&draft.reorder_level>0?<small className="inventory-reorder-off">Reorder alerts are off, so no alert is raised at this level. Tick "Reorder alerts enabled".</small>:null}</label>
      <label>Restock Target<input type="number" required min={draft.reorder_enabled?draft.reorder_level:0} step="0.001" value={draft.reorder_target} onChange={event=>patch({reorder_target:Number(event.target.value)})}/></label>
      <label>Reorder Reminder<input type="date" value={draft.reorder_reminder_date||""} onChange={event=>patch({reorder_reminder_date:event.target.value||null})}/></label>
      <div className="inventory-wide inventory-attributes"><h3>Additional Attributes</h3>{attributes.map(([key,value],index)=><div className="inventory-attribute-row" key={index}>
        <input aria-label={`Attribute ${index+1} name`} value={key} maxLength={100} onChange={event=>setAttributes(previous=>previous.map((entry,position)=>position===index?[event.target.value,entry[1]]:entry))}/>
        <input aria-label={`Attribute ${index+1} value`} value={value} maxLength={500} onChange={event=>setAttributes(previous=>previous.map((entry,position)=>position===index?[entry[0],event.target.value]:entry))}/>
        <button className="ops-link-btn" type="button" title="Remove attribute" aria-label={`Remove attribute ${index+1}`} onClick={()=>setAttributes(previous=>previous.filter((_,position)=>position!==index))}><Trash2 size={16}/></button>
      </div>)}<button className="ops-link-btn" type="button" disabled={attributes.length>=40} onClick={()=>setAttributes(previous=>[...previous,["",""]])}><Plus size={16}/> Add Attribute</button></div>
      {(draftImages.length ? draftImages : variantMode && parentImage ? [parentImage] : []).map(image => <figure key={image} className="inventory-card-preview">
        <div style={{ backgroundColor: draft.image_background || product?.image_background || "white" }}>
          <img src={toAssetUrl(image)} alt="Product card preview" />
        </div>
        <figcaption><strong>{variantMode ? draft.variant_name || product?.name : draft.name || "Product"} · Card preview</strong>
          <span>Preferred 1000 x 1000 px. Square frame, full image, no stretching.</span></figcaption>
        <button type="button" className="btn light" onClick={() => setCropImage(image)}>Preview & crop</button>
      </figure>)}
    </fieldset><div className="inventory-actions"><button className="btn" type="submit" disabled={saving||imageBusy}><Save size={16}/>{saving?"Saving...":variantMode?"Save Variant":"Save Product"}</button></div></form>
  </section>;
}

export function VendorOfferEditor({ product, offer, variantId, vendors, onSaved, onClose }: {
  product:InventoryProduct; offer?:InventoryOffer; variantId:string|null; vendors:InventoryLookups['vendors']; onSaved:(product:InventoryProduct)=>void;onClose:()=>void;
}) {
  const draftKey = `inventory.offer.${product.id}.${offer?.id || variantId || "new"}.`;
  const clearDrafts = useClearDrafts();
  const [draft,setDraft]=useDraftState<InventoryOfferInput>(`${draftKey}form`, {vendor_id:offer?.vendor_id||"",variant_id:offer?.variant_id||variantId,mrp:offer?.mrp??null,buying_price:offer?.buying_price??null,
    available_quantity:offer?.available_quantity??0,availability:offer?.availability||"UNKNOWN",lead_time_days:offer?.lead_time_days||0,sku:offer?.sku||null,
    vendor_reference:offer?.vendor_reference||null,vendor_product_url:offer?.vendor_product_url||null,is_active:offer?.is_active??true});
  const [saving,setSaving]=useState(false);const[error,setError]=useState("");
  const patch=(values:Partial<InventoryOfferInput>)=>setDraft(previous=>({...previous,...values}));
  const submit=async(event:FormEvent)=>{event.preventDefault();setSaving(true);setError("");try{const result = await api.inventorySaveOffer(product.id,draft,offer?.id);clearDrafts(draftKey);onSaved(result);}catch(failure){setError(failure instanceof Error?failure.message:"Unable to save supplier offer.");}finally{setSaving(false);}};
  return <section className="inventory-editor" aria-label="Supplier offer editor"><div className="inventory-section-head"><h3>{offer?"Edit Supplier Offer":"Map Supplier to Product"}</h3><button className="ops-link-btn" type="button" aria-label="Close supplier offer" title="Close supplier offer" onClick={() => { clearDrafts(draftKey); onClose(); }}><X size={18}/></button></div>
    {error?<FloatingAlert>{error}</FloatingAlert>:null}<form className="ops-form" onSubmit={submit}><fieldset disabled={saving} className="inventory-fields">
      <PartySelect parties={vendors} value={draft.vendor_id} label="Supplier" required disabled={!!offer}
        onChange={id => patch({ vendor_id: id })} />
      <label>Product / Variant<select disabled={!!offer} value={draft.variant_id||""} onChange={event=>patch({variant_id:event.target.value||null})}><option value="">{product.name} - Base product</option>{product.variants.map(variant=><option value={variant.id} key={variant.id}>{variant.variant_name}</option>)}</select></label>
      <label>Supplier MRP (INR)<input type="number" min="0" step="0.01" value={draft.mrp??""} onChange={event=>patch({mrp:event.target.value===""?null:Number(event.target.value)})}/></label>
      <label>Buying Price (INR)<input type="number" min="0" step="0.01" value={draft.buying_price??""} onChange={event=>patch({buying_price:event.target.value===""?null:Number(event.target.value)})}/></label>
      <label>Supplier Available Quantity<input required type="number" min="0" step="0.001" value={draft.available_quantity} onChange={event=>patch({available_quantity:Number(event.target.value)})}/></label>
      <label>Availability<select value={draft.availability} onChange={event=>patch({availability:event.target.value as InventoryOfferInput['availability']})}>{['UNKNOWN','AVAILABLE','OUT_OF_STOCK','ON_ORDER'].map(value=><option key={value} value={value}>{value.split('_').join(' ')}</option>)}</select></label>
      <label>Lead Time (days)<input required type="number" min="0" max="3650" value={draft.lead_time_days} onChange={event=>patch({lead_time_days:Number(event.target.value)})}/></label>
      <label>Supplier SKU<input maxLength={100} value={draft.sku||""} onChange={event=>patch({sku:event.target.value||null})}/></label>
      <label>Supplier Reference<input maxLength={300} value={draft.vendor_reference||""} onChange={event=>patch({vendor_reference:event.target.value||null})}/></label>
      <label>Supplier Product URL<input maxLength={1000} value={draft.vendor_product_url||""} onChange={event=>patch({vendor_product_url:event.target.value||null})}/></label>
      <label className="inventory-check"><input type="checkbox" checked={draft.is_active} onChange={event=>patch({is_active:event.target.checked})}/>Offer active</label>
    </fieldset><button className="btn" type="submit" disabled={saving}><Save size={16}/>{saving?"Saving...":"Save Supplier Offer"}</button></form></section>;
}
