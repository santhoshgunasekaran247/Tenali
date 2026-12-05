# Inventory valuation foundation (limited test-only integration)

## Current status at revision 108

Guarded test-only paths cover stock transfers, exact transfer reversals and
standalone reviewed goods receipts. They require a privileged, immutable test
inventory fence installed after a same-day opening review. The receipt path also
requires its own test-only allowlist and explicit review of each cost and
liability mapping. The feature remains default-off: these migrations allowlist
or fence no companies, and no hosted database was changed. Stock, valuation,
document and ledger evidence commit together. Transfers require explicit
openings and reconciled quantities at both stores; their reversals require both
original valuation legs to remain latest and physical stock to reconcile.

Transfers do not change total inventory value, so they are GL-neutral and post
no voucher. Revision 108 separately supports the narrowly gated test goods sale
described below. This is **not complete operational inventory accounting**.
Ordinary purchase receipts, other sales issues, manual adjustments, returns, online
commerce, cancellations/refunds, deletion/merge, historical openings and
financial reports remain unintegrated; fenced tenants fail closed on those stock writers. AI
transfer actions also remain unavailable for fenced tenants until they use the
same guarded adapter. No cost is inferred retrospectively. Revisions 099–104
are local only; migrations 102–104 are irreversible.

## Earlier unwired transfer experiment (historical)

The following describes the implementation and test state before revision 102;
the current behavior and limitations are summarized above and in the revision
102 section below.

`inventory_valuation_transfer.transfer_with_valuation` is an internal experiment,
not called by any route or business workflow and not an activation mechanism.
Inside a caller-owned transaction and savepoint it invokes the existing stock
transfer, then writes matching valuation transfer events for each line. It needs
an idempotency key, explicit openings at both stores and matching operational
quantities; it checks quantities again after posting. A replay of an old transfer
without valuation evidence fails instead of inventing costs. A retry also checks
the persisted transfer document and stock movements against the original request,
and requires current stock quantities to match valuation. It still returns the
original result after later reconciled activity, reversal, or period closure.
The caller must commit or roll back; there is no GL posting.

The separate, equally unwired `reverse_transfer_with_valuation` experiment reverses
the exact original valuation legs and stock transfer in one caller-owned transaction.
It requires matching original movement and valuation evidence, reconciled quantities
and both original valuation legs to be latest. The existing operational reversal
uses today's date and rejects a repeat reversal; this helper preserves that behavior.
An error rolls back all staged reversal legs. Isolated PostgreSQL tests cover exact
value restoration, concurrent reversals, closed periods, tenant/store isolation,
changed evidence, later valuation activity and multi-line rollback.
On the separate revision-090 Supabase test project, a rollback-only experiment
also transferred one of three units valued at 10.00 for each of three synthetic
tenants, then reversed it. Each transfer moved 3.33 of value and each reversal
restored the original quantities and 10.00 value. Tenant-visible transfer counts
were checked, no ledger voucher was posted, deferred constraints passed, and the
synthetic tenants were absent after rollback. The test used a privileged login
with `SET ROLE`; it did not test restricted-login authentication, operational
inventory accounting or COGS.
The 19 isolated transfer/reversal regression cases also passed at revision 090,
including rollback, concurrency, changed evidence and tenant/store isolation.
These exercise the same unwired helper, not operational valuation or COGS.

**Do not wire or activate this helper yet.** The current database does not
fail closed against every legacy stock mutation: manual adjustments, commerce
receipts/sales, transfer reversals, transaction deletion, product merge and direct
stock balance or movement changes can bypass it. It also lacks a persisted,
reviewed activation policy that prevents later flag-off, database-enforced
one-to-one linkage between stock changes and valuation transfer events, and
guards on later postings to the reviewed inventory GL account.
Checking only the two transfer pools cannot establish tenant-wide reconciliation.
The experimental helper relies on cooperating application stock locks; direct
writers and transaction deletion do not necessarily follow its lock order. No
activation UI/API has been added while those guards remain unproven.
Manual inventory adjustments and stock transfers, including transfer reversals,
take the tenant period lock before product locks and require READ COMMITTED
isolation. Product merge and deletion also take it before product locks, and AI
execution takes it before its reference locks. This prevents those application
mutations from overlapping a review holding the same lock, but does not keep a
review valid after they commit. The lock also serializes these application
paths with period closure. Migration 085 requires READ COMMITTED and the same
tenant lock before runtime-role statements modifying stock balances or movements,
including direct SQL. Movement attribution takes that lock before AI reference
locks. The fence does not make stock and valuation match, reject direct stock
writes in closed periods, constrain privileged database roles, or enable valuation.
On a disposable PostgreSQL cluster, migration 085 was downgraded and reapplied
without losing a test stock balance; the reapplied fence rejected a
repeatable-read stock write. Tests also exercised reviewed transfer deletion,
goods sale and cancellation, COD online dispatch, pay-at-pickup, and transfer
reversal under the fence. These checks do not establish safety for all stock writers or
validate a production rollback.
A separate three-tenant stock test exercises adjustments, transfers, reversals,
tenant isolation and closed-period rejection. It does not test inventory value
or accounting entries.
The inventory review, operational writer and three-tenant stock regressions
also passed with migration 086's legacy-return fence installed; this does not
address the valuation and privileged-writer limitations above.
Confirming a pending goods receipt also
locks the period before the purchase row and checks today's period before
booking stock. Its supplied receipt timestamp remains informational; this is
not historical inventory valuation. Purchases marked "received now" likewise
check today's period for stock booking, in addition to the purchase-date check.

Migration 076 adds immutable, tenant-scoped **review-only** records. Each records
the current database date, an owner/admin reviewer, an active asset account, a
reviewed value and the opening-event and posted-ledger-line IDs examined. The
database checks that current stock quantities match explicit latest opening
events and that the reviewed amount matches both those values and the account's
posted balance. It refuses future-dated posted entries in that account. The
state is permanently `review_only`; attempts to activate it fail. Reviews are
snapshots, not cutovers: stock writers do not share an activation fence, so a
review can become stale immediately, and matching sums do not prove historical
ownership, tax treatment or opening GL correctness. The database also requires
READ COMMITTED for review insertion, including direct
runtime inserts, to prevent evidence from an older repeatable-read snapshot.
This isolation check does not serialize stock writers that bypass the period lock.
In particular, transfer
reversals and reviewed deletion can still change physical stock without
valuation. A safe cutover must serialize all such writes, reconcile again inside
that fence, and enforce matching immutable transfer, movement, balance and
valuation evidence before exposing activation. Neither experimental transfer helper
guards other writers. There is deliberately no route
or wiring to operational transfers.

The internal `check_review_snapshot` rechecks the reviewed opening event and
ledger line IDs, stock quantities, current account and value, and future
postings under the tenant period lock at READ COMMITTED. It is not exposed
through an API and always reports activation unavailable. A matching snapshot
is only a point-in-time comparison: it cannot prove the opening costs, establish
stock-to-valuation/GL links, or protect against later or privileged writes.
Disposable PostgreSQL tests through revision 098 exercise missing/matching
openings, stock and valuation drift, equal-net ledger changes, future postings,
tenant isolation and a recheck waiting on a stock writer.

## Arithmetic contract

`app.services.inventory_valuation` is a pure, database-free calculation module.
Each pool is identified by UUIDs for company, stock-holding store, product and
optional variant. The caller supplies immutable event UUIDs, effective dates, and exact
Decimal-compatible values, never floats. Quantity is nonnegative `numeric(14,3)`;
book value and explicitly supplied total receipt/opening cost are nonnegative
`numeric(14,2)`. Zero cost is valid only when explicitly supplied. An explicit
opening event, including zero/zero for an empty pool, is required before any
receipt or issue. No catalog, vendor offer, sale price or historical cost is
inferred.

`opening`, `receipt` and `issue` return an event with immutable before/after
balances and its quantity and cost. An issue consumes moving weighted-average
value, rounded half-up to currency precision; the final issue takes the entire
remaining book value, eliminating rounding residue. Insufficient stock, excessive
precision or range, and effective dates earlier than the latest pool event fail.
Same-day events are calculated in append order, not reordered retrospectively.
`transfer` produces two events with the same value between different stores of
the same company and item; both pools must already have explicit openings.
`reverse` restores the exact pre-event state only when the original is still the
latest event in that pool; it also checks the event's identity, pool, dates and
quantity/value arithmetic, including weighted-average issue cost. Opening and
reversal events cannot be reversed. This checks supplied event consistency, not
its authenticity or linkage to operational stock. A
transfer reversal would require both legs to satisfy this rule and be persisted
atomically. Returns need an explicitly justified original cost and linkage; the
arithmetic module does not validate or enforce return policy.

## Internal event writer and reads

`app.services.inventory_valuation_store` provides `post_opening`, `post_receipt`,
`post_issue`, `post_transfer`, `reverse_request`, `get_balance` and `list_events`.
Writes require a `Pool`, a stable `Source(type, id, line)`, effective date and
explicit exact quantity; opening and receipt additionally require total cost.
Transfers require two pools. Reversal identifies the original **request**, so a
transfer's two legs are reversed together or neither is. Read results disclose
whether a pool has an opening; an unopened pool is not a valued zero opening.
Same source with the same normalized input replays the original request and
events, even after period closure; different input returns a conflict. Persisted
request IDs and event IDs are generated by the service.

The service requires matching tenant context and checks permitted stores, product,
variant, stock-holding store and period. It coordinates with period closure
using the GL period advisory lock and acquires pool advisory locks in deterministic
company/product/variant/store key order. It reads a monotonically numbered chain
per pool and rejects earlier dates or reversals where either affected pool has
later activity. Writes require PostgreSQL `READ COMMITTED` isolation so reads
after waiting for an advisory lock see the latest committed chain. An inner
savepoint rolls back partial requests if an event write
fails. It never commits: the caller owns the outer transaction and must roll it
back on errors, and must atomically coordinate stock and GL before any operational
use. No authorization beyond tenant/store checks is implied; callers must enforce
their own module/role permissions.

Migration 071 supplies tenant RLS, composite tenant foreign keys, append-only
request/event triggers, chain/rounding/period checks, source uniqueness and a
deferred request-completeness check. The runtime role receives SELECT and INSERT,
but no update or delete. Direct inserts can still misrepresent acquisition cost,
source facts or actor identity and bypass the service's complete contract; INSERT
privileges are not an activation mechanism. Only trusted application code should
call the writer. The PostgreSQL integration tests and a fresh migration chain
through 072 passed on an isolated PostgreSQL 17.12 cluster. Focused concurrency
tests on a separate disposable PostgreSQL 17.12 cluster covered first openings,
source replay, competing and opposite-direction transfers, period closure in both
orders, tenant isolation, and exact value conservation. They use independent
connections and verify actual lock blocking. They do not prove all concurrency
interleavings or operational stock/GL integration.

The optional `test_inventory_valuation_postgres.py` requires a separately
provisioned, explicitly configured loopback test database with a different name
from the application database; its DDL and data are rolled back. The separate
`test_inventory_valuation_concurrency_postgres.py` additionally requires
`TENALI_INVENTORY_CONCURRENCY_TEST=1`: it commits a uniquely named schema and
test data so other connections can see them and intentionally does not drop
them. Run it only against a disposable cluster that will be discarded. Set
`DATABASE_URL` to a separate disposable loopback database and disable dotenv
loading before importing application or Alembic modules, so a local `.env`
cannot redirect the test process to a configured application database.
The experimental transfer and review PostgreSQL suites have separate explicit
opt-ins and require fresh, empty databases in a disposable loopback cluster;
their committed fixtures are not automatically deleted.

## Required before activation

* Agree a reviewed cutover and reconcile every owned inventory pool's opening
  quantity and book value to stock and opening ledger balances. Do not fabricate
  openings for historical stock. Define treatment of consignment and UOM.
* Extend isolated PostgreSQL concurrency testing to rollback, period reopening,
    failure recovery and end-to-end operational integration. Review database role
    privileges and ensure every intended writer and period-lock mutator uses the
    same locking protocol. The existing period-close and period-reopen services
    now acquire this lock.
* Atomically record operational stock movement, valuation event and balanced GL
  voucher in the same transaction. Protect against stock bypass, deletion,
  merge, cancellation, refunds and reversal paths. Existing stock adjustment,
  transfers, commerce stock, direct product merge and transaction deletion paths
  do not presently do this.
* For purchases, require the actual received quantity and explicitly approved
  total acquisition cost, excluding recoverable GST and including approved
  nonrecoverable tax and attributable landed costs. Receipt versus invoice date,
  discounts, cost allocation, returns and GRNI policy must be explicit. Sales
  and returns need reliable original event linkage for COGS and reversals. Do
  not value returns from today's catalog price or assume all tax is recoverable.
* Add a tenant feature gate that defaults off and cannot be enabled until all
  stock mutation paths and opening reconciliation are covered. When enabled,
  reject unsupported operations or missing inputs rather than silently skipping
  valuation. Add explicit cost entry where needed, access controls, reporting,
  integration and concurrency tests against an isolated PostgreSQL instance,
  and accountant-reviewed reconciliation before use.

No operational data was deleted to develop or test this foundation.

## Cutover decision and demonstrated blockers

The test-tenant cutover and valued-transfer subset remain **unwired**. Migration
076's immutable review is not an activation record. Migration 085 adds a
runtime-role statement-level fence for stock balances and movements, but cannot
keep a review valid after a later write or constrain privileged writers. The
following remain observable on a disposable PostgreSQL 17 cluster through
migration 085, using `tenali_runtime`:

* A later balanced voucher can post to the reviewed inventory account without
  any valuation event, making the reviewed ledger value stale.
* Runtime valuation opening and receipt events can commit without any
  corresponding stock balance or stock movement. Conversely, legacy transfers
  can commit without valuation events. Existing helper-level checks do not make
  the relationship a database invariant.

`test_inventory_review_snapshot_owned_postgres.py` verifies runtime stock writes
wait for a concurrent review, and also demonstrates the remaining unsafe
behaviors. It is not a test of a safe cutover. The unwired reversal tests also
exercise a legacy transfer with no valuation evidence.
At migration 086, 19 disposable-cluster tests also passed for the unwired
transfer helper and reversals, including retries, concurrent reversals, failed
valuation rollback, stock evidence mismatch and tenant/store access. These
tests do not establish that operational inventory valuation is safe to enable.

Safe activation needs an irreversible, test-tenant-only database policy and a
shared, consistently ordered fence acquired **before** all direct and application
stock writes, deletions and merges, period changes, relevant GL writes and the
cutover reconciliation. Under that fence it must recheck complete explicit
openings and the reviewed posted ledger, including future postings. Database
constraints or controlled privileges must enforce immutable, tenant/store-scoped
stock document, movement, balance and valuation links in both directions, for
each transfer and exact reversal, and block unsupported writers even when
application flags change or callers bypass helpers. The existing runtime
privileges and tenant-only RLS do not provide that proof. Lock ordering, stale
snapshots, direct DML, concurrent cutovers and period closure all need isolated
adversarial tests. Until those invariants are implemented and verified together,
there is no safe activation switch.

## Revision 099: test quarantine, not activation

Revision 099 is local and has not been applied to any hosted database. It creates
a default-empty protected test allowlist and an immutable `quarantined` fence.
Only a privileged database operator can insert them; there is no runtime API or
feature flag. A fence requires a same-day review and, while holding the tenant
period lock, rechecks stock against explicit opening events and their exact IDs,
the reviewed active inventory account, ledger value and line IDs, and future
postings. A stale snapshot cannot be quarantined. No quantity or cost is invented.

Once committed, the fence rejects `tenali_runtime` stock balance and movement
writes, valuation requests and events, changes to the selected inventory GL
account, lines on it, and changes or posting of existing vouchers containing
such lines. It also applies when a runtime caller enters a security-definer
function. Other ledger accounts remain usable. It has no bypass or operational
state and removing its test allowlist entry does not remove the fence. This
intentionally **stops inventory operations** for the selected tenant; do not
install it as an activation mechanism. Downgrade is refused.

Even with no fenced tenants, revision 099 makes runtime writes to the covered
tables acquire the tenant period lock and require READ COMMITTED. This is
necessary to serialize a fence with pre-existing writers, but changes the
isolation and locking requirements of GL-account and valuation-request writes
for every tenant. Covered row writes made under the runtime role, including
inside security-definer functions, must also match its current tenant context.
Hosted compatibility and lock ordering need separate review.
The guards cover the restricted runtime role, not an owner, superuser, other
privileged login, or a role allowed to bypass triggers. Runtime tenant identity
still comes from an application-set session variable, not independent database
authentication. They do not prove all stock-affecting metadata and privileged
writers are fenced or that opening value is factually correct. No valuation/GL
event link, operational posting, returns, reversal or COGS is implemented.

At revision 099, no valuation/GL event link, operational posting, returns,
reversal or COGS had been implemented; revision 102 adds only a GL-neutral
transfer/reversal valuation subset. The following tests document the original
099 quarantine behavior.

On disposable PostgreSQL 17 through revision 099, focused tests cover default-off
writes, explicit openings and stale reviews, direct stock/valuation/GL attempts,
preexisting unposted vouchers, security-definer calls, tenant isolation,
immutable quarantine, rollback and both stock/fence lock orders, and a concurrent
ledger posting. Separate default-off inventory/purchase regression tests passed.
This is not a production safety proof or authorization to enable a tenant.

The original local revision 099 role-setting check was bypassed in disposable
tests by a native `tenali_runtime` login with `role = none`, including inside
security-definer calls. A runtime-owned security-definer call without `SET ROLE`
also bypassed it. The local revision now checks session user, current user and
the role setting; fresh-cluster tests exercise all three paths. Enabling runtime
login was only a disposable adversarial test, not a recommended configuration.
Editing a migration does not repair databases already at revision 099; such a
database would require a separately reviewed corrective migration.

## Disabled earlier nested-definer draft (historical)

A disposable-cluster test exposed another revision-099 bypass: a restricted login
without `SET ROLE` called a runtime-owned security-definer function, which called
an owner-owned security-definer stock writer. At the final trigger, the session
user was the login, the current user was the owner, and the role setting was
`none`; the revision-099 identity checks did not detect the restricted caller.
The test deliberately created those functions and granted execute to the login;
it does not assert such a callable chain exists in a hosted deployment.

An earlier proposed correction and test remain `.disabled` files and were not
part of the Alembic chain. The real revision 100 is
`100_purchase_retry_guard_fix`. The correction was not applied to revision 102;
revision 103 below is a separate fix for that chain.

## Revision 102: guarded test-only transfer valuation

The local revision 102 follows `101_test_gst_refund_review`; its short Alembic
identifier is `102_test_inventory_transfer` to fit Alembic's 32-character
version column. It adds no allowlist entries or fences. For a company that an
operator has separately quarantined under revision 099, the inventory API
routes transfers and exact reversals through the valuation adapter. The
database authorization is transaction-scoped and private; row and deferred
constraints require the exact transfer movements, one balance change per pool,
matching valuation requests/events and reconciled final stock. A bare
authorization cannot commit without the matching valuation evidence. Failed
valuation, stale stock or a failed commit rolls back operational changes.

Transfers conserve total inventory value and therefore produce no GL voucher.
The inventory account is not activated for COGS. The adapter requires an
idempotency key and explicit matching openings; legacy transfer replays without
complete valuation evidence are rejected. Reversal is exact and latest-event
only. Other stock writers remain blocked for fenced tenants, including purchase
receipts, sales, adjustments, online orders and AI transfer paths not wired to
the adapter. Cancellation, refunds, product merge/deletion and returns remain
unsupported.

On a freshly migrated owned PostgreSQL 17 disposable cluster through revision
102, six integration tests passed: linked transfer and GL neutrality, exact
reversal, drift rejection, rollback on injected valuation failure, and both
application and direct-database attempts to bypass valuation. The fixture
included an explicit same-day opening review and inventory GL snapshot. These
results are not a hosted migration, COGS integration, complete inventory
cutover or accountant review. Revision 102 has no downgrade.

## Revision 103: restricted-session fence hardening, no COGS

On an owned PostgreSQL cluster at revision 102, a restricted login with
`role = none` invoked a runtime-owned definer which invoked an owner-owned
definer, and inserted a line on the fenced inventory account. Revision 103
classifies the original session login rather than the nested function owner.
It also guards deferred transfer-document authorization and prevents restricted
updates or deletes of fenced transfer documents.
The fence table owner, superusers and BYPASSRLS logins remain trusted; an
explicit runtime role is always restricted. Trigger functions enforce the
existing tenant and READ COMMITTED requirements even for unfenced restricted
sessions, including inside definer calls. This can affect existing privileged
definer workflows and needs a role/grant review before deployment.

Twenty-four owned-cluster tests at 103 cover nested stock, ledger and transfer
document calls, cross-tenant rejection, an unfenced scoped stock write, linked
transfer/reversal, rollback, retry and concurrent transfers. The migration
neither enables a tenant nor changes hosted databases and cannot be downgraded.

At revision 103, receipt and COGS posting remained disabled. Purchase receipt confirmation may
book stock for an earlier purchase using today's stock date without a reviewed
receipt cost or landed-cost/tax treatment; ordinary goods purchases have no
goods GL integration. Invoice stock booking likewise has no integrated goods
revenue/receivable policy: the existing sales ledger is service-only. Safe
activation requires explicit reviewed receipt costs and account mappings,
database-enforced links joining each operational document, stock mutation,
valuation event and balanced GL voucher, replay and concurrency guarantees, and
guards or coordinated support for document cancellation and voucher reversal.
Posting only COGS would leave the underlying goods accounting incomplete.

## Revision 104: standalone test-only goods receipt

Revision `104_test_inventory_receipt` adds an individually reviewed,
single-item receipt, not a purchase-document integration. A verified owner or
administrator must explicitly attest that the receipt is standalone and
unlinked to a purchase, has no tax or landed costs, and approve an exact positive
total cost, quantity, store, product and active liability account. The
case-insensitive external reference is unique within the tenant. Review and
first posting require today's open accounting period, and first posting requires a
pre-existing explicit, physically reconciled valuation opening. No historical
cost is inferred. A reviewer must independently avoid duplicating an existing
purchase or other external record.

Posting atomically increases physical stock, appends the receipt valuation and
posts a two-line voucher debiting the fenced inventory asset and crediting the
reviewed liability. The immutable review links the movement, valuation request
and voucher. Retrying the same review returns the original links even after the
period closes; a changed
review under the same reference is rejected. Private transaction-bound
authorization and deferred checks fence unlinked stock and ledger writes.
Receipt or voucher reversal, cancellation, vendor subledger/payment settlement,
tax, landed costs, multi-line receipt documents and ordinary purchase
confirmation remain unsupported. Sales and COGS remain fenced.

The HTTP endpoints under `/general-ledger/test-inventory-receipt-reviews`
create/list reviews and post `/{review_id}/post`. They require
`TENALI_GENERAL_LEDGER_ENABLED=true`,
`TENALI_TEST_INVENTORY_RECEIPTS_ENABLED=true`, the company UUID in
`TENALI_TEST_INVENTORY_RECEIPT_COMPANY_IDS`, a protected reviewer session, and
the separately privileged database receipt allowlist and inventory fence.
The flags and allowlists default off and the migration does not populate them.
Migration 104 is irreversible; evaluate role grants and the effect on existing
trigger functions before any deployment.

The standalone web component `TestInventoryReceipts` in
`web/src/components/TestInventoryReceipts.tsx` is not integrated into a page.
It requires an `AuthProvider` and owner/admin session, and its own
`VITE_TEST_INVENTORY_RECEIPTS_ENABLED=true` build-time flag, which defaults off.
The backend gates above remain mandatory. Interrupted requests must be refreshed
or retried with the same review/reference. Retry details are saved before a
write in `sessionStorage` scoped to the company and user, and survive reloads
in the same tab. Invalid or unavailable storage blocks new writes until evidence
is independently checked and the operator explicitly confirms clearing it.
Session storage does not protect another tab, device, or a cleared browser
session; independently check existing evidence before creating replacements.
The optional `onLedgerChange` prop is called before and after each posting
request, including retries, so a parent can invalidate stale ledger reports.

On owned disposable PostgreSQL 17, 34 receipt, transfer and fence tests passed,
including atomic posting, nested-definer fencing, retry and concurrent retry,
injected ledger failure and rollback, tenant/period isolation, and default-off
behavior. They do not establish purchase accounting or COGS support.

## Goods-sale COGS remains blocked at revision 105

The existing invoice path cannot safely be enabled for fenced goods. It calls
`book_stock` inside `BillingService.create_invoice`; the database quarantine
rejects that stock mutation before an invoice can commit. Valuation `post_issue`
is not connected to the invoice, and the stock and inventory-account exceptions
in revisions 102 and 104 are specifically for linked transfers and reviewed
standalone receipts, not sales.

Posting only an inventory/COGS voucher would omit the sale's receivable and
revenue. The existing sales policy and its deferred invoice verifier require
service-only, zero-tax invoices and reject product lines and invoice stock
movements; the test GST sales poster likewise requires non-stock service lines.
There is no reviewed goods-sales receivable/revenue/COGS mapping or protected
invoice-to-stock-to-valuation-to-voucher linkage. Invoice cancellation currently
returns physical goods through `book_stock`, without reversing their exact
valuation or a COGS voucher. Existing service/GST cancellation and collection
guards do not supply that goods-sale lifecycle.

A safe implementation needs a separately reviewed, explicitly test-allowlisted
goods policy; atomic invoice, receivable/revenue, stock issue, weighted-average
valuation and COGS/inventory evidence; database-enforced complete links and
writer fences; same-key retry and period/pool concurrency checks; and either
linked reversal/return support or explicit database-level rejection of every
cancellation and reversal path. Goods collections, mixed or taxed lines, online
orders and other unsupported writers must remain fenced. The 103 global trigger
effects also require a deployment role/workload review. None of these
requirements is solved by changing a feature flag or inventing a historical cost.

On an owned disposable PostgreSQL 17 cluster upgraded through revision 105, the
real `BillingService.create_invoice` path was exercised with two concurrent
attempts using the same invoice key and reconciled opening stock. Both were
rejected by the quarantine; neither invoice, retry record, invoice stock movement,
invoice valuation request nor sales voucher committed, and the original stock
and value remained unchanged. This is a fail-closed blocker test, not a COGS
integration or cancellation test.

## Revision 106: non-posting goods-sales mapping review

`106_test_goods_sale_cogs` records immutable `review_only` evidence for four
distinct active tenant accounts: receivable and inventory assets, revenue income,
and COGS expense. If an inventory fence exists, the selected inventory account
must match it. A transaction-bound protected owner/admin proof, READ COMMITTED,
and a separately administered database test allowlist are required; the API
additionally requires `TENALI_GENERAL_LEDGER_ENABLED=true`,
`TENALI_TEST_GOODS_SALES_REVIEW_ENABLED=true`, and the company UUID in
`TENALI_TEST_GOODS_SALES_REVIEW_COMPANY_IDS`. These gates default off.

The create/list endpoints are under
`/general-ledger/test-goods-sales-mapping-reviews`. Creation requires an explicit
non-posting attestation and a tenant-unique, case-insensitive review reference;
exact same-reviewer retries return the existing record and changed values
conflict. A review is historical evidence, not an activation: account status,
inventory-fence identity and all other prerequisites must be revalidated by any
future posting path. This revision does not create invoices, mutate stock, book
valuation, post vouchers, support cancellation, or enable COGS.

The local ledger page has a separate owner/admin review form behind
`VITE_TEST_GOODS_SALES_REVIEW_ENABLED=true`; the backend and database gates
remain mandatory. The form saves an uncertain request in tab-scoped session
storage and retries only the same reference and values. If saved evidence is
unreadable, it blocks new reviews until an operator checks the evidence and
explicitly clears it. The list is limited to 100 and cannot prove that a
review is absent. This form is not an accountant or CA certification.

## Revision 108: guarded test goods invoice and COGS

The default-off `/general-ledger/test-goods-sales-invoices` endpoint uses the
existing billing flow for a single unpaid, zero-tax goods line in the invoice
store. It requires the GL and `TENALI_TEST_GOODS_SALES_POSTING_ENABLED` flags,
the company in `TENALI_TEST_GOODS_SALES_POSTING_COMPANY_IDS`, a separately
administered database posting allowlist, current protected owner/admin proof,
and a revision 106 reviewed mapping whose accounts remain active and match the
inventory fence. No companies are allowlisted by the migration.

Within one transaction the invoice and receivable are linked to a physical
stock issue, reconciled weighted-average valuation issue, and balanced
receivable/revenue/COGS/inventory voucher. It requires an explicit reconciled
opening, sufficient stock, a positive rounded cost and an open current period;
there is no retrospective cost inference. Exact submission retries replay the
original evidence. Concurrent sales and period closures serialize.

Collections, invoice cancellation, returns and voucher reversal for these
invoices are explicitly blocked at application and database boundaries; no
replacement lifecycle is implied. Taxes, mixed lines, paid invoices, split
fulfilment stores, other invoice paths and online sales are not integrated.
The migration is irreversible and must be reviewed and tested before any
deployment. Tests used only an owned disposable PostgreSQL cluster.

The optional billing-page panel has its own default-off
`VITE_TEST_GOODS_INVOICE_ENABLED=true` gate and is visible only to owners and
administrators. It uses actual customers, stock stores, products, variants and
reviewed mappings; listing mappings also requires the separately gated review
service. Quantities and rates are sent as exact decimal strings. The invoice
response may encode top-level database decimals as JSON numbers, while document
line amounts are strings; the panel verifies both forms against its saved
request and linked IDs before clearing it. Uncertain requests are retained in
actor/tenant-scoped tab session storage. Corrupt or unavailable storage blocks
new requests until independently checked and explicitly cleared.

**Deployment risk:** revision 108 installs global row triggers on shared
`invoices`, `receivables`, `receivable_payments`, `account_transactions`,
`stock_movements`, `gl_vouchers`, `posting_requests`, and
`inventory_valuation_requests` tables, including for non-allowlisted and
unfenced companies. Related-row guards may lock the referenced invoice even
when no goods-sale link exists. Revision 103's pre-existing inventory/ledger
statement guards also impose tenant context, READ COMMITTED and transaction
advisory locking on restricted logins, including unfenced companies. These
global trigger, permission, lock-order and performance effects require review
before any hosted deployment; default-off flags do not remove them. Owned
PostgreSQL tests exercised unfenced legacy stock adjustment, goods sale,
collection, cancellation and an unrelated balanced voucher, but do not prove
compatibility with every production login, workload or integration.
