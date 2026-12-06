from datetime import date, timedelta

from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.services.access import allowed_stores, is_super
from app.services.refund_settlements import PENDING_REFUND_SQL, RefundSettlementsService
from app.services.settlements_service import SettlementsService
from app.services.stores_service import get_store


class DashboardService:
    def __init__(self, db: Session):
        self.db = db
        self.identity = db.info["tenant_context"]

    def summary(self, month: date | None = None, store_id: str | None = None,
                from_date: date | None = None, to_date: date | None = None) -> dict:
        if from_date is not None or to_date is not None:
            if month is not None or from_date is None or to_date is None or from_date > to_date:
                raise HTTPException(422, "Choose a valid date range without a reporting month")
            start, end = from_date, to_date
        else:
            start = month or date.today().replace(day=1)
            if start.day != 1 or start.year == 9999:
                raise HTTPException(422, "Choose the first day of a supported month")
            end = date(start.year + (start.month == 12), start.month % 12 + 1, 1) - timedelta(days=1)
        company = str(self.identity["company_id"])
        stores = allowed_stores(self.identity)
        if store_id:
            get_store(self.db, company, store_id, require_active=False)
            stores = [store_id]
        params = {"company": company, "stores": stores, "start": start, "end": end, "today": date.today()}
        scope = "company_id=:company and (cast(:stores as uuid[]) is null or store_id=any(cast(:stores as uuid[])))"

        def permitted(module):
            return is_super(self.identity) or self.identity.get("modules") is None or module in self.identity["modules"]

        def one(query):
            return dict(self.db.execute(text(query), params).mappings().one())

        result = {"month": start.replace(day=1), "from_date": start, "to_date": end, "store_id": store_id,
                  "inventory": None, "orders": None, "purchases": None, "sales": None, "outflow": None,
                  "cash_flow": None, "receivables": None, "borrowing_outstanding": None, "lending_outstanding": None,
                  "refunds_pending": None}
        if permitted("inventory"):
            result["inventory"] = one(f"""
                with quantities as (
                    select product_id,variant_id,sum(quantity) quantity from stock_balances
                    where {scope} group by product_id,variant_id
                ), items as (
                    select p.id,p.is_active,p.reorder_enabled,p.reorder_level,
                        coalesce((select sum(q.quantity) from quantities q where q.product_id=p.id),0) quantity
                    from products p where p.company_id=:company
                    union all
                    select v.id,p.is_active and v.is_active,v.reorder_enabled,v.reorder_level,coalesce(q.quantity,0)
                    from product_variants v join products p on p.id=v.product_id
                    left join quantities q on q.product_id=p.id and q.variant_id=v.id
                    where p.company_id=:company
                )
                select (select count(*) from products where company_id=:company) total_products,
                    (select count(*) from products where company_id=:company and is_active) active_products,
                    (select count(*) from product_categories where company_id=:company and is_active) categories,
                    (select coalesce(sum(quantity),0) from quantities) quantity_in_hand,
                    count(*) filter(where is_active and reorder_enabled and quantity<=reorder_level
                        and (cast(:stores as uuid[]) is null or cardinality(cast(:stores as uuid[]))>0)) low_stock_items
                from items
            """)
        if permitted("orders") and is_super(self.identity):
            activity = one(f"""
                select count(*) filter(where status='cod_requested') to_confirm,
                    count(*) filter(where fulfilment_method='delivery' and status in
                        ('paid','confirmed','shipping_pending','shipment_booked')) to_ship,
                    count(*) filter(where status='dispatched') to_deliver,
                    count(*) filter(where status='ready_for_pickup') to_collect,
                    count(*) filter(where status='fulfilment_review') needs_review,
                    count(*) filter(where invoice_id is null and status in
                        ('paid','confirmed','shipping_pending','shipment_booked','dispatched','delivered','ready_for_pickup','collected')) to_invoice
                from shop_orders where {scope}
                    and (expires_at is null or expires_at>now() or status not in ('awaiting_payment','cod_requested','confirmed'))
            """)
            channels = self.db.execute(text(f"""
                select channel,count(*) total,
                    count(*) filter(where status='awaiting_payment' and (expires_at is null or expires_at>now())) awaiting_payment,
                    count(*) filter(where status in ('paid','confirmed','cod_requested')
                        and (status='paid' or expires_at is null or expires_at>now())) confirmed,
                    count(*) filter(where status in ('shipping_pending','shipment_booked')) to_ship,
                    count(*) filter(where status='dispatched') dispatched,
                    count(*) filter(where status in ('delivered','collected')) completed,
                    count(*) filter(where status in ('cancelled','refunded','expired')
                        or (expires_at<=now() and status in ('awaiting_payment','cod_requested','confirmed'))) closed,
                    count(*) filter(where status='fulfilment_review') needs_review,
                    count(*) filter(where status='ready_for_pickup') ready_for_pickup
                from shop_orders where {scope} and created_at>=:start and created_at<cast(:end as date)+interval '1 day'
                group by channel order by channel
            """), params).mappings().all()
            result["orders"] = {**activity, "channels": [dict(row) for row in channels]}
        if permitted("purchases"):
            result["purchases"] = one(f"""
                select count(*) filter(where purchase_date>=:start and purchase_date<=:end
                        and (status='POSTED' or (status='CANCELLED' and cancelled_at>:end))) bills,
                    coalesce(sum(total) filter(where purchase_date>=:start and purchase_date<=:end
                        and (status='POSTED' or (status='CANCELLED' and cancelled_at>:end))),0) total,
                    count(*) filter(where status='POSTED' and receipt_status='PENDING' and receipt_type<>'SERVICE') pending_receipts,
                    coalesce(sum((select coalesce(sum((line->>'quantity')::numeric),0)
                        from jsonb_array_elements(line_items) line))
                        filter(where status='POSTED' and receipt_status='PENDING' and receipt_type<>'SERVICE'),0) quantity_to_receive
                from purchases where {scope}
            """)
        if permitted("billing"):
            sales = one(f"""
                select count(*) invoices,coalesce(sum(total),0) total
                from invoices where {scope} and (status='POSTED' or (status='CANCELLED' and cancelled_at>:end))
                    and invoice_date>=:start and invoice_date<=:end
            """)
            top = self.db.execute(text(f"""
                select line->>'product_id' product_id,
                    coalesce(p.name,line->>'description') name,p.image_url,
                    coalesce(p.uom,'units') uom,sum((line->>'quantity')::numeric) quantity
                from invoices i cross join lateral jsonb_array_elements(i.document_data->'lines') line
                left join products p on p.id::text=line->>'product_id' and p.company_id=i.company_id
                where i.company_id=:company
                    and (cast(:stores as uuid[]) is null or i.store_id=any(cast(:stores as uuid[])))
                    and (i.status='POSTED' or (i.status='CANCELLED' and i.cancelled_at>:end))
                    and i.invoice_date>=:start and i.invoice_date<=:end
                    and nullif(line->>'product_id','') is not null
                group by line->>'product_id',coalesce(p.name,line->>'description'),p.image_url,p.uom
                order by quantity desc,name,product_id limit 5
            """), params).mappings().all()
            returned = one("""
                select count(*) returns,coalesce(sum(r.total),0) total from (
                    select company_id,invoice_id,return_date,total from sale_returns
                    union all
                    select company_id,invoice_id,return_date,total from product_sale_returns) r
                join invoices i on i.id=r.invoice_id and i.company_id=r.company_id
                where r.company_id=:company
                    and (cast(:stores as uuid[]) is null or i.store_id=any(cast(:stores as uuid[])))
                    and r.return_date>=:start and r.return_date<=:end
            """)
            sales = {**sales, "gross_total": sales["total"], "returns": returned["returns"],
                     "returns_total": returned["total"], "total": sales["total"] - returned["total"]}
            result["sales"] = {**sales, "top_items": [dict(row) for row in top]}
        if permitted("accounts") and stores is None:
            cash_flow = one(f"""
                select count(*) filter(where from_account_id is not null and to_account_id is null) entries,
                    coalesce(sum(amount) filter(where from_account_id is not null and to_account_id is null),0) outflow,
                    coalesce(sum(amount) filter(where from_account_id is null and to_account_id is not null),0) inflow
                from account_transactions t where company_id=:company
                    and transaction_date>=:start and transaction_date<=:end
                    and not {PENDING_REFUND_SQL}
            """)
            result["outflow"] = {"entries": cash_flow["entries"], "total": cash_flow["outflow"]}
            result["cash_flow"] = {"inflow": cash_flow["inflow"], "outflow": cash_flow["outflow"],
                                   "net": cash_flow["inflow"] - cash_flow["outflow"]}
        if permitted("receivables"):
            result["receivables"] = one(f"""
                select count(*) filter(where status in ('UNPAID','PARTIAL')) open,
                    coalesce(sum(amount_due-amount_received) filter(where status in ('UNPAID','PARTIAL')),0) outstanding,
                    count(*) filter(where status='BAD_DEBT') bad_debt,
                    count(*) filter(where status in ('UNPAID','PARTIAL') and coalesce(reminder_date,due_date)<=:today) reminders_due
                from receivables where {scope}
            """)
        if permitted("settlements") and stores is None:
            loans = SettlementsService(self.db).summarize_borrowings(company)["items"]
            result["borrowing_outstanding"] = sum(row["net_outstanding"] for row in loans)
            result["lending_outstanding"] = sum(row["net_receivable"] for row in loans)
            result["refunds_pending"] = RefundSettlementsService(self.db).summary()
        return result
