# Opt-in experimental general-ledger interface

The HTTP and web interface is disabled unless `TENALI_GENERAL_LEDGER_ENABLED=true`
is set for the API process and `VITE_GENERAL_LEDGER_ENABLED=true` is set at web build
time. Both settings default to off. Do not enable or deploy this interface as an
accounting system.

## Test-only GST service invoices

Revision 094 adds an experimental path for a newly created, unpaid, non-stock
GST service invoice. It atomically posts receivables, revenue and the invoice's
CGST, SGST and IGST components to a reviewed account mapping. Cancellation
posts an exact linked reversal and closes the receivable. Revision 095 adds
separately enabled test collections and immediate same-account refund reversals,
described below. Stock, historical invoices and general refund/payment status
changes are not supported. A separate restricted test-service purchase GST path
exists; it is not general goods-purchase accounting. This is not a GST return
or evidence of tax compliance.

The ledger page's mapping review and the billing page's optional test invoice
controls require `VITE_TEST_SALES_GST_ENABLED=true`. API access additionally
requires `TENALI_GENERAL_LEDGER_ENABLED=true`, `TENALI_SALES_GST_REVIEW_TEST_ENABLED=true`,
`TENALI_TEST_SALES_GST_ENABLED=true`, the tenant UUID in both
`TENALI_SALES_GST_REVIEW_TEST_COMPANY_IDS` and `TENALI_TEST_SALES_GST_COMPANY_IDS`,
and the database test allowlist. The owner/admin must have all-store access and
a protected scoped reviewer session. Posting requires the exact confirmation
`POST TEST GST SERVICE ONLY` and a stable invoice submission key. The database
checks the proof and allowlist independently, and requires the new invoice to
have been created in the same transaction. This same-transaction check does not
support arbitrary savepoint-created invoices.

The all-posted reconciliation view includes the posted voucher and its
reversal, and source coverage recognizes the direct invoice link. These views
still omit unintegrated operational transactions and are not complete
financial statements.

The experimental `GET /reports/test-sales-gst-activity?start=...&end=...`
summarizes revenue and output CGST, SGST and IGST from linked test-service
voucher lines, net of linked cancellations in the selected voucher-date
range. It also reports distinct invoices and vouchers in the range. It excludes
all other sales, purchase/input tax, adjustments and unintegrated transactions;
it is not a GST return. This report additionally requires
`TENALI_GL_RECONCILIATION_ENABLED=true`, the mapping-review flags and tenant
allowlist above, and a protected owner/admin reviewer session. The matching
web control requires both `VITE_TEST_SALES_GST_ENABLED=true` and
`VITE_GL_RECONCILIATION_ENABLED=true`. Its aggregate is one database statement
under READ COMMITTED, which the reviewer-proof gate requires.

Revision 094 was applied to the separate hosted test project after a fresh
public-schema/data backup and rollback-only migration rehearsal. RLS, the
posting function, three period triggers and zero GST links were checked after
the upgrade. The archive was listed but not fully restored; managed schemas,
owners, grants and Storage objects were excluded. Production was not migrated.
The statement-level period locks on account transactions, receivable payments and
receivables affect all `tenali_runtime` tenants, not just allowlisted tenants:
those writes require READ COMMITTED and serialize with tenant period writes.
Local PostgreSQL tests verify that an affected write waits for its own tenant's
period lock and an unrelated tenant proceeds; they cannot prove every
operational lock ordering. Tests also cover three tenants, concurrent invoice
retries, cancellation and deferred integrity checks. A synthetic test workspace
has since been enabled for the restricted flow; that is not evidence of
production readiness or accountant approval.

### Test GST collections and immediate refunds

Revision 095 has been applied to the separate hosted test database only. For
explicitly allowlisted test tenants with cash GL already activated, the normal
receivables collection records the payment, cash transaction, voucher and retry
evidence atomically. It debits the mapped cash/bank ledger and credits the
invoice's reviewed receivable account. A collection cannot exceed the invoice.

An Accounts reversal records an immediate refund of the *entire collection*
from the original account and posts the exact inverse voucher. Use it only when
that money actually leaves the account. A paid invoice cannot be cancelled
until all its collections have been reversed, and the cancellation date cannot
precede the latest refund. The actual refund date cannot be in the future
according to the database date. This deployed flow has no pending obligation,
partial reversal of a single collection, alternate payout account, or link to
the legacy pending refund settlement flow. The distinct local-only revision 105
adds a restricted pending-obligation experiment; it is not deployed.
Disablement after posting prevents further collections and refunds, not the
underlying records.

With the collection UI flags enabled, Receivables offers "Test GST collections"
on invoice receivables, including settled ones when the open-only filter is
cleared. The paginated history identifies the original account and supports
recording a whole refund with an explicit actual refund date and confirmation.
It does not send money. History requires both receivables and accounts module
access, respects permitted stores, and is restricted by the server and database
test-collection authorization. It is not a general payment history.
The history endpoint is `GET /api/collections/receivables/{id}/test-gst-collections`
with bounded `page_size` and `cursor`; refund recording uses the existing
`POST /api/accounts/transactions/{transaction_id}/reverse` endpoint. Repeated
identical reversal submissions return the same reversal; changed details conflict.

The API requires `TENALI_GENERAL_LEDGER_ENABLED=true`, `TENALI_CASH_GL_ENABLED=true`,
`TENALI_TEST_SALES_GST_ENABLED=true`, `TENALI_TEST_GST_COLLECTION_ENABLED=true`,
and the tenant UUID in both `TENALI_TEST_SALES_GST_COMPANY_IDS` and
`TENALI_TEST_GST_COLLECTION_COMPANY_IDS`. The database separately requires
`service_gl_policy_test_allowlist`, `test_gst_collection_allowlist` and active
cash GL. The optional warning UI requires `VITE_TEST_SALES_GST_ENABLED=true`
and `VITE_TEST_GST_COLLECTION_ENABLED=true`; web flags do not authorize a tenant.
Cash GL activation is irreversible and only supports clean test tenants. The new
deferred checks also execute for writes to invoices, receivables, payments and
cash transactions belonging to other tenants; their operational impact needs
review and upgrade testing before hosted deployment.
Disposable PostgreSQL tests cover collection and refund rollback, existing
zero-tax service collections, and 094-to-095 upgrades with a previously posted
GST invoice and a previously posted service-purchase payment. These tests do
not demonstrate hosted application readiness or all production lock orderings.

## Test-only opening vouchers

Revision 093 adds `POST /test-opening-balances` under `/api/general-ledger`.
This posts one balanced opening voucher for an explicitly allowlisted **clean
test tenant**, using explicitly provided asset, liability and equity account
amounts. It does not import historical data or reconcile operational cash,
receivables, payables or stock. It is not a production opening-balance workflow.
The experimental ledger page exposes an owner/admin form only when the web is
built with `VITE_TEST_OPENING_BALANCE_ENABLED=true` as well as the ledger flag.
The web flag does not enable or authorize the endpoint; the API, scoped
session and database checks below still apply. Leave the web flag off outside
an isolated test deployment.

The form can prepare lines locally from pasted, unquoted CSV with the header
`account_code,debit,credit`. Codes must exactly match distinct active
balance-sheet accounts. Blank amounts count as zero, each row needs exactly
one positive side, and totals must balance. Preparation replaces the form
lines but does not post; review the date and lines before confirmation.
Preparation clears any existing confirmation, including when validation fails.
This is not a historical or operational balance import or reconciliation.

The endpoint requires `TENALI_GENERAL_LEDGER_ENABLED=true`,
`TENALI_TEST_OPENING_BALANCE_ENABLED=true`, the tenant UUID in
`TENALI_TEST_OPENING_BALANCE_COMPANY_IDS`, and a separate row in
`service_gl_policy_test_allowlist`. It also requires an owner/admin authenticated
through a protected scoped session and confirmation `POST TEST OPENING ONLY`.
The function checks the database proof and allowlist independently of the
process flags. It accepts a date and two to 500 distinct active tenant
balance-sheet accounts with explicit, balanced debit/credit amounts. It rejects
future dates, closed periods and the listed existing financial and stock
history. Those checks do not prove all operational history is absent.

The voucher and opening record are written atomically, once per tenant.
Identical retries return the same voucher even after period closure; changed
inputs conflict. The database rejects a forged opening source, reversal of
the opening, and vouchers dated before it. Other operational writers and
privileged database roles still require separate review. An opening on an
account also prevents later activation of the existing test-only service policy
that requires that account to have no posted activity; activate those policies
first if testing both paths. No policy is activated by the opening.

The source type is `test_opening_balance`: default manual-only reports exclude
it and show an excluded-source warning. The opt-in all-posted reconciliation
view includes it but remains incomplete. Neither view is a complete financial
statement. The isolated tests exercise three tenants, retry, closed periods,
rollback, authentication, direct source forgery and an in-flight invoice.
Revision 093 was applied to the separate test project after a public-schema
and data backup and rollback-only rehearsal. The opening table, function,
RLS and deferred voucher fence were checked; the test allowlist was unchanged
and no opening vouchers were created. A rollback-only test on the hosted test
project confirmed that an unverified reviewer was rejected; it did not test a
valid restricted-login session there. The backup archive was listed but not fully
restored, and excludes managed schemas, owners, grants and Storage objects. The
production database was not migrated.

The test-project administrative connection reports `log_parameter_max_length=-1`,
but a later test confirmed that Supabase accepts the necessary settings on a
dedicated restricted role. A temporary role configured with
`log_parameter_max_length=0`, `log_parameter_max_length_on_error=0`, and
`auto_explain.log_parameter_max_length=0` connected to the same test database,
passed `tenali_reviewer_proof_ready()`, and was removed afterward. No protected
application session or hosted posting was tested. A persistent scoped login,
process flags, and tenant allowlisting still need setup. The opening form has
been checked with mocked browser responses, not a hosted authenticated posting.

## Test-only service policy approval

Revision 090 adds `POST /test-service-policy/sales` and
`POST /test-service-policy/purchase` under `/api/general-ledger`. They are
disabled unless `TENALI_SERVICE_GL_POLICY_TEST_ENABLED=true` and the company
appears in `TENALI_SERVICE_GL_POLICY_TEST_COMPANY_IDS`. They also require the
corresponding sales or purchase service-ledger feature, a protected scoped
session with a live owner/admin proof, and a separately administered database
test allowlist. Each accepts the appropriate two tenant ledger account IDs
and the exact confirmation `ENABLE TEST SERVICE ONLY`. Database checks reject
existing document or retry history and posted activity on the selected accounts.

These are for disposable test tenants only, not a general setup workflow.
They activate immutable service-only policies and can block unsupported
transactions; there is no UI. They do not provide GST, inventory, refunds,
historical migration or statutory reports. The
database functions are also callable by a properly authorized runtime session,
so application flags are not a substitute for the database allowlist.
The history check is a cutover check. Revision 091 separately protects
experimental service-purchase retry links; its scope and limits are described
in [purchase service GL](PURCHASE_GL_SERVICE.md).

The separate configured test project was upgraded to revision 090 after a
schema-only backup. Its test-policy allowlist was verified empty. Rollback-only
checks on that project exercised balanced vouchers and tenant isolation; those
checks used a privileged login with `SET ROLE` and did not verify restricted
login authentication. They do not enable any policy or establish readiness.
The test project was later upgraded to revision 091 after a further schema-only
backup; a rollback-only check there exercised the purchase duplicate guard.
It was subsequently upgraded to revision 092 after a public-schema-and-data
backup and rollback-only rehearsal. The new review table's RLS, policy and guard
were checked, with no change to the test allowlist. That backup was not fully
restored and excludes managed schemas, owners, grants and Storage objects.
The revision 089 schema-only archive was restored to a disposable local
PostgreSQL 17 instance with owners and ACLs excluded and a precreated
`tenali_runtime` role. All 121 archived public tables and 102 policies were
present. Separately, the pre-accounting revision 069 archive's public schema
was restored under the same conditions, with all 98 archived public tables and
84 policies present. Neither test restored an Alembic version row; roles,
owners, grants, other schemas, extensions and a full Supabase restore were not
validated. These are structural checks, not complete database recovery tests.
The isolated PostgreSQL report tests also exercise the manual-voucher HTTP
routes for three synthetic tenants, including GST-registered and unregistered
companies, replay, tenant account isolation and report scope. Those tests inject
tenant identities and do not test login, GST posting or the browser.

## Default manual-only reports

The foundation service's report functions aggregate every posted voucher source. The
HTTP interface defaults to report readers filtered to
`source_type='manual'`: sales, purchases, cash, tax, inventory, and other operational
sources are excluded even where a narrowly scoped integration posts vouchers.
The interface itself forces account users' voucher source type to `manual`, and reversal
is available only for a manually sourced voucher. Reserve that source type for
human-entered vouchers; any future integration must use a distinct source type so
these reports can count and expose its excluded postings.

Each default report response includes a `scope` object stating that only manual vouchers are
included, plus the count and source-type names for any other posted vouchers in that
report's date range. Report calculations and the excluded-source count use one
SQL-statement snapshot so a concurrent posting cannot make the scope count
disagree with the displayed totals. The page repeats this scope beside every report
and prominently warns when any posted sources were excluded. Consumers must display
and preserve this metadata; they must not treat a manual-only report as a complete
trial balance or as financial statements.

## Optional posted-voucher reconciliation

For isolated testing only, administrators can explicitly select **all posted
vouchers** to reconcile the integrations that already post to the ledger. It
requires both `TENALI_GL_RECONCILIATION_ENABLED=true` on the API and
`VITE_GL_RECONCILIATION_ENABLED=true` at web build time, in addition to the
general-ledger flags. Both reconciliation flags default to off. Read access
still requires the Accounts module and access to all stores.

The five report endpoints accept `scope=all_posted`; when the API flag is off
this returns 404, and non-administrators receive 403 when it is on. The default
`scope=manual` and its existing output remain unchanged. The all-posted response
includes the posted-voucher count and source types and explicitly states that
unintegrated transactions, opening balances, inventory and tax may be missing.
Account ledger and day book include the source type, and pagination retains
the selected scope.

The optional **Direct source links** check counts sales invoices, purchases, and
account transactions dated through a selected date, and how many currently
point directly to a posted voucher dated no later than that date. It is
administrator-only under the same reconciliation flags. Counts are not amounts
or a reconciliation: categories overlap, may include cancellations and
reversals, omit other source types and reflect current links rather than
historical state. A source without a direct link may be represented by a manual
voucher. Even zero unlinked records cannot establish complete or correct
accounting, opening balances, GST, inventory valuation or statutory compliance.

**All posted is not all operational transactions.** This view is not a
complete trial balance or financial statement and must not be used for
filing, audit, lending, tax or other financial decisions. Do not enable it as
a production accounting system.

For date-range reports, the page also offers shortcuts ending on the selected
end date: daily, Monday-starting weekly, monthly, quarterly, financial
half-yearly (April or October start), and financial-year-to-date (April start).
The dates remain editable. These shortcuts do not change the selected voucher
scope or make either scope a complete financial statement.

An isolated PostgreSQL test through migration 085 checks these periods against
independently specified mixed zero-tax service, collection, vendor payment,
borrowing, cash and expense entries for two tenants. A separate three-tenant
test checks zero-tax service sales, collections, purchases and vendor payments.
It also tests synthetic manual suspense/clearing journals and linked bank
settlements; it does not prove automated gateway reconciliation. Another
three-tenant test covers borrowing, repayment, lending, collection and reviewed
zero-tax expenses and checks daily through annual posted-voucher reports for
each tenant. It then adds a service purchase and vendor payment to the same
tenant ledgers and checks the resulting combined reports; that combined
scenario also passes with migration 086 installed. These tests do not cover
GST or inventory accounting or replace a qualified accountant's review.

Another disposable PostgreSQL test uses synthetic journals only through
migration 086. It checks a reversal across a financial-year boundary, prior
earnings and a subsequent loss, scoped opening balances, excluded unposted and
future vouchers, same-voucher ledger lines across pages, whole-voucher day-book
pages and two-tenant isolation. Carry-forwards are calculated from the posted
history in the selected scope; the test does not validate imported opening
balances or statutory year-end closing. Pagination is not a single snapshot
across separate requests; restart after postings change the report period.

Additional isolated tests exercise collection and vendor-payment reversal,
cancellation, tenant isolation and period-close races through migration 086.
They use synthetic data and runtime-role connections; they do not establish
privileged-writer safety or production readiness. Revision 091's purchase
retry linkage remains experimental and is applied only to the test project.
At migration 086, 29 period-close regressions also passed for legacy cash,
borrowing, online capture, collections, vendor payments and receipts.
A separate synthetic report test checks cross-year reversals, carry-forward,
pagination, future and unposted exclusion, and tenant isolation at revision 086.
An isolated live-browser exercise used the real ledger page and HTTP routes
against a disposable revision-086 PostgreSQL database for three synthetic
tenants. Each posted a balanced manual voucher and saw only its own trial
balance; an identical retry replayed and a changed retry returned a conflict.
The browser used injected identities, the database connection was privileged,
and non-ledger endpoints were stubbed. It did not test real authentication,
restricted database login, operational posting or the configured test project.

## HTTP contract

All paths are under `/api/general-ledger` (also available at the API's root route when
enabled). Company identity always comes from authenticated tenant context; there is no
company override. Requests use the existing workspace cookie, CSRF, module, and tenant
boundaries. The accounts module is required for reads. Only owners and administrators
may create accounts, post vouchers, or reverse vouchers. Because the ledger is not
store-scoped, users restricted to particular stores cannot access it.

* `GET /accounts`, `POST /accounts`
* `POST /vouchers`, `POST /vouchers/{voucher_id}/reverse`
* `GET /reports/trial-balance?as_of=YYYY-MM-DD`
* `GET /reports/profit-and-loss?start=YYYY-MM-DD&end=YYYY-MM-DD`
* `GET /reports/balance-sheet?as_of=YYYY-MM-DD`
* `GET /reports/account-ledger/{account_id}?start=YYYY-MM-DD&end=YYYY-MM-DD`
* `GET /reports/day-book?start=YYYY-MM-DD&end=YYYY-MM-DD`
* `GET /reports/source-coverage?as_of=YYYY-MM-DD` (reconciliation flag and
  administrator required)

Manual voucher requests do not accept `source_type`; the server sets it to `manual`.
References are caller-provided, bounded, and restricted to safe identifier characters.
Money is decimal input and report monetary amounts are emitted as decimal strings to
preserve precision. Lines must balance, and the foundation rejects floats, inactive
or cross-tenant accounts, closed-period postings, and conflicting retries. Successful
writes are committed by the HTTP route; any operation or commit error rolls back.
The page clears displayed reports when an account, voucher or test refund or
receipt write is attempted, because even an interrupted response may follow a
committed write. Responses from reports invalidated while in flight are ignored.
If a voucher
outcome is uncertain, check the day book or retry with the same reference and
unchanged details; a different payload with that reference is rejected.
The account ledger uses debit-minus-credit running balances, including an opening
balance filtered to the selected scope. Account ledger and day book responses are cursor-paginated and set
`next_cursor` when more entries exist; day book pages contain whole vouchers. Re-run a
report from the first page after newly dated entries are posted. An empty account-ledger
page after a cursor shows the balance through the selected period, rather than resetting
to its opening balance. Account ledger also returns the period-wide debit and credit
totals and closing balance on every page, calculated with the same statement snapshot
as that page; the displayed page balance remains separate. Snapshots can differ across
page requests if postings change, so restart the report after changes.

`GET /reports/cash-reconciliation?as_of=YYYY-MM-DD` compares cash and bank
account balances to their currently mapped posted ledger balances. It requires
the ledger, reconciliation and cash-ledger flags and an owner or administrator
with all-store access. Unmapped accounts have null ledger balance and difference;
pending refund placeholders are excluded from operational movements. Monetary
values are decimal strings. The financial counts come from one SQL statement,
with schema identity checked before and after. Operational opening balances have
no effective date, and mappings and refund status are current rather than
historical. A matching balance does not prove complete accounting, correct
source links or bank reconciliation; rerun the comparison after changes.

This contract does not add migration, historical imports, opening balance migration,
complete operational integrations, bank reconciliation, account maintenance, approvals, or statutory
financial-statement presentation. Do not compare it as an integrated accounting ledger
or use its output for filing, lending, tax, audit, or other financial decisions.
