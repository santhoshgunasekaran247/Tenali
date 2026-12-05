# Sales GST evidence experiment

`sales_gst_evidence.inspect_invoice` is an unconnected, default-off internal
inspection primitive. It has no route, UI, posting path, migration or persisted
approval. It is not enabled by existing ledger flags. Do not deploy its
`TENALI_SALES_GST_EVIDENCE_ENABLED` setting as an accounting feature.

On an explicitly enabled test process it requires the restricted database login
and a current, transaction-bound owner/admin session proof from revision 089.
It takes the tenant period lock under READ COMMITTED, reads one tenant-scoped
invoice and reports its stored CGST, SGST and IGST sums only if the line,
document and invoice amounts reconcile exactly. Every stored line total is
required and must equal that line's taxable amount plus its three GST
components; missing, malformed or inconsistent totals are rejected, including
offsetting errors that leave the invoice total unchanged. It also retains each line's
exact component amounts and product/variant indicator, and reports whether the
invoice date is closed, whether an existing sales voucher is linked, and whether
tenant-scoped invoice cash transactions or receivable payment records exist.
Reversed receivable payments still count as history.
It never creates a voucher, mapping, review, attestation or source link.

The invoice and indicators come from one database statement, but this is a
transient, immediately staleable snapshot: it does not lock the invoice or
payment records, persist evidence, or prevent later changes. The indicators
check only the named source relationships; a false value does not establish
complete payment history. The result is not evidence that a line is a service,
tax treatment is legally correct, accounts were reviewed, or the document can
be posted. Absence of product IDs does not prove absence of stock activity.
It is not a GST return and must not authorize backfill or posting. Actual GST
ledger integration still needs database-enforced immutable evidence, authenticated
tax-account approval, atomic tenant/source/voucher and retry links, period and
cancellation/payment safeguards, and qualified tax review.

The separate `sales_gst_plan.plan_service_invoice` calculation returns an
immutable candidate-specific data type, not the general-ledger `VoucherCreate`
accepted by `post_voucher`. Candidate arithmetic is balanced and isolated in
unit tests; this type distinction is only an accidental-wiring safeguard, not a
security boundary or posting authorization. The application does not convert
or route candidates to posting; an isolated unit test verifies that the ledger
service rejects one before issuing SQL.

## Mapping review prerequisite

The `092_sales_gst_mapping_review` migration defines immutable,
review-only records for explicit receivable, revenue and output-tax accounts.
It requires a transaction-bound owner/admin proof, active tenant-owned accounts
of the expected types, distinct mappings and the database test-tenant allowlist.
It neither approves nor activates a policy or posts a voucher.
Account status can change after a review, so a future posting path must recheck
it under its own locks.

The experimental `GET` and `POST` endpoints at
`/general-ledger/test-sales-gst-mapping-reviews` are default-off. They require
`TENALI_GENERAL_LEDGER_ENABLED=true`, `TENALI_SALES_GST_REVIEW_TEST_ENABLED=true`,
and the tenant UUID in `TENALI_SALES_GST_REVIEW_TEST_COMPANY_IDS`. They also
require an owner/admin authenticated through the protected scoped database
session and the separate database test-tenant allowlist. These endpoints only
record or list reviews; they do not enable tax posting.

The complete Alembic chain through revision 092 and the review authorization,
tenant isolation, session-revocation and HTTP checks passed on a disposable
local PostgreSQL cluster. An existing service-purchase retry also replayed after
the 091-to-092 upgrade there. Revision 092 was applied to the separate test
project after a public-schema-and-data backup and a rollback-only migration
rehearsal. Its RLS, policy and guard trigger were verified, the test allowlist
was unchanged, and no reviews were created. The backup archive was listed but
not fully restored; it excludes managed schemas, owners, grants and Storage
objects. The production database was not migrated. Do not treat this review as
production GST support.
