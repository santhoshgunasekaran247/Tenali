"""Link borrowing entries to their originating account transactions."""

from alembic import op

revision = "020_borrowing_source_links"
down_revision = "019_product_minimum_order"
branch_labels = None
depends_on = None


def upgrade():
    op.execute(
        "alter table borrowings add column if not exists source_transaction_id uuid references account_transactions(id)"
    )
    op.execute(
        """
        do $$ begin
            if not exists (
                select 1 from pg_constraint c
                where c.contype='f'
                  and c.conrelid='borrowings'::regclass
                  and c.confrelid='account_transactions'::regclass
                  and c.conkey=array[(select attnum from pg_attribute
                      where attrelid='borrowings'::regclass and attname='source_transaction_id')]::smallint[]
                  and c.confkey=array[(select attnum from pg_attribute
                      where attrelid='account_transactions'::regclass and attname='id')]::smallint[]
            ) then
                alter table borrowings add constraint fk_borrowings_source_transaction_020
                    foreign key (source_transaction_id) references account_transactions(id);
            end if;
        end $$;
        create unique index if not exists uq_borrowings_source_transaction
        on borrowings(company_id, source_transaction_id)
        where source_transaction_id is not null;
        do $$ begin
            if not exists (
                select 1 from pg_index i
                where i.indexrelid='uq_borrowings_source_transaction'::regclass
                  and i.indrelid='borrowings'::regclass and i.indisunique and i.indisvalid
                  and i.indnkeyatts=2 and i.indnatts=2
                  and i.indkey[0]=(select attnum from pg_attribute
                      where attrelid='borrowings'::regclass and attname='company_id')
                  and i.indkey[1]=(select attnum from pg_attribute
                      where attrelid='borrowings'::regclass and attname='source_transaction_id')
                  and pg_get_expr(i.indpred,i.indrelid)='(source_transaction_id IS NOT NULL)'
            ) then
                raise exception 'Existing borrowing source index has an incompatible definition';
            end if;
        end $$;
        """
    )


def downgrade():
    op.execute("drop index uq_borrowings_source_transaction")
    op.execute("alter table borrowings drop column source_transaction_id")
