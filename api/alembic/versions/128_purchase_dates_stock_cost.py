"""Purchases recorded on a past date.

* ``post_product_purchase`` accepted only bills dated today. Shops enter bills days later, so any date up to
  today is now accepted. Locked periods, the books start date and the stock valuation order are still enforced
  by the existing checks in the function.
"""
from alembic import op

revision = "128_purchase_dates_stock_cost"
down_revision = "127_roles_menus_permissions"
branch_labels = None
depends_on = None

SIGNATURE = "public.post_product_purchase(uuid,uuid,uuid,uuid,uuid,uuid,uuid,text)"


def _swap(old: str, new: str) -> None:
    op.execute(f"""do $m$ declare body text; begin
        body := pg_get_functiondef('{SIGNATURE}'::regprocedure);
        if position('{old}' in body)=0 then
            raise exception 'post_product_purchase has an unexpected body';
        end if;
        execute replace(body,'{old}','{new}');
    end $m$""")


def upgrade() -> None:
    _swap("p.purchase_date<>current_date", "p.purchase_date>current_date")


def downgrade() -> None:
    _swap("p.purchase_date>current_date", "p.purchase_date<>current_date")

