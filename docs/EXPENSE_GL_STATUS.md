# Daily expense GL: restricted test path

Migrations 079 and 080 do not enable posting. `expense_gl_plan.py` only plans a
gross debit to an explicitly selected expense ledger and credit to a mapped
cash/bank asset ledger. It neither verifies approval nor posts, links, reverses
or calculates tax. No application route calls it. Migration 081 adds a
separate restricted posting path described below; it is not complete expense
integration or production-ready accounting.

The existing daily-expense API and AI action use
`AccountsService.create_business_payment`: `purpose=expense` writes an
`account_transactions` row, not an `expenses` row; its `source_id` is an
optional related party, not an expense identifier. It is rejected when cash
GL is active. The separate `expenses` table has no cash/voucher source link,
reviewed category mapping, immutable posting request or reversal. An isolated
PostgreSQL probe confirmed that before 079 an expense row could be inserted
even with cash GL active without any cash transaction or voucher.

Migration 079 fences inserts, updates and deletes in that table for cash-GL
tenants, regardless of deployment flags. It serializes these writes with cash
activation, which also rejects existing or archived expense rows and requires
read committed isolation. Inactive tenants retain their existing expense
behavior. It does not repair rows already written before migration or establish
that deleted pre-archive history never existed.

## Test-tenant review prerequisites

Migration 080 stores append-only category reviews, exact category-to-expense
ledger approvals and zero-tax **draft reviews**. A draft is not an expense,
cash transaction, voucher or posting request. It cannot be activated or
posted unless the additional migration 081 test-only posting flag is enabled.
The review feature is off by default and has no activation endpoint.

An operator must set `TENALI_GENERAL_LEDGER_ENABLED=true`,
`TENALI_CASH_GL_ENABLED=true` and `TENALI_EXPENSE_GL_REVIEW_ENABLED=true`, and
put the tenant UUID on both `TENALI_CASH_GL_TEST_COMPANY_IDS` and
`TENALI_EXPENSE_GL_TEST_COMPANY_IDS`. A DBA must separately insert the tenant
and reason into `expense_gl_test_allowlist`. An authenticated active tenant
owner/admin may then:

- `POST /accounts/expense-gl/review/categories` with `category`,
  `ledger_account_id` and `notes`, explicitly reviewing an unused active
  tenant expense ledger.
- `POST /accounts/expense-gl/review/approvals` with `review_id` to approve that
  exact category and ledger.
- `POST /accounts/expense-gl/review/drafts` with the exact approved `category`,
  mapped cash/bank `account_id`, positive `amount`, `expense_date`,
  `description`, `zero_tax_confirmation: "ZERO TAX"` and an
  `idempotency_key`. Retries with matching values return the same draft;
  conflicting values return 409.
- `GET /accounts/expense-gl/review` to inspect category reviews and approvals;
  `posting_available` indicates whether the posting flag and cash GL are active,
  not whether any particular draft qualifies.
- `GET /accounts/expense-gl/review/drafts` to inspect saved drafts and posting
  or reversal status. Use `limit` (1–100) and `before` (the returned
  `next_cursor`) to retrieve older drafts.

These are irreversible review records. The zero-tax attestation is per draft,
is never inferred from the category, and is not proof of tax treatment.

## Restricted posting

With migration 081 and all review prerequisites above, setting
`TENALI_EXPENSE_GL_ENABLED=true` additionally allows an owner/admin to
`POST /accounts/expense-gl/review/drafts/{draft_id}/post`. Cash GL must
already be active, and the draft must use an active, company-owned, explicitly
mapped cash/bank account and an active approved expense ledger. The transaction
debits the approved expense account and credits the cash/bank ledger. Posting
is atomic and retrying the same draft returns the existing transaction and
voucher. Reverse the linked cash transaction rather than deleting it.
If the general-ledger or cash-ledger flag is off, reversing a linked cash
transaction returns HTTP 503 before staging any reversal.
Approved expense ledgers are reserved for these reviewed postings and their
reversals; unrelated vouchers and manual cash counterparts cannot use them.
They must not be used by an active service-purchase policy; the database
rejects conflicting expense reviews and purchase policy activation.
Purchase policy activation and expense review require read committed
transactions and serialize on the tenant ledger lock.
Approval also advances the ledger account's row version so a stale
repeatable-read voucher cannot bypass the reservation; such a posting must
retry in a new transaction.
Migration 081 refuses to upgrade if an approved expense ledger already has
posted activity or is already used by an active service-purchase policy, so
that pre-reservation entries cannot silently become part
of a reviewed expense ledger. Such history requires reconciliation before
the upgrade; do not delete it merely to bypass this check.

An administrator-only experimental Accounts-page interface is available when
`VITE_CASH_GL_ENABLED=true` and `VITE_EXPENSE_GL_REVIEW_ENABLED=true`, in
addition to the backend requirements above. It shows saved drafts for recovery
after an interrupted request, requires a zero-tax attestation, and confirms
before posting. The backend remains authoritative; enabling the UI does not
enable posting or grant access.
When creating an account, the gated interface also allows an administrator to
explicitly designate a new zero-opening cash/bank account as the company
account. The existing model permits only one designated company account.

There is no AI workflow for this endpoint. The legacy business-payment and AI
expense paths remain fenced for cash-GL tenants; the separate `expenses` table
is not integrated. GST, historical expenses and complete financial
statements are unsupported. Further work includes an expense-specific
activation and history attestation, and safe
integration of business-payment, AI and deletion paths. Mapping the free-text
`business_expense` label or silently treating it as a category is not safe.
Do not treat the planner or cash manual counterparts as expense integration.
Existing GL HTTP reports are not complete operational reports.

`api/tests/run_expense_gl_unavailable_isolated.py` provisions and removes a
password-protected loopback PostgreSQL 17 cluster, runs the fresh migration
chain, and tests the fence and unsupported paths. It does not test successful
expense posting or reversal because those paths are unavailable. No
configured database is accessed, migrated or activated.
`api/tests/run_expense_gl_review_isolated.py` separately tests the 080
review-only records, isolation, approval, concurrency and rollback.
The isolated borrowing GL runner can also execute
`test_expense_gl_posting_postgres.py` against a fresh database through 081;
it tests retry, reversal, period lock, rollback, access and selected
database guard cases. These tests are not a substitute for complete workflow
testing or a qualified accountant's review.
