import type {
  SimpleReturnableSale,
  SimpleSaleReturn,
  SpendingSummary,
  CancellationResult,
  RefundSettlement,
  RefundSettleInput,
  RefundSummary,
  RefundAsOfSummary,
  OperationsDashboard,
  InventoryAlert, InventoryLookups, InventoryMissingSource, InventoryMovement, InventoryReconciliation, InventoryOfferInput, InventoryProduct, InventoryProductInput, InventoryItemInput,
  Store, StoreInput, StockTransfer, StockTransferInput, PurchaseRequest, PurchaseRequestInput,
  SiteTheme,
  Attachment,
  AttachmentEntity,
  AttachmentInput,
  HsnMaster,
  HsnMasterInput,
  HsnMasterUpdateInput,
  CompanySetup,
  CompanyUpdateInput,
  Account,
  AccountCreateInput,
  CardSettlementInput,
  CardSettlementPending,
  CardSettlementResult,
  AccountListResponse,
  AccountTransaction,
  AccountTransactionCreateInput,
  AccountTransactionListResponse,
  PeriodLock,
  PeriodLockCreateInput,
  PeriodLockListResponse,
  PeriodLockReopenInput,
  AccountTallyResponse,
  AccountUpdateInput,
  AuditJournalPeriod,
  AuditJournalResponse,
  BusinessPaymentCreateInput,
  BusinessPaymentResponse,
  BorrowingEntry,
  BorrowingEntryCreateInput,
  BorrowingListResponse,
  BorrowingSummaryResponse,
  BooksStartPreview,
  BooksStatus,
  LoanSide,
  LoanTerm,
  CatalogHomeResponse,
  CatalogStorefrontPreviewResponse,
  CatalogListResponse,
  StorefrontSection,
  ProductTag,
  CatalogProductResponse,
  Party,
  PartyCreateInput,
  Invoice,
  InvoiceCreateInput,
  Quotation, QuotationCreateInput,
  InvoiceListResponse,
  InvoiceReconcileResponse,
  InvoiceReconcileRunListResponse,
  Purchase,
  PurchaseCreateInput,
  PurchaseListResponse,
  PurchasePaymentCreateInput,
  PurchasePaymentListResponse,
  PurchaseReceiptConfirmInput,
  PartyListResponse,
  PartyUpdateInput,
  Receivable,
  ReceivableCreateInput,
  ReceivableListResponse,
  ReceivablePayment,
  ReceivablePaymentCreateInput,
  TestGstCollectionList,
  ReceivableReminderLogListResponse,
  ReceivableReminderUpdateInput,
  ReceivableStatusUpdateInput,
  TransactionReverseCreateInput,
  TransactionReverseResponse,
  DeletionHistoryItem,
  DeletionKind,
  DeletionPreview,
  DeletionRequest,
  DeletionResult,
} from "./types";

import { tenantFetch } from "./features/tenantTransport";
import { setBooksStatus } from "./features/booksMode";

function rememberBooks(status: BooksStatus) {
  setBooksStatus(status);
  return status;
}

export const API_BASE = "/api";
export type BulkKind = "products" | "variants" | "hsn" | "parties" | "brands" | "categories" | "images" | "purchases";
export type BulkJob = { id: string; kind: BulkKind; processed: number; total: number; success?: number; failures?: number; completed: boolean;
  created_at: string; expires_at: string };
export const API_RESULT_EVENT = "tenali-api-result";
export type ApiResult = { method: string; path: string; ok: boolean; status: number; data?: unknown; message?: string };

// Lets the workflow guide suggest the next step after any create, cancel, delete or failure, without each page wiring it up.
function announce(result: ApiResult) {
  if (result.method === "GET" || typeof window === "undefined" || typeof CustomEvent === "undefined") return;
  window.dispatchEvent(new CustomEvent<ApiResult>(API_RESULT_EVENT, { detail: result }));
}

async function request<T>(path: string, options?: RequestInit): Promise<T> {
  const method = (options?.method || "GET").toUpperCase();
  const response = await tenantFetch(`${API_BASE}${path}`, {
    headers: {
      "Content-Type": "application/json",
      ...(options?.headers || {}),
    },
    ...options,
  });

  if (!response.ok) {
    const body = await response.text();
    let message = body;
    try {
      const parsed: unknown = JSON.parse(body);
      if (parsed && typeof parsed === "object" && "detail" in parsed) {
        const detail: unknown = parsed.detail;
        if (typeof detail === "string") message = detail;
        else if (Array.isArray(detail)) {
          message = detail.map((item: unknown) => {
            if (!item || typeof item !== "object" || !("msg" in item)) return String(item);
            const location = "loc" in item && Array.isArray(item.loc) ? item.loc.join(".") : "";
            return `${location ? `${location}: ` : ""}${String(item.msg)}`;
          }).join("; ");
        }

      }
    } catch (error) {
      if (!(error instanceof SyntaxError)) throw error;
    }
    announce({ method, path, ok: false, status: response.status, message });
    throw new Error(message || `Request failed: ${response.status}`);
  }

  const data = await response.json();
  announce({ method, path, ok: true, status: response.status, data });
  return data;
}

async function bulkFile(path: string, options?: RequestInit) {
  const response = await tenantFetch(`${API_BASE}${path}`, options);
  if (!response.ok) {
    const body = await response.text();
    let message = body;
    try {
      const parsed: unknown = JSON.parse(body);
      if (parsed && typeof parsed === "object" && "detail" in parsed && typeof parsed.detail === "string") message = parsed.detail;
    } catch { /* Response may not be JSON. */ }
    throw new Error(message || `Request failed: ${response.status}`);
  }
  return { blob: await response.blob(), success: response.headers.get("X-Bulk-Success-Count"), failures: response.headers.get("X-Bulk-Failure-Count") };
}

async function bulkJobCounts(job: BulkJob): Promise<BulkJob> {
  if (Number.isInteger(job.success) && Number.isInteger(job.failures)) return job;
  if (!job.processed) return { ...job, success: 0, failures: 0 };
  if (!job.completed) return job;
  // Older API workers omit summary counts, but their result headers contain the real totals.
  const result = await bulkFile(`/bulk/jobs/${job.id}/results`);
  const success = result.success == null ? NaN : Number(result.success);
  const failures = result.failures == null ? NaN : Number(result.failures);
  if (!Number.isInteger(success) || !Number.isInteger(failures) || success < 0 || failures < 0 ||
    success + failures !== job.processed) throw new Error("Import result counts are unavailable. Update the API and refresh saved imports.");
  return { ...job, success, failures };
}

export const api = {
  bulkTemplate: (kind: BulkKind) => bulkFile(`/bulk/templates/${kind}`),
  bulkExport: (kind: BulkKind, ids: string[]) => bulkFile(`/bulk/exports/${kind}`, { method: "POST",
    headers: { "Content-Type": "application/json" }, body: JSON.stringify({ ids }) }),
  bulkJobs: async () => {
    const result = await request<{ items: BulkJob[] }>("/bulk/jobs");
    return { items: await Promise.all(result.items.map(bulkJobCounts)) };
  },
  bulkStart: (kind: BulkKind, file: File, key: string) => request<BulkJob>(`/bulk/jobs/${kind}?${new URLSearchParams({ client_key: key })}`,
    { method: "POST", headers: { "Content-Type": file.name.toLowerCase().endsWith(".zip")
      ? "application/zip" : "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet" }, body: file }).then(bulkJobCounts),
  bulkAdvance: (id: string) => request<BulkJob>(`/bulk/jobs/${id}/advance`, { method: "POST" }).then(bulkJobCounts),
  bulkResults: (id: string) => bulkFile(`/bulk/jobs/${id}/results`),
  bulkDelete: (id: string) => request(`/bulk/jobs/${id}`, { method: "DELETE" }),
  dashboard: (period: { month: string } | { from_date: string; to_date: string }, storeId: string) => request<OperationsDashboard>(`/dashboard?${new URLSearchParams({ ...period, ...(storeId ? { store_id: storeId } : {}) })}`),
  publicCompany:()=>request<import('./features/auth').PublicCompany>('/catalog/company'),
  auditEvents:(from:string,to:string,offset:number,limit=100)=>request<{items:Array<{id:string;action:string;entity_type:string;entity_id:string;created_at:string;old_value:unknown;new_value:unknown;actor_user_id?:string|null}>}>(`/reports/audit-events?offset=${offset}&limit=${limit}${from?`&from_date=${from}`:''}${to?`&to_date=${to}`:''}`),
  reconcileGstr2b:(csv_text:string,from_date:string,to_date:string)=>request<{items:Array<Record<string,string>>;counts:Record<string,number>;limitations:string[];working_paper_only:boolean}>("/reports/gstr2b/reconcile",{method:"POST",body:JSON.stringify({csv_text,from_date,to_date})}),
  inventoryMasterEntries:(kind:string)=>request<{items:Array<{id:string;name:string;code:string;description:string|null;is_active:boolean}>}>(`/inventory/lookups/${kind}`),
  inventoryUpdateMaster:(kind:string,id:string,payload:{name:string;description:string;is_active:boolean})=>request(`/inventory/lookups/${kind}/${encodeURIComponent(id)}`,{method:"PUT",body:JSON.stringify(payload)}),
  cancelInvoice:(id:string,reason:string,reversePayments=false)=>request<CancellationResult>(`/billing/invoices/${encodeURIComponent(id)}/cancel`,{method:"POST",body:JSON.stringify({reason,reverse_payments:reversePayments})}),
  cancelPurchase:(id:string,reason:string,reversePayments=false)=>request<CancellationResult>(`/purchases/${encodeURIComponent(id)}/cancel`,{method:"POST",body:JSON.stringify({reason,reverse_payments:reversePayments})}),
  refunds:(status?:"PENDING"|"SETTLED", pageSize?: number, cursor?: string | null, fromDate?: string, toDate?: string)=>{
    const params = new URLSearchParams();
    if (status) params.set("status", status);
    if (pageSize !== undefined) params.set("page_size", String(pageSize));
    if (cursor) params.set("cursor", cursor);
    if (fromDate) params.set("from_date", fromDate);
    if (toDate) params.set("to_date", toDate);
    return request<{items:RefundSettlement[];summary:RefundSummary;next_cursor?:string|null}>(`/settlements/refunds${params.size ? `?${params}` : ""}`);
  },
  refundSummaryAsOf:(asOf:string)=>request<RefundAsOfSummary>(`/settlements/refunds/as-of?${new URLSearchParams({as_of:asOf})}`),
  settleRefund:(id:string,payload:RefundSettleInput)=>request<{id:string;status:string}>(`/settlements/refunds/${encodeURIComponent(id)}/settle`,{method:"POST",body:JSON.stringify(payload)}),
  deletionPreview: (kind: DeletionKind, id: string | null, cascade = false) => request<DeletionPreview>(`/company/deletions/preview?${new URLSearchParams({ kind, cascade: String(cascade), ...(id ? { id } : {}) })}`),
  deleteTransaction: (payload: DeletionRequest) => request<DeletionResult>("/company/deletions", { method: "POST", body: JSON.stringify(payload) }),
  deletionHistory: (pageSize?: number, cursor?: string | null) => {
    const params = new URLSearchParams();
    if (pageSize !== undefined) params.set("page_size", String(pageSize));
    if (cursor) params.set("cursor", cursor);
    return request<{ items: DeletionHistoryItem[]; next_cursor?: string | null }>(`/company/deletions${params.size ? `?${params}` : ""}`);
  },
  inventoryProducts: () => request<{ items: InventoryProduct[] }>("/inventory/products"),
  inventoryProduct: (id: string) => request<InventoryProduct>(`/inventory/products/${encodeURIComponent(id)}`),
  inventoryProductPage: (pageSize: number, cursor: string | null, search: string, vendorId: string, includeInactive: boolean) => {
    const params = new URLSearchParams({page_size: String(pageSize), search, include_inactive: String(includeInactive)});
    if (cursor) params.set("cursor", cursor);
    if (vendorId) params.set("vendor_id", vendorId);
    return request<{items: InventoryProduct[]; next_cursor: string | null}>(`/inventory/products?${params}`);
  },
  inventoryProductIds: (cursor: string | null, search: string, vendorId: string, includeInactive: boolean) => {
    const params = new URLSearchParams({page_size: "100", search, include_inactive: String(includeInactive), ids_only: "true"});
    if (cursor) params.set("cursor", cursor);
    if (vendorId) params.set("vendor_id", vendorId);
    return request<{items: string[]; next_cursor: string | null}>(`/inventory/products?${params}`);
  },
  inventoryDeleteProduct: (id: string) => request<{deleted: boolean; id: string}>(`/inventory/products/${encodeURIComponent(id)}`, {method: "DELETE"}),
  inventoryConfirmProduct: (id: string) => request<InventoryProduct>(`/inventory/products/${encodeURIComponent(id)}/confirm`, {method: "POST"}),
  inventoryMergeProduct: (id: string, payload: {target_product_id: string; target_variant_id: string | null}) => request<InventoryProduct>(`/inventory/products/${encodeURIComponent(id)}/merge`, {method: "POST", body: JSON.stringify(payload)}),
  inventoryLookups: () => request<InventoryLookups>("/inventory/lookups"),
  inventoryCreateLookup: (kind: "brands" | "categories", name: string, extra?:{description:string;is_active:boolean}) => request<{id: string; name: string; code: string}>(`/inventory/lookups/${kind}`, {method:"POST",body:JSON.stringify({name,...extra})}),
  inventorySaveProduct: (payload: InventoryProductInput, id?: string) => request<InventoryProduct>(`/inventory/products${id ? `/${encodeURIComponent(id)}` : ""}`, {method:id ? "PUT" : "POST",body:JSON.stringify(payload)}),
  inventoryEnhanceImage: (id: string, imageUrl: string) => request<{product: InventoryProduct; image_url: string; ai_models: boolean}>(`/inventory/products/${encodeURIComponent(id)}/images/enhance`, {method:"POST",body:JSON.stringify({image_url:imageUrl})}),
  inventorySaveVariant: (product: string, payload: InventoryItemInput & {variant_name:string; image_url?: string | null}, id?: string) => request<InventoryProduct>(`/inventory/products/${encodeURIComponent(product)}/variants${id ? `/${encodeURIComponent(id)}` : ""}`, {method:id ? "PUT" : "POST",body:JSON.stringify(payload)}),
  inventorySaveOffer: (product: string, payload: InventoryOfferInput, id?: string) => request<InventoryProduct>(`/inventory/products/${encodeURIComponent(product)}/offers${id ? `/${encodeURIComponent(id)}` : ""}`, {method:id ? "PUT" : "POST",body:JSON.stringify(payload)}),
  inventoryBulkMap: (vendor_id: string, product_ids: string[]) => request<{mapped_count:number}>("/inventory/products/vendor-mappings", {method:"POST",body:JSON.stringify({vendor_id,product_ids})}),
  stores: (includeInactive = true) => request<{items:Store[]}>("/stores?include_inactive=" + includeInactive),
  purchaseRequests: (filters: { store_id?: string; status?: string } = {}) => {
    const params = new URLSearchParams(Object.entries(filters).filter(([, value]) => value) as [string, string][]);
    return request<{items:PurchaseRequest[]}>(`/purchases/requests${params.size ? `?${params}` : ""}`);
  },
  createPurchaseRequest: (payload: PurchaseRequestInput) => request<PurchaseRequest>("/purchases/requests", {method: "POST", body: JSON.stringify(payload)}),
  decidePurchaseRequest: (id: string, decision: "approve" | "reject", note?: string) => request<PurchaseRequest>(`/purchases/requests/${encodeURIComponent(id)}/decision`, {method: "POST", body: JSON.stringify({decision, note: note || null})}),
  cancelPurchaseRequest: (id: string) => request<PurchaseRequest>(`/purchases/requests/${encodeURIComponent(id)}/cancel`, {method: "POST"}),
  linkPurchaseRequest: (id: string, purchase_id: string) => request<PurchaseRequest>(`/purchases/requests/${encodeURIComponent(id)}/purchase`, {method: "POST", body: JSON.stringify({purchase_id})}),
  saveStore: (payload: StoreInput, id?: string, createMoneyAccounts = true) => request<Store>(`/stores${id ? `/${encodeURIComponent(id)}` : createMoneyAccounts ? "" : "?create_money_accounts=false"}`, {method: id ? "PUT" : "POST", body: JSON.stringify(payload)}),
  setDefaultStore: (id: string) => request<Store>(`/stores/${encodeURIComponent(id)}/default`, {method: "POST"}),
  stockTransfers: () => request<{items:StockTransfer[]}>("/inventory/transfers"),
  createStockTransfer: (payload: StockTransferInput) => request<StockTransfer>("/inventory/transfers", {method: "POST", body: JSON.stringify(payload)}),
  reverseStockTransfer: (id: string, notes: string) => request<StockTransfer>(`/inventory/transfers/${encodeURIComponent(id)}/reverse`, {method: "POST", body: JSON.stringify({notes})}),
  inventoryAdjustStock: (product: string, payload: {store_id?:string|null;variant_id:string|null;direction:"IN"|"OUT";quantity:number;notes:string;idempotency_key?:string;unit_cost?:number}) => request<InventoryProduct>(`/inventory/products/${encodeURIComponent(product)}/stock`, {method:"POST",body:JSON.stringify(payload)}),
  inventoryMovements: (product: string, pageSize?: number, cursor?: string | null) => {
    const params = new URLSearchParams();
    if (pageSize !== undefined) params.set("page_size", String(pageSize));
    if (cursor) params.set("cursor", cursor);
    const query = params.toString();
    return request<{items:InventoryMovement[]; next_cursor?: string | null}>(`/inventory/products/${encodeURIComponent(product)}/movements${query ? `?${query}` : ""}`);
  },
  inventoryReconciliation: () => request<{items:InventoryReconciliation[]}>("/inventory/reconciliation"),
  inventoryMissingSources: () => request<{items:InventoryMissingSource[]}>("/inventory/reconciliation/missing-sources"),
  inventoryAttributeExternalSource: (movement: string, external_reference: string, notes: string) =>
    request<InventoryMovement>(`/inventory/movements/${encodeURIComponent(movement)}/external-source`, {method:"POST", body: JSON.stringify({external_reference, notes})}),
  inventoryAlerts: () => request<{items:InventoryAlert[]}>("/inventory/alerts"),
  inventoryRemind: (product:string,variant_id:string|null,reminder_date:string) => request<{items:InventoryAlert[]}>(`/inventory/products/${encodeURIComponent(product)}/reminder`, {method:"PUT",body:JSON.stringify({variant_id,reminder_date})}),
  attachments: (entity: AttachmentEntity, id: string) => request<{ items: Attachment[] }>(
    `/documents/${entity}/${encodeURIComponent(id)}`
  ),
  uploadAttachments: (entity: AttachmentEntity, id: string, items: AttachmentInput[]) => request<{ items: Attachment[] }>(
    `/documents/${entity}/${encodeURIComponent(id)}`, { method: "POST", body: JSON.stringify({ items }) }
  ),
  async downloadAttachment(id: string) {
    const response = await tenantFetch(`${API_BASE}/documents/${encodeURIComponent(id)}/download`);
    if (!response.ok) throw new Error(await response.text() || "Unable to download attachment.");
    return response.blob();
  },
  hsnMasters: (filters?: { active_only?: boolean; search?: string }) => {
    const params = new URLSearchParams();
    if (filters?.active_only !== undefined) params.set("active_only", String(filters.active_only));
    if (filters?.search) params.set("search", filters.search);
    return request<{ items: HsnMaster[] }>(`/masters/hsn?${params}`);
  },
  createHsnMaster: (payload: HsnMasterInput) => request<HsnMaster>("/masters/hsn", {
    method: "POST", body: JSON.stringify(payload),
  }),
  updateHsnMaster: (id: string, payload: HsnMasterUpdateInput) => request<HsnMaster>(`/masters/hsn/${encodeURIComponent(id)}`, {
    method: "PUT", body: JSON.stringify(payload),
  }),
  company: () => request<CompanySetup>("/company"),
  updateSiteTheme: (theme: SiteTheme) => request<CompanySetup>("/company/site-theme", {
    method: "PUT", body: JSON.stringify(theme),
  }),
  updateCompany: (payload: CompanyUpdateInput) => request<CompanySetup>("/company", {
    method: "PUT",
    body: JSON.stringify(payload),
  }),
  storefrontSections: async () => (await request<{ sections: StorefrontSection[] }>("/company/storefront-sections")).sections,
  storefrontPreview: () => request<CatalogStorefrontPreviewResponse>("/company/storefront-preview"),
  productTags: async () => (await request<{ tags: ProductTag[] }>("/company/product-tags")).tags,
  saveProductTags: (tags: ProductTag[]) => request<{ tags: ProductTag[] }>("/company/product-tags", {
    method: "PUT",
    body: JSON.stringify({ tags: tags.map(({ code, name, product_ids }) => ({ code, name, product_ids })) }),
  }),
  saveStorefrontSections: (sections: StorefrontSection[]) => request<{ sections: StorefrontSection[] }>("/company/storefront-sections", {
    method: "PUT",
    body: JSON.stringify({ sections: sections.map((section) => ({
      section_key: section.section_key,
      section_type: section.section_type,
      title: section.title,
      eyebrow: section.eyebrow,
      description: section.description,
      image_url: section.image_url,
      sort_order: section.sort_order,
      is_enabled: section.is_enabled,
      configuration: section.configuration,
      product_ids: section.product_ids || [],
      category_ids: section.category_ids || [],
      brand_ids: section.brand_ids || [],
    })) }),
  }),
  home: () => request<CatalogHomeResponse>("/catalog/home"),
  async list(filters?: { brand?: string; category?: string; search?: string; label?: string }) {
    const params = new URLSearchParams();
    if (filters?.brand) params.set("brand", filters.brand);
    if (filters?.category) params.set("category", filters.category);
    if (filters?.search) params.set("search", filters.search);
    if (filters?.label) params.set("label", filters.label);
    const qs = params.toString();
    return request<CatalogListResponse>(`/catalog/list${qs ? `?${qs}` : ""}`);
  },
  product: (productId: string) =>
    request<CatalogProductResponse>(`/catalog/products/${encodeURIComponent(productId)}`),
  async parties(filters?: { search?: string; active_only?: boolean }) {
    const params = new URLSearchParams();
    if (filters?.search) params.set("search", filters.search);
    if (typeof filters?.active_only === "boolean") {
      params.set("active_only", String(filters.active_only));
    }
    const qs = params.toString();
    return request<PartyListResponse>(`/parties${qs ? `?${qs}` : ""}`);
  },
  createParty(payload: PartyCreateInput) {
    return request<Party>("/parties", {
      method: "POST",
      body: JSON.stringify(payload),
    });
  },
  billingCustomers() {
    return request<PartyListResponse>("/billing/customers");
  },
  createBillingCustomer(payload: PartyCreateInput) {
    return request<Party>("/billing/customers", { method: "POST", body: JSON.stringify(payload) });
  },
  updateParty(partyId: string, payload: PartyUpdateInput) {
    return request<Party>(`/parties/${encodeURIComponent(partyId)}`, {
      method: "PATCH",
      body: JSON.stringify(payload),
    });
  },
  async accounts(filters?: { active_only?: boolean; store_id?: string }) {
    const params = new URLSearchParams();
    if (typeof filters?.active_only === "boolean") {
      params.set("active_only", String(filters.active_only));
    }
    if (filters?.store_id) params.set("store_id", filters.store_id);
    const qs = params.toString();
    return request<AccountListResponse>(`/accounts${qs ? `?${qs}` : ""}`);
  },
  createAccount(payload: AccountCreateInput) {
    return request<Account>("/accounts", {
      method: "POST",
      body: JSON.stringify(payload),
    });
  },
  cardSettlements(asOf?: string) {
    return request<CardSettlementPending>(`/accounts/card-settlements${asOf ? `?as_of=${encodeURIComponent(asOf)}` : ""}`);
  },
  settleCardPayments(payload: CardSettlementInput) {
    return request<CardSettlementResult>("/accounts/card-settlements", {
      method: "POST",
      body: JSON.stringify(payload),
    });
  },
  updateAccount(accountId: string, payload: AccountUpdateInput) {
    return request<Account>(`/accounts/${encodeURIComponent(accountId)}`, {
      method: "PATCH",
      body: JSON.stringify(payload),
    });
  },
  async accountTransactions(filters?: {
    limit?: number;
    page_size?: number;
    cursor?: string | null;
    account_id?: string;
    from_date?: string;
    to_date?: string;
    category?: string;
    source_type?: string;
  }) {
    const params = new URLSearchParams();
    if (typeof filters?.limit === "number") {
      params.set("limit", String(filters.limit));
    }
    if (filters?.page_size !== undefined) params.set("page_size", String(filters.page_size));
    if (filters?.cursor) params.set("cursor", filters.cursor);
    if (filters?.account_id) params.set("account_id", filters.account_id);
    if (filters?.from_date) params.set("from_date", filters.from_date);
    if (filters?.to_date) params.set("to_date", filters.to_date);
    if (filters?.category) params.set("category", filters.category);
    if (filters?.source_type) params.set("source_type", filters.source_type);
    const qs = params.toString();
    return request<AccountTransactionListResponse>(
      `/accounts/transactions${qs ? `?${qs}` : ""}`
    );
  },
  async accountTally(filters?: { as_of?: string; include_inactive?: boolean }) {
    const params = new URLSearchParams();
    if (filters?.as_of) params.set("as_of", filters.as_of);
    if (typeof filters?.include_inactive === "boolean") {
      params.set("include_inactive", String(filters.include_inactive));
    }
    const qs = params.toString();
    return request<AccountTallyResponse>(`/accounts/tally${qs ? `?${qs}` : ""}`);
  },
  async accountAuditJournal(filters?: {
    period?: AuditJournalPeriod;
    from_date?: string;
    to_date?: string;
    category?: string;
    source_type?: string;
    limit?: number;
    page_size?: number;
    cursor?: string | null;
  }) {
    const params = new URLSearchParams();
    if (filters?.period) params.set("period", filters.period);
    if (filters?.from_date) params.set("from_date", filters.from_date);
    if (filters?.to_date) params.set("to_date", filters.to_date);
    if (filters?.category) params.set("category", filters.category);
    if (filters?.source_type) params.set("source_type", filters.source_type);
    if (typeof filters?.limit === "number") params.set("limit", String(filters.limit));
    if (typeof filters?.page_size === "number") params.set("page_size", String(filters.page_size));
    if (filters?.cursor) params.set("cursor", filters.cursor);
    const qs = params.toString();
    return request<AuditJournalResponse>(`/accounts/journal${qs ? `?${qs}` : ""}`);
  },
  createAccountTransaction(payload: AccountTransactionCreateInput) {
    return request<AccountTransaction>("/accounts/transactions", {
      method: "POST",
      body: JSON.stringify(payload),
    });
  },
  reverseAccountTransaction(transactionId: string, payload: TransactionReverseCreateInput) {
    return request<TransactionReverseResponse>(
      `/accounts/transactions/${encodeURIComponent(transactionId)}/reverse`,
      {
        method: "POST",
        body: JSON.stringify(payload),
      }
    );
  },
  async periodLocks(include_inactive?: boolean) {
    const params = new URLSearchParams();
    if (typeof include_inactive === "boolean") {
      params.set("include_inactive", String(include_inactive));
    }
    const qs = params.toString();
    return request<PeriodLockListResponse>(`/accounts/period-locks${qs ? `?${qs}` : ""}`);
  },
  closePeriodLock(payload: PeriodLockCreateInput) {
    return request<PeriodLock>("/accounts/period-locks", {
      method: "POST",
      body: JSON.stringify(payload),
    });
  },
  reopenPeriodLock(lockId: string, payload: PeriodLockReopenInput) {
    return request<PeriodLock>(`/accounts/period-locks/${encodeURIComponent(lockId)}/reopen`, {
      method: "POST",
      body: JSON.stringify(payload),
    });
  },
  async exportAccountTransactionsCsv(filters?: {
    limit?: number;
    full?: boolean;
    account_id?: string;
    from_date?: string;
    to_date?: string;
    category?: string;
    source_type?: string;
  }) {
    const params = new URLSearchParams();
    if (typeof filters?.limit === "number") params.set("limit", String(filters.limit));
    if (filters?.full) params.set("full", "true");
    if (filters?.account_id) params.set("account_id", filters.account_id);
    if (filters?.from_date) params.set("from_date", filters.from_date);
    if (filters?.to_date) params.set("to_date", filters.to_date);
    if (filters?.category) params.set("category", filters.category);
    if (filters?.source_type) params.set("source_type", filters.source_type);
    const qs = params.toString();
    const response = await tenantFetch(`${API_BASE}/accounts/transactions/export${qs ? `?${qs}` : ""}`);
    if (!response.ok) {
      const body = await response.text();
      throw new Error(body || `Request failed: ${response.status}`);
    }
    return response.blob();
  },
  async exportAccountJournalCsv(filters?: {
    period?: AuditJournalPeriod;
    from_date?: string;
    to_date?: string;
    category?: string;
    source_type?: string;
    limit?: number;
    full?: boolean;
  }) {
    const params = new URLSearchParams();
    if (filters?.period) params.set("period", filters.period);
    if (filters?.from_date) params.set("from_date", filters.from_date);
    if (filters?.to_date) params.set("to_date", filters.to_date);
    if (filters?.category) params.set("category", filters.category);
    if (filters?.source_type) params.set("source_type", filters.source_type);
    if (typeof filters?.limit === "number") params.set("limit", String(filters.limit));
    if (filters?.full) params.set("full", "true");
    const qs = params.toString();
    const response = await tenantFetch(`${API_BASE}/accounts/journal/export${qs ? `?${qs}` : ""}`);
    if (!response.ok) {
      const body = await response.text();
      throw new Error(body || `Request failed: ${response.status}`);
    }
    return response.blob();
  },
  async borrowings(filters?: { party_id?: string; limit?: number; page_size?: number; cursor?: string | null; from_date?: string; to_date?: string }) {
    const params = new URLSearchParams();
    if (filters?.party_id) params.set("party_id", filters.party_id);
    if (typeof filters?.limit === "number") params.set("limit", String(filters.limit));
    if (filters?.page_size !== undefined) params.set("page_size", String(filters.page_size));
    if (filters?.cursor) params.set("cursor", filters.cursor);
    if (filters?.from_date) params.set("from_date", filters.from_date);
    if (filters?.to_date) params.set("to_date", filters.to_date);
    const qs = params.toString();
    return request<BorrowingListResponse>(`/settlements/borrowings${qs ? `?${qs}` : ""}`);
  },
  borrowingSummary() {
    return request<BorrowingSummaryResponse>("/settlements/borrowings/summary");
  },
  createBorrowing(payload: BorrowingEntryCreateInput) {
    return request<BorrowingEntry>("/settlements/borrowings", {
      method: "POST",
      body: JSON.stringify(payload),
    });
  },
  booksStatus() {
    return request<BooksStatus>("/company/books").then(rememberBooks);
  },
  openBooks() {
    return request<BooksStatus>("/company/books/open", { method: "POST" }).then(rememberBooks);
  },
  prepareBooks() {
    return request<BooksStatus>("/company/books/prepare", { method: "POST" }).then(rememberBooks);
  },
  finishBooks() {
    return request<BooksStatus>("/company/books/finish", { method: "POST" }).then(rememberBooks);
  },
  chooseAccountingMode(mode: "simple" | "books") {
    return request<BooksStatus>("/company/books/choice", { method: "POST", body: JSON.stringify({ mode }) }).then(rememberBooks);
  },
  booksStartPreview() {
    return request<BooksStartPreview>("/company/books/start-preview");
  },
  startBooks(confirmation: string) {
    return request<BooksStatus>("/company/books/start", { method: "POST", body: JSON.stringify({ confirmation }) }).then(rememberBooks);
  },
  loanTerms() {
    return request<{ items: LoanTerm[] }>("/settlements/loan-terms");
  },
  saveLoanTerms(payload: { party_id: string; side: LoanSide; annual_rate: number; monthly_instalment?: number | null; start_date?: string | null; notes?: string | null }) {
    return request<LoanTerm>("/settlements/loan-terms", { method: "PUT", body: JSON.stringify(payload) });
  },
  recordLoanInstalment(payload: { party_id: string; side: LoanSide; account_id: string; principal: number; interest: number; payment_date?: string; idempotency_key: string; notes?: string }) {
    return request<unknown>("/settlements/loan-instalments", { method: "POST", body: JSON.stringify(payload) });
  },
  createBusinessPayment(payload: BusinessPaymentCreateInput) {
    return request<BusinessPaymentResponse>("/accounts/business-payments", {
      method: "POST",
      body: JSON.stringify(payload),
    });
  },
  businessPayments: (pageSize?: number, cursor?: string | null, fromDate?: string, toDate?: string) => {
    const params = new URLSearchParams();
    if (pageSize !== undefined) params.set("page_size", String(pageSize));
    if (cursor) params.set("cursor", cursor);
    if (fromDate) params.set("from_date", fromDate);
    if (toDate) params.set("to_date", toDate);
    const query = params.toString();
    return request<AccountTransactionListResponse>(`/accounts/business-payments${query ? `?${query}` : ""}`);
  },
  spendingSummary: (fromDate: string, toDate: string) =>
    request<SpendingSummary>(`/accounts/business-payments/summary?from_date=${fromDate}&to_date=${toDate}`),
  simpleReturnableSales: (search?: string) =>
    request<SimpleReturnableSale[]>(`/billing/sale-returns/returnable${search ? `?search=${encodeURIComponent(search)}` : ""}`),
  simpleSaleReturns: () => request<{ books_on: boolean; items: SimpleSaleReturn[] }>("/billing/sale-returns"),
  createSimpleSaleReturn: (payload: { request_key: string; invoice_id: string; lines: Array<{ line: number; quantity: string }>;
    refund_account_id: string; reason: string }) =>
    request<{ id: string; total: string; replayed: boolean }>("/billing/sale-returns", { method: "POST", body: JSON.stringify(payload) }),
  async receivables(filters?: { status?: string; open_only?: boolean; page_size?: number; cursor?: string | null }) {
    const params = new URLSearchParams();
    if (filters?.status) params.set("status", filters.status);
    if (filters?.open_only) params.set("open_only", "true");
    if (filters?.page_size !== undefined) params.set("page_size", String(filters.page_size));
    if (filters?.cursor) params.set("cursor", filters.cursor);
    const qs = params.toString();
    return request<ReceivableListResponse>(`/collections/receivables${qs ? `?${qs}` : ""}`);
  },
  createReceivable(payload: ReceivableCreateInput) {
    return request<Receivable>("/collections/receivables", {
      method: "POST",
      body: JSON.stringify(payload),
    });
  },
  collectReceivable(receivableId: string, payload: ReceivablePaymentCreateInput) {
    return request<ReceivablePayment>(
      `/collections/receivables/${encodeURIComponent(receivableId)}/payments`,
      {
        method: "POST",
        body: JSON.stringify(payload),
      }
    );
  },
  testGstCollections(receivableId: string, cursor?: string | null) {
    const query = new URLSearchParams({ page_size: "25" });
    if (cursor) query.set("cursor", cursor);
    return request<TestGstCollectionList>(
      `/collections/receivables/${encodeURIComponent(receivableId)}/test-gst-collections?${query}`
    );
  },
  updateReceivable(receivableId: string, payload: ReceivableStatusUpdateInput) {
    return request<Receivable>(`/collections/receivables/${encodeURIComponent(receivableId)}`, {
      method: "PATCH",
      body: JSON.stringify(payload),
    });
  },
  dueReceivableReminders(asOf?: string) {
    const query = asOf ? `?as_of=${encodeURIComponent(asOf)}` : "";
    return request<ReceivableListResponse>(`/collections/receivables-reminders${query}`);
  },
  markReceivableReminder(receivableId: string, payload: ReceivableReminderUpdateInput) {
    return request<Receivable>(
      `/collections/receivables/${encodeURIComponent(receivableId)}/remind`,
      {
        method: "POST",
        body: JSON.stringify(payload),
      }
    );
  },
  receivableReminderHistory(
    receivableId: string,
    filters?: { from_date?: string; to_date?: string; reminded_by?: string }
  ) {
    const params = new URLSearchParams();
    if (filters?.from_date) params.set("from_date", filters.from_date);
    if (filters?.to_date) params.set("to_date", filters.to_date);
    if (filters?.reminded_by) params.set("reminded_by", filters.reminded_by);
    const qs = params.toString();
    return request<ReceivableReminderLogListResponse>(
      `/collections/receivables/${encodeURIComponent(receivableId)}/reminders${qs ? `?${qs}` : ""}`
    );
  },
  async invoices(filters?: { collection_status?: string; store_id?: string; page_size?: number; cursor?: string | null }) {
    const params = new URLSearchParams();
    if (filters?.collection_status) params.set("collection_status", filters.collection_status);
    if (filters?.store_id) params.set("store_id", filters.store_id);
    if (filters?.page_size !== undefined) params.set("page_size", String(filters.page_size));
    if (filters?.cursor) params.set("cursor", filters.cursor);
    const qs = params.toString();
    return request<InvoiceListResponse>(`/billing/invoices${qs ? `?${qs}` : ""}`);
  },
  createInvoice(payload: InvoiceCreateInput) {
    return request<Invoice>("/billing/invoices", {
      method: "POST",
      body: JSON.stringify(payload),
    });
  },
  invoice(id: string) {
    return request<Invoice>(`/billing/invoices/${encodeURIComponent(id)}`);
  },
  quotations(storeId?: string, pageSize?: number, cursor?: string | null) {
    const params = new URLSearchParams();
    if (storeId) params.set("store_id", storeId);
    if (pageSize !== undefined) params.set("page_size", String(pageSize));
    if (cursor) params.set("cursor", cursor);
    return request<{ items: Quotation[]; next_cursor?: string | null }>(`/billing/quotations${params.size ? `?${params}` : ""}`);
  },
  createQuotation(payload: QuotationCreateInput) {
    return request<Quotation>("/billing/quotations", { method: "POST", body: JSON.stringify(payload) });
  },
  quotation(id: string) {
    return request<Quotation>(`/billing/quotations/${encodeURIComponent(id)}`);
  },
  async exportSalesRegisterCsv(filters?: { from_date?: string; to_date?: string }) {
    const params = new URLSearchParams();
    if (filters?.from_date) params.set("from_date", filters.from_date);
    if (filters?.to_date) params.set("to_date", filters.to_date);
    const qs = params.toString();
    const response = await tenantFetch(
      `${API_BASE}/billing/invoices/reports/sales-register/export${qs ? `?${qs}` : ""}`
    );
    if (!response.ok) {
      const body = await response.text();
      throw new Error(body || `Request failed: ${response.status}`);
    }
    return response.blob();
  },
  reconcileInvoices(triggeredBy?: string) {
    const query = triggeredBy ? `?triggered_by=${encodeURIComponent(triggeredBy)}` : "";
    return request<InvoiceReconcileResponse>(`/billing/invoices/reconcile${query}`, {
      method: "POST",
    });
  },
  invoiceReconcileRuns(limit = 10, offset = 0) {
    return request<InvoiceReconcileRunListResponse>(
      `/billing/invoices/reconcile-runs?limit=${encodeURIComponent(String(limit))}&offset=${encodeURIComponent(String(offset))}`
    );
  },
  async purchases(filters?: { payment_status?: string; vendor_party_id?: string; store_id?: string; page_size?: number; cursor?: string | null; from_date?: string; to_date?: string }) {
    const params = new URLSearchParams();
    if (filters?.payment_status) params.set("payment_status", filters.payment_status);
    if (filters?.store_id) params.set("store_id", filters.store_id);
    if (filters?.vendor_party_id) params.set("vendor_party_id", filters.vendor_party_id);
    if (filters?.page_size !== undefined) params.set("page_size", String(filters.page_size));
    if (filters?.cursor) params.set("cursor", filters.cursor);
    if (filters?.from_date) params.set("from_date", filters.from_date);
    if (filters?.to_date) params.set("to_date", filters.to_date);
    const qs = params.toString();
    return request<PurchaseListResponse>(`/purchases${qs ? `?${qs}` : ""}`);
  },
  createPurchase(payload: PurchaseCreateInput) {
    return request<Purchase>("/purchases", {
      method: "POST",
      body: JSON.stringify(payload),
    });
  },
  addPurchasePayment(purchaseId: string, payload: PurchasePaymentCreateInput) {
    return request<Purchase>(`/purchases/${encodeURIComponent(purchaseId)}/payments`, {
      method: "POST",
      body: JSON.stringify(payload),
    });
  },
  purchasePayments(purchaseId: string, pageSize?: number, cursor?: string | null) {
    const params = new URLSearchParams();
    if (pageSize !== undefined) params.set("page_size", String(pageSize));
    if (cursor) params.set("cursor", cursor);
    return request<PurchasePaymentListResponse>(
      `/purchases/${encodeURIComponent(purchaseId)}/payments${params.size ? `?${params}` : ""}`
    );
  },
  confirmPurchaseReceipt(purchaseId: string, payload: PurchaseReceiptConfirmInput) {
    return request<Purchase>(`/purchases/${encodeURIComponent(purchaseId)}/confirm-receipt`, {
      method: "POST",
      body: JSON.stringify(payload),
    });
  },
  async exportPurchaseRegisterCsv(filters?: { from_date?: string; to_date?: string; all_dates?: boolean; payment_status?: string; store_id?: string; entered_gst_only?: boolean }) {
    const params = new URLSearchParams();
    if (filters?.from_date) params.set("from_date", filters.from_date);
    if (filters?.to_date) params.set("to_date", filters.to_date);
    if (filters?.all_dates) params.set("all_dates", "true");
    if (filters?.payment_status) params.set("payment_status", filters.payment_status);
    if (filters?.store_id) params.set("store_id", filters.store_id);
    if (filters?.entered_gst_only) params.set("entered_gst_only", "true");
    const qs = params.toString();
    const response = await tenantFetch(
      `${API_BASE}/purchases/reports/purchase-register/export${qs ? `?${qs}` : ""}`
    );
    if (!response.ok) {
      const body = await response.text();
      throw new Error(body || `Request failed: ${response.status}`);
    }
    return response.blob();
  },
  async exportApAgingCsv(filters?: { as_of?: string }) {
    const params = new URLSearchParams();
    if (filters?.as_of) params.set("as_of", filters.as_of);
    const qs = params.toString();
    const response = await tenantFetch(`${API_BASE}/purchases/reports/ap-aging/export${qs ? `?${qs}` : ""}`);
    if (!response.ok) {
      const body = await response.text();
      throw new Error(body || `Request failed: ${response.status}`);
    }
    return response.blob();
  },
  async exportArAgingCsv(filters?: { as_of?: string }) {
    const params = new URLSearchParams();
    if (filters?.as_of) params.set("as_of", filters.as_of);
    const qs = params.toString();
    const response = await tenantFetch(
      `${API_BASE}/collections/receivables/reports/ar-aging/export${qs ? `?${qs}` : ""}`
    );
    if (!response.ok) {
      const body = await response.text();
      throw new Error(body || `Request failed: ${response.status}`);
    }
    return response.blob();
  },
};
