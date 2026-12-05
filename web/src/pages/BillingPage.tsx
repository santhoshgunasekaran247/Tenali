import { PaginatedTableBody } from "../components/PaginatedTableBody";
import { CursorPagination } from "../components/CursorPagination";
import { FloatingAlert } from "../components/Notifications";
import { useDraftState } from "../features/drafts";
import { FormEvent, useEffect, useState } from "react";
import { Link } from "react-router-dom";
import { Download, Info } from "lucide-react";
import { TaxLinesEditor, newTaxLine as newLine } from "../components/TaxLinesEditor";
import { PortalHomeLink } from "../components/PortalHomeLink";
import { api } from "../api";
import { postingKey } from "../features/postingKey";
import { calculateLineTotals } from "../features/taxTotals";
import { StoreSelect, useStores } from "../features/stores";
import { BillingCustomer } from "../components/BillingCustomer";
import { TestGoodsInvoice } from "../components/TestGoodsInvoice";
import { reissueInvoice } from "../features/invoiceReissue";
import { CancelDocumentDialog } from "../components/CancelDocumentDialog";
import { historyClient } from "../features/historyClient";
import { indiaDateKey } from "../features/workflowDates";
import { usePermission } from "../features/auth";
import { ledgerRequest, ledgerSalesEnabled } from "../features/generalLedger";
import { accountsForPaymentMode, accountsForStore, channelOf, PAYMENT_METHODS } from "../features/moneyAccounts";
import type { InventoryProduct } from "../types";
import type { Account, CompanySetup, HsnMaster, Invoice, InvoiceLineInput, InvoiceReconcileRun, Party, Quotation } from "../types";

type LedgerSaleDefaults = {
  defaults: { mapping_id: string; inventory_account_id: string; cogs_account_id: string } | null;
  ledger_goods_active: boolean;
};

type InvoiceForm = {
  customer_party_id: string;
  invoice_date: string;
  billing_address: string;
  shipping_name: string;
  shipping_address: string;
  place_of_supply: string;
  payment_mode: string;
  account_id: string;
  reference: string;
  due_date: string;
  reminder_date: string;
  amount_received: string;
  notes: string;
  auto_create_receivable: boolean;
};

const EMPTY_FORM: InvoiceForm = {
  customer_party_id: "",
  invoice_date: "",
  billing_address: "",
  shipping_name: "",
  shipping_address: "",
  place_of_supply: "",
  payment_mode: "",
  account_id: "",
  reference: "",
  due_date: "",
  reminder_date: "",
  amount_received: "0",
  notes: "",
  auto_create_receivable: true,
};

const SUPPLY_STATES = [
  "01 - Jammu and Kashmir", "02 - Himachal Pradesh", "03 - Punjab", "04 - Chandigarh",
  "05 - Uttarakhand", "06 - Haryana", "07 - Delhi", "08 - Rajasthan", "09 - Uttar Pradesh",
  "10 - Bihar", "11 - Sikkim", "12 - Arunachal Pradesh", "13 - Nagaland", "14 - Manipur",
  "15 - Mizoram", "16 - Tripura", "17 - Meghalaya", "18 - Assam", "19 - West Bengal",
  "20 - Jharkhand", "21 - Odisha", "22 - Chhattisgarh", "23 - Madhya Pradesh", "24 - Gujarat",
  "26 - Dadra and Nagar Haveli and Daman and Diu", "27 - Maharashtra", "29 - Karnataka",
  "30 - Goa", "31 - Lakshadweep", "32 - Kerala", "33 - Tamil Nadu", "34 - Puducherry",
  "35 - Andaman and Nicobar Islands", "36 - Telangana", "37 - Andhra Pradesh", "38 - Ladakh",
];

type Range = { preset: string; from: string; to: string };
const ALL_TIME: Range = { preset: "all", from: "", to: "" };
function rangeDates(range: Range) {
  if (range.preset === "all") return { from_date: "", to_date: "" };
  if (range.preset === "custom") return { from_date: range.from, to_date: range.to };
  const today = indiaDateKey();
  return { from_date: range.preset === "today" ? today : `${today.slice(0,7)}-01`, to_date: today };
}
function HistoryRange({ label, value, onChange }: { label: string; value: Range; onChange: (value: Range) => void }) {
  return <div className="ops-list-tools"><label>{label} date range <select aria-label={`${label} date range`} value={value.preset} onChange={event=>onChange({...value,preset:event.target.value})}>
    <option value="all">All time</option><option value="today">Today</option><option value="month">This month</option><option value="custom">Custom</option>
  </select></label>{value.preset==="custom"?<>
    <label>From Date<input aria-label={`${label} from date`} type="date" value={value.from} onChange={event=>onChange({...value,from:event.target.value})}/></label>
    <label>To Date<input aria-label={`${label} to date`} type="date" value={value.to} onChange={event=>onChange({...value,to:event.target.value})}/></label>
  </>:null}</div>;
}

export function BillingPage() {
  const salesPermission = usePermission("sales");
  const [cancelTarget, setCancelTarget] = useState<Invoice | null>(null);
  const [reconcilePageSize, setReconcilePageSize] = useState(10);
  const [parties, setParties] = useState<Party[]>([]);
  const [accounts, setAccounts] = useState<Account[]>([]);
  const [company, setCompany] = useState<CompanySetup | null>(null);
  const [inventory,setInventory]=useState<InventoryProduct[]>([]);
  const [requestKey,setRequestKey]=useDraftState("BillingPage.requestKey", postingKey);
  const [hsnMasters, setHsnMasters] = useState<HsnMaster[]>([]);
  const [invoices, setInvoices] = useState<Invoice[]>([]);
  const [invoicePageSize, setInvoicePageSize] = useState(25);
  const [invoiceCursors, setInvoiceCursors] = useState<Array<string | null>>([null]);
  const [invoicePage, setInvoicePage] = useState(0);
  const [invoiceNext, setInvoiceNext] = useState<string | null>(null);
  const [invoiceRange, setInvoiceRange] = useState<Range>(ALL_TIME);
  const [quotations, setQuotations] = useState<Quotation[]>([]);
  const [quotationSize, setQuotationSize] = useState(25);
  const [quotationCursors, setQuotationCursors] = useState<Array<string | null>>([null]);
  const [quotationPage, setQuotationPage] = useState(0);
  const [quotationNext, setQuotationNext] = useState<string | null>(null);
  const [quotationRange, setQuotationRange] = useState<Range>(ALL_TIME);
  const [quotationError, setQuotationError] = useState("");
  const [quotationLoading, setQuotationLoading] = useState(true);
  const [documentKind, setDocumentKind] = useDraftState<"invoice" | "quotation">("BillingPage.documentKind", "invoice");
  const [collectionStatus, setCollectionStatus] = useState("");
  const [form, setForm] = useDraftState<InvoiceForm>("BillingPage.form", EMPTY_FORM);
  const [lines, setLines] = useDraftState<InvoiceLineInput[]>("BillingPage.lines", [newLine()]);
  const [sameShipping, setSameShipping] = useDraftState("BillingPage.sameShipping", true);
  const [pdfBusy, setPdfBusy] = useState<string | null>(null);
  const [reconcileRuns, setReconcileRuns] = useState<InvoiceReconcileRun[]>([]);
  const [reconcileOffset, setReconcileOffset] = useState(0);
  const [reconcileTotal, setReconcileTotal] = useState(0);
  const [reconcileLoading, setReconcileLoading] = useState(true);
  const [reconcileExporting, setReconcileExporting] = useState(false);
  const [loading, setLoading] = useState(true);
  const [invoiceLoading, setInvoiceLoading] = useState(true);
  const [refreshVersion, setRefreshVersion] = useState(0);
  const [referenceErrors, setReferenceErrors] = useState<string[]>([]);
  const [invoiceError, setInvoiceError] = useState("");
  const [reconcileError, setReconcileError] = useState("");
  const [saving, setSaving] = useState(false);
  const [reconciling, setReconciling] = useState(false);
  const [message, setMessage] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const storeContext = useStores();
  const storeAccounts = accountsForStore(accounts, storeContext.selectedId);
  const paymentCandidates = accountsForPaymentMode(storeAccounts, form.payment_mode);
  const selectedPaymentAccount = paymentCandidates.find(account => account.id === form.account_id) || null;
  const choosePaymentMethod = (mode: string) => setForm(prev => {
    if (!mode) return { ...prev, payment_mode: "", account_id: "", amount_received: "0" };
    const account = accountsForPaymentMode(storeAccounts, mode)[0];
    const amount = Number(prev.amount_received) > 0 ? prev.amount_received : total > 0 ? total.toFixed(2) : prev.amount_received;
    return { ...prev, payment_mode: mode, account_id: account?.id || "", amount_received: amount };
  });
  const [saleDefaults, setSaleDefaults] = useState<LedgerSaleDefaults | null>(null);
  const [storeFilter, setStoreFilter] = useState("");
  const { subtotal, gstTotal, total } = calculateLineTotals(company?.gst_registered === false ? lines.map(line => ({ ...line, gst_rate: 0 })) : lines, true);
  const invoiceDates = rangeDates(invoiceRange);
  const quotationDates = rangeDates(quotationRange);
  const invoiceRangeInvalid = invoiceRange.preset === "custom" && (!invoiceRange.from || !invoiceRange.to || invoiceRange.from > invoiceRange.to);
  const quotationRangeInvalid = quotationRange.preset === "custom" && (!quotationRange.from || !quotationRange.to || quotationRange.from > quotationRange.to);

  const exportInvoice = async (invoice: Invoice) => {
    setPdfBusy(invoice.id);
    setError(null);
    try {
      const { downloadInvoicePdf } = await import("../features/invoicePdf");
      await downloadInvoicePdf(invoice);
    } catch (pdfError) {
      setError(pdfError instanceof Error ? pdfError.message : "Unable to generate invoice PDF.");
    } finally {
      setPdfBusy(null);
    }
  };

  const exportQuotation = async (quotation: Quotation) => {
    setPdfBusy(quotation.id); setError(null);
    try {
      const { downloadQuotationPdf } = await import("../features/invoicePdf");
      await downloadQuotationPdf(quotation);
    } catch (failure) {
      setError(failure instanceof Error ? failure.message : "Unable to generate quotation PDF.");
    } finally { setPdfBusy(null); }
  };

  useEffect(() => {
    let active = true;
    setLoading(true);
    setReferenceErrors([]);
    const report = (label: string, failure: unknown) => {
      if (active) setReferenceErrors(previous => [...previous, `${label}: ${failure instanceof Error ? failure.message : "Unable to load data."}`]);
    };
    void Promise.all([
      api.billingCustomers().then(result => { if (active) setParties(result.items.filter(party => party.party_type !== "vendor")); })
        .catch(failure => report("Customers", failure)),
      api.accounts({ active_only: true }).then(result => { if (active) setAccounts(result.items); })
        .catch(failure => report("Accounts", failure)),
      api.hsnMasters().then(result => { if (active) setHsnMasters(result.items); })
        .catch(failure => report("HSN / SAC", failure)),
      api.inventoryProducts().then(result => { if (active) setInventory(result.items); })
        .catch(failure => report("Inventory", failure)),
      api.company().then(result => { if (active) setCompany(result); })
        .catch(failure => report("Company", failure)),
      ledgerSalesEnabled()
        ? ledgerRequest<LedgerSaleDefaults>("/product-sales/defaults")
          .then(result => { if (active) setSaleDefaults(result); })
          .catch(() => { if (active) setSaleDefaults(null); })
        : Promise.resolve(),
    ]).finally(() => { if (active) setLoading(false); });
    return () => { active = false; };
  }, [refreshVersion]);

  useEffect(() => {
    let active = true;
    setInvoiceLoading(true); setInvoiceError(""); setInvoices([]); setInvoiceNext(null);
    if (invoiceRangeInvalid) { setInvoiceLoading(false); return () => { active = false; }; }
    const filters = { collection_status: collectionStatus || undefined, store_id: storeFilter || undefined,
      page_size: invoicePageSize, cursor: invoiceCursors[invoicePage] };
    (invoiceRange.preset === "all" ? api.invoices(filters) : historyClient.invoices({...filters, ...invoiceDates}))
      .then(result => { if (active) { setInvoices(result.items); setInvoiceNext(result.next_cursor || null); } })
      .catch(failure => { if (active) setInvoiceError(failure instanceof Error ? failure.message : "Unable to load invoices."); })
      .finally(() => { if (active) setInvoiceLoading(false); });
    return () => { active = false; };
  }, [collectionStatus, storeFilter, refreshVersion, invoicePageSize, invoiceCursors, invoicePage, invoiceRange, invoiceRangeInvalid]);

  useEffect(() => {
    let active = true;
    setQuotationError(""); setQuotationLoading(true); setQuotations([]); setQuotationNext(null);
    if (quotationRangeInvalid) { setQuotationLoading(false); return () => { active = false; }; }
    (quotationRange.preset === "all" ? api.quotations(storeFilter || undefined, quotationSize, quotationCursors[quotationPage]) :
      historyClient.quotations({store_id:storeFilter, page_size:quotationSize, cursor:quotationCursors[quotationPage], ...quotationDates})).then(result => { if (active) { setQuotations(result.items); setQuotationNext(result.next_cursor || null); } })
      .catch(failure => { if (active) setQuotationError(failure instanceof Error ? failure.message : "Unable to load quotations."); })
      .finally(() => { if (active) setQuotationLoading(false); });
    return () => { active = false; };
  }, [storeFilter, refreshVersion, quotationSize, quotationCursors, quotationPage, quotationRange, quotationRangeInvalid]);

  useEffect(() => {
    let active = true;
    setReconcileError(""); setReconcileLoading(true); setReconcileRuns([]);
    api.invoiceReconcileRuns(reconcilePageSize, reconcileOffset).then(result => {
      if (active) { setReconcileRuns(result.items); setReconcileTotal(result.total); }
    }).catch(failure => { if (active) setReconcileError(failure instanceof Error ? failure.message : "Unable to load reconciliation history."); })
      .finally(() => { if (active) setReconcileLoading(false); });
    return () => { active = false; };
  }, [reconcileOffset, reconcilePageSize, refreshVersion]);

  const submit = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    setSaving(true);
    setError(null);
    setMessage(null);

    try {
      const amountReceived = Number(form.amount_received || 0);

      if (!form.customer_party_id) throw new Error("Select customer party.");
      if (company?.gst_registered !== false && lines.some((line) => !hsnMasters.some((master) => master.code === line.hsn))) {
        throw new Error("Select an active HSN / SAC code for every item.");
      }
      if (![subtotal, gstTotal, total].every(Number.isFinite)) {
        throw new Error("Line amounts are invalid or exceed the supported monetary limit.");
      }
      if (!subtotal || subtotal < 0) throw new Error("Subtotal must be greater than or equal to zero.");
      if (total <= 0) throw new Error("Total must be greater than zero.");
      const common = {
        idempotency_key:requestKey,
        store_id: storeContext.selectedId || undefined,
        customer_party_id: form.customer_party_id,
        reference: form.reference || undefined,
        notes: form.notes || undefined,
        lines,
        billing_address: form.billing_address,
        place_of_supply: form.place_of_supply,
        shipping_name: sameShipping ? undefined : form.shipping_name,
        shipping_address: sameShipping ? undefined : form.shipping_address,
      };
      if (documentKind === "quotation") {
        await api.createQuotation({ ...common, quotation_date: form.invoice_date || undefined });
      } else {
        if (amountReceived < 0) throw new Error("Amount received cannot be negative.");
        if (amountReceived > total) throw new Error("Amount received cannot exceed total.");
        if (amountReceived > 0 && !form.payment_mode) throw new Error("Choose how the customer paid: cash, UPI, card or bank transfer.");
        if (amountReceived > 0 && !form.account_id) throw new Error("This store has no account for that payment method yet. Ask an administrator to add one in Stores & Warehouses.");
        if (form.payment_mode && amountReceived <= 0) throw new Error("Enter the amount received, or choose 'Not paid yet'.");
        const invoice = { ...common, invoice_date: form.invoice_date || undefined, subtotal, gst_total: gstTotal, total,
          payment_mode: form.payment_mode || undefined, account_id: form.account_id || undefined,
          due_date: form.due_date || undefined, reminder_date: form.reminder_date || undefined,
          amount_received: amountReceived, auto_create_receivable: form.auto_create_receivable };
        if (saleDefaults?.ledger_goods_active) {
          if (!saleDefaults.defaults) {
            throw new Error("The books are not ready for product sales yet. Ask the accountant to finish Accounting → Setup (sales defaults).");
          }
          const { mapping_id, inventory_account_id, cogs_account_id } = saleDefaults.defaults;
          await ledgerRequest<unknown>("/product-sales", {
            method: "POST",
            body: JSON.stringify({ invoice, mapping_id, inventory_account_id, cogs_account_id,
              confirmation: "POST SALE AND ISSUE GOODS" }),
          });
        } else {
          await api.createInvoice(invoice);
        }
      }

      setForm(EMPTY_FORM);
      setRequestKey(postingKey());
      setLines([newLine()]);
      setSameShipping(true);
      setMessage(documentKind === "quotation" ? "Quotation saved. No stock, receivable or payment was posted; its PDF is available below." :
          "Invoice posted. PDF is available in the invoice list.");
      setRefreshVersion(previous => previous + 1);
    } catch (saveError) {
      setError(saveError instanceof Error ? saveError.message : `Unable to create ${documentKind}.`);
    } finally {
      setSaving(false);
    }
  };

  const reconcileInvoices = async () => {
    setReconciling(true);
    setError(null);
    setMessage(null);
    try {
      const result = await api.reconcileInvoices("operations_user");
      setMessage(`Reconciliation complete. Healed ${result.healed_count} invoice records.`);
      setRefreshVersion(previous => previous + 1);
    } catch (reconcileError) {
      setError(
        reconcileError instanceof Error ? reconcileError.message : "Unable to reconcile invoices."
      );
    } finally {
      setReconciling(false);
    }
  };

  const exportReconcileRunsCsv = async () => {
    setReconcileExporting(true); setError(null); setMessage(null);
    try {
    const blob = await historyClient.reconcileCsv();
    const url = URL.createObjectURL(blob);
    const link = document.createElement("a");
    link.href = url;
    link.download = `billing_reconcile_runs_${new Date().toISOString().slice(0, 10)}.csv`;
    document.body.appendChild(link);
    link.click();
    document.body.removeChild(link);
    URL.revokeObjectURL(url);
    setMessage("Reconcile audit CSV exported.");
    } catch (failure) {
      setError(failure instanceof Error ? failure.message : "Unable to export reconcile audit.");
    } finally { setReconcileExporting(false); }
  };

  const exportSalesRegisterCsv = () => {
    void (async () => {
      setError(null);
      setMessage(null);
      try {
        const blob = await historyClient.salesRegisterCsv({ ...invoiceDates, all_time: true,
          store_id: storeFilter, collection_status: collectionStatus });
        const url = URL.createObjectURL(blob);
        const link = document.createElement("a");
        link.href = url;
        link.download = `sales_register_${new Date().toISOString().slice(0, 10)}.csv`;
        document.body.appendChild(link);
        link.click();
        document.body.removeChild(link);
        URL.revokeObjectURL(url);
        setMessage("Sales register exported.");
      } catch (exportError) {
        setError(exportError instanceof Error ? exportError.message : "Unable to export sales register.");
      }
    })();
  };

  return (
    <div className="ops-page billing-page">
      <section className="ops-hero">
        <PortalHomeLink />
        <p className="eyebrow">Operations</p>
        <h1>Sales &amp; Quotations</h1>
        <p>
          Make a bill for a customer, or a quotation (price estimate) that does not change stock or money. Anything unpaid is added to
          customers who owe you.
        </p>
      </section>

      <TestGoodsInvoice customers={parties} products={inventory} stores={storeContext.stores}
        supplyStates={SUPPLY_STATES} onInvoiceChange={() => setRefreshVersion(previous => previous + 1)} />

      <section className="ops-grid billing-layout">
        <article className="ops-card billing-create-card">
          <div className="ops-card-head">
            <h2>Create {documentKind === "invoice" ? "Invoice" : "Quotation"}</h2>
          </div>

          {error ? <FloatingAlert>{error}</FloatingAlert> : null}
          {loading ? <p role="status">Loading invoice data...</p> : null}
          {referenceErrors.map((failure, index) => <FloatingAlert key={index}>{failure}</FloatingAlert>)}
          {storeContext.error ? <FloatingAlert>{storeContext.error}</FloatingAlert> : null}
          {referenceErrors.length || storeContext.error ? <button className="ops-link-btn" type="button" disabled={loading} onClick={() => { setRefreshVersion(previous => previous + 1); void storeContext.reload(); }}>Retry loading invoice data</button> : null}
          {message ? <FloatingAlert tone="success">{message}</FloatingAlert> : null}
          {company && company.gst_registered !== false && (!company.address?.trim() || !/^\d{2}[A-Z0-9]{13}$/.test((company.gst_number || "").trim())) ? (
            <p className="ops-error" role="status">
              Itemized invoices require a company address and a valid 15-character GSTIN.
              Update your real details in <Link to="/portal/company#company-profile">Company Setup</Link>, or mark the business as not GST-registered there.
            </p>
          ) : null}
          {company && company.gst_registered === false ? (
            <p className="ops-copy-note" role="status">This business is not GST-registered: invoices are issued as Bills of Supply with no GST.</p>
          ) : null}

          {!salesPermission.create ? <p className="ops-copy-note" role="status">Your role can look at invoices but cannot create new ones.</p> : null}
          <form className="ops-form" onSubmit={submit} hidden={!salesPermission.create}>
            <StoreSelect value={storeContext.selectedId} stores={storeContext.stockStores} label="Step 1 · Which store is selling?"
              onChange={id => { storeContext.setSelectedId(id); setForm(prev => ({ ...prev, account_id: accountsForPaymentMode(accountsForStore(accounts, id), prev.payment_mode)[0]?.id || "" })); }} />
            <p className="ops-copy-note">The payment goes into this store's own cash drawer, UPI or card machine automatically (or a company account if the store has none).</p>
            <label>Document type
              <select value={documentKind} disabled={saving} onChange={event => setDocumentKind(event.target.value as "invoice" | "quotation")}>
                <option value="invoice">Sales invoice</option><option value="quotation">Quotation</option>
              </select>
            </label>
            {documentKind === "quotation" ? <p className="ops-copy-note">A quotation is an offer, not a tax invoice. It does not change stock, accounts or receivables.</p> : null}
            {documentKind === "invoice" && saleDefaults?.ledger_goods_active ? (
              <p className="ops-copy-note">Every invoice here — goods or services — goes into the books automatically: the sale, the GST and, for goods, the stock that left the shop.</p>
            ) : null}
            {documentKind === "invoice" && saleDefaults && !saleDefaults.ledger_goods_active && company?.gst_registered ? (
              <p className="ops-copy-note">GST is worked out and printed on this bill automatically. To have every bill also go into the accounts books, finish the first-day setup (Company Setup → First-day setup).</p>
            ) : null}
            <BillingCustomer parties={parties} value={form.customer_party_id} disabled={saving}
                onChange={(id) =>
                  setForm((prev) => {
                    const customer = parties.find((party) => party.id === id);
                    return {
                      ...prev,
                      customer_party_id: id,
                      billing_address: customer?.address || "",
                      place_of_supply: SUPPLY_STATES.find((state) => state.startsWith(`${customer?.gst_number?.slice(0, 2)} - `)) || "",
                    };
                  })
                }
                onCreated={party => {
                  setParties(previous => [...previous, party]);
                  setForm(previous => ({ ...previous, customer_party_id: party.id, billing_address: party.address || "", place_of_supply: "" }));
                }} />

            <label>
              {documentKind === "quotation" ? "Quotation Date" : "Invoice Date"}
              <input
                type="date"
                value={form.invoice_date}
                onChange={(event) => setForm((prev) => ({ ...prev, invoice_date: event.target.value }))}
              />
            </label>

            <label>
              Bill To Address
              <textarea required rows={3} value={form.billing_address}
                onChange={(event) => setForm((prev) => ({ ...prev, billing_address: event.target.value }))} />
            </label>
            <label>
              Place of Supply
              <select required value={form.place_of_supply}
                onChange={(event) => setForm((prev) => ({ ...prev, place_of_supply: event.target.value }))}>
                <option value="">Select state</option>
                {SUPPLY_STATES.map((state) => <option key={state} value={state}>{state}</option>)}
              </select>
            </label>
            <label className="ops-toggle">
              <input type="checkbox" checked={sameShipping} onChange={(event) => setSameShipping(event.target.checked)} />
              Ship to billing address
            </label>
            {!sameShipping && <>
              <label>
                Ship To Name
                <input required value={form.shipping_name}
                  onChange={(event) => setForm((prev) => ({ ...prev, shipping_name: event.target.value }))} />
              </label>
              <label>
                Ship To Address
                <textarea required rows={3} value={form.shipping_address}
                  onChange={(event) => setForm((prev) => ({ ...prev, shipping_address: event.target.value }))} />
              </label>
            </>}
            <TaxLinesEditor lines={lines} masters={hsnMasters} products={inventory} onChange={setLines} disabled={saving} pricesIncludeGst gstRegistered={company?.gst_registered !== false} />

            {documentKind === "invoice" && <><fieldset className="ops-choice-group" disabled={saving}>
              <legend>How did the customer pay?</legend>
              <div className="ops-choice-row" role="radiogroup" aria-label="How did the customer pay?">
                {PAYMENT_METHODS.map(method => (
                  <label key={method.mode || "none"} className={`ops-choice${(form.payment_mode || "") === method.mode ? " is-selected" : ""}`}>
                    <input type="radio" name="payment_method" value={method.mode}
                      checked={(form.payment_mode || "") === method.mode}
                      onChange={() => choosePaymentMethod(method.mode)} />
                    {method.label}
                  </label>
                ))}
              </div>
            </fieldset>

            {form.payment_mode ? <>
              {paymentCandidates.length > 1 ? <label>
                Which {PAYMENT_METHODS.find(method => method.mode === form.payment_mode)?.label.toLowerCase()} account?
                <select value={form.account_id} onChange={event => setForm(prev => ({ ...prev, account_id: event.target.value }))}>
                  {paymentCandidates.map(account => (
                    <option key={account.id} value={account.id}>
                      {account.nickname}{account.store_id ? "" : " · company"}
                    </option>
                  ))}
                </select>
              </label> : null}
              {selectedPaymentAccount ? <p className="ops-copy-note" role="status">
                Money goes to: <strong>{selectedPaymentAccount.nickname}</strong>{selectedPaymentAccount.store_id ? "" : " (company account)"}. {
                channelOf(selectedPaymentAccount) === "card"
                  ? "The sale is recorded now. The money is kept as 'card payments to be received' until the bank pays it out; the accounts team then records that payout in Accounting → Card & Online Payment Settlements."
                  : channelOf(selectedPaymentAccount) === "bank"
                    ? "The money is counted in this bank account today."
                    : "Settled immediately: the money is counted in this account today."}</p>
                : <p className="ops-error" role="alert">This store has no {PAYMENT_METHODS.find(method => method.mode === form.payment_mode)?.label.toLowerCase()} account yet. Ask an administrator to add one in Stores & Warehouses or Bank Accounts Setup.</p>}
              <label>
                Amount received now
                <input
                  type="number"
                  step="0.01"
                  min="0"
                  value={form.amount_received}
                  onChange={(event) =>
                    setForm((prev) => ({ ...prev, amount_received: event.target.value }))
                  }
                />
              </label>
              {Number(form.amount_received) > 0 && Number(form.amount_received) < total ? <p className="ops-copy-note">
                Part payment: the remaining {(total - Number(form.amount_received)).toFixed(2)} is kept as money the customer still owes.</p> : null}
            </> : <p className="ops-copy-note">Nothing is paid now. The full bill is kept as money the customer owes (Customer Collections).</p>}

            <label>
              Due Date
              <input
                type="date"
                value={form.due_date}
                onChange={(event) => setForm((prev) => ({ ...prev, due_date: event.target.value }))}
              />
            </label>

            <label>
              Reminder Date
              <input
                type="date"
                value={form.reminder_date}
                onChange={(event) =>
                  setForm((prev) => ({ ...prev, reminder_date: event.target.value }))
                }
              />
            </label>
            </>}

            <label>
              Reference
              <input
                value={form.reference}
                onChange={(event) => setForm((prev) => ({ ...prev, reference: event.target.value }))}
              />
            </label>

            <label>
              Notes
              <textarea
                rows={3}
                value={form.notes}
                onChange={(event) => setForm((prev) => ({ ...prev, notes: event.target.value }))}
              />
            </label>

            {documentKind === "invoice" && <label className="ops-toggle">
              <input
                type="checkbox"
                checked={form.auto_create_receivable}
                onChange={(event) =>
                  setForm((prev) => ({ ...prev, auto_create_receivable: event.target.checked }))
                }
              />
              Add the unpaid amount to customers who owe us
            </label>}

            <button className="btn" type="submit" disabled={saving || loading || !!referenceErrors.length || !!storeContext.error || !storeContext.selected || (company?.gst_registered !== false && !hsnMasters.length)}>
              {saving ? "Saving..." : documentKind === "quotation" ? "Save Quotation" : "Post Invoice"}
            </button>
          </form>
        </article>

        <div className="billing-records">
        <article className="ops-card ops-list-card billing-quotations-card" aria-labelledby="billing-quotations-heading">
          <div className="ops-card-head"><h2 id="billing-quotations-heading">Quotations</h2><span className="catalog-count">{quotations.length} records on this page</span></div>
          <HistoryRange label="Quotation" value={quotationRange} onChange={value=>{setQuotationRange(value);setQuotationCursors([null]);setQuotationPage(0);}} />
          {quotationRangeInvalid?<FloatingAlert>Select a valid quotation date range.</FloatingAlert>:null}
          {quotationError ? <FloatingAlert>{quotationError}</FloatingAlert> : null}
          {quotationLoading ? <p role="status">Loading quotations...</p> : null}
          <div className="ops-table-wrap"><table className="ops-table"><thead><tr>
            <th>Quotation #</th><th>Store</th><th>Date</th><th>Customer</th><th>Total</th><th>Actions</th>
          </tr></thead><tbody>
            {quotations.length ? quotations.map(item => <tr key={item.id}>
              <td>{item.quotation_number}</td><td>{item.store_code}</td><td>{item.quotation_date}</td>
              <td>{item.document_data.bill_to.name}</td><td>{Number(item.document_data.total).toFixed(2)}</td>
              <td><button className="ops-link-btn" type="button" disabled={pdfBusy !== null}
                onClick={() => void exportQuotation(item)} aria-label={`Download PDF for ${item.quotation_number}`}>
                <Download size={16} aria-hidden="true" /> {pdfBusy === item.id ? "Generating..." : "PDF"}</button></td>
            </tr>) : !quotationLoading && !quotationError && !quotationRangeInvalid ? <tr><td colSpan={6}>No quotations found.</td></tr> : null}
          </tbody></table></div>
          <CursorPagination size={quotationSize} page={quotationPage} hasNext={!!quotationNext} busy={quotationLoading} onSize={size => { setQuotationSize(size); setQuotationCursors([null]); setQuotationPage(0); }} onPrevious={() => setQuotationPage(page => page - 1)} onNext={() => { if (quotationNext) { setQuotationCursors(previous => [...previous.slice(0, quotationPage + 1), quotationNext]); setQuotationPage(page => page + 1); } }} />
        </article>

        <article className="ops-card ops-list-card billing-invoices-card" aria-labelledby="billing-invoices-heading">
          <div className="ops-card-head">
            <h2 id="billing-invoices-heading">Invoices</h2>
            <span className="catalog-count">{invoices.length} records on this page</span>
          </div>

          <div className="ops-list-tools">
            <label>History store <select aria-label="History store" value={storeFilter} onChange={event => {
              setStoreFilter(event.target.value); setInvoiceCursors([null]); setInvoicePage(0);
              setQuotationCursors([null]); setQuotationPage(0);
            }}><option value="">All stores</option>{storeContext.stores.map(store=><option key={store.id} value={store.id}>{store.code} · {store.name}</option>)}</select></label>
            <select aria-label="Collection status" value={collectionStatus} onChange={(event) => { setCollectionStatus(event.target.value); setInvoiceCursors([null]); setInvoicePage(0); }}>
              <option value="">All Collection Status</option>
              <option value="UNPAID">UNPAID</option>
              <option value="PARTIAL">PARTIAL</option>
              <option value="SETTLED">SETTLED</option>
              <option value="BAD_DEBT">BAD_DEBT</option>
            </select>
            <button className="btn" type="button" onClick={() => void reconcileInvoices()} disabled={reconciling}>
              {reconciling ? "Rechecking..." : "Recheck payment status"}
            </button>
            <button className="btn" type="button" onClick={() => setRefreshVersion(previous => previous + 1)}>
              Refresh
            </button>
            <button className="btn" type="button" disabled={invoiceRangeInvalid} onClick={exportSalesRegisterCsv}>
              Export Sales Register
            </button>
          </div>
          <HistoryRange label="Invoice" value={invoiceRange} onChange={value=>{setInvoiceRange(value);setInvoiceCursors([null]);setInvoicePage(0);}} />
          {invoiceRangeInvalid?<FloatingAlert>Select a valid invoice date range.</FloatingAlert>:null}

          {invoiceLoading ? <p role="status">Loading invoices...</p> : null}
          {invoiceError ? <FloatingAlert>{invoiceError}</FloatingAlert> : null}
          {reconcileError ? <FloatingAlert>{reconcileError}</FloatingAlert> : null}

          <div className="ops-table-wrap">
            <table className="ops-table">
              <thead>
                <tr>
                  <th>Invoice #</th>
                  <th>Store</th>
                  <th>Date</th>
                  <th>Customer</th>
                  <th>Total</th>
                  <th>Received</th>
                  <th>Status</th>
                  <th>Due</th>
                  <th>Actions</th>
                </tr>
              </thead>
              <tbody>
                {invoices.length === 0 ? (
                  <tr>
                    <td colSpan={9}>{invoiceLoading ? "Loading invoices..." : invoiceError ? "Unable to load invoices." : invoiceRangeInvalid ? "Select a valid date range." : "No invoices on this page."}</td>
                  </tr>
                ) : (
                  invoices.map((item) => (
                    <tr key={item.id}>
                      <td>{item.invoice_number}</td>
                      <td>{item.store_code || ""}</td>
                      <td>{item.invoice_date}</td>
                      <td>{item.customer_name}</td>
                      <td>{item.total.toFixed(2)}</td>
                      <td>{item.amount_received.toFixed(2)}</td>
                      <td>{item.status==='CANCELLED'?'CANCELLED':item.collection_status}</td>
                      <td>{item.due_date || "-"}</td>
                      <td className="billing-invoice-actions">
                        <button className="ops-link-btn" type="button"
                          title={item.document_data ? "Download tax invoice PDF" : "Legacy invoice has no saved product details"}
                          aria-label={`Download PDF for ${item.invoice_number}`}
                          disabled={!item.document_data || pdfBusy !== null}
                          onClick={() => void exportInvoice(item)}>
                          <Download size={16} aria-hidden="true" /> {pdfBusy === item.id ? "Generating..." : "PDF"}
                        </button>
                        {item.status!=='CANCELLED' && salesPermission.delete ? (item.amount_received > 0 && (item.test_sales_gst_voucher_id || item.sales_gl_voucher_id)
                          ? <span className="billing-cancel-hint" tabIndex={0}
                            title="To cancel, first refund each payment received against this invoice (the refund must already be paid out), and record it in Accounts."
                            aria-label="Cannot cancel yet: refund each payment received first, then record it in Accounts.">
                            <Info size={14} aria-hidden="true" />Can't cancel</span>
                          : <button type="button" className="ops-link-btn"
                            title={item.amount_received>0?"Cancel this invoice; its receipts become pending refunds":"Cancel this unpaid invoice"}
                            onClick={()=>setCancelTarget(item)}>Cancel Invoice</button>) : null}
                        {item.status==='CANCELLED'&&item.document_data?<button type="button" className="ops-link-btn" title="Start a new invoice with the same customer and items" onClick={()=>{
                          const draft=reissueInvoice(item);
                          setForm({...EMPTY_FORM,...draft.form});setLines(draft.lines.length?draft.lines:[newLine()]);setSameShipping(draft.sameShipping);setRequestKey(postingKey());
                          setError(null);setMessage(`Copied ${item.invoice_number} into a new invoice. Review it and post; it gets a new number.`);window.scrollTo({top:0,behavior:'smooth'});
                        }}>Reissue</button>:null}
                        {item.status!=='CANCELLED'&&(item.collection_status === "UNPAID" ||
                          item.collection_status === "PARTIAL") && (
                          <Link
                            className="ops-link-btn"
                            to={`/portal/receivables?invoice_id=${encodeURIComponent(item.id)}`}
                          >
                            Collect
                          </Link>
                        )}
                      </td>
                    </tr>
                  ))
                )}
              </tbody>
            </table>
          </div>
          <CursorPagination size={invoicePageSize} page={invoicePage} hasNext={!!invoiceNext} busy={invoiceLoading} onSize={size => { setInvoicePageSize(size); setInvoiceCursors([null]); setInvoicePage(0); }} onPrevious={() => setInvoicePage(page => page - 1)} onNext={() => { if (invoiceNext) { setInvoiceCursors(previous => [...previous.slice(0, invoicePage + 1), invoiceNext]); setInvoicePage(page => page + 1); } }} />
          {cancelTarget ? <CancelDocumentDialog kind="invoice" id={cancelTarget.id} number={cancelTarget.invoice_number} paid={Number(cancelTarget.amount_received || 0)}
            ledgerLinked={Boolean(cancelTarget.test_sales_gst_voucher_id || cancelTarget.sales_gl_voucher_id)}
            onClose={() => setCancelTarget(null)}
            onDone={result => { const refunds = result.refunds?.length || 0; setMessage(`${cancelTarget.invoice_number} was cancelled. Its PDF now shows CANCELLED${refunds ? `; ${refunds} refund(s) are pending in Settlements → Refunds` : ""}. Use Reissue for a corrected invoice.`); setCancelTarget(null); setRefreshVersion(previous => previous + 1); }} /> : null}
        </article>

        <article className="ops-card ops-list-card billing-audit-card" aria-labelledby="billing-audit-heading">
          <div className="ops-card-head">
            <h2 id="billing-audit-heading">Payment status checks</h2>
            <span className="catalog-count">{reconcileTotal} runs</span>
          </div>

          <div className="ops-list-tools">
            <label>Rows per page <select value={reconcilePageSize} onChange={event => { setReconcilePageSize(Number(event.target.value)); setReconcileOffset(0); }}>{[10, 25, 50, 100].map(size => <option key={size} value={size}>{size}</option>)}</select></label>
            <button
              className="btn"
              type="button"
              onClick={() => setReconcileOffset((prev) => Math.max(prev - reconcilePageSize, 0))}
              disabled={reconcileLoading || reconcileOffset === 0}
            >
              Prev
            </button>
            <button
              className="btn"
              type="button"
              onClick={() => setReconcileOffset((prev) => prev + reconcilePageSize)}
              disabled={reconcileLoading || !!reconcileError || reconcileOffset + reconcileRuns.length >= reconcileTotal}
            >
              Next
            </button>
            <button className="btn" type="button" disabled={reconcileExporting} onClick={() => void exportReconcileRunsCsv()}>
              Export CSV
            </button>
            <span className="catalog-count">
              Showing {reconcileRuns.length === 0 ? 0 : reconcileOffset + 1}-
              {reconcileOffset + reconcileRuns.length}
            </span>
          </div>

          <div className="ops-table-wrap">
            <table className="ops-table">
              <thead>
                <tr>
                  <th>Run At</th>
                  <th>Healed</th>
                  <th>Triggered By</th>
                </tr>
              </thead>
              <tbody>
                {reconcileLoading || reconcileError || reconcileRuns.length === 0 ? (
                  <tr>
                    <td colSpan={3}>{reconcileLoading ? "Loading reconciliation history..." : reconcileError ? "Unable to load reconciliation history." : "No reconcile runs yet."}</td>
                  </tr>
                ) : (
                  reconcileRuns.map((run) => (
                    <tr key={run.id}>
                      <td>{run.created_at}</td>
                      <td>{run.healed_count}</td>
                      <td>{run.triggered_by || "-"}</td>
                    </tr>
                  ))
                )}
              </tbody>
            </table>
          </div>
        </article>
        </div>
      </section>
    </div>
  );
}
