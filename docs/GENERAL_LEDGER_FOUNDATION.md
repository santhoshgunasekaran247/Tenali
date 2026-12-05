# General ledger foundation

Application voucher posting and reversal require READ COMMITTED isolation and
take the tenant period lock before locking source vouchers. Runtime-role
statements changing vouchers, lines, or period locks likewise require tenant
context and READ COMMITTED, and take that lock before row locks. This prevents
these paths from posting using a stale period snapshot. Privileged database
roles bypass this runtime-role guard and must follow the same lock protocol;
runtime session variables are not a database-authenticated tenant identity.

This foundation is an isolated **service interface**, not an integration with sales,
purchases, cash accounts, tax, inventory or existing reports. An optional, separately
gated HTTP interface is documented in `GENERAL_LEDGER_HTTP_INTERFACE.md`. Only explicitly
posted general-ledger vouchers appear in these reports. Empty or balanced reports do not establish
complete, reconciled, Tally-equivalent or statutory accounts. No historical transactions or
opening balances are inferred.

## Deployment safety

Before applying any migration, take a backup of the target database, review the
migration and verify the recovery procedure appropriate for that database. The
separate Supabase test project has been migrated through revision 088; the primary
application database remains at revision 069. Revision 070 has no destructive
downgrade, so reverting code or selecting revision 069 does not remove its schema.
Recovery requires a reviewed restore or a separately recreated database. Do not
deploy or use this as a production ledger before database, isolation, concurrency,
permission and accounting acceptance tests are completed.

For a Supabase backup, a successful database restore alone does not establish
recovery of managed services, object storage, configuration, or Vault secrets.
Vault encrypts secrets in database dumps using keys managed outside SQL; see the
[Supabase Vault documentation](https://github.com/supabase/vault). A recovery
plan must separately verify compatible extensions, key availability and secret
access without exposing secret values. Do not claim a full recovery based only
on listing or decompressing the archive.

## Opt-in PostgreSQL integration tests

The tests in `api\tests\test_general_ledger_postgres.py` are **not run against a database
unless** `TENALI_GL_TEST_DATABASE_URL` is explicitly set. An invalid URL fails before
an engine is created. Only `postgresql+psycopg`, explicit loopback host, port and user,
no query options, and a lowercase database name with a separate `test` component are
accepted. The test database name must differ from both `DATABASE_URL` in the environment
and `DATABASE_URL` in `api\.env`; ambiguous application database URLs are rejected.
`localhost` is forced to `127.0.0.1`, and the libpq host address is explicitly pinned.
Never use port forwarding, proxies, or a production PostgreSQL instance; a local proxy
can defeat any URL-only host check.

Provision a **separate disposable local PostgreSQL 13+ instance and database** first.
The test user needs `CREATE` on that database, must not itself be `tenali_runtime`, and
must be able to `SET ROLE tenali_runtime`. Provision `tenali_runtime` separately as
`NOLOGIN NOSUPERUSER NOBYPASSRLS`; the tests do not create or alter cluster roles.
For example, on that isolated instance only, an administrator can create the role and
grant it to the test user. Do not copy production data or use an application database.
Use the real dedicated username and password in place of these placeholders:

```powershell
Set-Location api
$env:TENALI_GL_TEST_DATABASE_URL = 'postgresql+psycopg://test_user:password@127.0.0.1:5432/tenali_ledger_test'
.\.venv\Scripts\python.exe -m unittest discover -s tests -p test_general_ledger_postgres.py -v
Remove-Item Env:TENALI_GL_TEST_DATABASE_URL
```

Each run creates a randomly named private schema, minimal prerequisite tables and a
tenant-scope function, then executes the real `070_general_ledger` upgrade through
Alembic operations. It tests SQL/RLS, posting and period-close concurrency with separate
connections. It drops only its own schema after the run; an interrupted process may leave
that schema for manual inspection and cleanup. Tests never create or drop databases.
This intentionally does **not** run the preceding migration chain, exercise the actual
application session hook, cover privileged/bypass-RLS callers, or validate the complete
deployment schema, all database versions, accounting policies or operational integrations.
These tests passed on an isolated local PostgreSQL 17.12 instance with synthetic data.
A staging restore and application-level end-to-end/concurrency tests are still required
before deployment.

## Service contract

`app.services.general_ledger` accepts a SQLAlchemy `Session` with `db.info["tenant_context"]`
containing matching `company_id` and optional `user_id`. The normal session tenant hook must
set the runtime role and tenant configuration. The caller must enforce appropriate accounting
permissions and must commit the entire operation on success or roll back on **any** error.
Functions never commit. Do not call them through unrestricted SQL or expose them as endpoints
without authorization and transaction handling. Dates are `datetime.date`; money is `Decimal`.

* `create_account(db, company_id, LedgerAccountCreate(code, name, account_type))` inserts
  an active account; types are `asset`, `liability`, `equity`, `income`, `expense`.
  Codes are unique per company, and classifications and codes are immutable.
* `list_accounts(db, company_id)` returns all accounts including inactive accounts.
* `post_voucher(db, company_id, VoucherCreate(voucher_date, description, source_type,
  source_id, lines))` returns `{"id": UUID, "replayed": bool}`. Each ordered line is
  `LedgerLine(account_id, debit, credit)` with exactly one positive side; at least two
  lines and equal totals are required. Amounts have at most 12 integer and two fractional
  digits; use decimal strings, integers or Decimal, never floats. Source type and ID are
  nonempty, case-sensitive caller-assigned strings unique together within the tenant. A
  same-source, same-payload retry returns the existing ID; different content returns 409.
  Line order and description are part of the payload. Separate source references must
  not be assigned to retries of the same business event.
  Voucher balance validation and source hashing use sufficient local decimal
  precision even when the caller's decimal context has a lower precision.
* `reverse_voucher(db, company_id, voucher_id, VoucherReversal(voucher_date, description,
  source_type, source_id))` posts exact opposite lines and returns the same result shape.
  A voucher can be reversed once, never before its date; a reversal cannot be reversed.
  Corrections use a reversal and a separately sourced replacement, not edits. Reversal
  requires its accounts to remain active. Closed-period postings are rejected.
* `trial_balance(db, company_id, as_of)` returns `as_of`, `items`, `debit_total`, and
  `credit_total`. Each item has `id`, `code`, `name`, `account_type`, cumulative `debit`
  and `credit`, plus net `debit_balance` and `credit_balance`.
* `profit_and_loss(db, company_id, start, end)` returns inclusive dates, `income` and
  `expenses` lists of `{id, code, name, amount}`, `income_total`, `expense_total` and
  `net_income`. Income is credit-minus-debit; expense is debit-minus-credit.
* `balance_sheet(db, company_id, as_of)` returns `asset`, `liability` and `equity` lists
  of `{id, code, name, amount}`, corresponding totals, `unclosed_earnings` and
  `liabilities_and_equity`. Income and expense balances through the date are included in
  unclosed earnings. Negative balances are retained, not silently reclassified. These are
  raw account-class summaries, not a financial-year closing or statutory presentation.

All reports include only posted vouchers, include inactive accounts, and are scoped by
company. Results are Python objects, not a JSON wire format. No currency conversion,
multi-currency handling, tax logic, account hierarchy, fiscal-year close, approval workflow,
account maintenance API, pagination or operational source validation is provided.
Trial balance, profit and loss, and balance sheet arithmetic uses sufficient local
precision for the returned account totals, including in the optional HTTP reports.
Source references are opaque: the future integration must prove ownership and existence of
the referenced operational record. The service treats the tenant context as trusted; it is
not an authorization boundary by itself.

The database has tenant RLS for the runtime role, composite tenant foreign keys, source
and reversal uniqueness, balanced posting checks and immutability guards. Service posting,
period close and runtime-role SQL writes to ledger and period-lock tables share a
transaction-scoped lock. Privileged roles, external period-lock writers and account changes
outside this service are not covered by that concurrency contract. Account reactivation or deactivation
requires a future authorized interface. Until then keep accounts active. Financial data
must not be deleted to correct it.
