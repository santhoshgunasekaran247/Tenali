# Accounting integration verification status

This records what was verified on the current worktree and what remains. It authorizes no deployment.
All accounting flags remain default-off; the only enabled flag in `api/.env` is the unrelated
`TENALI_CUSTOM_DOMAINS_ENABLED`. Nothing here was run against, or migrated onto, the primary database.

## Supplier number requirement

New purchases require a nonblank supplier invoice/reference number (`bill_number`) at the API, AI and (from
revision 090) database layers, and a matching vendor/date/amount/number is rejected as a duplicate. Test
fixtures that create purchases supply a unique number per purchase. Replay fixtures must send the *same*
number with the same submission key; a different number is a changed request and conflicts.
Fixtures inserting raw purchase rows must also supply a number once revision 090 is installed.

## Fixtures at older schema revisions

The service-purchase path fails closed with HTTP 503 unless revision 091's retry-evidence table exists.
Isolated fixtures pinned below 091 that need a successful service purchase call
`schema_support.apply_purchase_retry_migration(engine)`, which applies only that migration body and leaves
`alembic_version` at the fixture's own target. `test_089_reviewer_proof_gate_owned_postgres` instead asserts
the 503 at revision 089. The revision-087 privacy test pins its upgrade to 087 (later revisions refuse
downgrade). The audit and archive tests read through the tenant-scoped views that revision 087 introduced.

## How to reproduce (all on disposable loopback clusters)

- Owned suites: `run_borrowing_gl_isolated.main(<test file>)`; purchase suites: `run_purchase_gl_isolated.py`.
- Rollback-only legacy suites and the dedicated-schema suites: `python api/tests/run_legacy_isolated.py [module...]`
  (migrates a runner-owned cluster to 091; disables `.env` loading). The inventory experiments need their
  `TENALI_INVENTORY_*_EXPERIMENT`/`TENALI_INVENTORY_CONCURRENCY_TEST=1` opt-ins, and the review experiment
  must be run with `TENALI_LEGACY_REVISION=085_inventory_runtime_fence` (its reviewer path is superseded by the
  revision-089 proof gate, which `test_086_inventory_review_owned_postgres` covers).
- Never import `app.core.database` with `.env` loading enabled: it calls `load_dotenv(override=True)`, so the
  file's `DATABASE_URL` (the primary database) would replace the environment value.

## Backup recovery drill

`python api/tests/run_backup_recovery_drill.py` migrates a source cluster to 091, seeds two tenants, takes
`pg_dumpall --globals-only` and a custom-format `pg_dump`, restores both into a fresh cluster and compares
eleven schema fingerprints, every table's row count, tenant-runtime RLS scoping and the duplicate-purchase
fence. `TENALI_DRILL_SELFTEST=1` drops a guard trigger in the restored copy and must make it fail.
With `TENALI_DRILL_REVISION=092_sales_gst_mapping_review`, the same local drill passed for 124 table
counts and all eleven fingerprints. Its negative control failed as expected, reporting the missing
trigger and accepted duplicate. The seed contains no sales GST mapping reviews, so this does not test
restoring their data or their authorization behavior.
This tests the local procedure, RLS scoping and the duplicate fence. It does **not** validate the hosted
provider's backups, point-in-time recovery, encryption-key custody or restore time at production size.
Before any production deployment, restore a real backup into a throwaway project, rerun the
fingerprint and fence checks there, and rehearse the migration on that restore. Supabase-managed schemas,
Vault access, and Storage objects also require a provider-aware recovery plan and separate verification.

## Recent isolated regression checks

On disposable local clusters at revision 091, 45 purchase inventory, inventory, history paging and billing
report tests passed. Ten finance concurrency tests also passed with the race barrier before the tenant period
lock and an assertion that each worker reached a synchronization point. Separately, six duplicate-purchase
guard tests and 18 service-purchase retry and policy tests passed on owned local clusters. These checks do
not validate operational GST or inventory accounting, real hosted recovery, or deployment readiness.
Further isolated checks passed for the GST candidate, valuation arithmetic and transfer, and legacy refund
settlement (44 tests), GST candidates for three tenants (4), transfer reversal (38), three-tenant ledger
reports (2), revision-092 mapping review (5), and synthetic report boundary checks (3). The refund checks
also passed against an isolated revision-069 schema. These exercise the existing experimental boundaries,
not complete accounting.

## Remaining work and restricted test progress

A local, unapplied revision `101_test_gst_refund_review` adds a **non-posting**
test-only review of a customer refund-liability account against an existing
sales GST mapping. The API is default-off (`TENALI_TEST_GST_REFUND_REVIEW_ENABLED`)
and additionally requires the tenant in `TENALI_TEST_GST_REFUND_REVIEW_COMPANY_IDS`;
the new database review allowlist is empty by default and independent of the
existing service test allowlist. An authenticated, protected owner/admin session
must record the review. The review is immutable evidence of an account
selection, not proof of accountant/CA qualifications or approval of accounting
treatment. No review has been created for a real tenant. The review is not an
activation, and by itself does not post a liability voucher, settlement
voucher, refund payout, or pending GST obligation. Reviews can become stale; any
posting must independently revalidate the evidence and current accounts.
With revision 101 alone, paid test GST invoices remain blocked from cancellation
until collections have actually been refunded: revision 095 requires each
reversed collection's posted cash reversal before cancellation. Revision 101 depends on unapplied
local revisions 099 and 100 and must not be deployed without independent review.
The protected endpoints are `POST` and `GET`
`/general-ledger/test-gst-refund-liability-reviews`. The POST accepts
`sales_mapping_id`, `liability_account_id`, and nonblank `notes`; it creates a
review-only record rather than a posting authorization. The local ledger UI can
create a review when `VITE_TEST_GST_REFUNDS_ENABLED=true` and the required
backend gates are enabled. Review creation has no idempotency key; after an
uncertain response the UI blocks retry and requires independent verification
before clearing its saved evidence, because retries can create duplicates.

Local, unapplied revision `105_test_gst_refunds` adds a separately gated
test path for collected GST service invoices, with an opt-in ledger-page UI.
Cancellation reverses
the invoice and posts one reviewed refund liability per unreversed collection;
it creates no cash payout. The separate settlement endpoint records a **full**
payout and balanced voucher on the supplied actual date. Both require a protected
owner/admin session, existing service/collection gates, the refund review gates,
`TENALI_TEST_GST_REFUNDS_ENABLED=true`, the tenant in
`TENALI_TEST_GST_REFUND_COMPANY_IDS`, and an independently populated
`test_gst_refund_allowlist` (empty by default). No allowlist or review has been
created for a real tenant. The reviewed liability ledger is exclusively reserved
once used; unrelated postings to it are rejected. The endpoints are `POST
/general-ledger/test-gst-refund-invoices/{invoice_id}/cancel`, `GET
/general-ledger/test-gst-refund-obligations` (at most 100 records), and `POST
/general-ledger/test-gst-refund-obligations/{obligation_id}/settle`. Settlement
is an operator attestation, not a money transfer or independent proof of payment.
Revision 105 alone does not support partial payouts; payout reversal and goods
remain unsupported. Legacy refund lists and totals do not include these obligations.
The refund UI saves uncertain requests in tab-scoped session storage; exact
cancellation and payout retries reuse their saved details. The receipt UI uses
the same storage approach for uncertain reviews and postings. Storage errors
block new writes until evidence has been independently checked.
The gated `GET /general-ledger/test-gst-refund-liability-summary?as_of=YYYY-MM-DD`
and refund UI show whole-population obligation, paid and outstanding totals
through the selected effective date, including partial payouts when revision 107
is present. They use currently recorded evidence, not a historical snapshot,
and exclude legacy and vendor refunds. They are not complete financial reports.
A disposable PostgreSQL test checked 103 obligations against the separately
bounded 100-item list, and dated payout/corrupted-evidence cases were checked.
Revision 105 and this accounting treatment require independent review before
deployment. A fresh owned PostgreSQL upgrade through 105 and 22 isolated
refund and inherited GST tests passed; this does not verify hosted deployment.

Local, unapplied revision `107_test_gst_partial_refunds` adds an independent,
default-off test-only partial-payout path after the non-posting revision 106.
Partial payout requires all 105 gates, the
empty-by-default `test_gst_partial_refund_allowlist`,
`TENALI_TEST_GST_PARTIAL_REFUNDS_ENABLED=true`, and the tenant in
`TENALI_TEST_GST_PARTIAL_REFUND_COMPANY_IDS`. The UI additionally requires
`VITE_TEST_GST_PARTIAL_REFUNDS_ENABLED=true`. Each explicitly confirmed payout
records a positive exact two-decimal amount, payment date, reference and notes,
with a unique retry UUID and balanced liability/cash voucher. Payouts are
serialized and cannot exceed the remaining obligation. The whole-payout endpoint
is unavailable after any partial payout; use the partial endpoint for the
remaining amount. Existing whole-payout retries are unchanged. `GET` and `POST`
`/general-ledger/test-gst-refund-obligations/{obligation_id}/partial-payouts`
show bounded evidence and record payouts, respectively. They do not transfer
money or verify that payment occurred. Payout and voucher reversal remain
unsupported, and the liability ledger remains reserved. The tab-scoped saved
request preserves the exact retry UUID and amount after an uncertain result;
closing the tab can lose this evidence. Goods, legacy refund totals, financial
statement completeness and deployment readiness remain outside this path.
Independent accounting and database security review is required before enabling.
The reconciled 105-to-106-to-107 upgrade and 32 focused and inherited tests passed on an
owned disposable PostgreSQL cluster; 18 UI tests and the web type-check passed.
This is not evidence of hosted deployment or accounting approval.

Local, unapplied revision `109_test_vendor_refund_review` adds a separately
gated test-only vendor refund receivable and whole actual receipt for cancelled
paid GST service purchases. It depends on `108_test_goods_sale_posting`.
The original purchase GST voucher is exactly reversed, and each unreversed
payment produces a linked receivable without moving cash. A later explicitly
confirmed receipt debits mapped cash and clears that receivable; it does not
transfer money or verify that it arrived. The original payment evidence remains
unchanged. The legacy reversal-before-cancellation path remains available.
Partial receipts and refund-receipt or receivable-voucher reversals are not
supported; one whole receipt per payment is required. Existing legacy refund
lists and totals do not include these receivables, and purchase payment status
continues to reflect the original payment history after cancellation.

The review and posting paths require protected owner/admin proof, existing GST
purchase, payment and cash gates, separate empty-by-default database allowlists
`test_vendor_refund_review_allowlist` and `test_vendor_refund_allowlist`,
`TENALI_TEST_VENDOR_REFUND_REVIEW_ENABLED=true`,
`TENALI_TEST_VENDOR_REFUND_REVIEW_COMPANY_IDS`, `TENALI_TEST_VENDOR_REFUNDS_ENABLED=true`
and `TENALI_TEST_VENDOR_REFUND_COMPANY_IDS`. The UI additionally requires
`VITE_TEST_VENDOR_REFUNDS_ENABLED=true`. It accepts exact workspace IDs and
displays exact amount strings; its bounded lists are not proof that evidence
is absent. The tab-scoped saved request supports identical cancellation and
receipt retries after an uncertain result, but can be lost when the tab closes.
Review creation is not automatically retried. Independent accounting and
database-security review is required before enabling; no accountant approval
or hosted deployment is implied.

An unfinished inventory quarantine draft and its test are retained with
`.py.disabled` suffixes to keep them out of migration and test discovery. They
are unverified and must not be deployed or treated as enabling inventory
valuation or COGS. Separate local revisions 102 and 103 add guarded transfer
valuation and harden the inventory fence; revision 104 adds a separately
reviewed standalone, no-tax test receipt with stock, valuation and payable
ledger posting, plus a separate opt-in ledger-page UI. None is applied to
`tenali-test`. Thirty-four disposable
PostgreSQL receipt, transfer and fence tests at revision 104 passed. Ordinary
purchase receipts, sales, COGS, receipt reversals and vendor settlement remain
unsupported. Revisions 103 and 104 change restricted-session trigger behavior
and need role/grant review before any deployment. Revision 103 applies tenant
context, READ COMMITTED and advisory-lock requirements to writes by restricted
logins even for unfenced companies, including zero-row statements. Its effect on
other logins and workloads is not yet verified. The receipt UI additionally
requires `VITE_TEST_INVENTORY_RECEIPTS_ENABLED=true`; web flags alone do not
authorize writes. The distinct local revision 100 fixes a purchase GST retry
guard that broke unrelated posting-request updates and reviewed deletion. It
has not been deployed. The function installed at hosted test revision 098 was
independently compared with revision 100's corrected function and matches it;
there is no need to apply revision 100 solely for this correction there.

Legacy pending refunds remain visible in transaction and audit history but are
excluded from account balances, cash-flow summaries and journal movement totals
until settlement records the actual date. Settlement cannot be dated before the
document cancellation. This is a reporting correction, not
ledger posting for refund obligations or partial settlement.
The application refund lists, pending totals and settlement actions respect staff
store access; company-wide access remains available to unrestricted users. This
does not add database-level store authentication for a shared runtime role.
The customer and vendor scope/date safeguards passed on a disposable PostgreSQL
cluster. The AI business-read suite also passed with pending refunds excluded
from cash balances; its isolated runner selects the required read-test database name.
The refund screen also offers an effective-date summary of recorded legacy
refunds. Missing or inconsistent document, direction or settlement details are counted as
excluded records. Backdated entries are included, and unsupported refunds
remain absent: this is not a historical audit or a general-ledger balance.
The dated summary checks each obligation's original transaction, reversal,
document, amount, account direction and payment link before including it.
Records with inconsistent evidence are counted as excluded, not added to totals.
Settlement also rejects a reversal date that conflicts with a recorded
cancellation date; older records without a cancellation date retain their
existing settlement behavior but remain excluded from the dated summary.
AI transaction and account-journal reads now expose pending-refund status and
explain that those placeholders are not cash movement. Their read-contract
fingerprints change, so the platform administrator must review and approve
those contracts before re-enabling them after deployment.
The AI refund-settlement preview rejects dates before cancellation or in a
closed period, and requires the user to confirm the full refund has already
moved; it does not transfer money. Its action contract also changed and requires
platform-administrator review and approval before execution is re-enabled.

Full GST (input/output) ledger posting, inventory valuation/COGS integration with receipt/transfer/merge/delete
paths, production linked refund settlement posting, operational financial statements, and imported opening balances remain
unimplemented. Revision 094 adds a restricted unpaid non-stock GST service invoice path and linked
cancellation; it does not cover goods or purchase GST. Revision 095 adds opt-in collections and
same-account, whole-collection immediate refund reversals for this test-only service path; it does not
implement pending refund obligations, partial refund of a collection or alternate payout accounts.
Revisions 095–098 were applied to `tenali-test` on 2026-11-29 after a fresh public-schema/data backup
and rollback-only rehearsal. The new link tables' RLS and initially empty collection/payment allowlists
were verified; the backup was listed but not fully restored and excludes managed schemas, grants and Storage.
Six focused disposable PostgreSQL
tests, 49 non-concurrency legacy tests, ten separately enabled finance concurrency tests and 20 UI tests passed;
the web type-check and build also passed. A separately gated test-service GST activity report totals linked
voucher lines and cancellation reversals by date; it is not a tax return and omits other sources.
Invoice history identifies linked test GST and service-ledger vouchers, and does not offer a paid
invoice cancellation that would incorrectly promise a pending refund. It directs the user to record
each actual refund before cancelling. Unpaid linked invoices can still be cancelled.
The later revision-095 disposable PostgreSQL suite passed 16 tests, including collection and whole-refund
isolation across three synthetic tenants. This does not test hosted deployment or pending refund obligations.
Revision 096 adds a separate test-only unpaid GST service-purchase posting with
recoverable input accounts or nonrecoverable expense treatment, plus linked cancellation. It does not
support goods, payments or receipt changes. See [purchase GST review](PURCHASE_GST_REVIEW.md) for flags and the
global purchase/purchase-payment runtime locks introduced by this migration.
Revision 098 adds separately gated partial and full payments
for these test-only service purchases. It debits the linked payable and credits
mapped cash/bank. The local revision also supports recording a whole actual
refund to the original account before cancellation; partial refunds, alternate
accounts and pending refund obligations remain unsupported;
see [purchase GST review](PURCHASE_GST_REVIEW.md). This is not GST goods or
complete purchasing accounting.
The revision-098 isolated suite passed 30 tests, including payment/refund retry,
concurrency, date, closed-period and forged-reversal checks. Fifty legacy
finance tests passed after these changes. These results do not establish hosted
deployment readiness or substitute for accountant review.
At revision 096, 20 isolated purchase/collection tests and 50 legacy finance tests passed;
the purchase and ledger report UI tests and type-check also passed. The test purchase GST
activity report includes linked expense, payable and input-tax voucher lines and cancellation
reversals by date, and was checked for three-tenant isolation; it is not a GST return.
Purchase history identifies linked test vouchers
and hides unsupported actions, including after a reload; revision-095 purchase regression tests
passed with the link table absent. Separate upgrade checks preserved an existing service-purchase
payment and reversal and rejected both reserved-source collisions without advancing the revision.
These are local results, not hosted enablement.
The test opening form can prepare balanced lines from pasted CSV; this remains a single test voucher,
not an import or reconciliation of operational opening balances. The related UI suites now include 22
passing tests, and the web type-check passed.
Revision 097 permits experimental cash-ledger activation after a protected test
opening voucher only when it does not affect a mapped cash or bank ledger and there is no other
operational or voucher history. Cash/bank opening balances remain unsupported: their operational
accounts must still have zero opening balances and their mapped ledgers must have no opening activity.
The new database trigger rejects unsafe direct activation for tenants with a protected opening.
Four isolated PostgreSQL tests, 21 cash-ledger unit tests, 46 legacy finance/report tests and six
cash UI tests passed, and the web type-check passed. This does not reconcile or import cash balances.
Revision 094 was applied to the separate hosted test project after a fresh public-schema/data backup and
rollback-only rehearsal. The new table's RLS, posting function, period triggers and empty GST link table were
verified. The backup was listed but not fully restored, and excludes managed schemas, owners, grants and
Storage objects. No hosted tenant was enabled. Its period locks affect all runtime tenants, not just test GST
tenants. See
[purchase GST review](PURCHASE_GST_REVIEW.md), [sales GL](SALES_GL_PLANNING.md),
[sales GST evidence](SALES_GST_EVIDENCE.md) and [inventory valuation](INVENTORY_VALUATION_FOUNDATION.md).
Those documents list design and tax-review prerequisites (trusted actor binding, immutable evidence and
retry links, period/cancellation/payment safeguards, qualified tax review). Revision 092 was applied to the separate test project after a public-schema
and data backup and rollback-only rehearsal; its review table, RLS policy and trigger were verified. The
archive listing was checked, but its full restore and recovery of managed schemas, grants and Storage
objects were not verified. Revision 093 adds a restricted test-only opening voucher path for clean
allowlisted tenants, not an operational or historical import; see
[ledger interface](GENERAL_LEDGER_HTTP_INTERFACE.md). It was applied to the test project after a fresh
public-schema/data backup and rollback-only rehearsal. Its table, RLS, function and deferred fence were
verified; no test tenant was enabled and no opening vouchers were created. The archive was listed, not
fully restored. Production was not migrated.

The test opening form remains behind a separate disabled-by-default flag. On 2026-11-29, a local-only
application was connected to `tenali-test` using the certificate downloaded from its Supabase dashboard.
It uses separate, temporary logins with protected parameter logging: a privileged identity login and a
restricted tenant-scoped login. A synthetic owner signed in, read the scoped ledger account endpoint,
and was denied an attempted foreign-company override. The login roles expire for new connections after
eight hours and are removed on normal API shutdown; an abnormal termination requires explicit cleanup.
This setup is for local testing, not a production deployment configuration.

The synthetic demo tenant is allowlisted for test service GST, collections, purchase payments and the
restricted opening form, with the corresponding flags enabled only in the local processes. Its protected
GST mapping and activity endpoints returned successfully, but no GST or opening voucher has been posted.
The synthetic tenant now has twelve explicitly labeled demo ledger accounts, one zero-opening demo bank
account mapped to its bank ledger, and cash-ledger activation. Scoped database checks returned true
for its collection and purchase-payment gates. GST review mappings and eligible test documents are still
needed before those workflows can be exercised. Social login is not configured. These checks do not
verify hosted accounting posting, complete reports,
inventory/COGS, or accountant/CA approval.

The source-coverage report reads its source counts in one SQL statement under
read committed, compatible with protected reviewer sessions. It checks optional
link-table identities before and after that statement and fails closed if they
change; its counts remain limited to direct links, not a reconciliation.
The experimental trial balance, profit and loss, balance sheet, account ledger and day book now use
one statement per report, preserving a snapshot while satisfying the protected login's read-committed
requirement. Manual and all-posted summary variants returned successfully in the demo; a rollback-only
test also verified nonempty totals, scope counts, opening balance and paginated ledger/day-book entries.
The account ledger also provides whole-period debit, credit and closing totals alongside each page's
separate running balance. Three isolated PostgreSQL boundary tests and the report UI tests passed;
the totals still cover only the selected, potentially incomplete voucher scope. The restarted local
test API returned the new fields through an authenticated frontend-proxy request.
The cash/bank comparison separately shows unmapped accounts and differences between operational and
posted-ledger balances; it excludes pending refund placeholders and warns that mappings, refund status
and undated operational openings are not historical evidence. It does not import openings or prove
bank reconciliation. Isolated PostgreSQL checks cover matching and mismatched balances, pending
refunds, unmapped accounts and tenant isolation. The local test API also returned the mapped
demo cash comparison through the authenticated frontend proxy.
Source coverage still requires multiple statements and now returns HTTP 503 with a protected scoped
login rather than bypassing reviewer readiness or returning an internal error.

## Single database login (revision 110, local)

The two-login (identity plus restricted scoped login) and reviewer session-proof
model has been retired. Local revision `110_single_login_reviewer_gate` redefines
`tenali_reviewer_gate_proof` so database reviewer gates accept the actor the API
bound to the current transaction (`app.actor_user_id`) in the current tenant. The gate
itself re-checks, under share locks, that the actor has an active owner/admin
membership, is an active user and belongs to an active company; ledger integrity rules
are unchanged. The API uses one database login; reviewer authority is decided by the
signed-in session and tenant role. Session tenant scope is applied once per outer
transaction, so savepoints no longer reset `app.actor_user_id`. Multi-statement reports, including source coverage,
run under REPEATABLE READ instead of returning HTTP 503. `TENALI_SCOPED_DATABASE_URL`
is ignored. Database-level ledger restrictions for an accountant role are deferred.
Fixtures at revisions below 110 install the revision-110 gate unless they test the
retired proof primitives (`legacy_reviewer_proof`); the app-level proof tests were removed.

## Accounting redesign (revisions 111-113, tenali-test)

The test database is at `113_reconciled_store_close`. Revisions 112 and 113 were
applied after a fresh, listed public-schema-only backup (1,815 archive entries).
This is not a full Supabase, Vault or Storage backup. Production and Render
were not changed. The earlier sections are historical verification records.

### Accountant and separate ledgers

The `accountant` application role has finance-module access, ledger-account and
voucher creation, reports, purchases and store closing, without administrator
access to team, company or store settings. Purchases also permit read-only
contact, HSN and product lookups; those permissions do not allow master-data
writes. GST activity reports are readable without granting mapping-review
administration. The existing single application database login is retained.

Use separate asset ledgers for business bank accounts and separate liability
ledgers for borrowings. Existing cash/borrowing mapping and posting controls
remain in effect; creating a chart account alone does not reconcile a bank.

### Product purchases

`POST /general-ledger/product-purchases` atomically records an itemized,
current-day goods purchase, the full stock receipt, weighted-average receipt
valuation, input GST or capitalized nonrecoverable GST, supplier payable, and
any initial payment. Later purchase payments reduce that payable. Exact
retries do not add stock, vouchers or payments twice. Multiple existing
products/variants are supported. A genuinely empty item pool can receive an
explicit zero opening automatically; existing stock without a reconciled
valuation is rejected, not assigned an invented cost.

In Purchases, select **Post product purchase to inventory and general ledger**,
choose the inventory/payable/input-tax accounts and confirm receipt now.
The API requires `TENALI_LEDGER_PURCHASES_ENABLED=true` and the company in
`TENALI_LEDGER_PURCHASE_COMPANY_IDS`, plus the existing reviewed inventory
fence/service allowlist. The browser requires
`VITE_LEDGER_PURCHASES_ENABLED=true` and the general-ledger flag.
Payments retain the existing cash and purchase-payment gates.

This path deliberately rejects partial receipts, landed costs, mixed GST
treatments and goods cancellations/journal-only reversals without a valued
return. The UI discloses these boundaries and does not offer a goods Cancel
Bill action.

### Source-reconciled store close

Revision 113 replaces the revision-111 operator-entered close. In General
Ledger, choose a store/date and receivable/sales/output-tax accounts, then
**Prepare source totals**. Review sales, exact saved GST components, receipts,
already-posted amounts and the generated journal before confirming.
`POST /general-ledger/store-daily-closes/prepare` returns an evidence hash;
posting re-reads the sources and rejects a stale preview. Editable operator
amounts are not accepted.

Unlinked service sales and mapped receipts are consolidated. Already-posted
goods/service sales and cash vouchers are reconciled without posting again.
If everything is already posted, the close retains its immutable source
snapshot without fabricating a journal. Unlinked goods lacking valuation/COGS,
incomplete GST components and unposted refunds fail explicitly.

Closed dates freeze economic invoice fields and dated account transactions;
later-day collections remain allowed. Checks run after automatic store
attribution and serialize with existing writers using the tenant period lock.
Reversal preserves evidence and reopens the store date, including no-voucher
closes. History displays the saved sales, GST and net-receipt totals, not a
recalculation of later records. This does not independently verify physical cash or bank statements.
Store-close API/browser flags remain default-off outside the test preview.

### Verification and local preview

Verified: 14 owned PostgreSQL tests across 111-113 (including rollback, variant
zero openings, accountant payment/report access, no double posting, stale
sources and concurrent writers); 17 legacy purchase/refund/report tests at
113; 32 focused API unit tests; 39 ledger/purchase/navigation UI tests;
and pre-integration source-coverage compatibility. TypeScript and the web
production build passed, with the existing large-chunk warning.

Authenticated HTTP checks against the local application and **tenali-test**
persisted a complete synthetic purchase/payment/goods-sale/COGS sequence:
two units received for 100, payments of 40 and 60, one unit sold for 80,
remaining stock one unit valued at 50. Its daily close recognized the already
posted sales without a duplicate voucher, then was reversed to leave the demo
store open. The `GLDEMO` store, synthetic supplier/product, inventory and COGS
ledgers are available for inspection. Synthetic seller/tax details are test
fixtures, not validated legal registration data.

Local preview: `http://127.0.0.1:5180` (API `http://127.0.0.1:8011`).
Select **all-posted** report scope to include integrated vouchers; manual-only
scope intentionally excludes them. Trial balance, balance sheet, P&L and GST
activity endpoints were checked over authenticated HTTP. These reports cover
recorded postings, not unentered history or a certified statutory return.
An actual temporary accountant login also verified purchase lookup access,
GST/financial reports, source previews and saved close history, while writes
to company/store/product settings and team administration were denied. Its
trial balance balanced and showed inventory 50; P&L showed COGS 50. Temporary
verification accounts were deactivated.

## End-to-end business flow on tenali-test (revisions 114-118)

Revisions 114-118 add the product sale ledger, valued stock openings/transfers and
write-offs, additive borrowing mappings, warehouse-fulfilled sales, and (118) store
cash accounts paying reviewed business expenses without being company accounts.
Each was applied to `tenali-test` after a public-schema backup.

An authenticated HTTP script against the local API (pointing at `tenali-test`)
created a fresh synthetic tenant set per run and passed all 29 steps:

- stores (offline, warehouse, online) and store cash/bank/UPI accounts;
- customer, vendor, lender and borrower parties; capital introduction; bank-to-cash
  transfer and reversal;
- store rent paid from store cash through an approved expense ledger (replay safe;
  unapproved ledger refused);
- GST purchase with stock receipt and part payment; valued stock, warehouse transfer
  and write-off at cost (unvalued adjustment refused);
- quotation; cash, UPI and credit ledger sales posting sale, GST, COGS and collection;
  cancellation of a ledger sale refused;
- online COD order fulfilled from the warehouse, delivered and settled into the ledger;
- borrowing ledgers reviewed, mapped and activated; borrowing, lending and partial
  repayments with party balances;
- chart of accounts across asset, liability, equity, income and expense; journal
  vouchers and reversal; exact purchase/sale/COGS/write-off voucher amounts;
- daily store close recognising already-posted sales without duplicates, sales blocked
  while closed, then reopen;
- trial balance (balanced), P&L, balance sheet, account ledger, day book, cash
  reconciliation, source coverage and dashboard figures.

Known limitations: UPI receipts settle into bank-type accounts; ledger sales cannot be
cancelled (use a sales return, revision 120); prepaid online orders are refused for fenced test tenants;
online dispatch needs an owner/admin/accountant; borrowing GL activation is
irreversible; store expenses need an approved, unused expense ledger and are
zero-tax only.

## Ledger groups, sales returns and the Accounting menu (revisions 119-120)

- **119 `ledger_account_groups`**: every ledger carries a Tally-style group
  (Bank Accounts, Cash-in-Hand, Sundry Debtors, Stock-in-Hand, Fixed Assets,
  Loans & Advances, Sundry Creditors, Secured/Unsecured Loans, Duties & Taxes,
  Capital Account, Sales/Purchase Accounts, Direct/Indirect Incomes and Expenses...).
  The trial balance, P&L and balance sheet return `group_totals`; `PUT /accounts/{id}`
  corrects a group (a group from another account type is refused).
- **120 `product_sale_returns`**: `POST /general-ledger/product-sale-returns` returns
  goods from a fully collected ledger sale. It posts one credit note (Dr sales and
  GST output, Cr receivable; Dr inventory, Cr COGS at the original cost), restocks
  the store, and refunds the customer from a mapped cash/bank account. Typed
  confirmation `RETURN GOODS AND REFUND`, replay-safe `request_key`, over-returns,
  unpaid sales and refunds on a closed store day are refused, and a return voucher
  cannot be reversed. Owned-Postgres test:
  `test_120_product_sale_returns_owned_postgres.py` (5/5).
- **Ledger directory**: `GET /general-ledger/reports/ledger-directory?as_of=` lists
  every store cash/bank account with its ledger balance, loan parties (owed by/to
  us), customer and supplier outstanding with their control ledgers, and group
  balances.
- **Business time zone**: the API sets the database session `TimeZone` to
  `TENALI_BUSINESS_TIMEZONE` (default `Asia/Kolkata`). Posting rules compare dates
  with `current_date`; in UTC, sales and purchases made after midnight IST were
  refused for "today".

The web app has an **Accounting** menu, with a help panel on each screen (what it is,
when to use it, steps, tip):

| Screen | Path |
|---|---|
| Accounting Dashboard | `/portal/accounting` |
| Getting Started Guide | `/portal/accounting/guide` |
| Cash & Bank Accounts | `/portal/accounts` |
| Business Payments, Receivables, Borrowing & Lending, Refund Settlements | existing screens |
| Store Daily Close | `/portal/accounting/store-close` |
| Sales Returns | `/portal/accounting/returns` |
| Ledgers (per store, loan party, customer, supplier, all) | `/portal/accounting/ledgers` |
| Chart of Accounts (type → group tree) | `/portal/accounting/chart` |
| Vouchers & Day Book | `/portal/accounting/vouchers` |
| Financial Statements (balance sheet, P&L, trial balance by group) | `/portal/accounting/statements` |
| Accounting Setup & Checks | `/portal/general-ledger` |

The "experimental"/"test tenant" wording is gone from the screens. The uppercase
confirmation phrases (for example `POST TEST OPENING ONLY`) and the per-company
allowlists remain: they are server-side rollout safety gates.

The tenali-test HTTP E2E now has 32 steps, adding a sales return (24b), the ledger
directory (30) and group classification (31).

## Store-first accounts, expenses, purchase requests and staff billing (revisions 121-123)

- **121 `money_account_classification`**: each cash, UPI, card or bank account has a
  `payment_channel` and an optional `store_id`. Creating an account links it to its
  own ledger automatically (`link_money_account_ledger`): cash goes to Cash-in-Hand,
  bank and UPI to Bank Accounts, and card to Current Assets as "card payments to be
  received". The account's opening balance is posted through the ledger. Products
  carry `inventory_purpose` (`for_sale` or `own_use`).
- **Billing is store-first**: pick the store, and the payment list shows only that
  store's accounts plus company accounts. The server refuses a payment account that
  belongs to another store. UPI and cash sales are settled at once. A card sale sits
  in the store's card account until the bank pays it out; record that payout as a
  transfer from the card account to the bank account.
- **Expenses** (formerly Business Payments): the paying account decides whether an
  expense belongs to a store (a store account) or to the company (a company
  account). `account_transactions.store_id` follows the paying account's store.
- **122 `store_purchase_requests`**: a store raises a purchase request; an owner,
  admin or accountant approves or rejects it; once bought, the store links the
  purchase bill (same store, not cancelled, used once). Routes are under
  `/purchases/requests`, and the screen is **Store Purchase Requests**. Linking is not
  yet compulsory for every purchase; the store close shows "No request linked".
- **Own-use items** (`inventory_purpose = own_use`) never appear in the online shop
  and cannot be billed. They stay in stock and in the inventory ledger, so each
  store's holdings remain visible.
- **Store close** now also lists the day's store expenses, store purchases (in the
  books / linked to a request), and the money in, out and net for each of the
  store's accounts. Only sales and customer payments that are not yet in the
  books are posted by the close; expenses and purchases are already posted one by
  one.
- **123 `store_staff_ledger_sales`**: posting a ledger goods sale uses a new
  `ledger_sale_authorized` gate that also admits active **staff**. The API limits
  staff to their own stores and to the company's saved sale ledgers. Staff without
  the accounts module can list (`GET /accounts`) only company accounts and their
  stores' accounts, with no personal accounts. Sales returns, purchases, write-offs,
  journals and the store close keep the owner/admin/accountant gate.
- Setup & Checks screen headings are now in plain language: "Is everything in the
  books?" and "Do the account balances match the books?".
- **124 `service_only_ledger_sales`**: `post_product_sale_from` no longer requires a
  product line, so a bill made only of services (delivery, repairs, installation)
  is posted like any other sale: revenue and output GST, with no stock or COGS.
  When ledger sales are active and the sale defaults are saved, Billing sends
  every invoice through `/general-ledger/product-sales`, and the plain
  `POST /billing/invoices` returns 409 so no counter sale can skip the books. The
  old pilot boxes ("Post this service invoice/purchase to the GST ledger") are
  hidden in such workspaces; service spending goes through **Expenses**.

The tenali-test HTTP E2E has 39 steps, adding:

- classified store accounts (24a);
- card sale and bank settlement, plus refusal of another store's account (24b);
- a store expense (24c);
- the purchase request lifecycle (24d);
- own-use items (24e);
- counter staff billing (24f);
- store close totals covering all of the above (25);
- a services-only bill posted to the books, and refusal of a plain invoice (25b).

## Card settlements, automatic shop accounts and company bank accounts (no new migration)

- **Card & Online Payment Settlements** (Accounting menu, accounts module only;
  `GET/POST /accounts/card-settlements`): lists every store card machine account,
  plus any non-cash account chosen as an online store's "Where online payments are
  held" account, with the money still waiting from the bank (same formula as the
  account tally). Recording a payout moves the amount paid in to the chosen bank or
  UPI account (category `card_settlement`). Any fee the bank or Razorpay kept is
  booked as an expense to the ledger `BANK-CHARGES` "Bank charges & card fees",
  which is created on first use. Paid in plus fee can never exceed what is waiting.
  Billing staff cannot open this screen; only the accounts team, who can see the
  bank statement, record payouts.
- **New shops get their money accounts**: creating an active offline shop also
  creates "<shop> cash drawer", "<shop> UPI" and "<shop> card machine", each linked
  to its ledger (Cash-in-Hand, Bank Accounts, Current Assets). The Stores form has a
  checkbox for this, on by default (`POST /stores?create_money_accounts=false` to
  skip it). Warehouses and online stores get none. Existing shops are not changed;
  add their accounts in Cash & Bank. The store "Settlement account" field is now
  shown only for online stores.
- **Company Setup → Bank Accounts**: lists the company's bank accounts with their
  ledgers, and adds new ones with "Balance in it today", which is posted as the
  opening balance.
- E2E 24a checks the automatic shop accounts and ledger groups. E2E 24b sells ₹200
  by card, refuses an over-settlement (199 + 5), settles 196 + 4 fee, and checks
  that the card account is cleared, the bank received 196, the fee ledger exists,
  and cash accounts are not listed as money to be received.

## Plain-English Accounts page and books switch (no new migration)

- The books switch (cash/bank/UPI/card accounts into the ledger) and the optional expense approvals panel moved from Cash & Bank Accounts to Accounting → Setup & checks (`BooksSetupPanels`).
- The confirmation phrase is now `SWITCH ON THE BOOKS` for both the cash and borrowing ledgers. The older `NEW TEST TENANT` phrase is still accepted by the API for existing callers.
- Store day close is allowed for any company whose books are switched on (`cash_gl_active`), in addition to `TENALI_STORE_DAILY_CLOSE_COMPANY_IDS`. The master flag `TENALI_STORE_DAILY_CLOSE_ENABLED` still applies.
- The Accounts page sections were renamed and explained in plain English: Balance of each account, Lock a finished period, Money in and out by day, month or year.
- Known gaps at the time: existing companies with history could not switch on the books, and loans had no interest handling. Both are covered by the next section.

## Company books setup, start from today, loan interest (migration 125)

- Wording: "Supplier" replaces "Vendor" across the web app (same records).
- `books_access.py` centralises the books feature checks (env allow-lists or a company whose books are on, plus `TENALI_BOOKS_SELF_SERVE_ENABLED` for self-service).
- **Company Setup → Books** (`/company/books`):
  - New company: `POST /company/books/open` creates the 25 standard ledgers, links every cash/bank/UPI/card account (including the main office accounts) and every loan party to its ledger, then switches the books on. New accounts added later are linked automatically.
  - Company that already trades: `GET /company/books/start-preview` shows what the company owns and owes today (money balances, stock value, customer and supplier dues, loans) and any problems that block the start. `POST /company/books/start` with the typed confirmation posts one balanced opening voucher dated today and switches the books on. Old history is not re-posted; old customer/supplier dues are cleared against the opening balances when they are paid.
  - Each step commits separately; if switching on fails, the status shows `finish` and `POST /company/books/finish` retries it.
  - Limits: the start date is always today; the start is blocked by negative balances or stock already valued in the books; reversing a payment on an old due is not supported.
- **Loan interest** (`/settlements/loan-terms`, `/settlements/loan-instalments`): save an annual rate and monthly instalment per lender or borrower. Each instalment is split into interest (rate ÷ 1200 × what is still owed, capped at the instalment) and principal (capped at what is owed). The split is a suggestion and can be edited. Interest paid posts to Interest Expense, and interest received to Interest Income. Instalments carry an idempotency key, so a retry does not post twice. Interest is not accrued automatically each month.
- Verified: `api/tests/test_loan_interest.py` (interest maths) and an HTTP script that runs both the open and start flows on fresh test workspaces: ledgers balanced, opening voucher balanced, old dues cleared, inventory carried in, a 12% instalment split 800 + 200, replay safe, and later sales and purchases posted.

## Operations/Accounting split, setup wizard, company money on closed store days (migration 126)

- **Portal split:** the Operations Portal home shows an Operations dashboard card and an Accounting dashboard card, and groups screens into Operations, Accounting and Admin & Setup. Reports & Exports moved to Accounting.
- **Setup wizard** (`/portal/setup`, admin only): eight steps (how it works, your business, shops and cash counters, open the books, bank accounts, owner's money and loans, check the links, daily/monthly/yearly routine). Each step explains itself in plain English and links to the normal screen. Existing screens are unchanged.
- **Migration 126 (`126_store_close_company_money`):** `store_close_tender_guard` used to refuse every account transaction tagged with a closed store and day. Company-level entries are tagged with the main store, so closing the main store froze company bank payments for that day. A closed day now locks only (a) sales receipts (`invoice` / `receivable_payment`, and reversals of them) for that store, and (b) movements in or out of accounts owned by that store (`accounts.store_id`). Downgrade restores the 113 rule.
- **Store close screen:** the five ledgers (customers who owe us, sales, CGST/SGST/IGST collected) are pre-filled from the standard ledger codes and kept under "Advanced".
- **Verified:** a scripted business scenario on tenali-test (setup, two trading days, monthly and yearly payments, GST, refund, card payout, loan instalments, two store closes) passed 174/174 checks. The books were balanced, every money account matched its ledger, and both dashboards were correct. Full report with screenshots: [SETUP_AND_SCENARIO_TEST_REPORT.md](SETUP_AND_SCENARIO_TEST_REPORT.md).
- **Limits:** goods bills and purchases can only be dated today; loan interest is suggested per instalment, not accrued automatically.

## First-day setup tab, accounting tabs, opening-balance wording (web only)

- **First-day setup** is now a tab of Company Setup (the old `/portal/setup` address redirects to it), and the separate "Setup Wizard" menu entry is gone. The tab is the default until setup is complete: business details, at least one shop, books on, at least one company bank account, and every money account linked. Owner's money and loans are optional. After that the tab is hidden, with a "Run first-day setup again" link. Opening the tab directly shows "Setup complete — use Company details for changes". The rule is in `web/src/features/setupProgress.ts` and is shared by Company Setup and the portal home card.
- **Bank accounts and books status** moved out of Company Setup into Accounting → **Bank accounts & opening balances** (`/portal/accounting/bank-accounts`).
- **Accounting tabs:** one tab bar, rendered by a shared route layout on every accounting screen, grouped into Record (manual entries), Reports (view only) and Setup & help. Expenses, Customer collections, Borrowing & lending, Refunds and Reports & exports now have tabs too. Tabs follow the same role and module rules as the side menu. A test checks that every Accounting menu entry has a tab.
- **Opening balance wording:** the bank form asks for the "Closing balance on <yesterday's date>". This becomes today's opening balance. The opening entry is still dated today, the day the account or books start. Start-from-today advises running it before the first sale of the day. No backend change.
