"""Run mixed-source GL tests in the existing isolated borrowing test runner."""
import sys

from run_borrowing_gl_isolated import main


if __name__ == "__main__":
    sys.exit(main("test_mixed_gl_postgres.py"))
