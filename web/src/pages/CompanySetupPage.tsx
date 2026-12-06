import { FloatingAlert } from "../components/Notifications";
import { useDraftState } from "../features/drafts";
import { FormEvent, useEffect, useState } from "react";
import { Link, useSearchParams } from "react-router-dom";
import { Download, Save, Trash2, Upload } from "lucide-react";
import { PortalHomeLink } from "../components/PortalHomeLink";
import { TransactionDeletionPanel } from "../components/TransactionDeletionPanel";
import { TenantAISettings } from "../components/TenantAISettings";
import { BenefitList, RequestButton, STOREFRONT_BENEFITS, useOpenRequests } from "../components/TenantRequests";
import { FirstDaySetup } from "./SetupWizardPage";
import { useSetupProgress } from "../features/setupProgress";
import { api } from "../api";
import { toAssetUrl } from "../features/catalog/utils";
import { DEFAULT_INVOICE_SETTINGS } from "../features/invoiceSettings";
import { normalizeSiteTheme, setSavedSiteTheme } from "../features/siteTheme";
import { STOREFRONT_COPY_FIELDS, STOREFRONT_COPY_GROUP_LABELS, type StorefrontCopyGroup } from "../features/catalog/storefrontCopyFields";
import { storefrontDisplay } from "../features/catalog/storefrontDisplay";
import { tenantBase } from "../features/tenantTransport";
import type { CompanySetup, CompanyUpdateInput, Invoice, InvoiceSettings, StorefrontDisplay } from "../types";

type AssetInputProps = {
  label: string;
  value?: string | null;
  disabled: boolean;
  onChange: (value: string | null) => void;
  onError: (message: string) => void;
  privateAsset?: boolean;
};

function AssetInput({ label, value, disabled, onChange, onError, privateAsset = false }: AssetInputProps) {
  const upload = async (file?: File) => {
    if (!file) return;
    if (!["image/png", "image/jpeg", "image/webp"].includes(file.type) || file.size > 1024 * 1024) {
      onError("Choose a PNG, JPEG or WebP image under 1 MB.");
      return;
    }
    try {
      const source = await new Promise<string>((resolve, reject) => {
        const reader = new FileReader();
        reader.onload = () => resolve(String(reader.result));
        reader.onerror = () => reject(new Error("Unable to read image."));
        reader.readAsDataURL(file);
      });
      onChange(source);
    } catch (error) {
      onError(error instanceof Error ? error.message : "Unable to read image.");
    }
  };

  return (
    <div className="company-asset">
      <h3>{label}</h3>
      {value ? <img className="company-asset-preview" src={toAssetUrl(value)} alt={`${label} preview`}
        onError={() => onError(`${label} could not be loaded.`)} /> : null}
      <label>
        {label} {privateAsset ? "protected URL" : "URL or Asset Path"}
        <input disabled={disabled} readOnly={privateAsset} value={value?.startsWith("data:") ? "" : value || ""}
          placeholder={value?.startsWith("data:") ? "Selected image - save to upload" : privateAsset ? "Upload a signature image below" : ""}
          onChange={(event) => onChange(event.target.value || null)} />
      </label>
      <div className="company-asset-actions">
        <label className="company-upload">
          <Upload size={16} aria-hidden="true" /> Upload
          <input type="file" accept="image/png,image/jpeg,image/webp" disabled={disabled}
            aria-label={`Upload ${label.toLowerCase()}`}
            onChange={(event) => { void upload(event.target.files?.[0]); event.target.value = ""; }} />
        </label>
        <button className="ops-link-btn" type="button" title={`Remove ${label.toLowerCase()}`}
          aria-label={`Remove ${label.toLowerCase()}`} disabled={disabled || !value} onClick={() => onChange(null)}>
          <Trash2 size={16} aria-hidden="true" />
        </button>
      </div>
      <p className="social-caption">{privateAsset ? "Stored privately in Supabase when you save. Only authorised workspace users can load it." : "Stored in Supabase as a public image URL when you save. PNG, JPEG or WebP, up to 1 MB."}</p>
    </div>
  );
}

export function CompanySetupPage() {
  const progress = useSetupProgress();
  const requests = useOpenRequests();
  const [params, setParams] = useSearchParams();
  const runAgain = params.get("again") === "1";
  const firstDayAvailable = progress.loaded && (!progress.complete || runAgain);
  const requested = params.get("tab") ?? (window.location.hash ? "details" : null);
  const tab: "first-day" | "details" | null = requested === "first-day" || requested === "details" ? requested
    : !progress.loaded ? null : progress.complete ? "details" : "first-day";
  const showTab = (next: "first-day" | "details") => setParams(next === "details" ? { tab: "details" } : { tab: next, ...(runAgain ? { again: "1" } : {}) });
  const [company, setCompany] = useDraftState<CompanySetup | null>("company.profile", null);
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const [previewing, setPreviewing] = useState(false);
  const [error, setError] = useState("");
  const [message, setMessage] = useState("");
  const [socialLinks, setSocialLinks] = useDraftState("company.socialLinks", "");
  useEffect(() => {
    let active = true;
    api.company().then((result) => {
      if (!active) return;
      setSavedSiteTheme(result.site_theme);
      setCompany(previous => previous ? { ...previous, features: result.features } : { ...result, invoice_settings: { ...DEFAULT_INVOICE_SETTINGS, ...result.invoice_settings }, site_theme: normalizeSiteTheme(result.site_theme) });
      if (!company) setSocialLinks(JSON.stringify(result.social_links || {}, null, 2));
    }).catch((failure) => {
      if (active) setError(failure instanceof Error ? failure.message : "Unable to load company.");
    }).finally(() => { if (active) setLoading(false); });
    return () => { active = false; };
  }, []);

  const update = (patch: Partial<CompanyUpdateInput>) => {
    setCompany((previous) => previous ? { ...previous, ...patch } : previous);
    setMessage("");
  };
  const updateInvoice = (patch: Partial<InvoiceSettings>) => {
    setCompany((previous) => previous ? { ...previous, invoice_settings: { ...previous.invoice_settings, ...patch } } : previous);
    setMessage("");
  };
  const updateStorefrontCopy = (group: StorefrontCopyGroup, key: string, value: string) => {
    setCompany((previous) => previous ? {
      ...previous,
      storefront_content: {
        ...previous.storefront_content,
        [group]: { ...previous.storefront_content[group], [key]: value },
      },
    } : previous);
    setMessage("");
  };
  const updateDisplay = (patch: Partial<StorefrontDisplay>) => {
    setCompany((previous) => previous ? {
      ...previous,
      storefront_content: { ...previous.storefront_content, display: { ...storefrontDisplay(previous), ...patch } },
    } : previous);
    setMessage("");
  };
  const save = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    if (!company) return;
    setSaving(true);
    setError("");
    setMessage("");
    try {
      const links: unknown = JSON.parse(socialLinks || "{}");
      if (!links || typeof links !== "object" || Array.isArray(links) || Object.values(links).some((value) => typeof value !== "string")) {
        throw new Error("Social links must be a JSON object with text values.");
      }
      const result = await api.updateCompany({
        company_name: company.company_name,
        nickname: company.nickname || undefined,
        address: company.address || undefined,
        gst_number: company.gst_number || undefined,
        gst_registered: company.gst_registered !== false,
        whatsapp_number: company.whatsapp_number || undefined,
        udyam_number: company.udyam_number || undefined,
        tenant_slug: company.tenant_slug,
        phone: company.phone || undefined,
        email: company.email || undefined,
        website: company.website || undefined,
        logo_url: company.logo_url || undefined,
        social_links: links as Record<string, string>,
        invoice_settings: company.invoice_settings,
        site_theme: company.site_theme,
        storefront_template: company.storefront_template || "current",
        storefront_content: company.storefront_content,
        storefront_enabled: company.features?.storefront.platform_allowed ? company.storefront_enabled !== false : undefined,
        workflow_guidance_enabled: company.workflow_guidance_enabled !== false,
      });
      setSavedSiteTheme(result.site_theme);
      setCompany(result);
      setMessage("Company settings saved.");
      window.dispatchEvent(new Event("company-updated"));
      if (tenantBase() && result.tenant_slug !== company.tenant_slug) {
        window.location.assign(`/c/${result.tenant_slug}/portal/company`);
      }
    } catch (failure) {
      setError(failure instanceof Error ? failure.message : "Unable to save company.");
    } finally { setSaving(false); }
  };
  const preview = async () => {
    if (!company) return;
    setPreviewing(true);
    setError("");
    try {
      const { downloadInvoicePdf } = await import("../features/invoicePdf");
      const { items: masters } = await api.hsnMasters();
      const master = masters[0];
      if (!master) throw new Error("Add an active HSN / SAC code in Operations → HSN / GST before generating a sample invoice.");
      const gstRate = Number(master.gst_rate);
      const gstCents = Math.round(1000 * gstRate);
      const cgstCents = Math.round(gstCents / 2);
      const sampleTotal = 1000 + gstCents / 100;
      const sample: Invoice = {
        id: "preview", company_id: company.id, invoice_number: "SAMPLE-NOT-FOR-ISSUE",
        invoice_date: new Date().toLocaleDateString("en-CA"), customer_party_id: "preview",
        customer_name: "Sample Customer", subtotal: 1000, gst_total: gstCents / 100, total: sampleTotal,
        status: "SAMPLE", collection_status: "UNPAID", amount_received: 0, created_at: "",
        document_data: {
          seller: company,
          bill_to: { name: "Sample Customer", address: "Sample billing address" },
          ship_to: { name: "Sample Customer", address: "Sample shipping address" },
          place_of_supply: company.gst_number?.slice(0, 2) || "Sample", interstate: false,
          subtotal: "1000.00", gst_total: (gstCents / 100).toFixed(2), total: sampleTotal.toFixed(2),
          lines: [{ description: master.description, hsn: master.code, quantity: "1", rate: "1000.00", gst_rate: String(gstRate), taxable: "1000.00", cgst: (cgstCents / 100).toFixed(2), sgst: ((gstCents - cgstCents) / 100).toFixed(2), igst: "0", total: sampleTotal.toFixed(2) }],
        },
      };
      await downloadInvoicePdf(sample);
    } catch (failure) {
      setError(failure instanceof Error ? failure.message : "Unable to preview invoice.");
    } finally { setPreviewing(false); }
  };

  return (
    <main className="ops-page company-setup-page">
      <section className="company-setup-heading">
        <PortalHomeLink />
        <h1>Company Setup</h1>
        {firstDayAvailable
          ? <p className="setup-wizard-intro">Setting up for the first time? Start with the <strong>First-day setup</strong> tab — it walks
            through business details, shops, your products and contacts, what the business already has (cash, bank, stock, dues and loans), owner's money and, with full books, opening the books, in plain words.</p>
          : progress.complete
            ? <p className="setup-wizard-intro">First-day setup is complete. Change business details, invoices and the storefront here.
              Bank accounts, opening balances and ledgers are managed in <Link to="/portal/accounting/bank-accounts">Accounting →
              Bank accounts &amp; opening balances</Link>. <Link to="/portal/company?tab=first-day&again=1">Run first-day setup again</Link></p>
            : null}
      </section>
      {firstDayAvailable || tab === "first-day" ? <nav className="company-setup-tabs" role="tablist" aria-label="Company Setup">
        <button type="button" role="tab" aria-selected={tab === "first-day"} className={tab === "first-day" ? "active" : ""}
          onClick={() => showTab("first-day")}>First-day setup</button>
        <button type="button" role="tab" aria-selected={tab === "details"} className={tab === "details" ? "active" : ""}
          onClick={() => showTab("details")}>Company details</button>
      </nav> : null}
      {tab === "first-day"
        ? progress.complete && !runAgain
          ? <section className="company-setup-section" role="status">
            <h2>✓ Setup complete — you're ready to trade</h2>
            <p><strong>Next:</strong> add your products in <Link to="/portal/inventory">Product Inventory</Link>, record the stock you
              bought in <Link to="/portal/purchases">Purchases</Link>, then make your first bill in <Link to="/portal/billing">Sales
              &amp; Quotations</Link>.</p>
            <p>To change something set up on the first day:</p>
            <ul>
              <li>Business name, address, GST, invoices and storefront: the <Link to="/portal/company?tab=details">Company
                details</Link> tab.</li>
              <li>A new shop or warehouse: <Link to="/portal/stores">Stores &amp; Warehouses</Link> (its cash drawer, UPI and card
                machine accounts and their ledgers are created automatically).</li>
              <li>A new bank account with its opening balance: <Link to="/portal/accounting/bank-accounts">Accounting → Bank accounts
                &amp; opening balances</Link>.</li>
              <li>Loans and their interest: <Link to="/portal/settlements">Accounting → Borrowing &amp; Lending</Link>.</li>
            </ul>
          </section>
          : <FirstDaySetup progress={progress} />
        : null}
      {tab === "details" ? <>
      <nav className="company-setup-nav company-setup-nav-grouped" aria-label="Company settings sections">
        <div className="company-setup-nav-group" role="group" aria-label="Business">
          <span className="company-setup-nav-label">Business</span>
          <a href="#company-profile">Profile &amp; Contact</a>
          <a href="#portal-settings">Portal Settings</a>
          <Link to="/portal/accounting/bank-accounts">Bank Accounts ↗</Link>
        </div>
        <div className="company-setup-nav-group" role="group" aria-label="Online store">
          <span className="company-setup-nav-label">Online store</span>
          <a href="#storefront-copy">Wording</a>
          <a href="#storefront-display">Display</a>
          <Link to="/portal/storefront-design">Design ↗</Link>
          <Link to="/portal/policies">Policies ↗</Link>
        </div>
        <div className="company-setup-nav-group" role="group" aria-label="Invoices">
          <span className="company-setup-nav-label">Invoices</span>
          <a href="#brand-assets">Signature</a>
          <a href="#invoice-wording">Wording</a>
          <a href="#invoice-colours">Colours</a>
        </div>
      </nav>
      {loading ? <p className="company-setup-status">Loading...</p> : null}
      {error ? <FloatingAlert>{error}</FloatingAlert> : null}
      {message ? <FloatingAlert tone="success">{message}</FloatingAlert> : null}
      {company ? <form className="company-setup-form ops-form" onSubmit={save}>
        <fieldset id="company-profile" disabled={saving} className="company-setup-section">
          <legend>Company Details</legend>
          <div className="company-fields">
            <label>Company Name<input required maxLength={200} value={company.company_name} onChange={(event) => update({ company_name: event.target.value })} /></label>
            <label>Display Name<input maxLength={100} value={company.nickname || ""} onChange={(event) => update({ nickname: event.target.value })} /></label>
            <label>Storefront Address<input required minLength={3} maxLength={48} pattern="[a-z0-9](?:[a-z0-9-]{1,46}[a-z0-9])" value={company.tenant_slug} onChange={(event) => update({ tenant_slug: event.target.value.toLowerCase() })} /><span className="access-workspace-url">/c/{company.tenant_slug}</span></label>
            <div className="company-field-wide company-storefront-design-link">
              <strong>Storefront appearance</strong>
              <span>Choose a theme, change colours and images, and arrange homepage sections with a live preview.</span>
              <Link className="btn light" to="/portal/storefront-design">Open Storefront Design</Link>
            </div>
            <label id="storefront-visibility" className="ops-toggle company-field-wide"><input type="checkbox" disabled={!company.features?.storefront.platform_allowed} checked={!!company.features?.storefront.platform_allowed && company.storefront_enabled !== false} aria-describedby="storefront-policy-note" onChange={(event) => update({ storefront_enabled: event.target.checked })} />Storefront open to the public</label>
            {!company.features?.storefront.platform_allowed ? <div className="company-field-wide feature-request-panel" id="storefront-policy-note">
              <p className="ops-copy-note"><strong>The online store is not switched on for this workspace yet.</strong> What it does for you:</p>
              <BenefitList items={STOREFRONT_BENEFITS} />
              <RequestButton kind="enable_storefront" open={requests.open} onSent={requests.reload} light />
            </div> : null}
            {company.storefront_enabled === false ? <p className="ops-copy-note company-field-wide">Storefront is off: visitors see an &quot;unavailable&quot; page and cannot browse products, add to cart, check out or send enquiries. Store policies, shopper order tracking and this Operations Portal keep working. Save to apply.</p> : null}
            <label className="company-field-wide">Registered Address<textarea rows={4} maxLength={2000} value={company.address || ""} onChange={(event) => update({ address: event.target.value })} /></label>
            <label className="ops-toggle"><input type="checkbox" checked={company.gst_registered !== false} onChange={(event) => update({ gst_registered: event.target.checked })} />GST registered for sales documents</label>
            <p className="ops-copy-note">This setting does not determine legal eligibility and does not model composition or other special GST regimes. Confirm your setting and document type with your CA before issuing documents.</p>
            {company.gst_registered === false ? <p className="ops-copy-note">With this setting off, sales documents are issued as Bills of Supply without GST. Purchase bills still record the GST your suppliers charge.</p> : null}
            <label>GSTIN<input pattern="[0-9]{2}[A-Z0-9]{13}" maxLength={15} disabled={company.gst_registered === false} value={company.gst_number || ""} onChange={(event) => update({ gst_number: event.target.value.toUpperCase() })} /></label>
            <label>WhatsApp number (default for all stores)<input placeholder="+919876543210" value={company.whatsapp_number || ""} onChange={(event) => update({ whatsapp_number: event.target.value })} /></label>
            <label>Udyam Number<input maxLength={50} value={company.udyam_number || ""} onChange={(event) => update({ udyam_number: event.target.value })} /></label>
            <label>Phone<input type="tel" maxLength={60} value={company.phone || ""} onChange={(event) => update({ phone: event.target.value })} /></label>
            <label>Email<input type="email" maxLength={254} value={company.email || ""} onChange={(event) => update({ email: event.target.value })} /></label>
            <label>Website<input inputMode="url" maxLength={300} value={company.website || ""} onChange={(event) => update({ website: event.target.value })} /></label>
            <label>Social Links (JSON)<textarea rows={3} value={socialLinks} onChange={(event) => setSocialLinks(event.target.value)} /></label>
          </div>
        </fieldset>
        <section id="storefront-copy" className="company-storefront-copy">
          <h2>Storefront Copy</h2>
          <p>Update customer-facing wording without changing products or company records. Manage product tags in <Link to="/portal/inventory">Product Inventory</Link>; use <Link to="/portal/storefront-design">Storefront Design</Link> to arrange homepage sections and see the storefront update live.</p>
          {(Object.keys(STOREFRONT_COPY_FIELDS) as StorefrontCopyGroup[]).map((group) => (
            <details className="company-copy-group" key={group}>
              <summary>{STOREFRONT_COPY_GROUP_LABELS[group]}</summary>
              <div className="company-fields">
                {STOREFRONT_COPY_FIELDS[group].map(([key, label]) => {
                  const value = company.storefront_content[group][key] || "";
                  const longText = /description|body|note/i.test(key);
                  return <label key={key}>{label}
                    {longText
                      ? <textarea rows={3} maxLength={600} value={value} onChange={(event) => updateStorefrontCopy(group, key, event.target.value)} />
                      : <input maxLength={600} value={value} onChange={(event) => updateStorefrontCopy(group, key, event.target.value)} />}
                  </label>;
                })}
              </div>
            </details>
          ))}
        </section>
        <fieldset id="storefront-display" disabled={saving} className="company-setup-section">
          <legend>Storefront Display</legend>
          <label className="ops-toggle"><input type="checkbox" checked={storefrontDisplay(company).show_bulk_pricing} onChange={(event) => updateDisplay({ show_bulk_pricing: event.target.checked })} />Show the &quot;Better pricing on bulk orders&quot; strip</label>
          <label className="ops-toggle"><input type="checkbox" checked={storefrontDisplay(company).whatsapp_enquiry_enabled} onChange={(event) => updateDisplay({ whatsapp_enquiry_enabled: event.target.checked })} />Show WhatsApp enquiry buttons and links</label>
          <p className="ops-copy-note">Checkout and enquiry actions use your existing WhatsApp and payment setup. Change storefront styling in <Link to="/portal/storefront-design">Storefront Design</Link>.</p>
        </fieldset>
        <fieldset id="portal-settings" disabled={saving} className="company-setup-section">
          <legend>Operations Portal</legend>
          <TenantAISettings />
          <label className="ops-toggle"><input type="checkbox" checked={company.workflow_guidance_enabled !== false} onChange={(event) => update({ workflow_guidance_enabled: event.target.checked })} />Show next-step workflow messages</label>
          <p className="ops-copy-note">After a record is created, cancelled or deleted, or a save fails, a separate &quot;Next step&quot; message suggests what to do next (for example settle a refund, record a payment or reopen a closed period). Applies to everyone in this workspace. Save to apply.</p>
        </fieldset>
        <fieldset id="brand-assets" disabled={saving} className="company-setup-section">
          <legend>Invoice Signature</legend>
          <div className="company-fields">
            <AssetInput label="Signature Image" privateAsset value={company.invoice_settings.signature_image} disabled={saving} onChange={(value) => updateInvoice({ signature_image: value })} onError={setError} />
            <label>Invoice Logo Width (mm)<input type="number" min={25} max={75} required value={company.invoice_settings.logo_width_mm} onChange={(event) => updateInvoice({ logo_width_mm: Number(event.target.value) })} /></label>
            <label>Signature Width (mm)<input type="number" min={15} max={50} required value={company.invoice_settings.signature_width_mm} onChange={(event) => updateInvoice({ signature_width_mm: Number(event.target.value) })} /></label>
          </div>
        </fieldset>
        <fieldset id="invoice-wording" disabled={saving} className="company-setup-section">
          <legend>Invoice Wording</legend>
          <div className="company-fields">
            {([
              ["title", "Invoice Title", 60], ["bill_to_label", "Bill To Label", 60],
              ["ship_to_label", "Ship To Label", 60], ["amount_in_words_label", "Amount in Words Label", 60],
              ["signatory_label", "Signatory Label", 80], ["signatory_name", "Signatory Name", 100],
              ["signatory_designation", "Signatory Designation", 100],
            ] as const).map(([key, label, maxLength]) => (
              <label key={key}>{label}<input maxLength={maxLength} required={!["signatory_name", "signatory_designation"].includes(key)} value={company.invoice_settings[key]}
                onChange={(event) => updateInvoice({ [key]: event.target.value })} /></label>
            ))}
            <label className="company-field-wide">Thank-you Note<textarea rows={3} maxLength={500} value={company.invoice_settings.thank_you_note} onChange={(event) => updateInvoice({ thank_you_note: event.target.value })} /></label>
            <label className="company-field-wide">Footer Text<textarea rows={2} maxLength={240} value={company.invoice_settings.footer_text} onChange={(event) => updateInvoice({ footer_text: event.target.value })} /></label>
          </div>
        </fieldset>
        <fieldset id="invoice-colours" disabled={saving} className="company-setup-section">
          <legend>Invoice Colours</legend>
          <div className="company-colors">
            {([["primary_color", "Primary / Footer"], ["accent_color", "Separator"], ["footer_text_color", "Footer Text"]] as const).map(([key, label]) => (
              <label key={key}>{label}<input type="color" value={company.invoice_settings[key]} onChange={(event) => updateInvoice({ [key]: event.target.value })} /></label>
            ))}
          </div>
        </fieldset>
        <div className="company-setup-actions">
          <button className="btn" type="submit" disabled={saving || previewing}><Save size={16} aria-hidden="true" /> {saving ? "Saving..." : "Save Changes"}</button>
          <button className="btn light" type="button" disabled={saving || previewing} onClick={() => void preview()}><Download size={16} aria-hidden="true" /> {previewing ? "Generating..." : "Sample Invoice PDF"}</button>
        </div>
      </form> : null}
      <TransactionDeletionPanel />
      </> : null}
    </main>
  );
}