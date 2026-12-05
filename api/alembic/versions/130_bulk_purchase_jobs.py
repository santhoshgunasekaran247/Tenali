"""Bulk Excel upload can also load supplier purchase bills."""
from alembic import op

revision = "130_bulk_purchase_jobs"
down_revision = "129_upi_deposits_into_bank"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        alter table bulk_import_jobs drop constraint if exists bulk_import_jobs_kind_check;
        alter table bulk_import_jobs add constraint bulk_import_jobs_kind_check
            check(kind in ('products','variants','hsn','parties','brands','categories','images','purchases'));
    """)


def downgrade() -> None:
    op.execute("""
        delete from bulk_import_jobs where kind='purchases';
        alter table bulk_import_jobs drop constraint if exists bulk_import_jobs_kind_check;
        alter table bulk_import_jobs add constraint bulk_import_jobs_kind_check
            check(kind in ('products','variants','hsn','parties','brands','categories','images'));
    """)
