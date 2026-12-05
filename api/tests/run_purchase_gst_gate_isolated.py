"""Verify the unsupported GST posting gate in the owned purchase test cluster."""
import sys

from run_purchase_gl_isolated import main


if __name__ == "__main__":
    sys.exit(main("test_purchase_gst_gate_postgres.py"))
