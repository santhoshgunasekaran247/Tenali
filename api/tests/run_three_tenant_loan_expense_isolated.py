"""Run three-tenant synthetic GL tests on the owned disposable PostgreSQL cluster."""
import sys

from run_borrowing_gl_isolated import main


if __name__ == "__main__":
    sys.exit(main("test_three_tenant_loan_expense_owned_postgres.py"))
