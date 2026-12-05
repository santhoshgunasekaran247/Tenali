"""Run expense safety probes on a runner-owned loopback PostgreSQL cluster."""
import sys

from run_borrowing_gl_isolated import main


if __name__ == "__main__":
    sys.exit(main("test_expense_gl_unavailable_postgres.py"))
