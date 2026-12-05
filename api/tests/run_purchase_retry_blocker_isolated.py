"""Verify unprotected purchase creation is unavailable in an owned cluster."""
import sys

from run_purchase_gl_isolated import main


if __name__ == "__main__":
    sys.exit(main("test_purchase_retry_blocker_postgres.py"))
