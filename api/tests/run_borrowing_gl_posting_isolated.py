"""Run borrowing posting tests in a fresh password-protected loopback cluster."""
import sys

from run_borrowing_gl_isolated import main


if __name__ == "__main__":
    sys.exit(main("test_borrowing_gl_postgres.py"))
