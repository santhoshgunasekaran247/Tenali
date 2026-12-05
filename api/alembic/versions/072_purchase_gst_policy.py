"""Store optional purchase GST review decisions without posting to the ledger."""
from alembic import op

revision = "072_purchase_gst_policy"
down_revision = "071_inventory_valuation"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("alter table purchases add column gst_review jsonb")


def downgrade():
    raise NotImplementedError("Purchase GST review decisions must not be discarded by downgrade")
